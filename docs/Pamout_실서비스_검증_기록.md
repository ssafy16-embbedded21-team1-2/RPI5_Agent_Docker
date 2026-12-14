# Pamout 외부 LLM 실서비스 검증 기록

검증일: 2026-11-11, 약 15:27~15:29 KST.

## 1. 범위와 환경

- 실행 환경: Windows PC의 Python 3.12 / `uv` 프로젝트 환경, FastAPI `TestClient`.
- 외부 경로: 실제 `https://llm.pamout.com/v1`, 요청 모델 `glm-5.3`.
- 진단 입력: 기존 fixture만 사용. 실제 CAN·STM32 데이터가 아님.
- 인증: 로컬 `.env`의 개인 키를 읽어 Bearer 인증에 사용. User-Agent도 전송.
- 원본 설정: `LLM_ENABLED=false`, `EXTERNAL_LLM_ENABLED=true`, 외부 출력 모드 `prompt`, 최대 출력 토큰 4096.
- 전체 LLM은 테스트 프로세스의 설정 복사본에서만 활성화했다. `.env` 파일 해시를 전후 비교해 변경 없음을 확인했다.
- 외부 요청 수: 모델 목록 GET 1건, Chat Completions POST 3건. 실서비스 자동 재시도 없이 수행했다.

키·요청 인증 헤더·서버 오류 본문은 검증 기록에 저장하지 않았다. 실응답을 사용하는 검증이며 모의 HTTP 응답을 성공 결과로 기록하지 않았다.

## 2. 설정·모델 목록 확인

| 확인 항목                              | 결과                                       |
| -------------------------------------- | ------------------------------------------ |
| 인증된 `GET /v1/models`                | HTTP 200                                   |
| 설정한 `glm-5.3`의 목록 포함 여부      | 포함                                       |
| 기존 `.env` 그대로 `use_llm=true` 요청 | HTTP 409, 전체 LLM 스위치가 꺼져 있기 때문 |
| 테스트 프로세스에서 전체 LLM 활성화    | 실제 외부 진단 요청 가능                   |

모델 ID 목록 조회는 해당 키의 현재 접근 목록 확인이며, 모델의 내부 가중치나 성능을 검증한 것은 아니다.

## 3. 실제 진단 요청 결과

| 시험                   | 요청·조건                                                                          | 선택 이유           | 경과시간 | 입력/출력 토큰 | 결과                                     |
| ---------------------- | ---------------------------------------------------------------------------------- | ------------------- | -------- | -------------- | ---------------------------------------- |
| 외부 직접 지정         | `bms_timeout`, `llm_target=external`                                               | `explicit_external` | 13.19초  | 388 / 1192     | HTTP 200, `generated`, `stop`            |
| 오류 수준 자동 선택    | `bus_off`, `llm_target=auto`                                                       | `error_findings`    | 14.38초  | 356 / 1178     | HTTP 200, `generated`, `stop`            |
| 로컬 실패 후 외부 전환 | `bms_timeout`, `llm_target=auto`, 테스트용 로컬 주소를 접속 불가 loopback으로 지정 | `local_failure`     | 19.34초  | 388 / 1187     | 로컬 `OpenAITimeoutError` 뒤 Pamout 성공 |

경과시간은 PC에서 진단 요청을 실행한 단일 관측값이다. 마지막 시험에는 의도한 로컬 실패 대기와 외부 호출이 모두 포함된다. 토큰 수는 서버가 보고한 값이며 화면에 표시되는 두 문장의 문자 수와 다르다. 반복 성능·품질·부하 시험 결과나 RPi 지연 보장으로 사용하지 않는다.

세 응답 모두 `hypothesis`, `next_check`만 포함하는 JSON을 기존 Pydantic 검증기로 확인했다. 각 값은 1~50자의 단일 행 문자열이며 종료 사유는 `stop`이었다. 형식 통과가 원인 확정이나 진단 정확성 검증을 의미하지 않는다.

직접 외부 지정 응답 예시:

```json
{
  "hypothesis": "BMS와 게이트웨이 간 통신 지연 또는 BMS 내부 처리 지연일 가능성이 있습니다.",
  "next_check": "BMS에서 게이트웨이로 전송되는 CAN 메시지 주기와 에러를 확인하세요."
}
```

오류 수준 자동 선택에서는 `LOCAL_ADAPTER_BUS_OFF`, `REMOTE_STATE_UNKNOWN` 판정이 유지됐다. 응답은 현재 증거만으로 원인을 특정할 수 없다는 설명과 로컬 어댑터 배선·커넥터 점검을 제시했다. 로컬 실패 전환에서는 호출 이력에 로컬 실패와 Pamout 성공이 순서대로 남았고 `GATEWAY_FRESH`, `BMS_STALE` 판정이 유지됐다.

## 4. 남은 범위와 사용 시 설정

이 절은 PC 시험 당시의 범위를 기록한다. 이후 RPi ARM64 Docker의 실제 모델 선택·실패 전환·재부팅 복구도 [2026-11-11 실기기 검증](RPi5_모델선택_실기기_검증_기록.md)에서 확인했다.

- 정상 사용에는 `.env`의 `LLM_ENABLED=true`도 필요하다. 이 PC 시험은 파일을 수정하지 않았고 당시 원본 값은 `false`였다. 이후 사용자가 바꾼 설정과 구분한다.
- 이번 실서비스 시험은 `prompt` 모드만 확인했다. Pamout의 `json_object`·`json_schema` 지원과 강제 정도는 검증하지 않았다.
- 이 PC 시험의 로컬 실패는 PC 테스트 설정으로 주입했다. 당시 RPi Qwen 서버를 정지하거나 RPi에 코드를 배포하지 않았다.
- PC 시험 당시 남겨 둔 RPi Docker의 외부 DNS/TLS·키 전달·실제 지연은 이후 위 실기기 검증에서 확인했다.
- 외부 429/500·비정상 종료·잘린 출력·잘못된 JSON은 기존 모의 서버 테스트 범위다. 실제 서비스를 고의로 과부하시키거나 인증 실패를 반복하지 않았다.

기계 판독용 결과는 로컬 `data/pamout-live-verification-20261111.json`에 보관했다. `data/`는 Git 추적에서 제외되므로 공유용 근거는 이 문서에 요약했다. 결과 파일에도 키는 포함하지 않았다.

---

## 5. 2026-12-01\~12-03 특정 모델 장애 관측 및 대체 모델 검증

2026-12-01과 2026-12-03에 동일한 Pamout API 엔드포인트(`https://llm.pamout.com/v1`)와 인증 키로 점검한 결과, `GET /v1/models`는 양일 모두 HTTP `200 OK`로 5개 모델(`glm-5.3`, `glm-5.2`, `gemma4:26b`, `qwen3.8:27b`, `qwen3.6-colibri`)을 반환했으나 일부 모델의 업스트림 추론 백엔드에서 `502 Bad Gateway` 및 `120초` 타임아웃 장애가 관측됐다.

### 5-1. 장애 양상 및 파서 보강 (`669d1a6`)

- **`glm-5.3` 업스트림 장애 지속**: `/v1/models` 카탈로그에는 유지되지만 실제 Chat Completions 호출 시 즉시 `502 Bad Gateway`(`OpenAIAPIError`, 약 `0.65초`)가 반환됐다. 같은 키·URL로 타 모델이 정상 동작하므로 클라이언트 인증이나 설정 문제가 아닌 Pamout 측 `glm-5.3` 전용 워커 장애로 확인했다.
- **`prompt` 모드 마크다운 코드 펜스 보강 (`669d1a6`)**: 대체 모델 점검 중 `glm-5.2`와 `gemma4:26b`가 스키마에 맞는 유효 JSON을 단일 ```` ```json ... ``` ```` 코드 블록으로 감싸 반환해 초기에는 `invalid_model_output`(`field=root,type=json_invalid`)로 거절됐다. 커밋 `669d1a6`에서 `src/rpi5_agent/llm.py`에 `_extract_json_payload()`를 추가해 **전체 응답이 단일 최상위 코드 펜스일 때만** 내부 JSON을 추출하도록 보강했으며(앞뒤 자유 문구 혼입·스키마 위반·의미 가드레일은 기존과 동일하게 차단), `tests/test_model_integration.py`에 7개 회귀 테스트를 추가했다.
- **장애 시 에이전트 동작**: 외부 모델이 `502` 또는 `OpenAITimeoutError`를 반환하더라도 결정적 판정(`findings`)과 관측 요약은 유지되며, 로컬 Qwen으로 순환 폴백하지 않고 `llm_status="unavailable"`로 안전하게 내려준다.

### 5-2. 모델별 실호출 비교 (`bms_timeout`, `llm_target=external`, `prompt` 모드)

| 모델 | 2026-12-01 관측 (PC / RPi 5) | 2026-12-03 관측 (PC / RPi 5) | 비고 |
| --- | --- | --- | --- |
| `glm-5.3` | `unavailable` (`502 Bad Gateway`) | `unavailable` (`OpenAIAPIError`, `0.65초`) | Pamout `glm-5.3` 업스트림 장애 지속 |
| `glm-5.2` | 보강 후 PC `generated` (`60.9초`, 481 / 3,712토큰)<br>RPi 5 Docker `generated` (`37.0초`, 481 / 2,820토큰) | `unavailable` (`OpenAITimeoutError`, `120.3초`) | 12-01 정상 후 12-03 기본 `120초` 제한 초과(불안정) |
| `qwen3.8:27b` | `unavailable` (`OpenAITimeoutError`, `120.2초`) | `unavailable` (`OpenAITimeoutError`, `120.3초`)<br>단문 프로브(`max_tokens=32`)도 `32.5초` `ReadTimeout` | Dense 27.8B + 기본 Thinking으로 비스트리밍 완료 지연 지속 |
| `gemma4:26b` | 보강 후 PC `generated` (`15.0초`, 461 / 795토큰) | PC `generated` (`20.7초`, 461 / 1,135토큰)<br>**RPi 5 Docker `generated` (`26.4초`, 461 / 1,487토큰)** | 양일 모두 안정·최단 응답(권장 1순위) |
| `qwen3.6-colibri` | PC `generated` (`35.0초`, 425 / 66토큰) | PC `generated` (`30.2초`, 425 / 49토큰) | 출력 토큰 최소, 예비 대안(권장 2순위) |

2026-12-03 RPi 5 Docker(`EXTERNAL_LLM_MODEL=gemma4:26b`) 실제 응답 예시:

```json
{
  "hypothesis": "BMS 데이터 지연은 통신 주기나 전원 및 배선 문제일 수 있습니다.",
  "next_check": "통신 주기, 물리 배선·종단저항, 전원, 어댑터, 빌드 일치 여부를 점검하세요."
}
```

### 5-3. 운영 시 유의사항

- `/v1/models` 목록 응답(`200 OK`)은 개별 모델 백엔드의 실시간 가용성을 보장하지 않으므로, 외부 모델 변경 후에는 반드시 `POST /diagnose` (`llm_target="external"`)로 `llm_status="generated"` 통과를 확인한다.
- 2026-12-03 기준 RPi 5 운영 `.env`는 `EXTERNAL_LLM_MODEL=gemma4:26b`로 전환해 정상 동작을 검증했으며, `gemma4:26b` 장애 시 `qwen3.6-colibri`를 예비 모델로 사용할 수 있다.

---

## 6. 2026-12-07 외부 LLM 모델 재검증 및 비교

검증일: 2026-12-07, 약 14:02\~14:05 KST (`https://llm.pamout.com/v1`, `bms_timeout` fixture, `use_llm=true`, `llm_target="external"`, `prompt` 모드, `timeout=120.0초`, Windows PC `TestClient` 인메모리 설정 복사본 사용 — `.env` 무수정·원본 비공개).

- `GET /v1/models`는 기존과 동일하게 5개 모델(`glm-5.3`, `glm-5.2`, `gemma4:26b`, `qwen3.8:27b`, `qwen3.6-colibri`)을 반환했다.

| 모델 | `llm_status` (`finish_reason`) | 경과시간 | 입력 / 출력 토큰 | 추이 및 비고 |
| --- | --- | --- | --- | --- |
| `gemma4:26b` | **`generated`** (`stop`) | **17.17초** | 461 / 926 | **1순위 권장**: 12-01·12-03·12-07 연속 안정 및 최단 응답 |
| `glm-5.2` | **`generated`** (`stop`) | 22.44초 | 481 / 2,037 | 12-03 타임아웃 이후 복구됐으나 출력 토큰 소모가 큼(변동성 유의) |
| `qwen3.6-colibri` | **`generated`** (`stop`) | 29.72초 | **425 / 49** | **2순위 예비**: \~30초대 일관 응답 및 출력 토큰 최소 |
| `glm-5.3` | `unavailable` (`OpenAIAPIError`) | 0.94초 | - | 업스트림 장애 지속 |
| `qwen3.8:27b` | `unavailable` (`OpenAITimeoutError`) | 120.03초 | - | `120초` 제한 초과 지속 |

2026-12-07 `gemma4:26b` 실제 응답 예시:

```json
{
  "hypothesis": "BMS 데이터 갱신 지연은 통신 주기나 배선 문제일 수 있습니다.",
  "next_check": "통신 주기와 물리적 배선 및 종단저항 상태를 점검하세요."
}
```

- **결론**: `glm-5.3`·`qwen3.8:27b`는 여전히 사용할 수 없으며, `gemma4:26b`가 지연·토큰·연속 가용성 모두에서 1순위 기본 모델로 적합하다(`qwen3.6-colibri`는 예비 대안, `glm-5.2`는 보조 대안).

---

## 7. 2026-12-09 신규 모델(`amazon-ergo`) 검증 및 RPi 5 운영 전환

검증일: 2026-12-09, 약 09:59\~10:02 KST (`https://llm.pamout.com/v1`, `prompt` 모드, `timeout=120.0초`).

- `GET /v1/models`에 기존 5종 외 신규 모델 **`amazon-ergo`**가 추가되어 총 6개 모델(`glm-5.3`, `glm-5.2`, `gemma4:26b`, `qwen3.8:27b`, `qwen3.6-colibri`, `amazon-ergo`)이 노출됐다.
- **PC(`TestClient`, 인메모리 설정 복사본)** 및 **RPi 5 Docker(`EXTERNAL_LLM_MODEL=amazon-ergo`)** 실호출 결과 모두 `finish_reason="stop"`, Pydantic·의미 가드레일 검증을 통과했다.

| 실행 환경 | 시나리오 (`llm_target`) | 라우팅 사유 | `llm_status` (`finish_reason`) | 경과시간 | 입력 / 출력 토큰 | 비고 |
| --- | --- | --- | --- | --- | --- | --- |
| PC (`TestClient`) | `bms_timeout` (`external`) | `explicit_external` | **`generated`** (`stop`) | **6.38초** | 428 / 563 | 기존 최단(`gemma4:26b` 17.17초) 대비 약 2.7배 빠름 |
| PC (`TestClient`) | `bus_off` (`auto`) | `error_findings` | **`generated`** (`stop`) | **14.62초** | 410 / 1,674 | `REMOTE_STATE_UNKNOWN` 경계 준수 |
| **RPi 5 Docker** | `bms_timeout` (`external`) | `explicit_external` | **`generated`** (`stop`) | **8.28초** | 428 / 864 | `.env` 전환(`gemma4:26b` → `amazon-ergo`) 후 재기동 검증 |

2026-12-09 RPi 5 Docker(`EXTERNAL_LLM_MODEL=amazon-ergo`) 실제 응답 예시 (`bms_timeout`):

```json
{
  "hypothesis": "BMS 송신 주기 지연 또는 통신 경로 이상 가능성이 있습니다.",
  "next_check": "BMS 주기·전원·배선·종단저항·어댑터 상태·빌드/심벌 일치를 점검하세요."
}
```

- **운영 전환 결과**: RPi 5 운영 `.env`의 `EXTERNAL_LLM_MODEL`을 `gemma4:26b`에서 `amazon-ergo`로 변경하고 `docker compose up -d --force-recreate` 후 `GET /health` (`200`), `GET /` (`200`), `POST /diagnose` (`generated`, `8.28초`) 정상 동작을 확인했다. (`gemma4:26b`와 `qwen3.6-colibri`는 예비 대안으로 유지)

---

## 8. 2026-12-11 GMS 외부 OpenAI 호환 API (`gpt-6-luna` · `gpt-5.4-nano`) 검증 및 호환 보완 (`PJT-14`)

검증일: 2026-12-11 (`https://gms.ssafy.io/gmsapi/api.openai.com/v1`, `timeout=60.0초`, `max_tokens=1024`, PC `TestClient` 인메모리 설정). *(보안상 API 키와 `.env` 실측 값은 저장소에 기록하지 않음)*

### 8-1. 호환성 이슈 원인 및 코드 보완 (`361b98b`)

* 초기 `gpt-6-luna` 호출 시 `max_tokens` 필드 및 `temperature=0.2` 전송으로 인해 `HTTP 400`(`OpenAIInvalidRequestError`: `max_completion_tokens` 필수 및 기본 `temperature=1` 외 거부)이 발생했다.
* [src/rpi5_agent/llm.py](../src/rpi5_agent/llm.py)에서 `max_completion_tokens`를 명시 전송하도록 개선하고, [src/rpi5_agent/config.py](../src/rpi5_agent/config.py)·[compose.yaml](../compose.yaml)·[.env.example](../.env.example)에 `EXTERNAL_LLM_SEND_TEMPERATURE` 스위치(기본값 `true`, `false` 시 `temperature` 미전송)를 추가했으며, [tests/test_model_integration.py](../tests/test_model_integration.py)에 payload 회귀 테스트 2건(`212 passed`)을 반영했다.

### 8-2. GMS 모델 2종 비교 검증 결과 (`bms_timeout` · `bus_off` · `crash_recorded`)

| 모델 / 응답 형식 | `EXTERNAL_LLM_SEND_TEMPERATURE` | `bms_timeout` | `bus_off` | `crash_recorded` | 요약 평가 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`gpt-6-luna`** (`json_schema`) | `false` | **3.62초** (487 / 337 tok) | **4.75초** (467 / 392 tok) | **3.25초** (679 / 278 tok) | **3/3 통과** · 문장 완결성·가드레일 준수 우수 (1 Credit/호출) |
| **`gpt-6-luna`** (`prompt`) | `false` | 실패 (`hypothesis` 62자 > 50자, 4.11초) | 3.50초 (417 / 370 tok) | 5.35초 (629 / 771 tok) | `prompt` 모드에서는 50자 길이 초과 발생 → `json_schema` 권장 |
| **`gpt-5.4-nano`** (`json_schema`) | `true` | **1.52초** (487 / 70 tok) | **1.16초** (467 / 84 tok) | **1.63초** (679 / 69 tok) | **3/3 통과** · 최단 지연(1.2\~1.6초), 단 50자 경계 끝 글자 절단 경향 |

2026-12-11 `gpt-6-luna` (`json_schema`, `EXTERNAL_LLM_SEND_TEMPERATURE=false`) 실제 응답 예시:

```json
{
  "hypothesis": "과거 부팅·빌드에서 발생한 크래시 기록일 가능성이 있습니다.",
  "next_check": "기록 당시 빌드와 일치하는 심벌로 PC를 분석하고 현재 재현 여부를 확인하세요."
}
```

### 8-3. GMS 전환 시 `.env` 설정 예시 (참고)

* RPi 5 운영 `.env`는 현재 Pamout `amazon-ergo`로 유지 중이며, GMS `gpt-6-luna`로 전환하려면 `.env`에 아래 항목을 설정한 뒤 `docker compose up -d --force-recreate`를 실행하면 된다.
  * `EXTERNAL_LLM_BASE_URL=https://gms.ssafy.io/gmsapi/api.openai.com/v1`
  * `EXTERNAL_LLM_MODEL=gpt-6-luna`
  * `EXTERNAL_LLM_RESPONSE_FORMAT=json_schema`
  * `EXTERNAL_LLM_SEND_TEMPERATURE=false`
  * `EXTERNAL_LLM_API_KEY=<개인_발급_GMS_키>`
