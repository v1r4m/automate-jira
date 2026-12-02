# automate-jira

GitHub organization 레포에 **내가 한 커밋**을 Jira 이슈로 자동 생성하고, 커밋이 **머지되면 이슈를 완료**로 바꿉니다.
macOS launchd로 내 컴퓨터에서 15분마다 실행됩니다.

- org 관리자 권한이나 webhook이 필요 없습니다. 내 토큰으로 읽기만 합니다.
- 커밋 1개당 Jira 이슈 1개를 만듭니다. 티켓에는 커밋 흔적(라벨, 커밋 링크, 해시)을 남기지 않습니다.
- 어느 커밋으로 어떤 이슈를 만들었는지는 **상태 파일** `~/Library/Application Support/automate-jira/state.json`에만 기록하고, 이걸로 중복 생성을 막고 머지를 확인합니다.
- 모든 브랜치를 봅니다. 같은 커밋이 여러 브랜치에 있으면 1개만 만들고, merge 커밋은 건너뜁니다.

## LLM 티켓 문구

`AX_LINK_API_KEY`가 있으면 사내 AX Link 게이트웨이(기본 `anthropic/claude-haiku-5.5`)로 커밋 내용을 정리해 티켓을 씁니다.

- **LLM에 보내는 것:** 커밋 메시지, 변경 파일 목록, 줄 수. `SEND_DIFF=true`면 diff 일부(최대 6000자)도 보냅니다.
- **제목:** `[레포] 업무 언어로 쓴 요약` 형식입니다.
- **본문:** 배경 / 작업 내용 / 기대 효과 / 확인 포인트만 씁니다. 커밋 해시·링크·브랜치와 '커밋'이라는 표현은 넣지 않습니다.
- LLM 호출이 실패하거나 `USE_LLM=false`면 커밋 메시지를 그대로 씁니다. 이슈 생성 자체는 막지 않습니다.
- 문구를 미리 보려면: `DRY_RUN=true LOOKBACK_HOURS=336 GH_REPOS=sms ./run.sh`

## ITSM 시스템 변경 요청 (승인 흐름)

`JIRA_REQUEST_TYPE_ID`가 있으면 ITSM에 `작업` 대신 **「시스템 변경 요청(신규/개선)」**을 만듭니다.
포털과 같은 서비스 데스크 API로 양식(form)에 답해서 만들기 때문에, 사내 자동화가 컴포넌트·담당자·승인자·ITGC 대상을 채우고 승인 흐름을 그대로 탑니다.

```sh
JIRA_SERVICE_DESK_ID=50
JIRA_REQUEST_TYPE_ID=812                   # 시스템 변경 요청(신규/개선)
ITSM_APPROVER_ACCOUNT_ID=<accountId>       # 양식의 '승인자 (부서 상급자)'
REPO_ITSM_SYSTEMS="*=13931"               # 레포=양식의 '시스템' 선택지 id. * 는 나머지 전부
```

- 양식 답: 요약 = 티켓 제목, 개발 필요 이유 = LLM 배경, 상세 내용 = 티켓 본문, 마감일·희망 완료일 = 아니오.
- 지금은 `*=13931`로 **모든 레포의 커밋을 SMS (매장관리시스템)으로** 만듭니다. 레포별로 다르게 하려면 `sms=13931;fnco-eas=14024;*=13931`처럼 씁니다.
- **`REPO_ITSM_SYSTEMS`에 없고 `*`도 없는 레포는 ITSM에 만들지 않습니다.** 시스템이 필수 항목이고, 일부 시스템(ERP·SAP·온라인몰 등)은 세부 영역까지 필수라서입니다.
- **개발 프로젝트 에픽은 ITSM 규칙이 만듭니다.** `ERP_RULE_ID`가 있으면 요구사항이 승인된 뒤 ITSM의 수동 자동화 규칙 「ERP 프로젝트로 이슈 생성 및 연결 처리」를 대신 실행합니다. 규칙이 시스템에 맞는 프로젝트(SMS → SMSDEV)에 에픽을 만들고 Problem/Incident로 연결하면, 그 에픽 아래에 LLM이 나눈 작업을 만듭니다. 요청마다 한 번만 실행하고, 이미 연결된 개발 이슈가 있으면 그걸 씁니다. 이때는 `REPO_EPIC_PROJECTS`로 에픽을 직접 만들지 않습니다.
- **개발 프로젝트 이슈도 같이 닫습니다.** `REPO_EPIC_PROJECTS`의 프로젝트(SMSDEV)에서 내게 할당된 열린 이슈 중, 커밋이 머지됐거나 연결된 ITSM이 완료되면 완료로, ITSM이 취소되면(머지 안 됨) 취소로 옮깁니다. 에픽이면 아래 작업부터 닫습니다. 끄려면 `AUTO_CLOSE_DEV=false`.
- **승인은 사람이 합니다.** 요구사항·개발·배포 승인은 승인자가 하고, 스크립트는 담당자 몫인 단계만 대신 진행합니다.
  - `요구 사항 분석 중` → 변경 유형(`프로그램·DB 구조 변경`)을 채워 `개발 승인 대기 중`
  - `할 일` → `진행 중` → `테스트 중`
  - `테스트 중` → 테스트(UAT) 승인. UAT 승인자가 나일 때만 하고, 다른 사람이면 기다립니다.
  - 상태마다 한 번만 진행합니다. 사람이 앞 단계로 되돌린 요청은 그 단계를 다시 진행하지 않습니다. 끄려면 `AUTO_ADVANCE=false`, 테스트 승인만 끄려면 `AUTO_UAT_APPROVAL=false`.
- 머지되면 "운영 반영되었습니다. 승인 절차에 따라 진행 부탁드립니다." 코멘트를 한 번 남깁니다. 그 뒤의 상태 진행은 승인자·담당자가 합니다.
- SMSDEV 에픽·작업은 예전처럼 머지되면 자동으로 완료됩니다.

시스템 선택지 id 예: `13931` SMS (매장관리시스템), `14024` EAS, `13926` S-ERP, `13933` WMS, `14031` SCM API.

## 레포별 컴포넌트와 에픽

특정 레포의 커밋에는 ITSM 컴포넌트를 붙이고, 개발 프로젝트에 에픽을 따로 만들 수 있습니다.

```sh
REPO_COMPONENTS="sms=SMS (매장관리시스템)"   # 따옴표 필수 (괄호·공백 때문)
REPO_EPIC_PROJECTS=sms=SMSDEV
```

- 형식은 `레포=값`이고, 여러 개는 `;`로 구분합니다. 컴포넌트 이름에 쉼표·콜론이 있어서 `;`를 씁니다.
- **에픽:** ITSM 이슈와 같은 제목·본문으로 SMSDEV에 에픽을 만들고, ITSM 이슈와 `Relates`로 링크합니다.
  ITSM 이슈에는 `상위 항목` 필드가 없어서, 에픽을 상위로 지정하지 않고 링크로 연결합니다.
- **작업:** 에픽 아래에 `작업`을 만듭니다. LLM이 커밋을 화면·API·DB 등 성격별로 1~6개로 나눕니다.
  LLM이 없거나 실패하면 커밋 제목 하나로 작업 1개를 만듭니다.
- 에픽과 작업도 상태 파일에 같은 커밋으로 기록되므로, 머지되면 ITSM 이슈와 함께 완료됩니다.
- 에픽 생성만 실패했다면 다음 실행에서 에픽만 다시 만듭니다 (`LOOKBACK_HOURS` 안의 커밋만 해당).
- 컴포넌트는 새로 만드는 ITSM 이슈에만 붙습니다. 이미 있는 이슈는 바꾸지 않습니다.

## 머지 → 완료 규칙

상태 파일에서 아직 머지 처리 전인 커밋마다 다음을 확인합니다.

1. 커밋을 포함한 **PR이 머지됨** (squash·rebase 머지 포함)
2. 또는 커밋이 레포의 **기본 브랜치**에 들어가 있음 (PR 없이 직접 push한 경우)

둘 중 하나라도 해당하면 그 커밋으로 만든 이슈를 코멘트 없이 완료 상태로 옮깁니다. 사람이 이미 닫거나 취소한 이슈는 건너뜁니다.
(시스템 변경 요청으로 만든 ITSM 건은 예외입니다. 코멘트만 남기고 상태는 그대로 둡니다.)

- 상태 분류가 '완료'인 전환을 쓰되, **취소·거절·반려** 같은 전환은 제외합니다. ITSM에는 '할 일 → 취소'가 완료 분류로 있습니다.
- ITSM처럼 '할 일'에서 '완료'로 바로 갈 수 없으면 **'진행 중'을 거쳐서** 갑니다 (할 일 → 진행 중 → 완료).
- `보류`처럼 작업을 멈추는 상태는 거치지 않습니다.
- 특정 전환을 쓰고 싶으면 `JIRA_DONE_TRANSITION`에 이름을 지정하세요.

> 기본 브랜치는 레포마다 다릅니다. 예를 들어 `sms`는 `prd`라서, master에 push한 커밋은 master가 prd로 머지될 때 완료됩니다.
> 기본 브랜치에 바로 커밋하면 이슈가 만들어진 다음 실행에서 곧바로 완료됩니다.

## 상태 파일

- 이슈를 하나 만들 때마다 바로 저장하므로, 중간에 실패해도 다음 실행에서 중복으로 만들지 않습니다.
- 처음 실행할 때 상태 파일이 없으면, 예전 버전이 `gh-commit` 라벨을 붙여 만든 이슈를 Jira에서 읽어 한 번 채웁니다.
- **지우면 안 됩니다.** 지우면 남은 라벨 이슈만으로 다시 채우는데, 라벨 없이 만든 이슈는 알 수 없어서 `LOOKBACK_HOURS` 안의 커밋이 다시 만들어집니다.
- launchd 실행과 손으로 돌린 실행이 겹치면 나중 실행은 건너뜁니다.

## 설치

```sh
cp .env.example .env              # 값 채우기 (아래 표)
DRY_RUN=true ./run.sh             # 무엇을 할지 미리 보기
./scripts/install-launchd.sh      # 15분마다 자동 실행 등록 (간격 변경: ./scripts/install-launchd.sh 600)
tail -f ~/Library/Logs/automate-jira.log
```

macOS는 launchd 작업이 `~/Documents` 같은 보호된 폴더를 읽지 못하게 막습니다.
그래서 설치 스크립트는 `commit_to_jira.py`, `run.sh`, `.env`를 `~/Library/Application Support/automate-jira/`로 복사해서 거기서 실행합니다.
**코드나 `.env`를 고친 뒤에는 `./scripts/install-launchd.sh`를 다시 실행**해야 반영됩니다.

| 작업 | 명령 |
|---|---|
| 지금 한 번 실행 | `./run.sh` (미리 보기: `DRY_RUN=true ./run.sh`) |
| 자동 실행 즉시 트리거 | `launchctl kickstart gui/$(id -u)/com.automate-jira.sync` |
| 상태 확인 | `launchctl print gui/$(id -u)/com.automate-jira.sync \| grep -E "state\|last exit"` |
| 끄기 | `./scripts/uninstall-launchd.sh` |

명령줄에서 준 환경변수가 `.env`보다 우선합니다. 예: `LOOKBACK_HOURS=336 DRY_RUN=true ./run.sh`

## 설정 (`.env`)

| 이름 | 필수 | 설명 / 기본값 |
|---|---|---|
| `GH_TOKEN` | | GitHub PAT (classic: `repo`, `read:org`). 비우면 `gh auth token` 사용 |
| `GH_ORG` | ✅ | `fnf-es` |
| `GH_AUTHOR` | | 비우면 토큰 소유자 |
| `GH_REPOS` | | 비우면 org 전체. 일부만: `repo-a,repo-b` |
| `BRANCH_SCOPE` | | `all`(기본) / `default` |
| `LOOKBACK_HOURS` | | 몇 시간 전 커밋까지 볼지. 컴퓨터가 꺼져 있던 시간까지 커버하도록 `72` 권장 |
| `SKIP_MERGE_COMMITS` | | `true` |
| `JIRA_BASE_URL` | ✅ | `https://fnf.atlassian.net` |
| `JIRA_EMAIL` | ✅ | Atlassian 계정 이메일 |
| `JIRA_API_TOKEN` | ✅ | https://id.atlassian.com/manage-profile/security/api-tokens |
| `JIRA_PROJECT_KEY` | ✅ | `ITSM` |
| `JIRA_ISSUE_TYPE` | | ITSM·ERPTEST 모두 `작업` (기본값 `Task`. 없는 유형이면 사용 가능한 목록을 출력하고 멈춤) |
| `JIRA_SERVICE_DESK_ID` | | ITSM 서비스 데스크 id. `50` |
| `JIRA_REQUEST_TYPE_ID` | | 있으면 이 요청 유형으로 만들고 상태는 안 바꿈. `812` |
| `ITSM_APPROVER_ACCOUNT_ID` | | 요청 유형을 쓸 때 필수. 승인자(부서 상급자) accountId |
| `REPO_ITSM_SYSTEMS` | | 레포별 양식 '시스템' 선택지 id. `*`는 나머지 전부. 없는 레포는 ITSM에 안 만듦 |
| `ERP_RULE_ID` | | ITSM 수동 규칙 「ERP 프로젝트로 이슈 생성 및 연결 처리」 id. 있으면 에픽을 이 규칙으로 만듦 |
| `ERP_LINK_TYPE` | | `Problem/Incident`. 규칙이 만드는 연결 유형 (이미 연결됐는지 볼 때 씀) |
| `AUTO_CLOSE_DEV` | | `true`. ITSM 이 종결됐거나 머지된 개발 프로젝트 이슈를 닫음 |
| `DEV_CLOSE_PROJECTS` | | 기본은 `REPO_EPIC_PROJECTS` 의 프로젝트들 |
| `AUTO_ADVANCE` | | `true`. 담당자 몫인 단계(분석→개발 승인 대기, 할 일→진행 중→테스트 중)를 대신 진행 |
| `AUTO_UAT_APPROVAL` | | `true`. 테스트 중이고 내가 UAT 승인자면 승인 |
| `ITSM_CHANGE_TYPE` | | `프로그램·DB 구조 변경`. 넘길 때 채우는 변경 유형 |
| `ITSM_CHANGE_TYPE_FIELD` | | `customfield_12207` (변경 유형) |
| `ITSM_ADVANCE_FROM` / `ITSM_ADVANCE_TO` | | `요구 사항 분석 중` → `개발 승인 대기 중` |
| `ITSM_ADVANCE_WAIT` | | `요청 승인 대기 중,개발 승인 대기 중,보류`. 이 상태면 다음 실행에서 다시 확인 |
| `ITSM_TODO_STATUS` / `ITSM_PROGRESS_STATUS` / `ITSM_TEST_STATUS` | | `할 일` / `진행 중` / `테스트 중` |
| `JIRA_LABELS` | | 비움(기본). 붙이고 싶은 라벨이 있으면 쉼표로 |
| `STATE_FILE` | | `~/Library/Application Support/automate-jira/state.json`. 손으로 돌려도 launchd와 같은 파일을 씁니다 |
| `JIRA_ASSIGNEE_ACCOUNT_ID` | | `me`(기본) / `none` / accountId |
| `REPO_COMPONENTS` | | 레포별 ITSM 컴포넌트. 예: `"sms=SMS (매장관리시스템)"` |
| `REPO_EPIC_PROJECTS` | | 레포별로 에픽을 만들 프로젝트. 예: `sms=SMSDEV` |
| `EPIC_ISSUE_TYPE` | | `에픽` |
| `EPIC_TASK_TYPE` | | 에픽 아래 만들 이슈 유형. `작업` |
| `EPIC_LINK_TYPE` | | ITSM 이슈와 에픽을 잇는 링크 유형. `Relates` |
| `AUTO_DONE_ON_MERGE` | | `true`. 머지되면 완료 처리 |
| `MERGE_BASE_BRANCHES` | | 비우면 어느 브랜치로든 PR이 머지되면 완료. 예: `prd,main`이면 그 브랜치로 머지된 경우만 |
| `JIRA_DONE_TRANSITION` | | 쓸 전환 이름 (예: `완료`). 비우면 취소·거절 등을 뺀 '완료' 분류의 첫 전환 |
| `AX_LINK_API_KEY` | | 사내 AX Link 키(`svc_...`). 비우면 LLM 없이 커밋 메시지 사용 |
| `AX_LINK_MODEL` | | `anthropic/claude-haiku-5.5` |
| `USE_LLM` | | `true` |
| `SEND_DIFF` | | `false`. `true`면 diff 일부도 LLM에 보냄 |
| `DRY_RUN` | | `true`면 Jira를 바꾸지 않고 출력만 함 |

> org가 SSO를 쓰면 PAT를 만든 뒤 **Configure SSO → Authorize**를 해야 org 레포가 보입니다.
> 커밋 작성자는 GitHub 계정에 등록된 이메일 기준으로 매칭합니다. 회사 이메일로 커밋한다면 GitHub Settings → Emails에 그 주소가 등록돼 있어야 합니다.
