import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = ROOT / "deploy" / "systemd" / "rpi5_hat_mode.py"


def load_module():
    spec = importlib.util.spec_from_file_location("rpi5_hat_mode", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SAMPLE_PROJECT_CONFIG = """# For more options and information see
dtparam=i2c_arm=on
#dtparam=i2s=on
dtparam=spi=on
dtparam=audio=on

[pi5]
dtoverlay=nospi10

[all]
# dtoverlay=rpi-sense                 # CAN 진단 중 임시 비활성화
# dtoverlay=dwc2,dr_mode=peripheral # USB Gadget 사용 중이면 다시 활성화
dtparam=uart0=on

# SEENGREAT RS485 Dual CAN I: factory DIP configuration
dtoverlay=spi1-3cs
dtoverlay=mcp2515,spi0-1,oscillator=16000000,interrupt=25
dtoverlay=mcp2515,spi1-1,oscillator=16000000,interrupt=24
"""


def test_transform_to_sensehat_disables_can_and_spi_and_enables_rpi_sense():
    mod = load_module()
    converted = mod.transform_to_sensehat(SAMPLE_PROJECT_CONFIG)
    assert mod.detect_config_mode(SAMPLE_PROJECT_CONFIG) == "project"
    assert mod.detect_config_mode(converted) == "sensehat"

    active = [mod.parse_active_directive(line) for line in converted.splitlines()]
    active = [item for item in active if item]
    assert "dtparam=i2c_arm=on" in active
    assert "dtoverlay=rpi-sense" in active
    assert "dtparam=uart0=on" in active
    assert "dtoverlay=nospi10" in active
    assert "dtparam=spi=on" not in active
    assert not any(item.startswith("dtoverlay=spi1-3cs") for item in active)
    assert not any(item.startswith("dtoverlay=mcp2515") for item in active)

    # Idempotent on repeated transform
    assert mod.transform_to_sensehat(converted) == converted


def test_transform_to_sensehat_inserts_missing_directives_under_all():
    mod = load_module()
    minimal = "[pi5]\ndtoverlay=nospi10\n[all]\ndtparam=uart0=on\ndtoverlay=mcp2515,spi0-1\n"
    converted = mod.transform_to_sensehat(minimal)
    assert mod.detect_config_mode(converted) == "sensehat"
    lines = converted.splitlines()
    assert lines[0] == "dtparam=i2c_arm=on"
    all_idx = lines.index("[all]")
    assert lines[all_idx + 1] == "dtoverlay=rpi-sense"


def test_detect_config_mode_identifies_conflict_and_custom():
    mod = load_module()
    conflict = (
        "[all]\ndtoverlay=rpi-sense\ndtoverlay=mcp2515,spi0-1,oscillator=16000000,interrupt=25\n"
    )
    assert mod.detect_config_mode(conflict) == "conflict"
    assert mod.detect_config_mode("[all]\ndtparam=i2c_arm=on\n") == "custom"


def test_roundtrip_sensehat_and_project_restore_is_byte_exact(tmp_path: Path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0, raising=False)

    config_path = tmp_path / "config.txt"
    backup_dir = tmp_path / "backup"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    config_path.write_text(SAMPLE_PROJECT_CONFIG, encoding="utf-8")

    commands: list[list[str]] = []

    def fake_runner(cmd):
        commands.append(list(cmd))
        if cmd[:3] == ["systemctl", "show", "-p"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="loaded\n", stderr="")
        if cmd[:2] == ["systemctl", "is-enabled"]:
            mode = (
                (backup_dir / "mode").read_text().strip() if (backup_dir / "mode").exists() else ""
            )
            val = "disabled" if mode == "sensehat" else "enabled"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{val}\n", stderr="")
        if cmd[:2] == ["systemctl", "is-active"]:
            mode = (
                (backup_dir / "mode").read_text().strip() if (backup_dir / "mode").exists() else ""
            )
            val = "inactive" if mode == "sensehat" else "active"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{val}\n", stderr="")
        return subprocess.CompletedProcess(
            cmd, 0, stdout="running (restart=unless-stopped)\n", stderr=""
        )

    common_args = [
        "--config-path",
        str(config_path),
        "--backup-dir",
        str(backup_dir),
        "--repo-dir",
        str(repo_dir),
    ]

    assert (
        mod.main(["sensehat", *common_args], runner=fake_runner, which=lambda _: "/usr/bin/docker")
        == 0
    )
    assert (backup_dir / "config.txt.project").read_text(encoding="utf-8") == SAMPLE_PROJECT_CONFIG
    assert (backup_dir / "config.txt.initial").read_text(encoding="utf-8") == SAMPLE_PROJECT_CONFIG
    sensehat_text = config_path.read_text(encoding="utf-8")
    assert mod.detect_config_mode(sensehat_text) == "sensehat"
    assert [
        "systemctl",
        "disable",
        "--now",
        "rpi5-hw-collector.service",
        "rpi5-can0.service",
        "rpi5-agent-llama.service",
    ] in commands
    assert [
        "docker",
        "compose",
        "--project-directory",
        str(repo_dir),
        "-f",
        str(repo_dir / "compose.yaml"),
        "stop",
    ] in commands

    # Repeated sensehat switch must not overwrite the saved project snapshot.
    assert (
        mod.main(["sensehat", *common_args], runner=fake_runner, which=lambda _: "/usr/bin/docker")
        == 0
    )
    assert (backup_dir / "config.txt.project").read_text(encoding="utf-8") == SAMPLE_PROJECT_CONFIG

    assert (
        mod.main(["status", *common_args], runner=fake_runner, which=lambda _: "/usr/bin/docker")
        == 0
    )

    commands.clear()
    assert (
        mod.main(["project", *common_args], runner=fake_runner, which=lambda _: "/usr/bin/docker")
        == 0
    )
    assert config_path.read_text(encoding="utf-8") == SAMPLE_PROJECT_CONFIG
    assert (backup_dir / "mode").read_text(encoding="utf-8").strip() == "project"
    assert [
        "systemctl",
        "enable",
        "--now",
        "rpi5-can0.service",
        "rpi5-hw-collector.service",
        "rpi5-agent-llama.service",
    ] in commands
    assert [
        "docker",
        "compose",
        "--project-directory",
        str(repo_dir),
        "-f",
        str(repo_dir / "compose.yaml"),
        "up",
        "-d",
    ] in commands
