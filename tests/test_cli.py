from pathlib import Path

import pytest

from osx_proxmox_next import cli as cli_module
from osx_proxmox_next import cli_common
from osx_proxmox_next.cli import run_cli
from osx_proxmox_next.planner import POST_INSTALL_BOOT_ORDER


@pytest.fixture(autouse=True)
def _stub_restrictevents(monkeypatch, tmp_path):
    """Keep the best-effort RestrictEvents fetch off the network in tests."""
    ensured: list[Path] = []
    downloaded: list[bool] = []

    monkeypatch.setattr(
        cli_common, "ensure_restrictevents",
        lambda dest_dir: ensured.append(dest_dir) or None,
    )

    def fake_download(dest_dir, on_progress=None, force=False):
        downloaded.append(force)
        return tmp_path / "RestrictEvents-1.1.6-RELEASE.zip"

    monkeypatch.setattr(cli_module, "download_restrictevents", fake_download)
    return {"ensured": ensured, "downloaded": downloaded}


def test_cli_parser_has_expected_commands() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "preflight" in cmds
    assert "plan" in cmds
    assert "apply" in cmds
    assert "bundle" in cmds
    assert "download" in cmds


def test_cli_version(capsys):
    """--version flag prints version and exits."""
    import pytest
    from osx_proxmox_next import __version__
    with pytest.raises(SystemExit) as exc_info:
        run_cli(["--version"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out


def test_cli_plan_json(monkeypatch, capsys):
    """--json flag outputs plan as JSON array."""
    import json as json_mod
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    rc = run_cli(_plan_args() + ["--json"])
    assert rc == 0
    captured = capsys.readouterr()
    data = json_mod.loads(captured.out)
    assert isinstance(data, list)
    assert len(data) > 0
    assert "title" in data[0]
    assert "command" in data[0]
    assert "risk" in data[0]
    assert "step" in data[0]
    # JSON mode should NOT print CPU info
    assert "CPU:" not in captured.out


def test_cli_plan_prints_cpu_info(monkeypatch, capsys):
    """Non-JSON plan prints CPU info line."""
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    rc = run_cli(_plan_args())
    assert rc == 0
    captured = capsys.readouterr()
    assert "CPU:" in captured.out


def test_cli_plan_cpu_override_display(monkeypatch, capsys):
    """CPU model override is shown in plan output."""
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    rc = run_cli(_plan_args() + ["--cpu-model", "Skylake-Server-IBRS"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "override" in captured.out


def test_cli_plan_net_model_e1000(monkeypatch, capsys):
    """--net-model e1000-82545em flows into qm create command."""
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    rc = run_cli(_plan_args() + ["--net-model", "e1000-82545em"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "e1000-82545em" in captured.out


@pytest.mark.parametrize("cpu_kwargs", [
    dict(vendor="Intel", model_name="Intel(R) Core(TM) i7-10700K", family=6, model=165,
         needs_emulated_cpu=False, needs_penryn=False, is_xeon=False),
    dict(vendor="Intel", model_name="Intel(R) Xeon(R) CPU E5-2690 v3", family=6, model=63,
         needs_emulated_cpu=False, needs_penryn=False, is_xeon=True),
    dict(vendor="Intel", model_name="Intel(R) Core(TM) i7-4770K", family=6, model=60,
         needs_emulated_cpu=False, needs_penryn=True, is_xeon=False),
], ids=["modern-intel", "xeon", "pre-skylake"])
def test_cli_plan_net_model_defaults_to_vmxnet3_on_every_cpu(monkeypatch, capsys, cpu_kwargs):
    """Omitting --net-model gives vmxnet3, Xeon and pre-Skylake included (issue #214).

    e1000-82545em never sends a frame in a Sequoia recovery, so it must not be
    picked for any host."""
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.defaults import CpuInfo
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    cpu = CpuInfo(**cpu_kwargs)
    monkeypatch.setattr(cli_module, "detect_cpu_info", lambda: cpu)
    rc = run_cli(_plan_args())
    assert rc == 0
    captured = capsys.readouterr()
    assert "vmxnet3" in captured.out
    assert "e1000" not in captured.out


def test_cli_plan_hedt_xeon_cpu_display(monkeypatch, capsys):
    """Multi-socket-capable Xeon hosts show the pinned profile in plan output."""
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.defaults import CpuInfo
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    scalable_cpu = CpuInfo(
        vendor="Intel", model_name="Intel(R) Xeon(R) Gold 6248 @ 2.50GHz",
        family=6, model=85, needs_emulated_cpu=False, is_xeon=True,
        xeon_hedt_model="Skylake-Client-noTSX-IBRS",
    )
    monkeypatch.setattr(cli_module, "detect_cpu_info", lambda: scalable_cpu)
    rc = run_cli(_plan_args())
    assert rc == 0
    captured = capsys.readouterr()
    assert "Skylake-Client-noTSX-IBRS (multi-socket Xeon profile)" in captured.out
    assert "native host passthrough" not in captured.out


def test_cli_preflight(monkeypatch):
    from osx_proxmox_next.preflight import PreflightCheck
    monkeypatch.setattr(
        cli_module, "run_preflight",
        lambda: [PreflightCheck("qm available", True, "/usr/sbin/qm")],
    )
    rc = run_cli(["preflight"])
    assert rc == 0


def test_cli_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_module, "export_log_bundle", lambda: tmp_path / "bundle.tar.gz")
    rc = run_cli(["bundle"])
    assert rc == 0


def test_cli_preflight_reruns_after_install(monkeypatch):
    from osx_proxmox_next.preflight import PreflightCheck
    calls = []

    def fake_run_preflight():
        calls.append(1)
        return [PreflightCheck("dmg2img", len(calls) > 1, "/usr/bin/dmg2img")]

    monkeypatch.setattr(cli_module, "run_preflight", fake_run_preflight)
    monkeypatch.setattr(cli_module, "has_missing_build_deps", lambda checks: len(calls) == 1)
    monkeypatch.setattr(cli_module, "install_missing_packages", lambda on_output=None: (True, ["dmg2img"]))
    rc = run_cli(["preflight"])
    assert rc == 0
    assert len(calls) == 2


def test_cli_guide():
    rc = run_cli(["guide", "boot issue"])
    assert rc == 0


def _plan_args():
    return [
        "plan",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
    ]


def test_cli_plan(monkeypatch, tmp_path):
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    rc = run_cli(_plan_args())
    assert rc == 0


def test_cli_plan_script_out(monkeypatch, tmp_path):
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, ""), AssetCheck("Rec", Path("/tmp/rec.iso"), True, "")],
    )
    out_file = tmp_path / "script.sh"
    rc = run_cli(_plan_args() + ["--script-out", str(out_file)])
    assert rc == 0
    assert out_file.exists()
    assert "#!/usr/bin/env bash" in out_file.read_text()


def test_cli_apply_validation_fail():
    rc = run_cli([
        "apply",
        "--vmid", "5",
        "--name", "x",
        "--macos", "unknown",
        "--cores", "1",
        "--memory", "100",
        "--disk", "10",
        "--bridge", "br0",
        "--storage", "",
    ])
    assert rc == 2


def test_cli_apply_missing_assets(monkeypatch):
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), False, "missing")],
    )
    monkeypatch.setattr(
        cli_common, "suggested_fetch_commands",
        lambda cfg: ["# fetch oc"],
    )
    rc = run_cli([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
    ])
    assert rc == 3


def test_cli_apply_success(monkeypatch, tmp_path):
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, "")],
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
    ])
    assert rc == 0


def test_cli_apply_failure(monkeypatch, tmp_path, capsys):
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, "")],
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=False, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
    ])
    assert rc == 4
    assert "ko-fi" not in capsys.readouterr().out


def test_config_from_args_smbios():
    from osx_proxmox_next.cli import build_parser, _config_from_args
    parser = build_parser()
    args = parser.parse_args([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
        "--smbios-serial", "SERIAL123456",
        "--smbios-uuid", "UUID-1234",
        "--smbios-mlb", "MLB12345678901234",
        "--smbios-rom", "AABBCCDDEE00",
        "--smbios-model", "MacPro7,1",
    ])
    config = _config_from_args(args)
    assert config.smbios_serial == "SERIAL123456"
    assert config.smbios_uuid == "UUID-1234"
    assert config.smbios_mlb == "MLB12345678901234"
    assert config.smbios_rom == "AABBCCDDEE00"
    assert config.smbios_model == "MacPro7,1"


def test_cli_no_smbios():
    from osx_proxmox_next.cli import build_parser, _config_from_args
    parser = build_parser()
    args = parser.parse_args([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
        "--no-smbios",
    ])
    config = _config_from_args(args)
    assert config.no_smbios is True


def test_cli_main_block(monkeypatch, capsys):
    """Cover the if __name__ == '__main__' block.

    runpy re-executes the module in a fresh namespace, so patching
    cli_module.run_preflight has no effect there: the re-executed
    ``from .preflight import ...`` reads the names from the preflight module.
    Patch them at the source, and make a real apt-get unreachable (as root with
    missing build tools it would install packages and can stall on the network).
    """
    import runpy
    import sys
    from osx_proxmox_next import preflight as preflight_module
    from osx_proxmox_next.preflight import PreflightCheck

    calls = []

    def fake_preflight():
        calls.append("run_preflight")
        return [PreflightCheck("qm available", True, "/usr/sbin/qm")]

    def forbidden_install(*_args, **_kwargs):
        raise AssertionError("the __main__ block must not reach a real apt-get install")

    monkeypatch.setattr(preflight_module, "run_preflight", fake_preflight)
    monkeypatch.setattr(preflight_module, "install_missing_packages", forbidden_install)
    monkeypatch.setattr(sys, "argv", ["osx-next-cli", "preflight"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("osx_proxmox_next.cli", run_name="__main__")
    assert exc.value.code == 0
    assert calls == ["run_preflight"]
    assert "OK qm available: /usr/sbin/qm" in capsys.readouterr().out


def test_cli_progress_with_total(capsys):
    from osx_proxmox_next.cli import _cli_progress
    from osx_proxmox_next.downloader import DownloadProgress
    p = DownloadProgress(downloaded=1048576, total=2097152, phase="opencore")
    _cli_progress(p)
    out = capsys.readouterr().out
    assert "opencore" in out
    assert "50%" in out
    assert "1.0" in out


def test_cli_progress_without_total(capsys):
    from osx_proxmox_next.cli import _cli_progress
    from osx_proxmox_next.downloader import DownloadProgress
    p = DownloadProgress(downloaded=1048576, total=0, phase="recovery")
    _cli_progress(p)
    out = capsys.readouterr().out
    assert "recovery" in out
    assert "1.0" in out


def test_auto_download_missing_opencore(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    downloaded = []

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OpenCore image", Path("/tmp/oc.iso"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "run_download_worker",
        lambda cfg, missing, on_progress: (downloaded.append("oc"), []),
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)
    assert "oc" in downloaded


def test_download_force_passes_through(monkeypatch, tmp_path):
    """`download --force` forwards force=True into download_opencore."""
    captured = {}

    def fake_download_opencore(macos, dest_dir, on_progress=None, force=False):
        captured["force"] = force
        return tmp_path / "opencore-sequoia.iso"

    monkeypatch.setattr(cli_module, "download_opencore", fake_download_opencore)
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only", "--force"])
    assert rc == 0
    assert captured["force"] is True


def test_auto_download_missing_cached_assets_still_ensures_restrictevents(
    monkeypatch, tmp_path, _stub_restrictevents
):
    """A fully cached asset set must still pull the RestrictEvents kext zip."""
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OpenCore image", Path("/tmp/oc.iso"), True, "")],
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)
    assert _stub_restrictevents["ensured"] == [tmp_path]


def test_download_fetches_restrictevents(monkeypatch, tmp_path, _stub_restrictevents):
    """`download` pulls the RestrictEvents kext zip alongside OpenCore."""
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest_dir, on_progress=None, force=False: tmp_path / "oc.iso",
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only"])
    assert rc == 0
    assert _stub_restrictevents["downloaded"] == [False]


def test_download_force_passes_through_to_restrictevents(
    monkeypatch, tmp_path, _stub_restrictevents
):
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest_dir, on_progress=None, force=False: tmp_path / "oc.iso",
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only", "--force"])
    assert rc == 0
    assert _stub_restrictevents["downloaded"] == [True]


def test_download_restrictevents_failure_is_non_fatal(monkeypatch, tmp_path, capsys):
    """A RestrictEvents download error must not fail the download command."""
    from osx_proxmox_next.downloader import DownloadError

    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest_dir, on_progress=None, force=False: tmp_path / "oc.iso",
    )

    def boom(dest_dir, on_progress=None, force=False):
        raise DownloadError("offline")

    monkeypatch.setattr(cli_module, "download_restrictevents", boom)
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "memory warning fix skipped" in out


def test_download_without_force_defaults_false(monkeypatch, tmp_path):
    """Omitting --force keeps the cache-respecting default."""
    captured = {}

    def fake_download_opencore(macos, dest_dir, on_progress=None, force=False):
        captured["force"] = force
        return tmp_path / "opencore-sequoia.iso"

    monkeypatch.setattr(cli_module, "download_opencore", fake_download_opencore)
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only"])
    assert rc == 0
    assert captured["force"] is False


def test_auto_download_missing_recovery(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    downloaded = []

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("Installer / recovery image", Path("/tmp/rec.iso"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "run_download_worker",
        lambda cfg, missing, on_progress: (downloaded.append("rec"), []),
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)
    assert "rec" in downloaded


def test_auto_download_missing_opencore_error(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OpenCore image", Path("/tmp/oc.iso"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "run_download_worker",
        lambda cfg, missing, on_progress: ["OpenCore: network error"],
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)  # Should not raise


def test_auto_download_missing_recovery_error(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("Installer / recovery image", Path("/tmp/rec.iso"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "run_download_worker",
        lambda cfg, missing, on_progress: ["Recovery: network error"],
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)  # Should not raise


def test_auto_download_missing_unknown_asset_type(monkeypatch, tmp_path):
    """Asset with unknown name is silently skipped (run_download_worker handles routing)."""
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    called = []
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("Unknown Asset", Path("/tmp/unknown"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "run_download_worker",
        lambda cfg, missing, on_progress: (called.append(True), []),
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)  # Should not raise, just skip


def test_auto_download_missing_nothing_downloadable(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, "")],
    )

    from osx_proxmox_next.domain import VmConfig
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)  # No-op, nothing missing


def test_cli_download_success(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest, on_progress=None, force=False: tmp_path / f"opencore-{macos}.iso",
    )
    monkeypatch.setattr(
        cli_module, "download_recovery",
        lambda macos, dest, on_progress=None: tmp_path / f"{macos}-recovery.img",
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path)])
    assert rc == 0


def test_cli_download_opencore_only(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest, on_progress=None, force=False: tmp_path / f"opencore-{macos}.iso",
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path), "--opencore-only"])
    assert rc == 0


def test_cli_download_recovery_only(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli_module, "download_recovery",
        lambda macos, dest, on_progress=None: tmp_path / f"{macos}-recovery.img",
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path), "--recovery-only"])
    assert rc == 0


def test_cli_download_failure(monkeypatch, tmp_path):
    from osx_proxmox_next.downloader import DownloadError
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest, on_progress=None, force=False: (_ for _ in ()).throw(DownloadError("fail")),
    )
    monkeypatch.setattr(
        cli_module, "download_recovery",
        lambda macos, dest, on_progress=None: (_ for _ in ()).throw(DownloadError("fail")),
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path)])
    assert rc == 5


def test_cli_apply_no_download_flag(monkeypatch):
    from osx_proxmox_next.assets import AssetCheck
    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), False, "missing", downloadable=True)],
    )
    monkeypatch.setattr(
        cli_common, "suggested_fetch_commands",
        lambda cfg: ["# fetch oc"],
    )
    rc = run_cli([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
        "--no-download",
    ])
    assert rc == 3


def test_cli_download_both_exclusive_flags(monkeypatch, tmp_path):
    """Passing both --opencore-only and --recovery-only results in no downloads."""
    oc_called = []
    rec_called = []
    monkeypatch.setattr(
        cli_module, "download_opencore",
        lambda macos, dest, on_progress=None: oc_called.append(1),
    )
    monkeypatch.setattr(
        cli_module, "download_recovery",
        lambda macos, dest, on_progress=None: rec_called.append(1),
    )
    rc = run_cli(["download", "--macos", "sequoia", "--dest", str(tmp_path),
                  "--opencore-only", "--recovery-only"])
    assert rc == 0
    assert oc_called == []
    assert rec_called == []


def test_cli_auto_download_on_missing(monkeypatch, tmp_path):
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.rollback import RollbackSnapshot

    call_count = [0]

    def fake_required_assets(cfg):
        call_count[0] += 1
        if call_count[0] == 1:
            return [AssetCheck("OC", Path("/tmp/oc.iso"), False, "missing", downloadable=True)]
        return [AssetCheck("OC", Path("/tmp/oc.iso"), True, "")]

    monkeypatch.setattr(cli_common, "required_assets", fake_required_assets)
    monkeypatch.setattr(cli_common, "auto_download_missing", lambda cfg, dest: None)
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli([
        "apply",
        "--vmid", "900",
        "--name", "macos-sequoia",
        "--macos", "sequoia",
        "--cores", "8",
        "--memory", "16384",
        "--disk", "128",
        "--bridge", "vmbr0",
        "--storage", "local-lvm",
    ])
    assert rc == 0



def test_cli_apply_refreshes_stale_opencore(monkeypatch, tmp_path):
    """A present but stale OpenCore image (prebuilt fallback) still triggers a refresh."""
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.rollback import RollbackSnapshot

    refreshed = []
    monkeypatch.setattr(cli_common, "required_assets", lambda cfg: [
        AssetCheck("OpenCore image", Path("/tmp/oc.iso"), True, "", downloadable=True, stale=True)])
    monkeypatch.setattr(cli_common, "auto_download_missing", lambda cfg, dest: refreshed.append(dest))
    monkeypatch.setattr(cli_common, "detect_iso_storage", lambda: [str(tmp_path)])
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["apply", "--vmid", "900", "--name", "macos-sequoia", "--macos", "sequoia",
                  "--cores", "8", "--memory", "16384", "--disk", "128", "--bridge", "vmbr0",
                  "--storage", "local-lvm"])
    assert rc == 0
    assert refreshed == [tmp_path]


def test_auto_download_includes_stale_opencore(monkeypatch, tmp_path):
    from osx_proxmox_next.cli import _auto_download_missing
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.domain import VmConfig

    sent = []
    monkeypatch.setattr(cli_common, "required_assets", lambda cfg: [
        AssetCheck("OpenCore image", Path("/tmp/oc.iso"), True, "", downloadable=True, stale=True)])
    monkeypatch.setattr(cli_common, "run_download_worker",
                        lambda cfg, missing, on_progress: (sent.extend(missing), [])[1])
    cfg = VmConfig(vmid=900, name="macos-sequoia", macos="sequoia", cores=8,
                   memory_mb=16384, disk_gb=128, bridge="vmbr0", storage="local-lvm")
    _auto_download_missing(cfg, tmp_path)
    assert [a.name for a in sent] == ["OpenCore image"]


# ── Status Tests ────────────────────────────────────────────────────


def test_cli_parser_has_status_command() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "status" in cmds


def test_cli_status_invalid_vmid():
    rc = run_cli(["status", "--vmid", "5"])
    assert rc == 2


def test_cli_status_vm_not_found(monkeypatch):
    monkeypatch.setattr(cli_module, "fetch_vm_info", lambda vmid, adapter=None: None)
    rc = run_cli(["status", "--vmid", "106"])
    assert rc == 2


def test_cli_status_success(monkeypatch, capsys):
    from osx_proxmox_next.planner import VmInfo
    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(
            vmid=vmid, name="macos-sonoma", status="running",
            config_raw="cores: 8\nmemory: 16384\nballoon: 0\nnet0: vmxnet3=AA:BB:CC:DD:EE:FF\ncpu: host\nmachine: q35\nide0: local:iso/opencore.iso\n",
        ),
    )
    rc = run_cli(["status", "--vmid", "106"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "macos-sonoma" in captured.out
    assert "running" in captured.out
    assert "cores: 8" in captured.out
    assert "memory: 16384" in captured.out
    assert "balloon: 0" in captured.out
    # ide0 should NOT be printed (not in the filter list)
    assert "ide0" not in captured.out


def test_cli_status_no_config(monkeypatch, capsys):
    from osx_proxmox_next.planner import VmInfo
    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="test-vm", status="stopped", config_raw=""),
    )
    rc = run_cli(["status", "--vmid", "200"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "test-vm" in captured.out
    assert "stopped" in captured.out


# ── Uninstall Tests ─────────────────────────────────────────────────


def test_cli_parser_has_uninstall_command() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "uninstall" in cmds


def test_cli_uninstall_dry_run():
    rc = run_cli(["uninstall", "--vmid", "106"])
    assert rc == 0


def test_cli_uninstall_dry_run_with_purge():
    rc = run_cli(["uninstall", "--vmid", "106", "--purge"])
    assert rc == 0


def test_cli_uninstall_invalid_vmid():
    rc = run_cli(["uninstall", "--vmid", "5"])
    assert rc == 2


def test_cli_uninstall_invalid_vmid_high():
    rc = run_cli(["uninstall", "--vmid", "9999999"])
    assert rc == 2


def test_cli_uninstall_vm_not_found(monkeypatch):
    monkeypatch.setattr(cli_module, "fetch_vm_info", lambda vmid, adapter=None: None)
    rc = run_cli(["uninstall", "--vmid", "106", "--execute"])
    assert rc == 2


def test_cli_uninstall_execute_success(monkeypatch, tmp_path, capsys):
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-test", status="running", config_raw="cores: 8"),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["uninstall", "--vmid", "106", "--execute"])
    assert rc == 0
    assert "ko-fi" not in capsys.readouterr().out


def test_cli_uninstall_execute_failure(monkeypatch, tmp_path):
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-test", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=False, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["uninstall", "--vmid", "106", "--execute"])
    assert rc == 6


def test_cli_uninstall_execute_with_purge(monkeypatch, tmp_path):
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    captured_steps = []

    def fake_apply(steps, execute=False):
        captured_steps.extend(steps)
        return ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt")

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-test", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(cli_module, "apply_plan", fake_apply)
    rc = run_cli(["uninstall", "--vmid", "106", "--purge", "--execute"])
    assert rc == 0
    assert any("--purge" in step.command for step in captured_steps)


def test_cli_uninstall_vm_info_displayed(monkeypatch, tmp_path, capsys):
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="my-macos", status="running", config_raw="cores: 8"),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    run_cli(["uninstall", "--vmid", "106", "--execute"])
    captured = capsys.readouterr()
    assert "my-macos" in captured.out
    assert "running" in captured.out


# ── edit command ──────────────────────────────────────────────────────


def test_cli_edit_parser_registered() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "edit" in cmds


def test_cli_edit_invalid_vmid() -> None:
    rc = run_cli(["edit", "--vmid", "5", "--cores", "4"])
    assert rc == 2


def test_cli_edit_no_changes() -> None:
    rc = run_cli(["edit", "--vmid", "900"])
    assert rc == 2


def test_cli_edit_dry_run(capsys) -> None:
    rc = run_cli(["edit", "--vmid", "900", "--cores", "4"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry run" in out.lower() or "qm stop" in out


def test_cli_edit_dry_run_shows_steps(capsys) -> None:
    rc = run_cli(["edit", "--vmid", "900", "--name", "my-vm", "--memory", "8192"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "qm stop" in out
    assert "my-vm" in out
    assert "8192" in out


def test_cli_edit_invalid_bridge() -> None:
    rc = run_cli(["edit", "--vmid", "900", "--bridge", "eth0"])
    assert rc == 2


def test_cli_edit_execute_success(monkeypatch, tmp_path) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-test", status="running", config_raw="cores: 4"),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["edit", "--vmid", "900", "--cores", "4", "--execute"])
    assert rc == 0


def test_cli_edit_execute_failure(monkeypatch, tmp_path) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-test", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "create_snapshot",
        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.conf"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=False, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["edit", "--vmid", "900", "--memory", "8192", "--execute"])
    assert rc == 7


def test_cli_edit_start_flag(capsys) -> None:
    rc = run_cli(["edit", "--vmid", "900", "--cores", "4", "--start"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "qm start" in out


def test_cli_edit_add_disk(capsys) -> None:
    rc = run_cli(["edit", "--vmid", "900", "--add-disk", "64"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "+64G" in out


def test_cli_edit_bridge_update(capsys) -> None:
    rc = run_cli(["edit", "--vmid", "900", "--bridge", "vmbr1"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vmbr1" in out


# ── clone command ─────────────────────────────────────────────────────


def test_cli_clone_parser_registered() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "clone" in cmds


def test_cli_clone_dry_run(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "qm clone" in out
    assert "--smbios1" in out


def test_cli_clone_dry_run_shows_vmgenid(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vmgenid" in out


def test_cli_clone_dry_run_no_apple_services(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--no-apple-services"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "vmgenid" not in out


def test_cli_clone_invalid_source_vmid_low() -> None:
    rc = run_cli(["clone", "--source-vmid", "5", "--new-vmid", "901"])
    assert rc == 2


def test_cli_clone_invalid_source_vmid_high() -> None:
    rc = run_cli(["clone", "--source-vmid", "9999999", "--new-vmid", "901"])
    assert rc == 2


def test_cli_clone_invalid_dst_vmid() -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "5"])
    assert rc == 2


def test_cli_clone_same_vmid() -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "900"])
    assert rc == 2


def test_cli_clone_invalid_macos(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--macos", "invalid"])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().out


def test_cli_clone_invalid_name_too_short(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--name", "ab"])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().out


def test_cli_clone_invalid_name_bad_chars(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--name", "has spaces!"])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().out


def test_cli_clone_with_name(capsys) -> None:
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--name", "my-clone"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "my-clone" in out


def test_cli_clone_vm_not_found(monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "fetch_vm_info", lambda vmid, adapter=None: None)
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute"])
    assert rc == 2


def test_cli_clone_execute_success(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-src", status="running",
                                           config_raw="net0: vmxnet3=AA:BB:CC:DD:EE:FF,bridge=vmbr0,firewall=0"),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Clone OK" in out
    assert "901" in out


def test_cli_clone_execute_failure(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="macos-src", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=False, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute"])
    assert rc == 8
    assert "ko-fi" not in capsys.readouterr().out


def test_cli_clone_preserves_bridge_from_source(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo

    captured_steps = []

    def fake_apply(steps, execute=False):
        captured_steps.extend(steps)
        return ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt")

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="src", status="stopped",
                                           config_raw="net0: vmxnet3=AA:BB:CC:DD:EE:FF,bridge=vmbr5,firewall=0"),
    )
    monkeypatch.setattr(cli_module, "apply_plan", fake_apply)
    run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute"])
    mac_step = next((s for s in captured_steps if "--net0" in s.argv), None)
    assert mac_step is not None
    assert "vmbr5" in mac_step.argv[-1]


# ---------------------------------------------------------------------------
# doctor command
# ---------------------------------------------------------------------------

def _make_doctor_checks(failures=0, warnings=0):
    from osx_proxmox_next.doctor import DoctorCheck, Severity
    checks = []
    for _ in range(failures):
        checks.append(DoctorCheck("balloon", Severity.FAIL, "balloon=1", fix="qm set 100 --balloon 0"))
    for _ in range(warnings):
        checks.append(DoctorCheck("agent", Severity.WARN, "agent not enabled"))
    if not checks:
        checks.append(DoctorCheck("balloon", Severity.OK, "balloon=0"))
    return checks


def test_cli_doctor_invalid_vmid_low(capsys) -> None:
    rc = run_cli(["doctor", "--vmid", "0"])
    assert rc == 2
    assert "ERROR" in capsys.readouterr().out


def test_cli_doctor_invalid_vmid_high(capsys) -> None:
    rc = run_cli(["doctor", "--vmid", "999999999"])
    assert rc == 2


def test_cli_doctor_all_ok(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli_module, "run_doctor", lambda vmid: _make_doctor_checks())
    rc = run_cli(["doctor", "--vmid", "100"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "All checks passed" in out
    assert "ko-fi" not in out


def test_cli_doctor_with_failures(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli_module, "run_doctor", lambda vmid: _make_doctor_checks(failures=1))
    rc = run_cli(["doctor", "--vmid", "100"])
    assert rc == 4
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "Fix:" in out


def test_cli_doctor_warnings_only(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli_module, "run_doctor", lambda vmid: _make_doctor_checks(warnings=2))
    rc = run_cli(["doctor", "--vmid", "100"])
    assert rc == 1
    assert "warning" in capsys.readouterr().out


def test_cli_doctor_mixed_failures_and_warnings(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli_module, "run_doctor", lambda vmid: _make_doctor_checks(failures=2, warnings=1))
    rc = run_cli(["doctor", "--vmid", "100"])
    assert rc == 4
    out = capsys.readouterr().out
    assert "failure" in out
    assert "warning" in out


# ---------------------------------------------------------------------------
# clone - apple_services message branch
# ---------------------------------------------------------------------------

def test_cli_clone_execute_success_prints_apple_services(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="src", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Apple services" in out
    assert "ko-fi.com/lucidfabrics" in out


def test_cli_clone_execute_no_apple_services_no_message(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.planner import VmInfo

    monkeypatch.setattr(
        cli_module, "fetch_vm_info",
        lambda vmid, adapter=None: VmInfo(vmid=vmid, name="src", status="stopped", config_raw=""),
    )
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["clone", "--source-vmid", "900", "--new-vmid", "901", "--execute", "--no-apple-services"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Apple services" not in out


# ---------------------------------------------------------------------------
# post-install subcommand
# ---------------------------------------------------------------------------

def test_cli_parser_has_post_install_command() -> None:
    from osx_proxmox_next.cli import build_parser
    parser = build_parser()
    cmds = parser._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "post-install" in cmds


def test_cli_post_install_dry_run(capsys) -> None:
    rc = run_cli(["post-install", "--vmid", "102"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert POST_INSTALL_BOOT_ORDER in out


def test_cli_post_install_invalid_vmid(capsys) -> None:
    rc = run_cli(["post-install", "--vmid", "1"])
    assert rc == 2
    assert "VMID" in capsys.readouterr().out


def test_cli_post_install_execute_success(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["post-install", "--vmid", "102", "--execute"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Post-install OK" in out
    assert POST_INSTALL_BOOT_ORDER in out
    assert "ko-fi.com/lucidfabrics" in out


def test_cli_post_install_execute_failure(monkeypatch, tmp_path, capsys) -> None:
    from osx_proxmox_next.executor import ApplyResult
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=False, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli(["post-install", "--vmid", "102", "--execute"])
    assert rc == 9
    out = capsys.readouterr().out
    assert "FAILED" in out
    assert "ko-fi" not in out


def test_cli_apply_post_install_hint_correct(monkeypatch, tmp_path, capsys) -> None:
    """Apply success message must reference post-install subcommand, not raw qm set."""
    from osx_proxmox_next.assets import AssetCheck
    from osx_proxmox_next.executor import ApplyResult
    from osx_proxmox_next.rollback import RollbackSnapshot

    monkeypatch.setattr(
        cli_common, "required_assets",
        lambda cfg: [AssetCheck("OC", Path("/tmp/oc.iso"), True, "")],
    )
    monkeypatch.setattr(cli_module, "create_snapshot",
                        lambda vmid: RollbackSnapshot(vmid=vmid, path=tmp_path / "snap.json"))
    monkeypatch.setattr(
        cli_module, "apply_plan",
        lambda steps, execute=False: ApplyResult(ok=True, results=[], log_path=tmp_path / "log.txt"),
    )
    rc = run_cli([
        "apply", "--vmid", "102", "--name", "macos-tahoe",
        "--macos", "sequoia", "--cores", "8", "--memory", "16384",
        "--disk", "128", "--bridge", "vmbr0", "--storage", "local-lvm",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "post-install" in out
    assert POST_INSTALL_BOOT_ORDER in out
    assert "virtio0;ide0" not in out
    assert "ko-fi.com/lucidfabrics" in out
    assert "buymeacoffee" not in out


# ---------------------------------------------------------------------------
# install-unattended (BETA)
# ---------------------------------------------------------------------------


class _FakeAdapter:
    def __init__(self, config_output="virtio0: local-lvm:vm-9-disk-0,iothread=1,size=128G",
                 status_output="status: running"):
        self._config = config_output
        self._status = status_output

    def qm(self, *args):
        from osx_proxmox_next.infrastructure import CommandResult
        if args[0] == "config":
            return CommandResult(ok=True, returncode=0, output=self._config)
        return CommandResult(ok=True, returncode=0, output=self._status)


def test_install_unattended_reads_disk_from_vm_config(monkeypatch, capsys):
    from osx_proxmox_next import cli as cli_mod

    monkeypatch.setattr(cli_mod, "get_proxmox_adapter", lambda: _FakeAdapter())
    monkeypatch.setattr("osx_proxmox_next.unattended.run_unattended_install",
                        lambda console, disk_gb, on_event: {"reboots": 3, "elapsed": 1800})
    rc = cli_mod.run_cli(["install-unattended", "--vmid", "953"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "128 GB" in out
    assert "post-install --vmid 953" in out


def test_install_unattended_requires_running_vm(monkeypatch, capsys):
    from osx_proxmox_next import cli as cli_mod

    monkeypatch.setattr(cli_mod, "get_proxmox_adapter",
                        lambda: _FakeAdapter(status_output="status: stopped"))
    rc = cli_mod.run_cli(["install-unattended", "--vmid", "953"])
    assert rc == 2
    assert "not running" in capsys.readouterr().out


def test_install_unattended_unknown_disk_errors(monkeypatch, capsys):
    from osx_proxmox_next import cli as cli_mod

    monkeypatch.setattr(cli_mod, "get_proxmox_adapter",
                        lambda: _FakeAdapter(config_output="scsi0: whatever"))
    rc = cli_mod.run_cli(["install-unattended", "--vmid", "953"])
    assert rc == 2
    assert "--disk-gb" in capsys.readouterr().out


def test_install_unattended_reports_driver_failure(monkeypatch, capsys):
    """A stalled run also saves the console: the log alone never says what
    was on screen, and the screen is gone by the time anyone reads it."""
    from osx_proxmox_next import cli as cli_mod
    from osx_proxmox_next.unattended import QmConsole, UnattendedError

    def boom(console, disk_gb, on_event):
        raise UnattendedError("no picker")

    monkeypatch.setattr(cli_mod, "get_proxmox_adapter", lambda: _FakeAdapter())
    monkeypatch.setattr("osx_proxmox_next.unattended.run_unattended_install", boom)
    monkeypatch.setattr(QmConsole, "save_frame",
                        lambda self, dest: "/var/log/osx-next-unattended-953.png")
    rc = cli_mod.run_cli(["install-unattended", "--vmid", "953", "--disk-gb", "64"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "no picker" in out
    assert "/var/log/osx-next-unattended-953.png" in out


def test_install_unattended_failure_without_a_frame_says_nothing_extra(monkeypatch, capsys):
    from osx_proxmox_next import cli as cli_mod
    from osx_proxmox_next.unattended import QmConsole, UnattendedError

    def boom(console, disk_gb, on_event):
        raise UnattendedError("no picker")

    monkeypatch.setattr(cli_mod, "get_proxmox_adapter", lambda: _FakeAdapter())
    monkeypatch.setattr("osx_proxmox_next.unattended.run_unattended_install", boom)
    monkeypatch.setattr(QmConsole, "save_frame", lambda self, dest: "")
    rc = cli_mod.run_cli(["install-unattended", "--vmid", "953", "--disk-gb", "64"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "saved to" not in out
    assert "left as-is" in out


def test_apply_ok_says_the_picker_waits_for_enter(monkeypatch, capsys):
    """Timeout=0 means the picker never boots on its own; a manual install
    that is not told to press Enter looks stuck forever (issue #142)."""
    from types import SimpleNamespace

    from osx_proxmox_next import cli as cli_mod

    monkeypatch.setattr(cli_mod, "create_snapshot", lambda vmid: None)
    monkeypatch.setattr(cli_mod, "apply_plan",
                        lambda steps, execute: SimpleNamespace(ok=True, log_path="/tmp/a.log"))
    config = SimpleNamespace(vmid=953)
    rc = cli_mod._handle_apply_command(SimpleNamespace(execute=True), config, [])
    out = capsys.readouterr().out
    assert rc == 0
    assert "press\nEnter on the macOS entry" in out
    assert "post-install --vmid 953" in out
