#!/usr/bin/env python3
"""Switch Raspberry Pi 5 between CAN HAT (project) and Sense HAT runtime modes safely."""

from __future__ import annotations

import argparse
import glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("/boot/firmware/config.txt")
DEFAULT_BACKUP_DIR = Path("/etc/rpi5-hat-mode")
DEFAULT_REPO_DIR = Path("/home/pi/RPI5_Agent_Docker")

PROJECT_SERVICES: tuple[str, ...] = (
    "rpi5-can0.service",
    "rpi5-hw-collector.service",
    "rpi5-agent-llama.service",
)
STOP_SERVICES: tuple[str, ...] = (
    "rpi5-hw-collector.service",
    "rpi5-can0.service",
    "rpi5-agent-llama.service",
)

SENSEHAT_DISABLED_PREFIX = "# disabled-by-rpi5-hat-mode(sensehat): "
PROJECT_DISABLED_PREFIX = "# disabled-by-rpi5-hat-mode(project): "

_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_COMMENTED_I2C_RE = re.compile(r"^\s*#\s*dtparam=i2c_arm=on(?:\s*(?:#.*)?)?$", re.IGNORECASE)
_COMMENTED_SENSE_RE = re.compile(
    r"^\s*#\s*(?:disabled-by-rpi5-hat-mode\(project\):\s*)?dtoverlay=rpi-sense(?:-v2)?\b",
    re.IGNORECASE,
)

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
WhichFn = Callable[[str], str | None]


@dataclass(frozen=True)
class Paths:
    config_path: Path
    backup_dir: Path
    repo_dir: Path

    @property
    def project_backup(self) -> Path:
        return self.backup_dir / "config.txt.project"

    @property
    def initial_backup(self) -> Path:
        return self.backup_dir / "config.txt.initial"

    @property
    def mode_file(self) -> Path:
        return self.backup_dir / "mode"


def default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, text=True, capture_output=True)


def parse_active_directive(line: str) -> str:
    """Return lowercase active config.txt directive with comments stripped."""
    stripped = line.split("#", 1)[0].strip()
    if not stripped or _SECTION_RE.match(line):
        return ""
    return stripped.lower()


def _is_can_or_spi_directive(directive: str) -> bool:
    return (
        directive == "dtparam=spi=on"
        or directive.startswith("dtparam=spi=on,")
        or directive.startswith("dtoverlay=spi1-3cs")
        or directive.startswith("dtoverlay=mcp2515")
    )


def detect_config_mode(text: str) -> str:
    """Classify config.txt as 'sensehat', 'project', 'conflict', or 'custom'."""
    directives = [parse_active_directive(line) for line in text.splitlines()]
    directives = [item for item in directives if item]
    has_sense = any(item.startswith("dtoverlay=rpi-sense") for item in directives)
    has_can = any(item.startswith("dtoverlay=mcp2515") for item in directives)
    has_spi1 = any(item.startswith("dtoverlay=spi1-3cs") for item in directives)
    if has_sense and (has_can or has_spi1):
        return "conflict"
    if has_sense:
        return "sensehat"
    if has_can:
        return "project"
    return "custom"


def transform_to_sensehat(text: str) -> str:
    """Return config.txt content configured safely for Sense HAT."""
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_newline = text.endswith(("\n", "\r\n"))
    lines = text.splitlines()

    has_active_i2c = False
    commented_i2c_idx: int | None = None
    has_active_sense = False
    commented_sense_idx: int | None = None
    first_section_idx: int | None = None
    last_all_idx: int | None = None

    for idx, line in enumerate(lines):
        section_match = _SECTION_RE.match(line)
        if section_match:
            if first_section_idx is None:
                first_section_idx = idx
            if section_match.group(1).strip().lower() == "all":
                last_all_idx = idx
            continue

        directive = parse_active_directive(line)
        if directive == "dtparam=i2c_arm=on" or directive.startswith("dtparam=i2c_arm=on,"):
            has_active_i2c = True
        elif not has_active_i2c and commented_i2c_idx is None and _COMMENTED_I2C_RE.match(line):
            commented_i2c_idx = idx

        if directive.startswith("dtoverlay=rpi-sense"):
            has_active_sense = True
        elif (
            not has_active_sense and commented_sense_idx is None and _COMMENTED_SENSE_RE.match(line)
        ):
            commented_sense_idx = idx

    updated: list[str] = []
    for idx, line in enumerate(lines):
        directive = parse_active_directive(line)
        if _is_can_or_spi_directive(directive):
            updated.append(f"{SENSEHAT_DISABLED_PREFIX}{line.strip()}")
            continue
        if not has_active_i2c and idx == commented_i2c_idx:
            updated.append("dtparam=i2c_arm=on")
            has_active_i2c = True
            continue
        if not has_active_sense and idx == commented_sense_idx:
            updated.append("dtoverlay=rpi-sense")
            has_active_sense = True
            continue
        updated.append(line)

    if not has_active_i2c:
        insert_idx = first_section_idx if first_section_idx is not None else 0
        updated.insert(insert_idx, "dtparam=i2c_arm=on")
        if last_all_idx is not None and insert_idx <= last_all_idx:
            last_all_idx += 1

    if not has_active_sense:
        if last_all_idx is not None:
            updated.insert(last_all_idx + 1, "dtoverlay=rpi-sense")
        else:
            if updated and updated[-1] != "":
                updated.append("")
            updated.extend(["[all]", "dtoverlay=rpi-sense"])

    result = newline.join(updated)
    if trailing_newline and not result.endswith(newline):
        result += newline
    return result


def transform_to_project_fallback(text: str) -> str:
    """Best-effort restore when no config.txt.project snapshot exists."""
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_newline = text.endswith(("\n", "\r\n"))
    updated: list[str] = []
    for line in text.splitlines():
        if line.startswith(SENSEHAT_DISABLED_PREFIX):
            updated.append(line[len(SENSEHAT_DISABLED_PREFIX) :])
            continue
        directive = parse_active_directive(line)
        if directive.startswith("dtoverlay=rpi-sense"):
            updated.append(f"{PROJECT_DISABLED_PREFIX}{line.strip()}")
            continue
        updated.append(line)
    result = newline.join(updated)
    if trailing_newline and not result.endswith(newline):
        result += newline
    return result


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _require_root() -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise PermissionError("Root privileges required. Run with sudo (e.g. sudo rpi5-hat-mode).")


def _unit_exists(runner: CommandRunner, unit: str) -> bool:
    res = runner(["systemctl", "show", "-p", "LoadState", "--value", unit])
    if res.returncode != 0:
        return False
    return res.stdout.strip() not in ("", "not-found")


def _manage_units(
    runner: CommandRunner, action: str, units: Sequence[str], *, dry_run: bool
) -> None:
    existing = [unit for unit in units if _unit_exists(runner, unit)]
    if not existing:
        print(f"[systemd] No matching units found for '{action}'; skipping.")
        return
    cmd = ["systemctl", action, "--now", *existing]
    if dry_run:
        print(f"[dry-run] {' '.join(cmd)}")
        return
    res = runner(cmd)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {detail}")
    print(f"[systemd] {' '.join(cmd)} -> ok")


def _compose_cmd(repo_dir: Path, action_args: Sequence[str]) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-directory",
        str(repo_dir),
        "-f",
        str(repo_dir / "compose.yaml"),
        *action_args,
    ]


def _manage_docker(
    runner: CommandRunner,
    which: WhichFn,
    repo_dir: Path,
    action_args: Sequence[str],
    *,
    dry_run: bool,
    allow_inactive_daemon: bool = False,
) -> None:
    compose_file = repo_dir / "compose.yaml"
    if not compose_file.is_file() or which("docker") is None:
        print("[docker] docker or compose.yaml unavailable; skipping.")
        return
    cmd = _compose_cmd(repo_dir, action_args)
    if dry_run:
        print(f"[dry-run] {' '.join(cmd)}")
        return
    if allow_inactive_daemon and runner(["docker", "info"]).returncode != 0:
        print("[docker] daemon is not running; skipping compose stop.")
        return
    res = runner(cmd)
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {detail}")
    print(f"[docker] {' '.join(cmd)} -> ok")


def switch_to_sensehat(
    paths: Paths,
    runner: CommandRunner,
    *,
    which: WhichFn = shutil.which,
    dry_run: bool = False,
) -> int:
    if not dry_run:
        _require_root()
    current_text = paths.config_path.read_text(encoding="utf-8")
    current_mode = detect_config_mode(current_text)

    should_save_initial = not paths.initial_backup.exists()
    should_save_project = (not paths.project_backup.exists()) or (current_mode == "project")
    new_text = transform_to_sensehat(current_text)

    if dry_run:
        print(f"[dry-run] Current config.txt mode: {current_mode}")
        print(f"[dry-run] Save initial backup: {should_save_initial} ({paths.initial_backup})")
        print(f"[dry-run] Save project backup: {should_save_project} ({paths.project_backup})")
        print(f"[dry-run] Update {paths.config_path} -> mode=sensehat")
    else:
        if should_save_initial:
            _atomic_write_text(paths.initial_backup, current_text)
        if should_save_project:
            _atomic_write_text(paths.project_backup, current_text)
        _atomic_write_text(paths.config_path, new_text)
        _atomic_write_text(paths.mode_file, "sensehat\n")
        print(f"[config] Backup saved: {paths.project_backup}")
        print(f"[config] Updated {paths.config_path} -> sensehat mode")

    _manage_units(runner, "disable", STOP_SERVICES, dry_run=dry_run)
    _manage_docker(
        runner,
        which,
        paths.repo_dir,
        ["stop"],
        dry_run=dry_run,
        allow_inactive_daemon=True,
    )

    print("")
    print("=== Sense HAT 전환 준비 완료 ===")
    print("1. 안전을 위해 전원을 끈 상태에서 HAT를 교체하세요:")
    print("   sudo poweroff   -> 전원선 분리 -> CAN HAT 분리 -> Sense HAT 장착 -> 전원 연결")
    print("2. 재부팅 후 확인: rpi5-hat-mode status")
    print("3. 추후 프로젝트(CAN HAT) 환경 복구: sudo rpi5-hat-mode project")
    return 0


def switch_to_project(
    paths: Paths,
    runner: CommandRunner,
    *,
    which: WhichFn = shutil.which,
    dry_run: bool = False,
) -> int:
    if not dry_run:
        _require_root()
    if paths.project_backup.is_file():
        target_text = paths.project_backup.read_text(encoding="utf-8")
        source_desc = f"snapshot ({paths.project_backup})"
    else:
        current_text = paths.config_path.read_text(encoding="utf-8")
        target_text = transform_to_project_fallback(current_text)
        source_desc = "marker-restore fallback"

    if dry_run:
        print(f"[dry-run] Restore {paths.config_path} from {source_desc}")
    else:
        _atomic_write_text(paths.config_path, target_text)
        restored = paths.config_path.read_text(encoding="utf-8")
        if sha256_text(restored) != sha256_text(target_text):
            raise RuntimeError("Restored config.txt checksum verification failed.")
        _atomic_write_text(paths.mode_file, "project\n")
        print(f"[config] Restored {paths.config_path} from {source_desc}")

    _manage_units(runner, "enable", PROJECT_SERVICES, dry_run=dry_run)
    _manage_docker(runner, which, paths.repo_dir, ["up", "-d"], dry_run=dry_run)

    print("")
    print("=== 프로젝트(CAN HAT) 환경 복구 완료 ===")
    print("1. CAN HAT를 다시 장착할 경우 반드시 전원을 끄고 작업하세요:")
    print("   sudo poweroff   -> 전원선 분리 -> Sense HAT 분리 -> CAN HAT 장착 -> 전원 연결")
    print("2. 이미 CAN HAT가 장착된 상태라면 sudo reboot 로 부팅 오버레이를 적용하세요.")
    print("3. 부팅 후 확인: rpi5-hat-mode status && curl -sS http://127.0.0.1:8000/health")
    return 0


def _read_sys_names(pattern: str) -> list[str]:
    names: list[str] = []
    for path_str in sorted(glob.glob(pattern)):
        try:
            names.append(f"{Path(path_str).parent.name}={Path(path_str).read_text().strip()}")
        except OSError:
            continue
    return names


def print_status(
    paths: Paths,
    runner: CommandRunner,
    *,
    which: WhichFn = shutil.which,
) -> int:
    config_text = paths.config_path.read_text(encoding="utf-8")
    boot_mode = detect_config_mode(config_text)
    recorded_mode = (
        paths.mode_file.read_text(encoding="utf-8").strip()
        if paths.mode_file.is_file()
        else "(none)"
    )

    fb_names = _read_sys_names("/sys/class/graphics/fb*/name")
    input_names = _read_sys_names("/sys/class/input/event*/device/name")
    sense_fb_loaded = any("rpi-sense" in item.lower() for item in fb_names)
    sense_js_loaded = any("sense hat" in item.lower() for item in input_names)
    can_ifaces = [
        Path(p).name for p in sorted(glob.glob("/sys/class/net/can*")) if Path(p).is_dir()
    ]
    i2c_devs = sorted(glob.glob("/dev/i2c-*"))

    print(f"Configured boot mode ({paths.config_path}): {boot_mode}")
    print(f"Recorded switch mode ({paths.mode_file}): {recorded_mode}")
    print(f"Current config.txt SHA-256: {sha256_text(config_text)}")
    if paths.project_backup.is_file():
        proj_sha = sha256_text(paths.project_backup.read_text(encoding="utf-8"))
        matches = "MATCH" if proj_sha == sha256_text(config_text) else "DIFFERS"
        print(f"Project snapshot ({paths.project_backup}): {proj_sha} [{matches}]")
    else:
        print(f"Project snapshot ({paths.project_backup}): (not saved yet)")

    print("")
    print(f"Kernel I2C devices : {', '.join(i2c_devs) if i2c_devs else 'none'}")
    print(f"Kernel CAN netdevs : {', '.join(can_ifaces) if can_ifaces else 'none'}")
    print(
        f"Sense HAT FB loaded: {sense_fb_loaded} ({', '.join(fb_names) if fb_names else 'no fb'})"
    )
    print(f"Sense HAT Joystick : {sense_js_loaded}")

    if boot_mode == "sensehat" and not (sense_fb_loaded or sense_js_loaded):
        print(
            "Boot note          : config.txt is Sense HAT mode; "
            "poweroff/swap HAT or reboot to activate."
        )
    elif boot_mode == "project" and (sense_fb_loaded or sense_js_loaded):
        print(
            "Boot note          : config.txt is project mode, "
            "but Sense HAT kernel devices remain active until reboot."
        )

    print("")
    print("Systemd units:")
    for unit in PROJECT_SERVICES:
        enabled = runner(["systemctl", "is-enabled", unit]).stdout.strip() or "unknown"
        active = runner(["systemctl", "is-active", unit]).stdout.strip() or "unknown"
        print(f"  - {unit}: enabled={enabled}, active={active}")

    if which("docker") is not None:
        inspect_res = runner(
            [
                "docker",
                "inspect",
                "rpi5-agent-agent-1",
                "--format",
                "{{.State.Status}} (restart={{.HostConfig.RestartPolicy.Name}})",
            ]
        )
        container_state = (
            inspect_res.stdout.strip() if inspect_res.returncode == 0 else "not-created"
        )
        print(f"Docker container   : rpi5-agent-agent-1 -> {container_state}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rpi5-hat-mode",
        description="Safely switch RPi 5 between CAN HAT (project) and Sense HAT modes.",
    )
    parser.add_argument(
        "action",
        choices=("sensehat", "project", "status"),
        help="Target mode or status inspection.",
    )
    parser.add_argument(
        "--config-path",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Boot config.txt path (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_DIR,
        help=f"Snapshot directory (default: {DEFAULT_BACKUP_DIR})",
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=DEFAULT_REPO_DIR,
        help=f"RPI5_Agent_Docker repository path (default: {DEFAULT_REPO_DIR})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned changes without writing files or changing services.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner = default_runner,
    which: WhichFn = shutil.which,
) -> int:
    args = build_parser().parse_args(argv)
    paths = Paths(
        config_path=args.config_path,
        backup_dir=args.backup_dir,
        repo_dir=args.repo_dir,
    )
    try:
        if args.action == "status":
            return print_status(paths, runner, which=which)
        if args.action == "sensehat":
            return switch_to_sensehat(paths, runner, which=which, dry_run=args.dry_run)
        return switch_to_project(paths, runner, which=which, dry_run=args.dry_run)
    except (PermissionError, RuntimeError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
