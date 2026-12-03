# RPi 5 Phase 2 (`aide-ecu-v1`) `vcan0` 통합 · LLM 품질 검증 기록

검증일: 2026-12-03 KST. 실물 보드 A·보드 B 통합 전 AI 파트 단독 사전 검증으로 RPi 5(`pi32`) 커널 `vcan0` 및 Windows PC 테스트 서버에서 수행했습니다.

---

## 1. 검증 환경 및 안전 격리

* **대상 호스트**: Raspberry Pi 5 (`pi32`, ARM64 Docker `rpi5-agent-agent-1`), 커널 `vcan0` (`500 kbit/s` 가상 Classic CAN)
* **물리 `can0` 보호**: 실물 CAN HAT(`can0` `UP`), `rpi5-can0.service`, `rpi5-hw-collector.service`(`:8090`), `rpi5-agent-llama.service` 및 `.env`는 변경하지 않고, 임시 `vcan0` 수집기를 별도 포트(`172.17.0.1:8091`, `--can-id-scheme pjt20`)로 격리 실행한 뒤 검증 종료 후 제거·복구했습니다.
* **명세**: `LIVE_SPECIFICATION=aide_ecu` (`aide-ecu-v1`, PJT-20 `× 256` ID: `A_FAN_CMD 0x100`, `A_THERMAL_STATUS 0x300`, `B_FAN_STATUS 0x340`)

---

## 2. Phase 2 `vcan0` 시나리오 시뮬레이터 및 8종 E2E 검증

재현 가능한 시나리오 송신·자동 검증 스크립트 [scripts/vcan_phase2_sim.py](../scripts/vcan_phase2_sim.py)와 회귀 테스트 [tests/test_vcan_phase2_sim.py](../tests/test_vcan_phase2_sim.py)(`pjt20`·`board_b` 양 스킴 및 `ALIVE_FROZEN` 복구 포함)를 추가했습니다.

### RPi 5 실기기 `vcan0` 8종 결정적 판정 결과 (`use_llm=false`)

| 시나리오 | 주입 조건 | 검증된 핵심 `findings` | 결과 |
| --- | --- | --- | --- |
| `normal` | 42.0°C, 듀티 58%, 1,500 RPM (`NORMAL`/`RUN`) | `LOCAL_ADAPTER_ACTIVE`, `A_FAN_CMD_FRESH`, `A_THERMAL_STATUS_FRESH`, `B_FAN_STATUS_FRESH` | PASS |
| `temp_sensor_fault` | 온도 `0x7FFF`(무효), `FAILSAFE` 100%, `fault_flags=0x01` | `BOARD_A_FAILSAFE_ACTIVE`, `BOARD_A_FAULT_TEMP_SENSOR` | PASS |
| `overtemp_warning` | 58.5°C, `thermal_state=2` (`OVER_TEMP`), 센서 정상 | `A_THERMAL_STATUS_FRESH`, `THERMAL_STATE_OVER_TEMP` | PASS |
| `fan_no_rotation` | 0 RPM, `FAULT`, `fault_code=0x01`, 보드 A `FAILSAFE` | `BOARD_A_FAILSAFE_ACTIVE`, `BOARD_A_FAULT_FAN_REPORTED`, `FAN_FAULT_NO_ROTATION` | PASS |
| `rpm_deviation` | 목표 80%, 실측 450 RPM, `fault_code=0x02` | `THERMAL_STATE_WARNING`, `BOARD_A_FAULT_FAN_REPORTED`, `FAN_FAULT_RPM_DEVIATION` | PASS |
| `duty_mismatch` | 목표 80% vs 적용 35%, `fault_flags=0x10` | `THERMAL_STATE_WARNING`, `BOARD_A_FAULT_FAN_DUTY_MISMATCH` | PASS |
| `cross_board_b_rx_fault` | `A_FAN_CMD` 정상 송신 + 보드 B `CMD_TIMEOUT(0x03)` | `A_FAN_CMD_FRESH`, `FAN_FAULT_CMD_TIMEOUT`, `CROSS_BOARD_B_RX_PATH_SUSPECTED` | PASS |
| `board_a_alive_frozen` | `0x300` `alive_cnt` 동일 값 반복 (`0x100`/`0x340` 정상) | `A_FAN_CMD_FRESH`, `B_FAN_STATUS_FRESH`, `A_THERMAL_STATUS_ALIVE_FROZEN` | PASS |

---

## 3. Phase 2 (`aide-ecu-v1`) LLM 프롬프트 보강 및 실응답 품질

### 3-1. 도메인 맞춤 프롬프트 개선 ([src/rpi5_agent/llm.py](../src/rpi5_agent/llm.py))

* 기존 시스템 프롬프트는 `fixture`·Phase 1용으로 "어댑터 상태, 빌드·심벌 일치 여부" 점검을 안내해 Phase 2(`aide-ecu-v1`) 고장에서도 SWD/심벌 문구가 섞일 수 있었습니다.
* `payload["assessment_specification"]["id"] == "aide-ecu-v1"`일 때만 점검 대상을 **"온도 센서(BMP280), 냉각팬 구동·홀 센서, CAN 통신 주기·수신 경로·물리 배선·종단저항, 전원, 태스크 상태"**로 분기해 기존 `fixture`·Phase 1 프롬프트 계약은 변경하지 않았습니다.

### 3-2. RPi 5 및 보강 프롬프트 실호출 결과

1. **RPi 5(`pi32`) `vcan0` 실호출 (프롬프트 분기 적용 전 컨테이너 기준)**
   * `fan_no_rotation` (`external` `gemma4:26b`, `27.6초`, 1,401 / 1,508토큰): `generated` — `"보드 B 냉각팬의 전원 공급 문제나 물리적 회전 방해가 의심됩니다."`
   * `cross_board_b_rx_fault` (`external` `gemma4:26b`, `26.8초`, 1,336 / 1,472토큰): `generated` — `"보드 B의 수신 경로 상 물리적 배선이나 종단저항 문제일 가능성이 있습니다."`
   * `fan_no_rotation` (`local` `local-qwen` 3B, `63.7초`, 1,429 / 57토큰): `generated`이나 문장이 `hypothesis`/`next_check`에 걸쳐 부자연스럽게 끊기고 `"부팅/빌드 정보를 확인합니다"`가 포함됨 — Phase 2 고장(`warning`/`error`)은 `gemma4:26b` 라우팅이 유리함을 확인.
2. **Phase 2 도메인 프롬프트 적용 후 검증 (`aide-ecu-v1`, `pjt20`)**

| 시나리오 | 라우팅 (`target` / `backend`) | 소요 시간 | 토큰 (in / out) | 생성된 `hypothesis` / `next_check` |
| --- | --- | :---: | :---: | --- |
| `normal` | `auto` → `deterministic-template` | **21.4 ms** | **0 / 0** | `"모든 진단 항목이 정상 범위 내에 있습니다."`<br>`"추가 조치 없이 주기적 상태 감시를 유지하세요."` |
| `temp_sensor_fault` | `external` → `pamout` (`gemma4:26b`) | 30.7초 | 1,345 / 1,681 | `"BMP280 온도 센서의 고장으로 인한 페일세이프 작동 가능성이 있습니다."`<br>`"센서 배선, 전원 및 BMP280 통신 경로를 점검하세요."` |
| `fan_no_rotation` | `external` → `pamout` (`gemma4:26b`) | 34.2초 | 1,414 / 1,968 | `"냉각팬의 회전 불능 또는 홀 센서 오작동 가능성이 있습니다."`<br>`"팬 구동 전원, 홀 센서 및 물리적 배선을 점검하십시오."` |

---

## 4. 대시보드 시연·사전 점검 재현 명령 (`vcan0`)

```bash
# 1) RPi 5에 vcan0 생성 및 격리 수집기(:8091) 실행
sudo modprobe vcan && sudo ip link add dev vcan0 type vcan 2>/dev/null || true && sudo ip link set up vcan0
python3 scripts/run_hw_collector.py --bind 172.17.0.1 --port 8091 --can-interface vcan0 --can-id-scheme pjt20

# 2) Agent 컨테이너를 vcan0 + aide_ecu 모드로 기동
EVIDENCE_PROVIDER=http_collector LIVE_SPECIFICATION=aide_ecu AIDE_CAN_ID_SCHEME=pjt20 \
  COLLECTOR_CAN_INTERFACE=vcan0 COLLECTOR_BASE_URL=http://host.docker.internal:8091 \
  docker compose up -d --force-recreate

# 3) 8종 자동 E2E 검증 또는 대시보드용 연속 스트리밍
python3 scripts/vcan_phase2_sim.py verify --interface vcan0
python3 scripts/vcan_phase2_sim.py stream --interface vcan0 --scenario fan_no_rotation

# 4) 테스트 종료 후 원상 복구 (stream 및 :8091 수집기 터미널 Ctrl+C 종료 후 실행)
sudo ip link delete vcan0 2>/dev/null || true
docker compose up -d --force-recreate          # .env 기본값(fixture)으로 복원
curl -sS http://127.0.0.1:8000/health && ip -brief link show can0
```

* 실물 CAN HAT(`can0`) 및 `systemd` 상시 수집기(`rpi5-hw-collector.service` `:8090`)는 테스트 중에도 건드리지 않으므로, 위 복구 후 별도 서비스 재기동 없이 기존 상태로 돌아갑니다.
