#!/usr/bin/env python3
"""GitHub 조직(org)에서 '내' 커밋을 찾아 Jira 이슈로 자동 생성한다.

동작 방식
  1. 최근 LOOKBACK_HOURS 동안 push된 org 레포를 훑는다.
  2. 각 레포의 브랜치에서 GH_AUTHOR(기본: 토큰 소유자)의 커밋만 모은다.
  3. 이미 이슈를 만든 커밋(상태 파일 STATE_FILE 에 기록)은 건너뛴다.
  4. 나머지를 오래된 순서대로 Jira 이슈로 만든다. REPO_COMPONENTS 의 레포면 컴포넌트를 붙이고,
     REPO_EPIC_PROJECTS 의 레포면 그 프로젝트에 에픽을 만들어 이슈와 링크한다.
  5. 상태 파일에서 아직 머지 전인 커밋을 확인해, 머지됐으면 이슈를 완료로 전환한다.

티켓에 커밋 흔적(라벨, 커밋 링크)을 남기지 않도록, 커밋과 이슈의 연결은 로컬 상태 파일에만 둔다.
상태 파일이 없으면 예전 방식(gh-commit 라벨)으로 만든 이슈를 Jira 에서 읽어 한 번 채운다.

표준 라이브러리만 사용한다 (pip install 불필요).
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

GITHUB_API = "https://api.github.com"
# 예전 버전이 이슈에 붙이던 라벨. 상태 파일을 처음 만들 때 기존 이슈를 찾는 데만 쓴다.
LABEL_PREFIX = "gh-commit-"
MERGED_LABEL = "gh-merged"
DEFAULT_STATE_FILE = "~/Library/Application Support/automate-jira/state.json"
# 승인 흐름을 타는 ITSM 요청은 상태를 바꾸지 않고, 운영 반영을 알리는 코멘트만 한 번 남긴다.
MERGED_COMMENT = "운영 반영되었습니다. 승인 절차에 따라 진행 부탁드립니다."


def env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name, "").strip() or default
    if required and not value:
        sys.exit(f"환경변수 {name} 가 필요합니다.")
    return value or ""


def env_map(name: str) -> dict[str, str]:
    """'sms=SMSDEV;wms=WMSDEV' 형식을 {레포: 값} 으로 읽는다. 컴포넌트 이름에 쉼표·콜론이 있어 ; 로 구분한다."""
    pairs = (item.split("=", 1) for item in env(name).split(";") if "=" in item)
    return {repo.strip(): value.strip() for repo, value in pairs if repo.strip() and value.strip()}


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "y", "on")


# --------------------------------------------------------------------------- HTTP


class HttpError(Exception):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} {url}\n{body[:500]}")
        self.status = status


def request(method: str, url: str, headers: dict, body: dict | None = None, timeout: int = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            payload = json.loads(raw) if raw else None
            return payload, resp.headers
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, url, e.read().decode(errors="replace")) from None


def next_link(headers) -> str | None:
    link = headers.get("Link") or ""
    match = re.search(r'<([^>]+)>;\s*rel="next"', link)
    return match.group(1) if match else None


# ------------------------------------------------------------------------- GitHub


class GitHub:
    def __init__(self, token: str):
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "automate-jira",
        }

    def get(self, path: str, params: dict | None = None):
        url = path if path.startswith("http") else GITHUB_API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return request("GET", url, self.headers)

    def paginate(self, path: str, params: dict | None = None):
        payload, headers = self.get(path, {"per_page": 100, **(params or {})})
        yield from payload
        url = next_link(headers)
        while url:
            payload, headers = self.get(url)
            yield from payload
            url = next_link(headers)

    def login(self) -> str:
        user, _ = self.get("/user")
        return user["login"]

    def recently_pushed_repos(self, org: str, since: datetime):
        # sort=pushed 내림차순이므로 since 이전 레포가 나오면 중단한다.
        for repo in self.paginate(f"/orgs/{org}/repos", {"type": "all", "sort": "pushed", "direction": "desc"}):
            pushed_at = repo.get("pushed_at")
            if not pushed_at or parse_ts(pushed_at) < since:
                break
            if repo.get("archived"):
                continue
            yield repo

    def graphql(self, query: str, variables: dict) -> dict:
        payload, _ = request("POST", GITHUB_API + "/graphql", self.headers, {"query": query, "variables": variables})
        if payload.get("errors"):
            raise RuntimeError(f"GraphQL 오류: {payload['errors']}")
        return payload["data"]

    def user_node_id(self, login: str) -> str:
        return self.graphql("query($login: String!) { user(login: $login) { id } }", {"login": login})["user"]["id"]

    def branch_commits(self, owner: str, name: str, author_id: str, since: datetime):
        """최근 갱신된 브랜치들에서 author 의 커밋을 (branch, commit) 으로 돌려준다.

        TAG_COMMIT_DATE 정렬은 브랜치에서 날짜순을 보장하지 않으므로(예: sms 에서 prd 가 더 최근
        master 보다 먼저 온다) 중간에 멈추지 않고 모든 브랜치를 보며 since 이전 브랜치만 건너뛴다.
        """
        cursor = None
        while True:
            data = self.graphql(BRANCH_COMMITS_QUERY, {
                "owner": owner, "name": name, "cursor": cursor, "since": iso(since), "author": author_id,
            })
            refs = data["repository"]["refs"]
            for ref in refs["nodes"]:
                target = ref["target"]
                if not target.get("committedDate"):  # 태그 등 커밋이 아닌 대상
                    continue
                if parse_ts(target["committedDate"]) < since:
                    continue
                for commit in target["history"]["nodes"]:
                    yield ref["name"], commit
            if not refs["pageInfo"]["hasNextPage"]:
                return
            cursor = refs["pageInfo"]["endCursor"]

    def commit_detail(self, full_name: str, sha: str) -> dict:
        data, _ = self.get(f"/repos/{full_name}/commits/{sha}")
        return {
            "additions": data.get("stats", {}).get("additions", 0),
            "deletions": data.get("stats", {}).get("deletions", 0),
            "files": [
                {
                    "name": f.get("filename", "?"),
                    "status": f.get("status", "?"),
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                    "patch": f.get("patch", ""),
                }
                for f in data.get("files") or []
            ],
        }

    def merge_reason(self, owner: str, name: str, sha: str, base_branches: set[str]) -> str | None:
        """커밋이 머지됐으면 그 근거(사람이 읽을 문장)를, 아니면 None 을 돌려준다.

        - 커밋을 포함한 PR 이 머지됨 (squash/rebase 머지도 PR 로 잡힌다)
        - 또는 커밋이 기본 브랜치에 이미 들어가 있음 (PR 없이 직접 push 한 경우)
        base_branches 가 비어 있지 않으면 그 브랜치로 머지된 경우만 인정한다.
        """
        data = self.graphql(MERGE_QUERY, {"owner": owner, "name": name, "oid": sha})
        repo = data["repository"]
        commit = repo and repo["object"]
        if not commit:  # 레포가 없거나 force-push 등으로 커밋이 사라짐
            return None
        for pr in commit["associatedPullRequests"]["nodes"]:
            if pr["merged"] and (not base_branches or pr["baseRefName"] in base_branches):
                return (f"PR #{pr['number']} \"{pr['title']}\" 이(가) {pr['baseRefName']} 브랜치에 머지되어 "
                        f"작업을 완료 처리합니다. {pr['url']}")
        default = repo["defaultBranchRef"]["name"]
        if base_branches and default not in base_branches:
            return None
        compare, _ = self.get(f"/repos/{owner}/{name}/compare/{urllib.parse.quote(default)}...{sha}")
        if compare["status"] in ("behind", "identical"):
            return f"커밋이 {default} 브랜치에 반영되어 작업을 완료 처리합니다."
        return None


MERGE_QUERY = """
query($owner: String!, $name: String!, $oid: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    object(oid: $oid) {
      ... on Commit {
        associatedPullRequests(first: 10) {
          nodes { number title url merged baseRefName }
        }
      }
    }
  }
}
"""


BRANCH_COMMITS_QUERY = """
query($owner: String!, $name: String!, $cursor: String, $since: GitTimestamp!, $author: ID!) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/heads/", first: 25, after: $cursor,
         orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        target {
          ... on Commit {
            committedDate
            history(first: 100, since: $since, author: {id: $author}) {
              nodes {
                oid
                url
                message
                parents { totalCount }
                author { name date }
              }
            }
          }
        }
      }
    }
  }
}
"""


# --------------------------------------------------------------------------- Jira


class Jira:
    def __init__(self, base_url: str, email: str, token: str):
        self.base_url = base_url.rstrip("/")
        basic = base64.b64encode(f"{email}:{token}".encode()).decode()
        self.headers = {
            "Authorization": f"Basic {basic}",
            "Accept": "application/json",
            "User-Agent": "automate-jira",
        }

    def call(self, method: str, path: str, body: dict | None = None):
        payload, _ = request(method, self.base_url + path, self.headers, body)
        return payload

    def my_account_id(self) -> str:
        return self.call("GET", "/rest/api/3/myself")["accountId"]

    def issue_type_names(self, project: str) -> list[str]:
        result = self.call("GET", f"/rest/api/3/issue/createmeta/{urllib.parse.quote(project)}/issuetypes")
        return [t["name"] for t in result.get("issueTypes", result.get("values", []))]

    def create_issue(self, fields: dict) -> str:
        return self.call("POST", "/rest/api/3/issue", {"fields": fields})["key"]

    def create_request(self, service_desk: str, request_type: str, answers: dict) -> str:
        """포털과 같은 경로로 고객 요청을 만든다. 양식(form)에 답해야 자동화가 승인자·담당자를 채운다."""
        return self.call("POST", "/rest/servicedeskapi/request", {
            "serviceDeskId": service_desk, "requestTypeId": request_type,
            "requestFieldValues": {}, "form": {"answers": answers},
        })["issueKey"]

    def update_fields(self, key: str, fields: dict) -> None:
        self.call("PUT", f"/rest/api/3/issue/{key}", {"fields": fields})

    def status_category(self, key: str) -> str:
        return self.call("GET", f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]["statusCategory"]["key"]

    def comment(self, key: str, text: str) -> None:
        self.call("POST", f"/rest/api/3/issue/{key}/comment", {"body": {
            "type": "doc", "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
        }})

    def link(self, a: str, b: str, link_type: str) -> None:
        self.call("POST", "/rest/api/3/issueLink", {
            "type": {"name": link_type}, "outwardIssue": {"key": a}, "inwardIssue": {"key": b},
        })

    def legacy_commit_issues(self, projects: list[str]):
        """예전 버전이 gh-commit 라벨을 붙여 만든 이슈를 모두 돌려준다 (상태 파일 초기화용)."""
        in_projects = ", ".join(f'"{p}"' for p in projects)
        body = {
            "jql": f'project in ({in_projects}) AND labels = "{LABEL_PREFIX.rstrip("-")}" ORDER BY created ASC',
            "fields": ["labels", "description", "status", "issuetype"],
            "maxResults": 100,
        }
        while True:
            result = self.call("POST", "/rest/api/3/search/jql", body)
            yield from result.get("issues", [])
            token = result.get("nextPageToken")
            if not token:
                return
            body["nextPageToken"] = token

    def transitions(self, key: str, with_fields: bool = False) -> list[dict]:
        query = "?expand=transitions.fields" if with_fields else ""
        return self.call("GET", f"/rest/api/3/issue/{key}/transitions{query}")["transitions"]

    def cloud_id(self) -> str:
        if not hasattr(self, "_cloud_id"):
            self._cloud_id = self.call("GET", "/_edge/tenant_info")["cloudId"]
        return self._cloud_id

    def run_manual_rule(self, rule_id: str, issue_id: str) -> None:
        """이슈 화면의 '자동화' 메뉴에서 수동 규칙을 누르는 것과 같다 (Jira 웹이 쓰는 내부 API)."""
        cloud = self.cloud_id()
        result = self.call("POST", f"/gateway/api/automation/internal-api/jira/{cloud}/pro/rest/v1/rules/manual/"
                                   f"invocation/{rule_id}", {"objects": [f"ari:cloud:jira:{cloud}:issue/{issue_id}"]})
        statuses = [i.get("status") for i in result.get("invocations", [])]
        if statuses != ["SUCCESS"]:
            raise RuntimeError(f"자동화 규칙 실행 실패: {result}")

    @staticmethod
    def linked_dev_issue(issue: dict, link_type: str, own_project: str) -> str | None:
        for link in issue["fields"].get("issuelinks", []):
            other = link.get("outwardIssue") or link.get("inwardIssue")
            if link["type"]["name"] == link_type and other and not other["key"].startswith(f"{own_project}-"):
                return other["key"]
        return None

    def cancel(self, key: str, dry_run: bool) -> str | None:
        """취소 상태로 바로 가는 전환이 있으면 옮긴다."""
        step = next((t for t in self.transitions(key) if t["to"]["statusCategory"]["key"] == "done"
                     and any(w in f"{t['name']} {t['to']['name']}".lower() for w in ("취소", "cancel"))), None)
        if not step:
            return None
        if not dry_run:
            self.call("POST", f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": step["id"]}})
        return step["to"]["name"]

    def status(self, key: str) -> dict:
        return self.call("GET", f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]

    def editable_field(self, key: str, field: str) -> dict | None:
        return self.call("GET", f"/rest/api/3/issue/{key}/editmeta")["fields"].get(field)

    def complete(self, key: str, preferred: str, comment: str | None, dry_run: bool) -> str | None:
        """이슈를 완료 상태로 옮기고 도착한 상태 이름을 돌려준다. 갈 방법이 없으면 None.

        '할 일 → 진행 중 → 완료' 처럼 바로 갈 수 없는 워크플로는 아직 안 거친 상태를 따라 최대 6단계까지 간다.
        dry_run 이면 실제로 옮기지 않고 경로만 계산한다(첫 단계까지만 확인 가능).
        """
        path: list[dict] = []
        visited = {self.call("GET", f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]["name"]}
        for _ in range(6):
            transitions = self.transitions(key)
            done = pick_done_transition(transitions, preferred)
            if done:
                path.append(done)
                break
            # 진행 중 상태를 우선 거치고, SMSDEV 처럼 '백로그 → 미해결' 을 먼저 지나야 하면 할 일 상태도 거친다.
            candidates = [t for t in transitions if t["to"]["name"] not in visited
                          and not any(w in f"{t['name']} {t['to']['name']}".lower() for w in HOLD_WORDS)]
            step = next((t for category in ("indeterminate", "new") for t in candidates
                         if t["to"]["statusCategory"]["key"] == category), None)
            if not step:
                return None
            path.append(step)
            visited.add(step["to"]["name"])
            if dry_run:  # 실제로 옮기지 않으면 그다음 전환은 알 수 없다
                return " → ".join(t["to"]["name"] for t in path) + " → …"
            self.call("POST", f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": step["id"]}})
        else:
            return None

        if not dry_run:
            if comment:
                self.comment(key, comment)
            self.call("POST", f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": path[-1]["id"]}})
        return " → ".join(t["to"]["name"] for t in path)


# 상태 분류는 '완료'지만 작업이 끝난 게 아닌 전환 (예: ITSM 의 '취소')
NOT_DONE_WORDS = ("취소", "거절", "반려", "철회", "cancel", "reject", "decline", "won't", "invalid", "duplicate")


# 진행 중 분류지만 작업을 멈추는 전환. 완료로 가는 길에 거치면 안 된다 (예: ITSM 의 '보류').
HOLD_WORDS = ("보류", "hold")


def pick_done_transition(transitions: list[dict], preferred: str) -> dict | None:
    if preferred:
        return next((t for t in transitions if preferred in (t["name"], t["to"]["name"])), None)
    for t in transitions:
        name = f"{t['name']} {t['to']['name']}".lower()
        if t["to"]["statusCategory"]["key"] == "done" and not any(w in name for w in NOT_DONE_WORDS):
            return t
    return None


COMMIT_URL_RE = re.compile(r"https://github\.com/([^/\"]+)/([^/\"]+)/commit/([0-9a-f]{40})")


# ------------------------------------------------------------------------ commits


@dataclass
class Commit:
    sha: str
    repo: str
    branch: str
    message: str
    url: str
    author_name: str
    date: str

    @property
    def title(self) -> str:
        return self.message.splitlines()[0].strip() if self.message.strip() else "(no message)"


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_commits(gh: GitHub, org: str, author: str, since: datetime, all_branches: bool, skip_merges: bool,
                    repo_filter: set[str]) -> list[Commit]:
    author_id = gh.user_node_id(author)
    commits: dict[str, Commit] = {}
    for repo in gh.recently_pushed_repos(org, since):
        if repo_filter and repo["name"] not in repo_filter:
            continue
        default = repo["default_branch"]
        for branch, c in gh.branch_commits(repo["owner"]["login"], repo["name"], author_id, since):
            if not all_branches and branch != default:
                continue
            if skip_merges and c["parents"]["totalCount"] > 1:
                continue
            # 같은 커밋이 여러 브랜치에 있으면 기본 브랜치를 우선 기록한다.
            if c["oid"] in commits and branch != default:
                continue
            commits[c["oid"]] = Commit(
                sha=c["oid"],
                repo=repo["full_name"],
                branch=branch,
                message=c["message"],
                url=c["url"],
                author_name=c["author"]["name"],
                date=c["author"]["date"],
            )
    return sorted(commits.values(), key=lambda c: c.date)


# ---------------------------------------------------------------------------- LLM

# 사내 AX Link 게이트웨이(OpenAI Chat Completions 형식). 모델명 프리픽스로 provider 가 정해진다.
AX_LINK_API = "https://ax-link-api.fnf.co.kr/v1/chat/completions"
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
MAX_FILES_IN_PROMPT = 40
MAX_DIFF_CHARS = 6000

TICKET_SYSTEM_PROMPT = """\
당신은 F&F IT 조직의 개발자입니다. 방금 GitHub에 올린 커밋을 근거로, 사내 IT 업무 요청 채널(Jira ITSM)에 \
남길 작업 티켓을 직접 작성합니다. 이 티켓은 현업 담당자와 IT 동료가 "무엇이, 왜, 어떻게 바뀌었는지"를 \
코드를 보지 않고도 이해할 수 있어야 합니다.

아래 JSON 하나만 출력하세요. 코드펜스나 다른 설명은 붙이지 마세요.
{
  "summary": "티켓 제목. 60자 이내. 어떤 화면/기능에서 무엇을 개선·수정했는지 업무 언어로. 레포 이름, 'feat:'/'fix:' 같은 접두어는 빼세요.",
  "background": "왜 이 작업이 필요했는지 2~3문장. 어떤 문제나 요구가 있었는지.",
  "changes": ["무엇을 어떻게 바꿨는지 3~6개 항목. 각 항목은 한 문장, '~하도록 수정' '~를 추가' 같은 개조식."],
  "impact": "이 변경으로 사용자·업무에 무엇이 나아지는지 1~3문장.",
  "check_points": ["배포 후 현업이나 IT가 확인해 보면 좋을 점 0~3개. 근거가 없으면 빈 배열."],
  "tasks": [{"summary": "개발 작업 제목. 40자 이내.", "description": "이 작업에서 한 일 1~3문장."}]
}

작성 규칙:
- 근거는 제공된 커밋 메시지, 변경 파일, 줄 수(있으면 diff)에 실제로 드러난 사실로 한정합니다. \
없는 기능·수치·영향을 지어내지 마세요. 확실하지 않은 내용은 쓰지 마세요.
- 전문 용어는 필요한 만큼만 쓰고, 파일명·함수명 나열보다 화면·기능·업무 흐름 중심으로 설명하세요.
- 정중한 존댓말 서술체. 과장된 홍보 문구, 이모지, 마크다운 문법은 쓰지 마세요.
- 커밋 해시, 링크, 브랜치 이름은 넣지 마세요. '커밋'이라는 단어나 자동으로 만들어졌다는 표현도 쓰지 마세요.
- tasks는 이 커밋의 작업을 개발팀 백로그(에픽 아래 작업)용으로 나눈 것입니다. 화면·API·DB·배치·설정처럼 \
성격이 다른 변경은 따로, 같은 성격의 자잘한 변경은 하나로 묶어 1~6개로 나누세요. 작은 커밋이면 1개로 충분합니다."""

# Co-Authored-By 같은 트레일러가 남아 있으면 모델이 그걸 내용으로 착각하므로 지운다.
TRAILER_RE = re.compile(
    r"^\s*(co-authored-by:|signed-off-by:|co-committed-by:|reviewed-by:|🤖|generated with\b)", re.IGNORECASE
)


def clean_message(message: str) -> str:
    return "\n".join(line for line in message.splitlines() if not TRAILER_RE.match(line)).strip()


def llm_complete(system: str, user: str, api_key: str, model: str) -> str:
    payload, _ = request("POST", AX_LINK_API, {"Authorization": f"Bearer {api_key}", "User-Agent": "automate-jira"}, {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": 4096,
    }, timeout=120)
    choices = payload.get("choices") or []
    text = (choices[0].get("message", {}).get("content") or "").strip() if choices else ""
    if not text:
        raise RuntimeError(f"AX Link 응답이 비어 있음: {str(payload)[:200]}")
    return text


def ticket_prompt(c: Commit, detail: dict, send_diff: bool) -> str:
    message = clean_message(c.message)
    subject, _, body = message.partition("\n")
    lines = [
        f"저장소: {c.repo} (브랜치 {c.branch})",
        f"커밋 제목: {subject}",
    ]
    if body.strip():
        lines.append(f"커밋 본문:\n{body.strip()}")
    lines.append(f"변경 규모: 파일 {len(detail['files'])}개, +{detail['additions']} / -{detail['deletions']} 줄")
    lines.append("변경 파일:")
    for f in detail["files"][:MAX_FILES_IN_PROMPT]:
        lines.append(f"  - {f['status']} {f['name']} (+{f['additions']}/-{f['deletions']})")
    if len(detail["files"]) > MAX_FILES_IN_PROMPT:
        lines.append(f"  - …외 {len(detail['files']) - MAX_FILES_IN_PROMPT}개 파일")
    if send_diff:
        budget = MAX_DIFF_CHARS
        for f in detail["files"]:
            if not f["patch"] or budget <= 0:
                continue
            chunk = f["patch"][:budget]
            budget -= len(chunk)
            lines.append(f"diff {f['name']}:\n{chunk}")
    lines.append("\n위 커밋을 바탕으로 작업 티켓 JSON을 작성해 주세요.")
    return "\n".join(lines)


def parse_ticket(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)  # 모델이 코드펜스를 붙여도 본문 JSON 만 꺼낸다
    if not match:
        raise RuntimeError(f"JSON 을 찾지 못함: {text[:200]}")
    ticket = json.loads(match.group(0))
    if not str(ticket.get("summary", "")).strip():
        raise RuntimeError("summary 가 비어 있음")
    return {
        "summary": str(ticket["summary"]).strip(),
        "background": str(ticket.get("background") or "").strip(),
        "changes": [str(x).strip() for x in ticket.get("changes") or [] if str(x).strip()],
        "impact": str(ticket.get("impact") or "").strip(),
        "check_points": [str(x).strip() for x in ticket.get("check_points") or [] if str(x).strip()],
        "tasks": [
            {"summary": str(t["summary"]).strip(), "description": str(t.get("description") or "").strip()}
            for t in ticket.get("tasks") or [] if isinstance(t, dict) and str(t.get("summary") or "").strip()
        ],
    }


def write_ticket(c: Commit, detail: dict) -> dict | None:
    """LLM 으로 티켓 문구를 만든다. 꺼져 있거나 실패하면 None (커밋 메시지 그대로 사용)."""
    api_key = env("AX_LINK_API_KEY")
    if not api_key or not env_bool("USE_LLM", True):
        return None
    try:
        text = llm_complete(TICKET_SYSTEM_PROMPT, ticket_prompt(c, detail, env_bool("SEND_DIFF", False)),
                            api_key, env("AX_LINK_MODEL", DEFAULT_MODEL))
        return parse_ticket(text)
    except (HttpError, RuntimeError, ValueError, OSError) as e:
        print(f"  ! LLM 문구 생성 실패, 커밋 메시지로 대체 ({c.repo}@{c.sha[:7]}): {e}", file=sys.stderr)
        return None


# ------------------------------------------------------------------------ issues


def adf_text(text: str, href: str | None = None, strong: bool = False) -> dict:
    node = {"type": "text", "text": text}
    marks = []
    if href:
        marks.append({"type": "link", "attrs": {"href": href}})
    if strong:
        marks.append({"type": "strong"})
    if marks:
        node["marks"] = marks
    return node


def adf_heading(text: str) -> dict:
    return {"type": "heading", "attrs": {"level": 3}, "content": [adf_text(text)]}


def adf_paragraph(text: str) -> dict:
    return {"type": "paragraph", "content": [adf_text(text)]}


def adf_bullets(items: list[str]) -> dict:
    return {"type": "bulletList", "content": [
        {"type": "listItem", "content": [adf_paragraph(item)]} for item in items
    ]}


def adf_description(c: Commit, ticket: dict | None) -> dict:
    content = []
    if ticket:
        if ticket["background"]:
            content += [adf_heading("배경"), adf_paragraph(ticket["background"])]
        if ticket["changes"]:
            content += [adf_heading("작업 내용"), adf_bullets(ticket["changes"])]
        if ticket["impact"]:
            content += [adf_heading("기대 효과"), adf_paragraph(ticket["impact"])]
        if ticket["check_points"]:
            content += [adf_heading("확인 포인트"), adf_bullets(ticket["check_points"])]
    if not content:  # LLM 이 없으면 커밋 메시지를 문단으로 옮긴다
        lines = [line.strip() for line in clean_message(c.message).splitlines() if line.strip()]
        content = [adf_paragraph(line) for line in lines] or [adf_paragraph(c.title)]
    return {"type": "doc", "version": 1, "content": content}


def issue_fields(c: Commit, ticket: dict | None, project: str, issue_type: str,
                 labels: list[str], assignee: str | None, component: str | None = None) -> dict:
    repo_name = c.repo.split("/", 1)[1]
    title = ticket["summary"] if ticket else c.title
    fields = {
        "project": {"key": project},
        "issuetype": {"name": issue_type},
        "summary": f"[{repo_name}] {title}"[:255],
        "description": adf_description(c, ticket),
    }
    if labels:
        fields["labels"] = labels
    if assignee:
        fields["assignee"] = {"accountId": assignee}
    if component:
        fields["components"] = [{"name": component}]
    return fields


def epic_tasks(c: Commit, ticket: dict | None) -> list[dict]:
    """에픽 아래 둘 작업 목록. LLM 이 나눈 tasks → 없으면 작업 내용 항목 → 그것도 없으면 커밋 제목 1개."""
    if ticket and ticket["tasks"]:
        return ticket["tasks"]
    if ticket and ticket["changes"]:
        return [{"summary": change, "description": ""} for change in ticket["changes"]]
    return [{"summary": ticket["summary"] if ticket else c.title, "description": ""}]


def task_fields(c: Commit, task: dict, project: str, issue_type: str, epic_key: str,
                labels: list[str], assignee: str | None) -> dict:
    fields = {
        "project": {"key": project},
        "issuetype": {"name": issue_type},
        "parent": {"key": epic_key},
        "summary": f"[{c.repo.split('/', 1)[1]}] {task['summary']}"[:255],
    }
    if task["description"]:
        fields["description"] = {"type": "doc", "version": 1, "content": [adf_paragraph(task["description"])]}
    if labels:
        fields["labels"] = labels
    if assignee:
        fields["assignee"] = {"accountId": assignee}
    return fields


# ITSM 「시스템 변경 요청(신규/개선)」 양식의 질문 번호 (양식 템플릿 d30ecaf0…). 양식이 바뀌면 같이 고친다.
FORM_SUMMARY, FORM_BACKGROUND, FORM_DESCRIPTION = "16", "6", "9"
FORM_APPROVER, FORM_SYSTEM = "34", "100"
FORM_HAS_DEADLINE, FORM_HAS_WISH_DATE = "11", "13"  # 선택지 "2" = 아니오


def request_answers(c: Commit, fields: dict, ticket: dict | None, system_id: str, approver: str) -> dict:
    background = (ticket or {}).get("background") or f"{c.title} 작업을 운영에 반영하기 위한 요청입니다."
    return {
        FORM_SUMMARY: {"text": fields["summary"]},
        FORM_BACKGROUND: {"adf": {"type": "doc", "version": 1, "content": [adf_paragraph(background)]}},
        FORM_DESCRIPTION: {"adf": fields["description"]},
        FORM_APPROVER: {"users": [approver]},
        FORM_SYSTEM: {"choices": [system_id]},
        FORM_HAS_DEADLINE: {"choices": ["2"]},
        FORM_HAS_WISH_DATE: {"choices": ["2"]},
    }


def require_issue_type(jira: Jira, project: str, issue_type: str, env_name: str) -> None:
    available = jira.issue_type_names(project)
    if issue_type not in available:
        sys.exit(f"프로젝트 {project} 에 이슈 유형 '{issue_type}' 이 없습니다. {env_name} 을 다음 중 하나로 지정하세요: {available}")


# -------------------------------------------------------------------------- state


class State:
    """커밋별로 만든 이슈를 기억하는 로컬 파일.

    {sha: {"repo": "owner/name", "itsm": key, "epic": key, "tasks": [key, ...], "merged": bool,
           "steps": [상태, ...], "flow_done": bool}}
    merged 는 머지 처리(완료 전환·운영 반영 코멘트)를 끝냈다는 뜻이다.
    steps 는 ITSM 요청에서 대신 진행한 상태들, flow_done 은 더 진행할 단계가 없다는 뜻이다.
    """

    def __init__(self, path: str):
        self.path = os.path.expanduser(path)
        self.loaded = os.path.exists(self.path)
        self.data: dict[str, dict] = {}
        if self.loaded:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    def get(self, sha: str) -> dict:
        return self.data.get(sha, {})

    def entry(self, sha: str, repo: str) -> dict:
        return self.data.setdefault(sha, {"repo": repo, "tasks": [], "merged": False})

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.path)  # 쓰는 도중 꺼져도 파일이 깨지지 않게 한 번에 바꾼다


def seed_state(jira: Jira, state: State, projects: list[str], project: str, epic_type: str) -> None:
    """예전 버전이 라벨을 붙여 만든 이슈로 상태 파일을 채운다. 이걸 안 하면 예전 커밋이 다시 만들어진다."""
    sha_re = re.compile(re.escape(LABEL_PREFIX) + r"([0-9a-f]{40})$")
    open_shas: set[str] = set()
    for issue in jira.legacy_commit_issues(projects):
        f = issue["fields"]
        sha = next((m.group(1) for label in f.get("labels") or [] if (m := sha_re.match(label))), None)
        if not sha:
            continue
        match = COMMIT_URL_RE.search(json.dumps(f.get("description") or {}))
        e = state.entry(sha, f"{match.group(1)}/{match.group(2)}" if match else "")
        if issue["key"].startswith(f"{project}-"):
            e["itsm"] = issue["key"]
        elif f["issuetype"]["name"] == epic_type:
            e["epic"] = issue["key"]
        else:
            e["tasks"].append(issue["key"])
        if f["status"]["statusCategory"]["key"] != "done" and MERGED_LABEL not in (f.get("labels") or []):
            open_shas.add(sha)
    for sha, e in state.data.items():
        e["merged"] = sha not in open_shas
    print(f"[상태] 기존 라벨 이슈로 상태 파일을 만듦: 커밋 {len(state.data)}개, 머지 확인 대기 {len(open_shas)}개")


# --------------------------------------------------------------------------- main


def create_issues(gh: GitHub, jira: Jira, state: State, org: str, project: str, labels: list[str],
                  dry_run: bool) -> int:
    author = env("GH_AUTHOR") or gh.login()
    since = datetime.now(timezone.utc) - timedelta(hours=float(env("LOOKBACK_HOURS", "24")))
    repo_filter = {r.strip() for r in env("GH_REPOS").split(",") if r.strip()}

    print(f"[생성] org={org} author={author} since={iso(since)}")
    commits = collect_commits(
        gh, org, author, since,
        all_branches=env("BRANCH_SCOPE", "all") == "all",
        skip_merges=env_bool("SKIP_MERGE_COMMITS", True),
        repo_filter=repo_filter,
    )
    print(f"내 커밋 {len(commits)}개 발견")
    if not commits:
        return 0

    components = env_map("REPO_COMPONENTS")
    epic_projects = env_map("REPO_EPIC_PROJECTS")
    # JIRA_REQUEST_TYPE_ID 가 있으면 ITSM 에 '작업' 대신 승인 흐름을 타는 고객 요청을 만든다.
    # 요청의 필수 항목인 '시스템' 을 정할 수 없는 레포(REPO_ITSM_SYSTEMS 에 없고 * 기본값도 없음)는 ITSM 에 만들지 않는다.
    request_type = env("JIRA_REQUEST_TYPE_ID")
    systems = env_map("REPO_ITSM_SYSTEMS")
    erp_rule = bool(request_type and env("ERP_RULE_ID"))

    def repo_name(c: Commit) -> str:
        return c.repo.split("/", 1)[1]

    def system_of(c: Commit) -> str | None:
        return systems.get(repo_name(c)) or systems.get("*")

    def needs_itsm(c: Commit) -> bool:
        return "itsm" not in state.get(c.sha) and (not request_type or system_of(c) is not None)

    # 에픽은 ITSM 이슈와 따로 확인한다. 에픽 생성만 실패했던 커밋은 다음 실행에서 에픽만 다시 만든다.
    def needs_epic(c: Commit) -> bool:
        if erp_rule:  # 에픽은 ITSM 자동화 규칙이 만든다 (link_erp_epics)
            return False
        return repo_name(c) in epic_projects and "epic" not in state.get(c.sha)

    unmapped = sorted({repo_name(c) for c in commits if "itsm" not in state.get(c.sha) and not needs_itsm(c)})
    if unmapped:
        print(f"  ! REPO_ITSM_SYSTEMS 에 없는 레포라 ITSM 요청을 만들지 않음: {', '.join(unmapped)}")
    todo = [c for c in commits if needs_itsm(c) or needs_epic(c)]
    new_count = sum(needs_itsm(c) for c in todo)
    print(f"이미 등록됨 {len(commits) - new_count}개, 새로 생성할 커밋 {new_count}개, "
          f"에픽만 만들 커밋 {len(todo) - new_count}개")
    if not todo:
        return 0

    issue_type = env("JIRA_ISSUE_TYPE", "Task")
    if request_type:
        service_desk = env("JIRA_SERVICE_DESK_ID", required=True)
        approver = env("ITSM_APPROVER_ACCOUNT_ID", required=True)
    else:
        require_issue_type(jira, project, issue_type, "JIRA_ISSUE_TYPE")
    epic_type = env("EPIC_ISSUE_TYPE", "에픽")
    task_type = env("EPIC_TASK_TYPE", "작업")
    for epic_project in {epic_projects[repo_name(c)] for c in todo if needs_epic(c)}:
        require_issue_type(jira, epic_project, epic_type, "EPIC_ISSUE_TYPE")
        require_issue_type(jira, epic_project, task_type, "EPIC_TASK_TYPE")
    link_type = env("EPIC_LINK_TYPE", "Relates")
    assignee = env("JIRA_ASSIGNEE_ACCOUNT_ID", "me")
    if assignee == "me":
        assignee = jira.my_account_id()
    elif assignee == "none":
        assignee = None

    failed = 0
    for c in todo:
        try:
            detail = gh.commit_detail(c.repo, c.sha)
            ticket = write_ticket(c, detail)
            fields = issue_fields(c, ticket, project, issue_type, labels, assignee, components.get(repo_name(c)))
            epic_project = epic_projects.get(repo_name(c)) if needs_epic(c) else None
            epic_fields = epic_project and issue_fields(c, ticket, epic_project, epic_type, labels, assignee)
            if dry_run:
                key = state.get(c.sha).get("itsm")
                kind = "(새 시스템 변경 요청)" if request_type else "(새 이슈)"
                print(f"  [dry-run] {c.repo}@{c.sha[:7]} → {key or (kind if needs_itsm(c) else '(ITSM 없음)')} "
                      f"{fields['summary']}"
                      + (f" / 컴포넌트 {fields['components'][0]['name']}"
                         if "components" in fields and needs_itsm(c) and not request_type else "")
                      + (f" / {epic_project} 에픽 생성 후 {link_type} 링크" if epic_project else ""))
                if ticket and needs_itsm(c):
                    print("    " + json.dumps(ticket, ensure_ascii=False, indent=2).replace("\n", "\n    "))
                if erp_rule and needs_itsm(c):
                    print("    요구사항 승인 후 'ERP 프로젝트로 이슈 생성 및 연결 처리' 규칙으로 에픽 생성, 그 아래 작업:")
                    for task in epic_tasks(c, ticket):
                        print(f"    └ {task_type}: {task['summary']}")
                if epic_project:
                    for task in epic_tasks(c, ticket):
                        print(f"    └ {task_type}: {task['summary']}")
                continue
            # 이슈를 하나 만들 때마다 바로 저장해야, 중간에 실패해도 다음 실행에서 중복으로 만들지 않는다.
            e = state.entry(c.sha, c.repo)
            if needs_itsm(c) and request_type:
                e["itsm"] = jira.create_request(service_desk, request_type,
                                                request_answers(c, fields, ticket, system_of(c), approver))
                state.save()
                if labels:  # 라벨은 양식에 없어서 만든 직후 붙인다
                    jira.update_fields(e["itsm"], {"labels": labels})
                if erp_rule:  # 에픽은 나중에 규칙이 만든다. 그 아래 둘 작업만 미리 적어 둔다
                    e["task_plan"] = [task_fields(c, task, "", task_type, "", labels, assignee)
                                      for task in epic_tasks(c, ticket)]
                    state.save()
                print(f"  생성 {e['itsm']} (시스템 변경 요청): {c.repo}@{c.sha[:7]} {fields['summary']}")
            elif needs_itsm(c):
                e["itsm"] = jira.create_issue(fields)
                state.save()
                print(f"  생성 {e['itsm']}: {c.repo}@{c.sha[:7]} {fields['summary']}")
            if epic_fields:
                e["epic"] = epic_key = jira.create_issue(epic_fields)
                state.save()
                itsm_key = e.get("itsm")
                if itsm_key:
                    jira.link(itsm_key, epic_key, link_type)
                print(f"  에픽 {epic_key}{f' ↔ {itsm_key}' if itsm_key else ''}: {epic_fields['summary']}")
                for task in epic_tasks(c, ticket):
                    task_key = jira.create_issue(task_fields(c, task, epic_project, task_type, epic_key,
                                                             labels, assignee))
                    e["tasks"].append(task_key)
                    state.save()
                    print(f"    └ {task_type} {task_key}: {task['summary']}")
        except HttpError as e:
            failed += 1
            print(f"  실패 {c.repo}@{c.sha[:7]}: {e}", file=sys.stderr)
    return failed


def complete_merged(gh: GitHub, jira: Jira, state: State, project: str, dry_run: bool) -> int:
    base_branches = {b.strip() for b in env("MERGE_BASE_BRANCHES").split(",") if b.strip()}
    preferred = env("JIRA_DONE_TRANSITION")
    # 승인 흐름을 타는 ITSM 요청은 승인자·담당자가 상태를 옮긴다. 여기서는 운영 반영 사실만 코멘트로 알린다.
    approval_flow = bool(env("JIRA_REQUEST_TYPE_ID"))

    pending = [(sha, e) for sha, e in state.data.items() if not e.get("merged") and e.get("repo")]
    print(f"[완료] 머지 확인 대기 커밋 {len(pending)}개 확인")

    failed = 0
    for sha, e in pending:
        owner, repo = e["repo"].split("/", 1)
        try:
            reason = gh.merge_reason(owner, repo, sha, base_branches)
            if not reason:
                continue
            ok = True
            # 작업을 먼저, 에픽을 나중에 닫는다.
            for key in [*e.get("tasks", []), *([e["epic"]] if e.get("epic") else []),
                        *([e["itsm"]] if e.get("itsm") else [])]:
                try:
                    if jira.status_category(key) == "done":  # 사람이 이미 닫았거나 취소함
                        continue
                except HttpError as err:
                    if err.status == 404:  # 지워진 이슈
                        continue
                    raise
                if approval_flow and key.startswith(f"{project}-"):
                    if not dry_run:
                        jira.comment(key, MERGED_COMMENT)
                    print(f"  {'[dry-run] ' if dry_run else ''}운영 반영 알림 {key} (상태는 그대로 둠: {reason})")
                    continue
                path = jira.complete(key, preferred, None, dry_run)
                if not path:
                    ok = False
                    print(f"  {key}: 완료로 보낼 전환(transition)을 찾지 못함", file=sys.stderr)
                    continue
                print(f"  {'[dry-run] ' if dry_run else ''}완료 {key} → {path} ({reason})")
            if ok:
                e["merged"] = True
                if not dry_run:
                    state.save()
            else:
                failed += 1
        except (HttpError, RuntimeError) as err:
            failed += 1
            print(f"  실패 {e['repo']}@{sha[:7]}: {err}", file=sys.stderr)
    return failed


def option_value(meta: dict, value: str) -> list | dict:
    """선택형 필드에 넣을 값을 만든다. 다중 체크박스면 배열로 감싼다."""
    option = next((o for o in meta.get("allowedValues", []) if value in (o.get("value"), o.get("name"))), None)
    if not option:
        allowed = [o.get("value") or o.get("name") for o in meta.get("allowedValues", [])]
        raise RuntimeError(f"'{meta.get('name')}' 에 '{value}' 값이 없습니다. 가능한 값: {allowed}")
    picked = {"id": option["id"]}
    return [picked] if meta.get("schema", {}).get("type") == "array" else picked


def env_list(name: str, default: str) -> list[str]:
    return [s.strip() for s in env(name, default).split(",") if s.strip()]


def link_erp_epics(jira: Jira, state: State, dry_run: bool) -> int:
    """ITSM 의 수동 자동화 규칙 'ERP 프로젝트로 이슈 생성 및 연결 처리' 를 대신 실행한다.

    규칙은 요청의 시스템에 맞는 개발 프로젝트(SMS → SMSDEV)에 제목·설명을 복사한 에픽을 만들고
    Problem/Incident 로 연결한다. 요구사항 승인 뒤(요청 승인 대기 중이 아닐 때) 한 번만 실행하고,
    생긴 에픽 아래에 미리 적어 둔 작업(task_plan)을 만든다. 이미 연결된 개발 이슈가 있으면 그걸 쓴다.
    """
    rule_id = env("ERP_RULE_ID")
    link_type = env("ERP_LINK_TYPE", "Problem/Incident")
    waiting = set(env_list("ERP_RULE_WAIT", "요청 승인 대기 중"))
    project = env("JIRA_PROJECT_KEY")
    pending = [e for e in state.data.values() if e.get("itsm") and not e.get("epic") and not e.get("erp_done")]
    print(f"[에픽] 개발 프로젝트 에픽 연결을 확인할 요청 {len(pending)}개")
    failed = 0
    for e in pending:
        key = e["itsm"]
        try:
            try:
                issue = jira.call("GET", f"/rest/api/3/issue/{key}?fields=status,issuelinks")
            except HttpError as err:
                if err.status != 404:
                    raise
                e["erp_done"] = True
                continue
            status = issue["fields"]["status"]
            linked = jira.linked_dev_issue(issue, link_type, project)
            if not linked:
                if status["statusCategory"]["key"] == "done":  # 취소·완료된 요청에는 만들지 않는다
                    e["erp_done"] = True
                    continue
                if status["name"] in waiting or e.get("erp_invoked"):
                    continue
                if dry_run:
                    print(f"  [dry-run] {key} 에 ERP 프로젝트 이슈 생성 규칙 실행")
                    continue
                jira.run_manual_rule(rule_id, issue["id"])
                e["erp_invoked"] = True
                state.save()
                for _ in range(10):  # 규칙은 비동기로 돈다
                    time.sleep(3)
                    linked = jira.linked_dev_issue(jira.call("GET", f"/rest/api/3/issue/{key}?fields=issuelinks"),
                                                   link_type, project)
                    if linked:
                        break
                if not linked:
                    print(f"  {key}: 규칙을 실행했지만 아직 연결된 이슈가 없음. 다음 실행에서 다시 확인", file=sys.stderr)
                    continue
            e["epic"] = linked
            print(f"  에픽 {linked} ↔ {key}")
            epic_project = linked.split("-", 1)[0]
            for fields in e.get("task_plan", []):
                if dry_run:
                    break
                fields = {**fields, "project": {"key": epic_project}, "parent": {"key": linked}}
                task_key = jira.create_issue(fields)
                e["tasks"].append(task_key)
                e["task_plan"] = e["task_plan"][1:]
                state.save()
                print(f"    └ {fields['issuetype']['name']} {task_key}: {fields['summary']}")
            e.pop("task_plan", None)
        except (HttpError, RuntimeError) as err:
            failed += 1
            print(f"  실패 {key}: {err}", file=sys.stderr)
        if not dry_run:
            state.save()
    return failed


def advance_requests(jira: Jira, state: State, dry_run: bool) -> int:
    """스크립트가 만든 ITSM 요청에서 담당자 몫인 단계를 대신 진행한다.

      요구 사항 분석 중 → 개발 승인 대기 중  (변경 유형을 채움)
      할 일            → 진행 중
      진행 중          → 테스트 중
      테스트 중        → 테스트(UAT) 승인  (내가 승인자일 때만)

    승인자 몫인 요구사항·개발·배포 승인은 건드리지 않고 기다린다.
    상태마다 한 번만 처리한다(steps). 사람이 앞 단계로 되돌린 요청은 그 단계를 다시 진행하지 않는다.
    더 진행할 게 없는 상태(배포 승인 단계, 완료, 취소 등)에 이르면 flow_done 으로 표시하고 더 보지 않는다.
    """
    analysis = env("ITSM_ADVANCE_FROM", "요구 사항 분석 중")
    moves = {
        analysis: env("ITSM_ADVANCE_TO", "개발 승인 대기 중"),
        env("ITSM_TODO_STATUS", "할 일"): env("ITSM_PROGRESS_STATUS", "진행 중"),
        env("ITSM_PROGRESS_STATUS", "진행 중"): env("ITSM_TEST_STATUS", "테스트 중"),
    }
    testing = env("ITSM_TEST_STATUS", "테스트 중")
    waiting = set(env_list("ITSM_ADVANCE_WAIT", "요청 승인 대기 중,개발 승인 대기 중,보류"))
    approve_test = env_bool("AUTO_UAT_APPROVAL", True)
    field = env("ITSM_CHANGE_TYPE_FIELD", "customfield_12207")
    value = env("ITSM_CHANGE_TYPE", "프로그램·DB 구조 변경")
    me = jira.my_account_id()

    for e in state.data.values():  # 예전 버전(advanced 하나만 기록)에서 넘어온 항목
        if "advanced" in e:
            e.setdefault("steps", [analysis] if e.pop("advanced") else [])

    pending = [e for e in state.data.values() if e.get("itsm") and not e.get("flow_done")]
    print(f"[진행] 진행할 단계를 확인할 요청 {len(pending)}개")
    failed = 0
    for e in pending:
        key = e["itsm"]
        steps = e.setdefault("steps", [])
        try:
            for _ in range(len(moves) + 1):  # 할 일 → 진행 중 → 테스트 중 → 승인을 한 번에 이어서 간다
                try:
                    status = jira.status(key)
                except HttpError as err:
                    if err.status != 404:
                        raise
                    e["flow_done"] = True  # 지워진 요청
                    break
                name = status["name"]
                if name in waiting or name in steps:  # 승인 대기 중이거나, 이미 한 번 진행한 단계로 되돌아옴
                    break
                if name == testing:
                    if not approve_test:
                        break
                    approval = next((a for a in jira.call("GET", f"/rest/servicedeskapi/request/{key}/approval")["values"]
                                     if a["finalDecision"] == "pending" and a.get("canAnswerApproval")
                                     and any(x["approver"]["accountId"] == me for x in a["approvers"])), None)
                    if not approval:  # UAT 가 다른 사람이면 그 사람이 승인할 때까지 기다린다
                        break
                    if dry_run:
                        print(f"  [dry-run] {key} 테스트 승인 ({approval['name']})")
                        break
                    jira.call("POST", f"/rest/servicedeskapi/request/{key}/approval/{approval['id']}",
                              {"decision": "approve"})
                    steps.append(name)
                    print(f"  {key} 테스트 승인")
                    break  # 다음은 배포 승인 단계라 사람 몫이다
                target = moves.get(name)
                if not target:  # 더 진행할 단계가 없음 (배포 승인 단계, 완료, 취소 등)
                    if status["statusCategory"]["key"] == "done" or testing in steps:
                        e["flow_done"] = True
                    break
                transition = next((t for t in jira.transitions(key, with_fields=True) if t["to"]["name"] == target),
                                  None)
                if not transition:
                    steps.append(name)  # 이 워크플로에는 없는 길. 매번 다시 시도하지 않는다
                    print(f"  {key}: '{name}' 에서 '{target}' 로 가는 전환이 없어 건너뜀", file=sys.stderr)
                    break
                if dry_run:
                    print(f"  [dry-run] {key} {name} → {target}")
                    break
                body: dict = {"transition": {"id": transition["id"]}}
                note = ""
                if name == analysis:
                    meta = transition.get("fields", {}).get(field)
                    if meta:
                        body["fields"] = {field: option_value(meta, value)}
                    elif meta := jira.editable_field(key, field):  # 예전 워크플로는 전환 화면에 필드가 없다
                        jira.update_fields(key, {field: option_value(meta, value)})
                    note = f" (변경 유형: {value})"
                jira.call("POST", f"/rest/api/3/issue/{key}/transitions", body)
                steps.append(name)
                print(f"  {key} {name} → {target}{note}")
                if target in waiting:
                    break
        except (HttpError, RuntimeError) as err:
            failed += 1
            print(f"  실패 {key}: {err}", file=sys.stderr)
        if not dry_run:
            state.save()
    return failed


def close_dev_issues(jira: Jira, state: State, project: str, dry_run: bool) -> int:
    """개발 프로젝트(SMSDEV 등)에서 내게 할당된 열린 이슈 중, 연결된 ITSM 이 종결됐거나 커밋이 머지된 것을 닫는다.

    - 커밋이 머지됐거나 ITSM 이 완료됨 → 완료 (에픽이면 아래 작업부터)
    - ITSM 이 취소됨(머지 안 됨)      → 취소
    규칙이 나중에 만든 에픽처럼 머지 처리 뒤에 생긴 이슈도 여기서 닫힌다.
    """
    dev_projects = env_list("DEV_CLOSE_PROJECTS", ",".join(sorted(set(env_map("REPO_EPIC_PROJECTS").values()))))
    if not dev_projects:
        return 0
    preferred = env("JIRA_DONE_TRANSITION")
    merged_keys = {k for e in state.data.values() if e.get("merged")
                   for k in [e.get("epic"), *e.get("tasks", [])] if k}
    in_projects = ", ".join(f'"{p}"' for p in dev_projects)
    body = {"jql": f"project in ({in_projects}) AND assignee = currentUser() AND statusCategory != Done "
                   f"AND parent is EMPTY ORDER BY key",
            "fields": ["issuelinks", "summary"], "maxResults": 100}
    issues = []
    while True:
        result = jira.call("POST", "/rest/api/3/search/jql", body)
        issues += result.get("issues", [])
        if not result.get("nextPageToken"):
            break
        body["nextPageToken"] = result["nextPageToken"]

    itsm_cache: dict[str, dict] = {}

    def itsm_status(key: str) -> dict:
        if key not in itsm_cache:
            itsm_cache[key] = jira.status(key)
        return itsm_cache[key]

    print(f"[종결] {', '.join(dev_projects)} 에서 내 열린 이슈 {len(issues)}개 확인")
    failed = 0
    for issue in issues:
        key = issue["key"]
        try:
            linked = [(link.get("outwardIssue") or link.get("inwardIssue"))["key"]
                      for link in issue["fields"].get("issuelinks", [])]
            itsm = [k for k in linked if k.startswith(f"{project}-")]
            statuses = [itsm_status(k) for k in itsm]
            if key in merged_keys or any(st["statusCategory"]["key"] == "done"
                                         and not any(w in st["name"].lower() for w in NOT_DONE_WORDS)
                                         for st in statuses):
                cancel, reason = False, "머지됨" if key in merged_keys else "ITSM 완료"
            elif statuses and all(st["statusCategory"]["key"] == "done" for st in statuses):
                cancel, reason = True, "ITSM 취소"
            else:
                continue
            children = jira.call("POST", "/rest/api/3/search/jql", {
                "jql": f"parent = {key} AND statusCategory != Done", "fields": ["summary"], "maxResults": 100,
            }).get("issues", [])
            for target in [*(c["key"] for c in children), key]:
                path = jira.cancel(target, dry_run) if cancel else jira.complete(target, preferred, None, dry_run)
                if not path:
                    failed += 1
                    print(f"  {target}: {'취소' if cancel else '완료'}로 보낼 전환을 찾지 못함", file=sys.stderr)
                    continue
                print(f"  {'[dry-run] ' if dry_run else ''}{'취소' if cancel else '완료'} {target} → {path} "
                      f"({reason}: {', '.join(itsm) or '-'})")
        except (HttpError, RuntimeError) as err:
            failed += 1
            print(f"  실패 {key}: {err}", file=sys.stderr)
    return failed


def main() -> int:
    dry_run = env_bool("DRY_RUN", False)
    gh = GitHub(env("GH_TOKEN", required=True))
    jira = Jira(env("JIRA_BASE_URL", required=True), env("JIRA_EMAIL", required=True),
                env("JIRA_API_TOKEN", required=True))
    org = env("GH_ORG", required=True)
    project = env("JIRA_PROJECT_KEY", required=True)
    labels = [label.strip() for label in env("JIRA_LABELS").split(",") if label.strip()]
    print(f"{datetime.now().isoformat(timespec='seconds')} dry_run={dry_run}")

    state = State(env("STATE_FILE", DEFAULT_STATE_FILE))
    # launchd 실행과 손으로 돌린 실행이 겹치면 같은 커밋을 두 번 만들 수 있으므로 한 번에 하나만 돈다.
    os.makedirs(os.path.dirname(state.path), exist_ok=True)
    with open(state.path + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("다른 실행이 아직 끝나지 않아 이번 실행은 건너뜀")
            return 0
        if not state.loaded:
            projects = [project, *sorted(set(env_map("REPO_EPIC_PROJECTS").values()) - {project})]
            seed_state(jira, state, projects, project, env("EPIC_ISSUE_TYPE", "에픽"))
            if not dry_run:
                state.save()

        failed = create_issues(gh, jira, state, org, project, labels, dry_run)
        if env("JIRA_REQUEST_TYPE_ID") and env("ERP_RULE_ID"):
            failed += link_erp_epics(jira, state, dry_run)
        if env("JIRA_REQUEST_TYPE_ID") and env_bool("AUTO_ADVANCE", True):
            failed += advance_requests(jira, state, dry_run)
        if env_bool("AUTO_DONE_ON_MERGE", True):
            failed += complete_merged(gh, jira, state, project, dry_run)
        if env_bool("AUTO_CLOSE_DEV", True):
            failed += close_dev_issues(jira, state, project, dry_run)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
