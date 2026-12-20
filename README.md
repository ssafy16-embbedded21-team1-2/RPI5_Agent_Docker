# RPi 5 Diagnostic Agent

Raspberry Pi 5에서 실행할 진단 Agent의 Docker 기반 시작 프로젝트입니다.
LangGraph가 증거 수집 → 규칙 판정 → 결과 작성 순서를 실행하고,
LangChain이 호스트의 `llama-server` 또는 선택적으로 Pamout 외부 LLM에 설명 생성을 요청합니다.

**기본 런타임 모드(`EVIDENCE_PROVIDER=fixture`)는 가상 데이터로 동작합니다.** CAN·UART 실측 **Phase 1 파일럿**(`0x100` + ST-LINK VCP `hw_test CAN normal v1`)과 **Phase 2 수동 주기 수신 코덱·판정**(`aide-ecu-v1`: `A_FAN_CMD 0x100`, `A_THERMAL_STATUS 0x300`, `B_FAN_STATUS 0x340`, `LIVE_SPECIFICATION=aide_ecu`)이 구현 및 PC 테스트 완료 상태입니다. `EVIDENCE_PROVIDER=http_collector`와 호스트 수집 데몬(`scripts/run_hw_collector.py`)을 함께 기동할 때 `mode="live"`로 동작하며, 능동 진단 요청(`DIAG_REQ`) 및 2-보드 실물 E2E 검증과 SWD 실물 제어는 팀 협의 및 보드 통합 후 진행합니다.

**현재 우선 목표 — 2026-11-13 회의 결정**: 장비·펌웨어·통신 명세·정상 기준을 충분히 확보한 환경에서
진단을 검증합니다. 미확인 장비의 규약 추정·미지 로그 분석은 후속 범위입니다.
[장비 정보 기반 검증](docs/장비_정보_기반_검증.md)에 준비 조건과 실행법을 정리했습니다.
현재 기본 모드는 고정된 가상 명세와 13개 케이스를 `POST /verify`로 비교하며, 실측 Phase 1(`hw-test-f103-v1`) 및 LLM 설명 정확성은 별도로 구분합니다.

제품 운용에서는 CAN 진단 기록을 주 증거로 삼고 SWD를 선택 경로로 두는
[SWD 없는 진단 구조](docs/SWD_선택_진단_구조.md)를 반영했습니다.
기본 `DIAGNOSTIC_PROFILE=product`는 SWD 요청을 공급자 실행 전에 차단합니다.
트랜시버와 모델 없이도 API와 진단 흐름을 실행할 수 있습니다.
실측 CAN(`can0`)·보조 UART 연동 아키텍처와 호스트 수집 브리지 설계·Phase 1 로드맵은
[실측 CAN·UART 연동 설계](docs/실측_CAN_UART_연동_설계.md)를 참고하세요. (현재 `pi32`는 `can0`·STM32 분리 상태로 실물 파일럿 검증은 재연결 후 수행합니다.)

PC Docker에서 확인한 결과는 [Docker 검증 기록](docs/Docker_검증_기록.md),
RPi 5와 실제 Qwen 연결 결과는 [RPi 5 검증 기록](docs/RPi5_검증_기록.md)을 참고하세요.
로컬/Pamout 선택·ARM64 테스트·최신 자원 제한·재부팅 자동 복구 결과는 [2026-11-11 실기기 검증](docs/RPi5_모델선택_실기기_검증_기록.md)에 있습니다.
이후 `9682de3`의 [SWD 선택 진단 실기기 검증](docs/RPi5_SWD_선택_진단_실기기_검증.md)에서 ARM64 테스트 112개·진단 13종을 통과했습니다.
이 시험에서는 모델 응답의 형식 거절·Qwen 설명 오류·87°C 스로틀링도 확인했습니다.
쿨러 장착 후 [2026-11-13 냉각 검증](docs/RPi5_액티브쿨러_검증_기록.md)에서는 4코어 부하 3분과 Qwen 추론 2회에서
최고 69.4°C, 스로틀링 없음, 팬 자동 제어를 확인했습니다. 설명 정확성과 장시간 반복 성능은 후속 검증 범위입니다.
PC에서 실제 외부 API를 호출한 결과는 [Pamout 실서비스 검증 기록](docs/Pamout_실서비스_검증_기록.md)에 있습니다.
내장 오프라인 웹 대시보드의 화면 구성·모드별 조작·트러블슈팅은 [웹 대시보드 사용 가이드](docs/웹_대시보드_사용_가이드.md)를 참고하세요.
Phase 2(`aide-ecu-v1`) `vcan0` 8종 시나리오 E2E 및 LLM 품질 검증 결과는 [Phase 2 vcan0 통합 검증 기록](docs/RPi5_Phase2_vcan0_통합_검증_기록.md)에 정리되어 있습니다.
Phase 2-B 능동 진단(`DIAG_REQ` / `UDS + ISO-TP`) 설계, 안전 가드레일 및 스켈레톤 구조는 [능동 진단 설계 및 협의안](docs/능동_진단_설계_및_협의안.md)을 참고하세요.
벤치 환경에서 RPi 5 유휴 GPIO 핀(`3.3 V` 입력 전용)으로 홀 센서·생존 핀·I2C 고착을 교차 진단하는 확장 설계는 [벤치 GPIO 프로브 설계](docs/벤치_GPIO_프로브_설계.md)에 정리되어 있습니다.
라즈베리파이 GPIO 핀의 이상은 `/pin-diag` 화면에서 찾습니다. 준비물 없이 핀 안쪽만 보는 CLI 진단과, 핀 진단 지그로 신호 경로 1,104개를 재는 지그 진단이 있습니다.
핀마다 정상·의심·고장과 판정 근거를 보여 주고, 지그의 선이 빠졌으면 그 선의 위치도 표시합니다. 기본값은 예시 데이터이며, 실물 연결과 사용법은 [라즈베리파이 핀 진단](docs/핀_진단_지그_대시보드.md)에 정리되어 있습니다.
지그 회로와 고장을 찾는 원리는 [핀 진단 지그 회로와 원리](docs/핀_진단_지그_회로와_원리.md), 만든 이유와 시행착오는 [핀 진단 개발 배경과 기록](docs/핀_진단_개발_배경과_기록.md)을 참고하세요.

## 1. 실행 구성

```text
RPi 5 호스트 (64-bit Linux)
├── Docker Engine + Compose
│   └── agent: FastAPI + LangGraph + LangChain
├── llama-server: Qwen GGUF 모델 (선택)
└── CAN 설정 / OpenOCD / 하드웨어 서비스 (향후 연결)
```

Agent 컨테이너는 호스트의 모델 서버를 HTTP로 호출합니다.
외부 기능을 설정하면 복잡한 요청·규칙상 오류 수준의 진단·로컬 추론 실패를 Pamout으로 보낼 수 있습니다.
모델 파일, CUDA/PyTorch, 컴파일러, Docker 데몬을 Agent 이미지 안에 넣지 않습니다.
이미지는 Python 3.12 기반이며 RPi에서 빌드하면 ARM64로, 일반 x64 PC에서 빌드하면 AMD64로 생성됩니다.

## 2. 빠른 시작: Docker

필수 조건은 실행 중인 Docker Engine과 `docker compose`입니다.
RPi에는 64-bit Raspberry Pi OS/Debian과 Docker Engine을 사용합니다.
Docker 설치는 [공식 Debian 설치 안내](https://docs.docker.com/engine/install/debian/)를 따릅니다.
Windows에서는 Docker Desktop의 Linux 엔진을 먼저 실행합니다.

레포 루트에서, `.env`가 없는 최초 실행에만 설정 파일을 복사합니다.

Linux/RPi:

```bash
cp .env.example .env
docker compose config --quiet
docker compose up -d --build
docker compose ps
python3 scripts/smoke_test.py
# 호스트 Python에 의존성이 없는 경우: uv run python scripts/smoke_test.py
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env
docker compose config --quiet
docker compose up -d --build
docker compose ps
python scripts/smoke_test.py
```

최초 빌드에는 인터넷이 필요합니다. 이미지를 빌드하고 모델을 준비한 뒤에는 기본 실행에 외부 LLM API가 필요하지 않습니다.
Pi에서 이미지를 빌드하는 동안 모델 추론을 함께 실행하면 CPU·메모리 경쟁이 생길 수 있습니다.

실행 후 확인할 주소:

- `http://127.0.0.1:8000/`: 내장 원격 관제 웹 대시보드 (3-노드 실시간 카드, 추이 차트, 이벤트 타임라인 로그, 라이트/다크 테마, `fixture` 시나리오·`/verify` 제어 — 상세: [웹 대시보드 사용 가이드](docs/웹_대시보드_사용_가이드.md))
- `http://127.0.0.1:8000/health`: Agent 프로세스 상태
- `http://127.0.0.1:8000/docs`: API 문서와 요청 실행 화면
- `http://127.0.0.1:8000/scenarios`: 사용할 수 있는 가상 시나리오

`/health`의 성공은 모델 연결이나 실제 CAN·STM32 연결 성공을 의미하지 않습니다.

진단 요청 예제:

```bash
curl -sS http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data-binary @examples/bms_timeout.json
```

PowerShell에서는 같은 명령의 `curl` 대신 `curl.exe`를 사용하거나 다음을 실행합니다.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/diagnose -Method Post `
  -ContentType application/json -Body (Get-Content -Raw examples/bms_timeout.json)
```

## 3. RPi에서 실행하고 PC로 접속

이 디렉터리의 소스와 `uv.lock`을 Pi에 전달하고, Pi의 레포 루트에서 2절 명령을 실행합니다.
Windows의 `.venv`, 빌드 캐시, `.env`는 복사하지 않고 Pi에서 새로 준비합니다.
Git 원격 저장소를 만들면 소스를 push한 뒤 Pi에서 clone하는 방식으로 공유할 수 있습니다.

기본 API는 Pi의 `127.0.0.1:8000`에만 공개됩니다. PC에서 SSH 터널을 연결하면 접속할 수 있습니다.

```bash
ssh -N -L 18000:127.0.0.1:8000 pi@<RPi주소>
```

PC 브라우저에서 `http://127.0.0.1:18000/`(관제 대시보드) 또는 `http://127.0.0.1:18000/docs`를 엽니다.
Tailscale 망이나 LAN에 직접 공개하려면 `.env`의 `AGENT_BIND`를 본인 RPi Tailscale IP 등으로 변경해야 합니다.
현재 API에는 인증이 없으므로 기본 설정은 로컬 접속과 SSH 터널을 전제로 합니다.

> Windows PowerShell에서 `pi` 비밀번호가 필요한 비대화형 SSH 접속·터널 실행 시에는 형제 저장소 `ssafy_embedded_pjt_setup`의 `utils/askpass_rpi.bat`을 `SSH_ASKPASS`(`SSH_ASKPASS_REQUIRE="force"`, `DISPLAY="1"`)로 지정하거나 `utils/ssh_rpi.ps1`을 활용할 수 있습니다.

## 4. 호스트 Qwen / llama-server 연결

기존 STM32 설정 레포의 `scripts/run_qwen3b_server.sh`를 그대로 호스트에서 실행할 수 있습니다.
이 서버 스크립트는 `8080` 포트와 `0.0.0.0` 바인딩을 사용합니다.
호스트에서 실행한 서버가 Docker bridge 네트워크에서도 접근 가능한 주소에 바인딩되어 있어야 합니다.
`127.0.0.1`에만 바인딩된 호스트 서버에는 이 bridge 구성이 접속하지 못합니다.

먼저 **호스트에서** 모델 ID를 확인합니다.

```bash
curl -sS http://127.0.0.1:8080/v1/models
```

응답 `data[].id`를 `.env`의 `LLM_MODEL`로 설정합니다.
서버를 `--alias local-qwen`으로 실행한다면 예제의 이름을 그대로 사용할 수 있습니다.

```dotenv
LLM_ENABLED=true
LLM_BASE_URL=http://host.docker.internal:8080/v1
LLM_MODEL=local-qwen
LLM_API_KEY=not-required
```

`not-required`는 인증하지 않는 로컬 서버용 자리표시자입니다.
서버에 API 키를 설정했다면 실제 키를 `.env`에 입력합니다. `.env`는 Git에 포함하지 않습니다.
환경변수 변경 후에는 컨테이너를 재생성합니다.

```bash
docker compose up -d --force-recreate
curl -sS http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data-binary @examples/bms_timeout_llm.json
```

Compose의 `extra_hosts`가 `host.docker.internal`을 Docker 호스트로 연결합니다.
컨테이너 내부의 `localhost`는 컨테이너 자신이므로 호스트 모델 주소로 쓰지 않습니다.
방화벽이 있는 환경에서는 Docker 네트워크에서 호스트 모델 포트로 접근할 수 있는지도 확인합니다.

이 단계는 **모델의 설명 생성만** 사용하며 native tool calling에 의존하지 않습니다.
모델은 도구 선택이나 하드웨어 명령을 실행하지 않습니다.
로컬 모델 서버는 Chat Completions의 `response_format` / JSON Schema 출력을 지원해야 합니다.
같은 서버에 자유 형식으로 재요청하지 않습니다. 외부 전환이 비활성화된 경우
미지원 서버 오류는 `llm_status=unavailable`로 반환합니다. 외부 전환은 다음 절의 명시된 정책을 따릅니다.
기존 2048 토큰 컨텍스트를 고려해 짧은 증거와 최대 256 토큰의 출력을 기본으로 사용합니다.
설정을 늘리기 전 실제 모델의 토큰 사용량과 메모리를 측정합니다.

### 4-1. Pamout 외부 LLM과 모델 선택

[Pamout API 문서](https://signup.pamout.com/api-docs.html)를 2026-11-11 확인한 기준으로
Chat Completions의 base URL은 `https://llm.pamout.com/v1`입니다.
개인 키는 Bearer 인증에 사용하고 의미 있는 User-Agent를 보냅니다.
`glm-5.3`은 문서 예제이며 실제 키로 조회한 `GET /v1/models`의 모델 ID를 설정해야 합니다.
문서의 모델 목록은 관측 시점의 카탈로그이며 키별 접근 가능 모델을 보장하지 않습니다.

기존 `.env`의 로컬 설정은 유지하고 다음 값을 추가합니다.
처음 설치라면 `.env.example`을 복사한 뒤 수정합니다.

```dotenv
LLM_ENABLED=true
EXTERNAL_LLM_ENABLED=true
EXTERNAL_LLM_BASE_URL=https://llm.pamout.com/v1
EXTERNAL_LLM_MODEL=glm-5.3
EXTERNAL_LLM_API_KEY=본인의_개인_API_키로_교체
EXTERNAL_LLM_USER_AGENT=rpi5-diagnostic-agent/0.1.0
EXTERNAL_LLM_TIMEOUT_SECONDS=120
EXTERNAL_LLM_MAX_TOKENS=4096
EXTERNAL_LLM_RESPONSE_FORMAT=prompt
EXTERNAL_LLM_FALLBACK_ON_LOCAL_FAILURE=true
```

실제 키는 추적되지 않는 `.env`에만 저장합니다. 외부 키가 비어 있는데 기능을 켜면 시작 시 설정 검증에 실패합니다.
기본 예제에서는 전체 LLM과 외부 기능이 모두 꺼져 있습니다.
로컬 요청은 HTTP를 허용하고 외부 URL은 HTTPS를 요구합니다. 모의 서버용 loopback HTTP는 예외입니다.

문서에는 외부 JSON Schema 지원 여부가 명시되지 않아 기본 `prompt` 모드는
`response_format`을 전송하지 않고 JSON 출력을 지시합니다.
응답은 로컬과 동일하게 `finish_reason=stop` 및 엄격한 Pydantic 검증을 통과해야 합니다.
코드 블록·자유 텍스트를 임의 추출하거나 잘린 JSON을 복구해 성공으로 처리하지 않습니다.
서버 지원을 확인한 경우에만 `json_object` 또는 `json_schema` 모드를 설정합니다.
이 모드 변경은 설정 선택이며 실패 후 같은 서버에 형식을 약하게 바꿔 재시도하는 기능은 없습니다.

요청의 `llm_target`으로 선택합니다. 기존 요청은 생략하면 `auto`입니다.

| 요청·조건 | 선택 | 응답의 `llm_routing.reason` |
| --- | --- | --- |
| `use_llm=false` | LLM 호출 없음 | `llm_routing=null` |
| `llm_target=local` | 로컬만 사용, 실패해도 외부 전환 없음 | `explicit_local` |
| `llm_target=external` | Pamout 직접 호출, 로컬 추론 불필요 | `explicit_external` |
| `auto`, 외부 활성, `severity=error` findings 존재 | Pamout 직접 호출 | `error_findings` |
| 그 외 `auto` | 우선 로컬 | `local_default` |
| `auto`의 로컬 실패, 외부 활성, fallback 설정 켬 | Pamout 1회로 전환 | `local_failure` |

현재 `bus_off` 시나리오는 오류 수준 finding이 있어 외부 활성 시 직접 Pamout을 선택합니다.
`healthy`·`bms_timeout`은 우선 로컬을 사용합니다.
오류 수준을 복잡도 신호로 쓰는 초기 규칙이며 실제 작업 난이도나 모델의 자신감을 측정한 것은 아닙니다.
다른 복잡한 요청은 호출자가 `external`을 지정하고, 향후 실측 지표를 바탕으로 라우팅 정책을 확장합니다.

외부가 비활성이면 `auto`는 로컬만 사용하고, 명시적인 `external` 요청은 HTTP 409입니다.
`use_llm=false`인데 `local`/`external`을 지정하면 HTTP 422입니다.
`EXTERNAL_LLM_FALLBACK_ON_LOCAL_FAILURE=false`는 로컬 실패 시 전환만 끕니다.
오류 finding의 직접 외부 라우팅까지 막으려면 `local`을 지정하거나 외부 기능 전체를 끕니다.

현재 외부에 보내는 내용은 **fixture 증거의 허용된 데이터·출처·유효성·기록 문맥·구조화된 오류 및 findings**입니다.
임의 로그·스택 덤프·자유 형식 오류는 전달하지 않고 입력 크기도 제한합니다.
외부 기능 활성화는 이 자료를 외부 API로 보낼 수 있는 설정입니다.
향후 실측 데이터 공급자를 추가하면 전송 허용 필드·민감 정보 제거를 그 경계에서 별도 구현해야 합니다.
외부 모델도 설명 생성에만 사용하며 도구 실행·제어 권한은 없습니다.
두 필드의 1~50자 출력 계약은 유지하고 외부 모델의 출력 토큰 예산만 별도로 둡니다.

컨테이너를 다시 빌드·재생성한 뒤 외부 지정 예제를 호출합니다.
실제 API 키 설정 후의 호출은 외부 서비스 사용입니다.

```bash
docker compose config --quiet
docker compose up -d --build --force-recreate
curl -sS http://127.0.0.1:8000/diagnose \
  -H 'Content-Type: application/json' \
  --data-binary @examples/bms_timeout_external.json
```

자동 선택은 `examples/bus_off_auto_llm.json`으로 확인할 수 있습니다.
`llm_routing`에는 최종 backend(`local`/`pamout`)·설정 모델 ID·선택 이유와
각 호출의 성공/실패·오류 종류·종료 사유·사용 토큰을 남깁니다. URL·키·서버 오류 본문은 반환하지 않습니다.
로컬 실패 후 외부 성공이면 `llm_status=generated`지만 첫 실패는 `attempts`에 남습니다.
두 백엔드가 모두 실패하면 코드 판정과 관측 요약을 유지합니다.
외부 장애를 이유로 다시 로컬을 호출하거나 순환 전환하지 않습니다.

각 백엔드는 SDK 자동 재시도 없이 최대 한 번 호출합니다. 한 진단은 최대 두 번의 모델 호출을 수행합니다.
기본 timeout은 각각 120초로, 순차 전환 시 두 대기 시간이 합산될 수 있습니다.
이는 요청 전체의 엄밀한 벽시계 제한을 보장하지 않으며 그동안 다른 진단은 기존처럼 HTTP 429입니다.
외부 429·인증 오류·timeout·출력 검증 실패는 안전한 오류 종류로 기록하고 무제한 재호출하지 않습니다.

자동 테스트는 로컬 HTTP 모의 서버로 외부 경로를 검증합니다.
2026-11-11에는 PC에서 실제 키의 모델 목록, `glm-5.3`의 prompt 모드와 세 가지 선택 경로를
[실서비스로 확인](docs/Pamout_실서비스_검증_기록.md)했습니다.
이어 같은 날 RPi에서 커밋 `e5b62df`를 배포해 ARM64 테스트 62개와 로컬/외부/auto·격리 실패 전환,
실제 재부팅 후 자동 복구를 [검증](docs/RPi5_모델선택_실기기_검증_기록.md)했습니다.
당시 시험 중 최고 85.9°C와 현재 스로틀링도 관측했습니다.
이후 쿨러 장착 상태의 단기 부하 시험은 [냉각 검증 기록](docs/RPi5_액티브쿨러_검증_기록.md)을 참고하세요.
다른 JSON 모드·모델·설명 품질·장시간 반복 성능은 후속 검증 범위입니다.

## 5. 구현된 범위

| 항목 | 현재 동작 |
| --- | --- |
| 진단 흐름 | LangGraph로 가상 증거 수집 → 규칙 판정 → 설명 작성 |
| `healthy` | 게이트웨이와 BMS 데이터가 모두 최신인 예제 |
| `bms_timeout` | 게이트웨이는 최신이고 BMS 원본만 오래된 예제 |
| `bus_off` | RPi 로컬 어댑터 Bus-Off와 원격 상태 미확인을 구분 |
| 부팅·크래시 기록 | 가상 조회로 부팅 변경·저장 기록 없음/미지원/시간 초과/손상·심벌 부재/불일치 구분 |
| SWD 정책 | 기본 제품 프로필에서 실행 전 차단. 벤치도 읽기 허용 목록만 지원 |
| LLM 설명 | 로컬 JSON Schema 또는 설정한 외부 JSON 모드로 생성하고 같은 Pydantic 계약 검증 |
| 모델 선택 | 요청별 `auto/local/external`, 오류 finding·로컬 실패 시 선택적 Pamout 전환 |
| 모델 오류 | 호출 이력을 보존하고 최종 실패 시 코드 기반 요약 유지 |
| 실제 CAN·UDS·SWD | Phase 1(`hw-test-f103-v1`) 및 Phase 2 수동 주기 수신(`aide-ecu-v1`: `0x100`/`0x300`/`0x340`) 구현. 능동 `DIAG_REQ`/UDS·SWD 실물 제어는 미구현 |
| 승인·제어·복구 | 미구현. 제어 API와 임의 명령 실행 경로 없음 |
| 이력·RAG·대화 | 미구현. 요청별 처리이며 결과는 응답으로 반환 |

공통 증거 응답은 `target`, `timestamp`, `status`, `data`, `error`와 원본 ECU·기록 Build ID·부팅·유효성 메타데이터를 포함합니다.
`source=fixture`와 결과의 `mode=fixture`로 실제 측정과 구분합니다.
오류 카운터 미확인은 `null`이며 0으로 대체하지 않습니다.
예제의 타임아웃 500/1000ms는 테스트용 값으로 실제 통신 규약의 확정값이 아닙니다.

모델 사용이 꺼져 있는데 `use_llm=true`로 요청하면 HTTP 409를 반환합니다.
동시에 진단을 여러 번 요청하면 진행 중인 요청 외에는 HTTP 429를 반환합니다.
같은 모델을 자동 재시도하지 않으며 기본 timeout은 백엔드별 120초입니다.
외부 기능이 켜진 `auto`는 정책에 따라 다른 백엔드를 한 번 추가 호출할 수 있습니다.
모델 실패는 HTTP 200 응답 안의 `llm_status=unavailable`로 구분하므로 호출자가 이 필드를 확인해야 합니다.

### 설명 출력과 종료 사유

관측 문장은 코드의 `findings`에서 조립합니다. 모델은 `hypothesis`와 `next_check` 두 필드만 작성하며,
각 필드는 공백 정리 후 1~50자의 단일 행 문자열이어야 합니다. 추가 필드·빈 값·잘못된 타입은 거절합니다.
한국어 한 문장씩 작성하도록 프롬프트에서 지시합니다.
정상 종료(`finish_reason=stop`)와 형식 검증을 모두 통과한 경우에만 `generated`로 처리합니다.
이는 진단 정확성이나 원인 확정을 의미하지 않습니다.

표시 형식 예시:

```text
[가상 데이터]
관측: 게이트웨이 집계 데이터는 최근에 갱신되었습니다. BMS 원본 데이터의 갱신이 지연되었습니다. 게이트웨이 생존과 구분합니다.
원인 후보: BMS 송신 또는 중계 경로에 문제가 있을 수 있습니다.
추가 확인: BMS 송신 기록과 게이트웨이 수신 기록을 비교하세요.
```

API에는 기존 `summary`와 함께 구조화된 `explanation`, `llm_metadata`, `llm_routing`을 제공합니다.
`llm_metadata`의 `finish_reason`, `input_tokens`, `output_tokens`는 서버가 제공한 값이며,
제공되지 않은 토큰 수는 `null`입니다.

| 상황 | `llm_status` | `llm_error` | 설명 표시 |
| --- | --- | --- | --- |
| 정상 종료와 형식 검증 통과 | `generated` | `null` | 관측 + 모델의 두 필드 |
| 출력 토큰 한도 도달 | `unavailable` | `output_truncated` | 코드 기반 관측만 |
| JSON·필드·길이 검증 실패 | `unavailable` | `invalid_model_output` | 코드 기반 관측만 |
| 종료 사유 누락 또는 비정상 종료 | `unavailable` | `unexpected_finish_reason` | 코드 기반 관측만 |
| 연결·서버 오류 | `unavailable` | 오류 종류 | 코드 기반 관측만 |
| 모델 미사용 | `disabled` | `null` | 코드 기반 관측만 |

실패한 모델 설명은 `explanation=null`로 반환합니다.
유효한 JSON이라도 종료 사유가 `length`이면 잘린 출력으로 처리합니다.
출력 글자 수 제한과 토큰 수 제한은 서로 다릅니다. 기본 출력 토큰 예산은 로컬 256, 외부 4096이며
외부 모델의 추론 방식·지원 파라미터를 실제 서비스에서 확인한 뒤 조정합니다.

## 6. 개발과 테스트

Docker 없이 Python 코드만 개발할 때는 [uv](https://docs.astral.sh/uv/)를 사용합니다.
멀티 PC 환경·AI 코딩 에이전트 공통 컨텍스트는 [`AGENTS.md`](AGENTS.md)를 단일 기준으로 삼으며, 세부 규칙·런북은 [`.agents/`](.agents/README.md)(및 [`CLAUDE.md`](CLAUDE.md), [`.gemini/settings.json`](.gemini/settings.json))로 공유합니다.

```bash
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pytest -q
uv run --frozen uvicorn rpi5_agent.api:app --host 127.0.0.1 --port 8000
```

`uv`가 Python 3.12 환경과 프로젝트 전용 `.venv`를 준비합니다.
`uv.lock`은 Git에 포함하며 Docker 빌드는 이 파일로 의존성 버전을 고정합니다.
의존성 변경 시 `uv lock` 후 테스트하고 `pyproject.toml`과 `uv.lock`을 함께 반영합니다.

네이티브 실행에서 모델을 연결할 때는 `.env`의 `LLM_BASE_URL`을
`http://127.0.0.1:8080/v1`로 변경합니다. 기본 `.env.example`의 주소는 Docker용입니다.

테스트는 가상 시나리오 판정, 입력 검증, 모델 오류 시 증거 유지, 동시 요청 제한,
로컬 HTTP 모형 서버를 통한 실제 LangChain API 호출과 구조화 출력을 검증합니다.
출력 잘림, 비정상 종료, JSON 오류, 초과 길이·추가 필드·줄바꿈 등도 검사합니다.
로컬·외부 모의 서버 두 개로 경로 선택·Bearer/User-Agent·실패 전환·외부 장애·timeout을 확인합니다.
테스트는 실제 Pamout에 접속하지 않습니다.
테스트 통과만으로 실제 Qwen 추론이나 RPi·STM32 연결이 검증되는 것은 아닙니다.

```text
scripts/
├── smoke_test.py         가상 13종 진단 스모크 테스트
└── run_hw_collector.py   호스트 읽기 전용 CAN/UART 수집 데몬 (Phase 1)

src/rpi5_agent/
├── api.py              HTTP 진입점과 동시 요청 제한
├── config.py           환경변수와 수집/모델 설정·검증
├── models.py           입력·증거·진단 결과 형식
├── errors.py           사용 불가능한 모델 응답의 오류 코드와 메타데이터
├── specification.py    가상(fixture-bench-v1) · Phase 1(hw-test-f103-v1) · Phase 2(aide-ecu-v1) 명세
├── workflow.py         LangGraph 수집·판정·설명 연결
├── assessment.py       순서·누락과 독립된 증거 검증·판정(가상/Phase 1/Phase 2 교차 판정)
├── active_diag.py      Phase 2-B 능동 진단 스켈레톤(single_frame_v1 / uds_isotp · 읽기 전용 가드, 기본 비활성)
├── evidence_summary.py 모델 입력 필드·크기 제한
├── hw_collector.py     CAN(0x100/0x300/0x340)/UART 파서 · 구간 차분 · HTTP 브리지
├── llm.py              요청별 모델 선택·LangChain 호출·공통 출력 검증
├── static/             내장 오프라인 웹 대시보드 (index.html, styles.css, app.js)
└── tools/
    ├── collection.py   수집기 계약·프로필·실행 전 도구 검사
    ├── fixtures.py     가상 증거 공급자
    └── live_provider.py 호스트 수집기 HTTP 클라이언트 (HttpHardwareProvider)
```

## 7. 운영 명령과 자원 확인

```bash
docker compose logs --tail=100 -f
docker stats --no-stream
docker compose stop
docker compose down
```

기본 Agent 제한은 RAM 768MiB, CPU 최대 1코어 상당입니다. 초기 설정값이므로 실제 사용량에 맞춰 조정합니다.
이 제한은 호스트에서 실행하는 `llama-server`에는 적용되지 않습니다.
`docker stats`와 함께 호스트의 `free -h`도 확인해 모델과 Docker 데몬을 포함한 전체 여유 메모리를 봅니다.
컨테이너 로그는 파일당 5MB, 최대 3개로 순환합니다.
컨테이너는 일반 사용자로 실행되며 기본 파일시스템은 읽기 전용입니다.
기록 저장을 추가할 때는 `data/` 등에 필요한 볼륨과 쓰기 권한을 별도로 설정합니다.

### 7-1. Sense HAT 일시 사용 및 프로젝트 환경 복구 (`rpi5-hat-mode`)

실습 등의 사유로 RPi 5에서 잠시 CAN HAT(`MCP2515`)을 분리하고 Sense HAT을 사용할 때는 `deploy/systemd/rpi5_hat_mode.py`(설치 시 `/usr/local/bin/rpi5-hat-mode`)로 부팅 오버레이와 상주 서비스를 함께 전환·복구할 수 있습니다.

```bash
rpi5-hat-mode status         # 현재 config.txt / 커널 장치 / systemd / 컨테이너 상태 확인
sudo rpi5-hat-mode sensehat  # 원본 config.txt 백업 후 SPI·CAN 비활성화 + rpi-sense 활성화 + 상주 서비스·컨테이너 중지
sudo rpi5-hat-mode project   # 원본 config.txt 복원 + rpi5-can0/hw-collector/llama/컨테이너 일괄 복구
```

> [!CAUTION]
> HAT 탈착·장착은 반드시 `sudo poweroff` 및 전원 케이블 분리 후 진행하세요. `sensehat` 모드에서는 `GPIO24`·`GPIO25`(CAN 인터럽트)와 SPI0/SPI1 핀 충돌을 막기 위해 `mcp2515`·`spi1-3cs`·`dtparam=spi=on`을 비활성화하며, `project` 실행 시 `/etc/rpi5-hat-mode/config.txt.project` 스냅샷으로 원본을 그대로 복원합니다.

## 8. 다음 개발 단계

첫 검증은 지정한 장비·펌웨어·규약·정상 기준 아래 정상/원본 갱신 지연/로컬 Bus-Off를 구분하는 범위입니다.
다음 목록은 단계별 후속 작업이며 CAN FD·모든 ECU·심벌 해석·복구 전체를 동시에 요구하지 않습니다.

1. 통신 규약 합의 후 DBC·코덱과 ECU 주소표를 버전 관리합니다.
2. 호스트에서 수집한 CAN·UDS 증거를 `ToolResult`로 변환하는 공급자를 추가합니다.
3. `gateway.snapshot`에 원본 BMS의 유효 여부와 경과시간을 연결합니다.
4. 가상 데이터와 실측 데이터의 출처를 결과에서 계속 구분합니다.
5. 승인 정보와 대상·명령·파라미터를 검증하는 공통 계층을 만든 뒤 제어 기능을 추가합니다.
6. 원본 진단 기록을 보관하고, 기록 Build ID별 ELF 검증·심벌 해석을 연결합니다.

SWD 없는 진단의 증거 계약·제품/벤치 정책·가상 시나리오는
[구현 설명](docs/SWD_선택_진단_구조.md)을 참고하세요. 실제 CAN 수집·심벌 해석·영구 저장은 후속 구현 범위입니다.
실물 RPi 5(`can0`) 및 STM32 보조 UART 기반의 호스트 수집 데몬 ↔ Agent 브리지·모듈 확장 설계는
[실측 CAN·UART 연동 설계](docs/실측_CAN_UART_연동_설계.md)에 정리했습니다.

Agent가 직접 SocketCAN을 사용하도록 확장한다면 `can0`은 `/dev/can0` 파일이 아닌 네트워크 인터페이스임에 유의합니다.
현재 bridge 구성에 장치를 마운트하는 것만으로 `can0`가 나타나지는 않습니다.
호스트 네트워크 공유 또는 호스트 수집 서비스 중 방식을 정하고, CAN 설정은 호스트에서 관리합니다.

참고 문서:

- [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)
- [LangChain ChatOpenAI](https://docs.langchain.com/oss/python/integrations/chat/openai)
- [uv와 Docker](https://docs.astral.sh/uv/guides/integration/docker/)
- [Docker 자원 제한](https://docs.docker.com/engine/containers/resource_constraints/)
