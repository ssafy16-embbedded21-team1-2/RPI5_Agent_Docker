# 온디맨드 벤치 GPIO 프로브 설계서 (`bench` 프로필 보조 진단)

> **문서 상태**: 설계 초안 (구현 전 — `PJT-27` 실물 2-보드 CAN 연동 전후 벤치 확장용)
>
> **핵심 원칙**: 기본 양산 프로필(`DIAGNOSTIC_PROFILE=product`)은 **0-배선(CAN 전용)** 을 유지하며, 원인이 CAN만으로 좁혀지지 않을 때만 `bench` 프로필에서 RPi 5 유휴 GPIO 핀에 점퍼선 1\~2가닥을 연결해 하드웨어↔펌웨어 경계 이상을 분리합니다.

---

## 1. 설계 목적 및 사용성 원칙

멀티미터·오실로스코프 없이도 RPi 5의 유휴 `3.3 V` 디지털 입력 핀(`libgpiod`)을 활용해, **신호 생존 여부 / `HIGH`·`LOW` 고착(Stuck) / 저속 펄스(홀 센서·생존 토글)** 수준의 물리 증거를 CAN 텔레메트리(`aide-ecu-v1`)와 교차 판정하는 구조를 정의합니다.

1. **평소엔 0-배선 (`Zero-Wiring Default`)**: `product` 프로필에서는 `gpio.read_signals` 도구를 실행 전 차단(`profile_disabled`)해 점퍼선 연결 없이 동작합니다.
2. **역할별 고정 슬롯 + 인접 `GND`**: 매번 BCM 핀 번호를 외울 필요 없이 RPi 5 40핀 헤더 하단 유휴 블록(물리 핀 `29`\~`34`)을 기능별 고정 슬롯으로 지정하고 바로 옆 `GND`(핀 `30`·`34`)와 짝짓습니다.
3. **미연결 오판 차단 (`Opt-in + 라이브 프리뷰`)**: 점퍼선을 꽂지 않은 핀은 플로팅/풀다운으로 `0(LOW)`가 읽혀 "펄스 없음 고장"으로 오판할 수 있습니다. 따라서 사용자가 **실제로 연결한 슬롯만 명시적으로 ON(선택)** 했을 때만 수집·판정하고, 진단 실행 전 대시보드에서 `HIGH`/`LOW`/`Hz`를 실시간으로 먼저 확인합니다.

---

## 2. RPi 5 (`pi32`) 실제 GPIO 점유 현황 및 고정 프로브 슬롯 맵

RPi 5(`pi32`, `Seengreat RS485 Dual CAN I HAT` 장착 상태)의 `/boot/firmware/config.txt`, `pinctrl get 0-27`, `gpioinfo` 실측 기준 `GPIO0`\~`27` 중 **19개는 커널·HAT이 점유 중**이며, **9개가 미사용 유휴(`none`, consumer 없음) 상태**입니다.

### 2-1. 점유 핀 (19개 — 절대 사용 금지)

| BCM 번호 | 40핀 물리 핀 | 점유 용도 (`config.txt` / `gpioinfo`) |
| :--- | :---: | :--- |
| `GPIO0`, `GPIO1` | 27, 28 | HAT EEPROM (`ID_SDA` / `ID_SCL`) |
| `GPIO2`, `GPIO3` | 3, 5 | I2C1 (`SDA1` / `SCL1`, `dtparam=i2c_arm=on`) |
| `GPIO7`\~`GPIO11` | 26, 24, 21, 19, 23 | **SPI0 (`can0` MCP2515)** — `CS1`/`CS0`/`MISO`/`MOSI`/`SCLK` |
| `GPIO14`, `GPIO15` | 8, 10 | **UART0 (RS485)** — `TXD0` / `RXD0` (`dtparam=uart0=on`) |
| `GPIO16`\~`GPIO21` | 36, 11, 12, 35, 38, 40 | **SPI1 (`can1` MCP2515)** — `CS2`/`CS1`/`CS0`/`MISO`/`MOSI`/`SCLK` (`dtoverlay=spi1-3cs`) |
| `GPIO24`, `GPIO25` | 18, 22 | **MCP2515 인터럽트** (`can1` IRQ=`GPIO24`, `can0` IRQ=`GPIO25`) |

### 2-2. 고정 프로브 슬롯 맵 (`3.3 V` 입력 전용, Hi-Z)

유휴 핀 9개(`GPIO4`, `GPIO5`, `GPIO6`, `GPIO12`, `GPIO13`, `GPIO22`, `GPIO23`, `GPIO26`, `GPIO27`) 중 `GND`와 인접하고 HAT 기본 인터페이스와 분리된 아래 슬롯을 표준 프로브 슬롯으로 배정합니다.

| 슬롯 ID | BCM / 물리 핀 | 짝 `GND` | 연결 대상 (보드 A·B) | 측정 지표 (1초 윈도우) | 분리 가능한 이상 |
| :--- | :---: | :---: | :--- | :--- | :--- |
| **`hall_pulse`** | `GPIO5` / **핀 29** | 핀 30 | 보드 B 홀 센서 `PB6` *(3.3 V)* | `edge_count`, `freq_hz` | 모터/센서 불량 vs 보드 B `PB6`/ICU 펌웨어 버그 |
| **`board_a_heartbeat`** | `GPIO6` / **핀 31** | 핀 30 | 보드 A `PA5` LD2 또는 `Dio` 토글 핀 | `edge_count`, `stuck_low`, `stuck_high` | 보드 A MCU 정지(Hang) vs CAN 트랜시버·배선 이상 |
| **`i2c_sda`** | `GPIO12` / **핀 32** | 핀 34 | 보드 A BMP280 `SDA` *(3.3 V)* | `level`, `stuck_low` | `TEMP_SENSOR` 시 I2C 버스 락업(`LOW` 고착) 여부 |
| **`i2c_scl`** | `GPIO13` / **핀 33** | 핀 34 | 보드 A BMP280 `SCL` *(3.3 V)* | `level`, `stuck_low` | `TEMP_SENSOR` 시 I2C 클럭선 고착 여부 |
| **`pwm_activity`** *(선택)* | `GPIO26` / **핀 37** | 핀 39 | 보드 B `PA8` (**분압 필수**) | `edge_count`, `stuck_low`, `stuck_high` | MCU PWM 출력 유무 vs ULN2003/모터 전원 불량 |

*(예비 유휴 핀: `GPIO22`[핀 15], `GPIO23`[핀 16], `GPIO27`[핀 13], `GPIO4`[핀 7] — 점퍼 연결 전 HAT 실크스크린에서 RS485 제어선 미연결 여부를 육안 확인합니다.)*

---

## 3. 시스템 아키텍처 및 안전 경계

```mermaid
flowchart LR
    PINS["보드 A·B 3.3V 테스트 핀<br/>(점퍼선 + 공통 GND)"] -->|"입력 전용 Hi-Z"| HWC["호스트 rpi5-hw-collector (:8090)<br/>GET /snapshot/gpio"]
    HWC -->|"JSON 스칼라 스냅샷"| AGENT["Docker Agent (read_only)<br/>/dev/gpiochip 비마운트"]
    AGENT --> POLICY{"DIAGNOSTIC_PROFILE<br/>및 슬롯 Opt-in 검사"}
    POLICY -->|"product 프로필"| BLOCK["실행 전 차단<br/>(profile_disabled)"]
    POLICY -->|"bench + 선택 슬롯"| ASSESS["assessment.py<br/>CAN + GPIO 교차 판정"]
    ASSESS --> SUM["evidence_summary.py<br/>허용 스칼라만 LLM 전달"]
    AGENT --> UI["웹 대시보드<br/>벤치 GPIO 프로브 카드 (1초 라이브 프리뷰)"]
```

- **컨테이너 격리 유지**: Docker 컨테이너에는 `/dev/gpiochip*` 디바이스를 마운트하지 않으며, 기존 CAN/UART와 동일하게 호스트 수집기(`scripts/run_hw_collector.py`)의 **읽기 전용 `GET` 브리지**만 사용합니다.
- **출력·제어 API 금지**: 호스트 수집기는 `libgpiod`를 **입력 방향(`DIRECTION_INPUT`)·바이어스 없음(`BIAS_DISABLED`, Hi-Z)** 으로만 열어 보드 측 핀과 전기적으로 충돌하지 않도록 합니다.

---

## 4. 백엔드 확장 계약 (구현 시 기준)

### 4-1. 호스트 수집기 (`src/rpi5_agent/hw_collector.py`)

- 엔드포인트: `GET /snapshot/gpio?slots=hall_pulse,board_a_heartbeat&window_ms=1000`
  - `slots` 미지정 또는 빈 값이면 하드웨어를 읽지 않고 빈 스냅샷을 반환합니다(Opt-in 강제).
  - `window_ms` 허용 범위: `100`\~`2000 ms` (기본 `1000 ms`).
- 응답 스키마 요약:

```json
{
  "backend": "gpiod",
  "window_ms": 1000,
  "slots": {
    "hall_pulse": {
      "bcm_pin": 5,
      "physical_pin": 29,
      "level": 1,
      "edge_count": 50,
      "freq_hz": 25.0,
      "stuck_low": false,
      "stuck_high": false
    }
  }
}
```

### 4-2. 도구 계약 · LLM 허용 목록 (`tools/collection.py`, `evidence_summary.py`)

- `BENCH_READ_TOOLS`에 `"gpio.read_signals"`를 추가합니다(`PRODUCT_READ_TOOLS`에는 포함하지 않음).
- `evidence_summary.py`의 `DATA_FIELDS["gpio.read_signals"]`에는 `window_ms`, `hall_pulse_freq_hz`, `hall_pulse_edges`, `board_a_heartbeat_edges`, `i2c_sda_stuck_low`, `i2c_scl_stuck_low` 등 **스칼라 값만** 등록해 임의 핀 로그나 오류가 LLM에 전달되지 않도록 제한합니다.

### 4-3. CAN + GPIO 결정적 교차 판정 (`src/rpi5_agent/assessment.py`)

| CAN 관측 (`aide-ecu-v1`) | 활성 GPIO 슬롯 관측 | 추가 판정 코드 (`Finding`, `error`) | 분리되는 원인 |
| :--- | :--- | :--- | :--- |
| `FAN_FAULT_NO_ROTATION` | `hall_pulse.edge_count > 0` | `GPIO_HALL_PULSE_PRESENT_BOARD_B_MISMATCH` | **보드 B 펌웨어·핀 설정 이상** (물리 펄스는 정상 발생) |
| `FAN_FAULT_NO_ROTATION` | `hall_pulse.edge_count == 0` | `GPIO_HALL_PULSE_ABSENT_CONFIRMED` | **모터·홀 센서·배선·구동부 하드웨어 이상 확정** |
| `A_THERMAL_STATUS_MISSING` | `board_a_heartbeat.edge_count > 0` | `GPIO_BOARD_A_ALIVE_CAN_PATH_FAULT` | **보드 A MCU 정상, CAN 트랜시버·배선 이상** |
| `A_THERMAL_STATUS_MISSING` | `board_a_heartbeat.edge_count == 0` | `GPIO_BOARD_A_MCU_STALLED` | **보드 A MCU 정지(Hang) 또는 전원 이상** |
| `BOARD_A_FAULT_TEMP_SENSOR` | `i2c_sda.stuck_low` 또는 `i2c_scl.stuck_low` | `GPIO_I2C_BUS_STUCK_LOW` | **BMP280 I2C 버스 `LOW` 락업 확정** |

---

## 5. 대시보드 UX 흐름 및 단계별 구현 로드맵

### 5-1. 사용자 진단 흐름 (`DIAGNOSTIC_PROFILE=bench`)

1. **1차 진단 (CAN 단독)**: 사용자가 점퍼 없이 진단을 실행해 `FAN_FAULT_NO_ROTATION` 등을 확인합니다.
2. **배선 가이드 제시**: 대시보드의 접이식 **"벤치 GPIO 프로브"** 카드가 필요한 슬롯의 물리 핀·`GND` 연결 안내를 표시합니다 (예: `핀 29(GPIO5) ↔ 보드 B PB6`, `핀 30 ↔ GND`).
3. **라이브 배선 확인**: 사용자가 점퍼선을 꽂고 해당 슬롯 체크박스를 켜면 1초 간격으로 `HIGH/LOW` 및 `Hz`가 표시되어 접촉 불량이나 오결선을 즉시 확인할 수 있습니다.
4. **2차 교차 진단 (`POST /diagnose`)**: 선택된 슬롯만 함께 수집해 위 표의 교차 판정 결과를 표시합니다.

### 5-2. 단계별 구현 순서

1. **1단계 (백엔드 스켈레톤)**: `hw_collector.py` `GET /snapshot/gpio` (`gpiod` 입력 전용 + PC/CI용 목), `BENCH_READ_TOOLS` 확장, `assessment.py` 교차 판정 5종 및 단위 테스트 작성.
2. **2단계 (대시보드 UI)**: `bench` 프로필일 때만 노출되는 프로브 슬롯 체크박스·배선 안내·라이브 프리뷰 폴링 추가.
3. **3단계 (실기기 검증)**: `pi32`에서 `PA5`(LD2 500 ms 토글)와 `PB6` 점퍼선 2가닥으로 실물 교차 판정 E2E 검증.

---

## 6. 전기적 안전 수칙 (필수 확인)

- **전압 한계 (`3.3 V` 전용)**: RPi 5 GPIO는 `5 V` 비내성이므로 `3.3 V` 디지털 신호만 직결합니다. 보드 B `PA8`(5 V 풀업 PWM)을 관측하려면 반드시 저항 분압(`5 V → 3.3 V`) 후 `pwm_activity`(`GPIO26`, 핀 37)에 연결하고, 대시보드에서도 분압 확인 체크를 거칩니다.
- **절대 직결 금지 대상**: CAN 버스 차동선(`CAN_H`/`CAN_L`), 모터 구동 전원, `ULN2003` 출력, `5 V` 라인은 RPi GPIO 핀에 직접 연결하지 않습니다.
- **공통 `GND` 우선 연결**: 신호선을 연결하기 전에 보드 A·B와 RPi 5(`핀 30`/`34`/`39`)의 `GND`를 먼저 연결합니다.
- **HAT 간섭 확인**: 점퍼 삽입 전 `Seengreat RS485 Dual CAN I HAT` 상단 헤더에서 해당 핀이 RS485 DE/RE 등에 물리적으로 연결되어 있지 않은지 확인합니다.
