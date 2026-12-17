# RPi 5 Phase 2 실물 보드(보드 A · 보드 B) CAN 연동 검증 기록

> **검증 일자**: 2026-12-17  
> **기준 커밋**: `RPI5_Agent_Docker@bfee500` (코드) / 이후 문서 추가 커밋  
> **목적**: 기존 가상 `vcan0` 검증에 이어, 실물 `STM32` 보드 A(열관리 ECU)와 보드 B(스마트 냉각팬 ECU)를 RPi 5 `can0` 버스에 물리 연결해 수동 주기 수신·제어 응답·AI 진단 설명·능동 진단(`single_frame_v1`) 실동작을 기록합니다.

---

## 1. 검증 환경 요약

| 항목 | 설정 / 상태 |
| :--- | :--- |
| **Agent 런타임** | `mode=live`, `assessment_specification_id=aide-ecu-v1` |
| **보드 B 고장 인코딩** | `AIDE_B_FAULT_ENCODING=bitmask` |
| **Phase 2-B 능동 진단** | `ACTIVE_DIAG_ENABLED=true`, `protocol=single_frame_v1`, 보드 A `0x680→0x600`, 보드 B `0x681→0x640` |
| **물리 CAN 인터페이스** | RPi 5 `can0` (`UP`, `ERROR-ACTIVE`, `500 kbit/s`, `sample-point 0.875`) |
| **로컬 호스트 수집기** | `rpi5-hw-collector` (`:8090`, `active_diag_enabled=true`) |

---

## 2. 보드 A 단독 실물 연결 검증 (`0x100`, `0x300`)

보드 B를 분리하고 **보드 A만 `can0` 버스에 물리 연결**한 상태에서 `candump`, `ip -details -statistics link show can0`, `POST /diagnose` (`use_llm=false`)를 확인했습니다.

### 2-1. `can0` 버스 및 `candump` 실측

```text
 (1797492088.508869)  can0  100   [8]  3C 00 00 00 00 00 00 42
 (1797492088.509107)  can0  300   [8]  0B 01 3C 00 00 01 00 41
 ...
 (1797492089.908951)  can0  100   [8]  3C 00 00 00 00 00 00 50
 (1797492089.909188)  can0  300   [8]  0B 01 3C 00 00 01 00 4F
```

* **송신 주기·위상**: `A_FAN_CMD (0x100)`과 `A_THERMAL_STATUS (0x300)` 모두 정확히 `100 ms` 간격으로 수신되며 `0x100` 직후 약 `0.24 ms` 뒤에 `0x300`이 뒤따름.
* **CAN 에러 카운터**: `can state ERROR-ACTIVE`, `RX 6,308 packets`, `bus-errors=0`, `rx_errors=0`, `tx_errors=0` (이전 재연결 구간 누적 `rx_dropped=390` 외 최근 5초 관측 윈도우 내 누락 0건).

### 2-2. 디코딩 및 결정적 판정 (`POST /diagnose`, `use_llm=false`)

| 스트림 (`CAN ID`) | 5초 관측 (`valid/total`) | 실측 디코딩 값 | `age_ms` / 누락·정지 |
| :--- | :---: | :--- | :--- |
| **`a_fan_cmd` (`0x100`)** | `50 / 50` | `duty_target=60%` (`0x3C`), `last_alive_counter=81` | `76.74 ms` / gap `0`, frozen `0` |
| **`a_thermal_status` (`0x300`)** | `50 / 50` | `temp_degc=26.7 °C` (`0x010B` LE), `temp_valid=true`, `duty_target=60%`, `a_state=1 (NORMAL)`, `thermal_state=0 (NORMAL)`, `fault_flags=0x00`, `last_alive_counter=80` | `76.54 ms` / gap `0`, frozen `0` |
| **`b_fan_status` (`0x340`)** | `0 / 0` | 보드 B 미연결 상태 | - |

* **산출 `findings`**:
  * `LOCAL_ADAPTER_ACTIVE` (`info`)
  * `A_FAN_CMD_FRESH` (`info`)
  * `A_THERMAL_STATUS_FRESH` (`info`)
  * `B_FAN_STATUS_MISSING` (`error` — 보드 B 미연결에 따른 정상 판정)

---

## 3. 보드 B 단독 실물 연결 · 제어 · AI 설명 · 능동 진단 검증 (`0x340`, `0x681→0x640`)

보드 A 단독 시험 전 동일 RPi 5 `can0` 환경에서 보드 B 단독 실물 검증도 완료했습니다.

1. **수동 주기 수신 (`0x340`, 100 ms, `50/50` valid, `bus-errors=0`)**:
   * 보드 A 미연결 상태에서 `fan_state=5 (FAILSAFE)`, `duty_actual=100%`, `fault_code=0x04 (CMD_TIMEOUT)` 및 3-노드 교차 판정 `CROSS_BOARD_A_CMD_ABSENT_CONFIRMED` 실물 동작 확인.
2. **모의 `A_FAN_CMD (0x100)` 제어 추종 (70프레임 / 3.5초, 에러 0)**:
   * `40%` → `70%` 송신 시 `FAILSAFE → 2 · RUN (40% → 70%, fault=0x00)` 전환 및 중단 후 `FAILSAFE (100%, 0x04)` 복귀 확인(종료 구간 타코 `fan_rpm` `3,084 → 3,530 RPM` 실측).
3. **실물 기반 하이브리드 LLM 진단 설명 (`POST /diagnose`, `use_llm=true`, `auto`)**:
   * `pamout / gpt-6-luna` 라우팅 (`llm_status=generated`, `1190` in / `789` out tokens), 의미 가드레일 통과.
4. **Phase 2-B 능동 진단 (`0x681 → 0x640`, `POST /diag/active` HTTP 200 ~20 ms)**:
   * `0x01 IDENTITY_BOOT`: `boot_counter=65535`, `reset_reason_flags=3`, `fw_build_tag=1217`, `capabilities=7` → `ACTIVE_DIAG_BOOT_RECORD_OK` (`info`)
   * `0x02 CAN_HEALTH`: `tec=0`, `rec=0`, `lec_last=0`, `last_cmd_age_ms=69210` → `ACTIVE_DIAG_REMOTE_CAN_OK` (`info`)
   * `0x03 FAN_HW_SELFCHECK`: 팬 구동 중 `measured_rpm=3544` (`ACTIVE_DIAG_FAN_SELFCHECK_OK`), 팬 정지 중 `target=100`, `measured_rpm=0`, `hall_pulse_ok=false`, `driver_enable=true` → `ACTIVE_DIAG_HALL_SENSOR_NO_PULSE` (`error`)
   * `0xFF` 미지원 프로브: `ff 02 00 00 00 00 00 00` (`0x02 UNSUPPORTED`) 응답 확인.

---

## 4. 다음 단계 (3-노드 동시 E2E)

* **보드 A + 보드 B + RPi 5 동시 버스 연결** 후 다음 시나리오를 최종 검증할 예정입니다.
  1. 정상 추종(3개 스트림 모두 `FRESH`, 0토큰 `deterministic_template` 즉시 응답)
  2. 온도 변화에 따른 보드 A 목표 듀티(`0x100`) ↔ 보드 B 실측 듀티·RPM(`0x340`) 연동
  3. 보드 A/B 고장 주입 및 `0x680`/`0x681` 능동 진단 동시 검증
