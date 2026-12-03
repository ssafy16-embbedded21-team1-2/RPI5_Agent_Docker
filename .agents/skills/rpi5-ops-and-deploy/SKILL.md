---
name: rpi5-ops-and-deploy
description: >-
  Use when deploying RPI5_Agent_Docker on Raspberry Pi 5, checking systemd services
  (rpi5-can0, rpi5-hw-collector, rpi5-agent-llama), inspecting SocketCAN can0 state,
  switching runtime specifications in .env, or running smoke tests on RPi 5.
---

# RPi 5 Operations and Deployment Runbook

Raspberry Pi 5 호스트에서 `RPI5_Agent_Docker`와 호스트 수집·추론 서비스를 점검하거나 배포할 때 따르는 절차입니다. (호스트 접속 정보·비밀번호·API 키는 각자 로컬 환경에서 관리하며 파일에 기록하지 않습니다.)

## Windows 호스트 비대화형 SSH 접속 (RPi 5)

Windows 개발 PC에서 RPi 5에 SSH 접속·배포할 때 `pi` 계정 비밀번호가 필요하면 대화형 프롬프트에서 대기하지 말고 형제 저장소의 `../ssafy_embedded_pjt_setup/utils/askpass_rpi.bat`을 `SSH_ASKPASS`로 사용합니다.

```powershell
$target = (tailscale status | Select-String -Pattern "\b<RPi_HOSTNAME>\b" | ForEach-Object { ($_ -split "\s+")[0] } | Select-Object -First 1)
$env:SSH_ASKPASS = (Resolve-Path ..\ssafy_embedded_pjt_setup\utils\askpass_rpi.bat).Path
$env:SSH_ASKPASS_REQUIRE = "force"
$env:DISPLAY = "1"
ssh -o StrictHostKeyChecking=no -o ConnectTimeout=8 "pi@$target" "hostname"
```

* PowerShell에서 여러 줄 bash 스크립트를 `ssh ... "bash -s"`로 파이프할 때는 CRLF를 LF로 변환(`-replace "`r`n", "`n"`)하고, 첫 줄 UTF-8 BOM 흡수를 위해 선두 빈 줄을 한 줄 두는 것을 권장합니다.
* `askpass_rpi.bat`의 비밀번호 값이나 실제 Tailscale IP, 개인 PC 절대 경로는 로그·문서·Jira·커밋에 출력하거나 기록하지 않습니다.

## Steps

1. **`systemd` 상시 서비스 및 Docker 컨테이너 확인**
   ```bash
   systemctl is-enabled rpi5-can0.service rpi5-hw-collector.service rpi5-agent-llama.service docker.service
   systemctl status rpi5-can0.service rpi5-hw-collector.service rpi5-agent-llama.service --no-pager
   docker compose ps
   ```
   * 새 RPi 5에 `systemd` 유닛을 설치/갱신할 때는 `deploy/systemd/install_pi32_systemd.sh`를 검토한 뒤 실행합니다.

2. **SocketCAN `can0` 상태 점검**
   ```bash
   ip -details -statistics link show can0
   candump -e -ta can0
   ```
   * 정상 기준: `UP`, `ERROR-ACTIVE`, `bitrate 500000`, `bus-error 0`.

3. **`.env` 모드 전환 및 컨테이너 재기동**
   * 가상 검증 모드: `EVIDENCE_PROVIDER=fixture`
   * Phase 1 (`hw_test` `0x100`): `EVIDENCE_PROVIDER=http_collector`, `LIVE_SPECIFICATION=hw_test_f103`
   * Phase 2 (`0x100`/`0x300`/`0x340`): `EVIDENCE_PROVIDER=http_collector`, `LIVE_SPECIFICATION=aide_ecu`
   ```bash
   docker compose config --quiet
   docker compose up -d --build --force-recreate
   ```

4. **헬스체크 및 스모크 테스트**
   ```bash
   curl -sS http://127.0.0.1:8000/health
   curl -sS http://127.0.0.1:8000/capabilities
   uv run python scripts/smoke_test.py
   ```
   * `scripts/smoke_test.py`는 `httpx`에 의존하므로 시스템 `python3`에 패키지가 없으면 `uv run python scripts/smoke_test.py`로 실행합니다.
   * `/health`의 `200 OK`는 API 프로세스 생존 여부만 의미하며 모델·CAN 연결 성공을 보장하지 않습니다. 실물 CAN 상태는 `/capabilities`와 `POST /diagnose` 결과의 `findings`로 확인합니다.

## HAT 일시 교체 (Sense HAT ↔ CAN HAT 모드 전환)

실습 등으로 CAN HAT를 잠시 분리하고 Sense HAT을 장착할 때는 `deploy/systemd/rpi5_hat_mode.py` (`/usr/local/bin/rpi5-hat-mode`)를 사용해 핀/IRQ 충돌(`GPIO24`/`GPIO25`, SPI0/SPI1 `mcp2515`)과 상주 서비스(`llama-server`, `hw-collector`, `can0`, Agent 컨테이너)를 안전하게 일괄 전환·복구합니다.

```bash
# 현재 부팅 오버레이·서비스·컨테이너·스냅샷 상태 확인
rpi5-hat-mode status

# Sense HAT 모드로 전환 (/etc/rpi5-hat-mode/config.txt.project 백업 후 config.txt 전환 + 서비스/컨테이너 중지)
sudo rpi5-hat-mode sensehat
# -> 반드시 sudo poweroff 후 전원선을 분리한 상태에서 CAN HAT 제거 및 Sense HAT 장착

# 프로젝트(CAN HAT) 환경으로 복구 (원본 config.txt.project 바이트 동일 복원 + 서비스/컨테이너 재기동)
sudo rpi5-hat-mode project
# -> 전원 차단 상태에서 CAN HAT 재장착 후 전원 인가 (또는 이미 장착된 경우 sudo reboot)
```
