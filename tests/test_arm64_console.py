"""The arm64 console: the unit and the scripts that make Proxmox's Start button show the guest desktop."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from osx_proxmox_next.arm64 import INSTALL_DISK, Arm64Config
from osx_proxmox_next.arm64_cloudinit import (
    CONSOLE_BRIDGE,
    CONSOLE_QMP,
    CONSOLE_START_PATH,
    CONSOLE_UNIT_PATH,
    render_cloud_init,
    render_console_start,
    render_console_unit,
    render_setup_script,
)

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "arm64" / "snapintosh"
HELPERS = ROOT / "arm64" / "lib" / "install" / "firstboot"
ECID = "4533301000242790675"


def cfg(**kw) -> Arm64Config:
    base = dict(vmid=478, name="macos27-runner", storage="sn850x", ecid=ECID,
                kdk_dir="/srv/kdk", template_file="/srv/golden-policy.img4", guest_user="snap")
    base.update(kw)
    return Arm64Config(**base)


def load_bridge():
    return load_bridge_like("console-fb")


def load_bridge_like(name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HELPERS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bash_syntax(text: str) -> None:
    check = subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True)
    assert check.returncode == 0, check.stderr


def test_the_unit_waits_for_the_network_and_the_disk_and_restarts():
    unit = render_console_unit(cfg())
    assert "[Unit]" in unit and "[Service]" in unit and "[Install]" in unit
    assert "Wants=network-online.target" in unit
    assert "After=network-online.target local-fs.target" in unit
    assert f"ConditionPathExists={INSTALL_DISK}" in unit
    assert "ExecStart=/usr/local/sbin/osx-console-start" in unit
    assert "Restart=always" in unit and "RestartSec=" in unit
    assert "WantedBy=multi-user.target" in unit


def test_the_unit_follows_the_disk_path_the_config_names():
    unit = render_console_unit(cfg(disk_target="/srv/macos.raw"))
    assert "ConditionPathExists=/srv/macos.raw" in unit


def test_the_start_script_waits_then_boots_the_guest_and_starts_the_viewer():
    script = render_console_start(cfg())
    assert "ip route get 1.1.1.1" in script and "no disk at" in script
    assert "runuser -l snapintosh -c" in script
    assert "snapintosh console" in script and "--vnc 5900" in script and "--work" in script
    assert f"qmp={CONSOLE_QMP}" in script and "[ -S \"$qmp\" ]" in script
    assert f"rm -f {CONSOLE_QMP}" in script
    assert f"python3 -I {CONSOLE_BRIDGE} --qmp \"$qmp\"" in script
    assert "vtconsole" in script
    assert "wait -n" in script and "exit \"$rc\"" in script
    # a restart clears the guest QEMU a killed attempt left behind, so the ports are free
    assert "pkill -x qemu-system-aar" in script
    bash_syntax(script)


def test_the_bridge_maps_keys_and_renders_the_guest_frame_for_the_framebuffer():
    bridge = load_bridge()
    assert bridge.QCODES[30] == "a" and bridge.QCODES[28] == "ret" and bridge.QCODES[125] == "meta_l"
    source = bytes([200, 100, 50]) * 1440 * 1080
    frame = bridge.render(source, 1440, 1080, 1280, 800)
    assert len(frame) == 1280 * 800 * 4
    # the guest screen is scaled to fit and centred: the middle is the guest, the corners are the black border
    middle = (400 * 1280 + 640) * 4
    assert frame[middle:middle + 3] == bytes([50, 100, 200])
    assert frame[0:3] == bytes([0, 0, 0])


def test_the_cloud_config_installs_the_full_kernel_and_the_unit():
    text = render_cloud_init(cfg())
    assert "  - linux-image-amd64" in text
    for path in (CONSOLE_UNIT_PATH, CONSOLE_START_PATH):
        assert f"  - path: {path}" in text, path
    assert "[systemctl, enable, osx-console.service]" in text


def test_without_the_firstboot_inputs_the_console_files_are_not_installed():
    text = render_cloud_init(cfg(kdk_dir="", template_file=""))
    assert CONSOLE_UNIT_PATH not in text and CONSOLE_START_PATH not in text
    assert "[systemctl, enable, osx-console.service]" not in text


def test_the_setup_script_switches_to_the_full_kernel_and_reboots_into_the_console():
    script = render_setup_script(cfg())
    assert "linux-image-*-cloud-amd64" in script and "apt-get purge -y $cloud linux-image-cloud-amd64" in script
    assert "pkill -x qemu-system-aar" in script
    assert "systemctl enable osx-console.service" in script
    assert "systemctl reboot" in script
    assert script.index("say ready") < script.index("say switching-kernel") < script.index("systemctl reboot")


def test_both_swap_files_survive_the_reboot():
    script = render_setup_script(cfg())
    assert "echo '/swapfile none swap sw 0 0' >> /etc/fstab" in script
    assert "echo '/swap2 none swap sw 0 0' >> /etc/fstab" in script


def test_the_console_files_are_not_named_like_secrets():
    text = render_cloud_init(cfg()).lower().replace("snapintosh", "")
    for word in ("snaplab", "vncpass"):
        assert word not in text


def test_desktop_only_run_sh_and_boot_sh_support_VNC_NO_PASS():
    run = (HELPERS / "run.sh").read_text()
    assert "--desktop-only" in run and "--vnc)" in run and "--ssh-state" in run
    assert 'VNC_NO_PASS="${VNC_NO_PASS:-0}"' in run
    assert 'wait "$qemu_pid"' in run
    boot = (HELPERS / "boot.sh").read_text()
    assert boot.count("VNC_NO_PASS") >= 2


def test_the_offline_pass_writes_the_password_hash_and_autologin():
    run = (HELPERS / "run.sh").read_text()
    assert "pbkdf2_hmac(\"sha512\"" in run and "40000, 128" in run
    assert "FIRSTBOOT_SALT=%s FIRSTBOOT_ENTROPY=%s" in run
    assert "SNAPINTOSH_AUTOLOGIN_FORCE=1" in run and "goldenctl.py\" extra" in run
    plist = (HELPERS / "user-plist.sh").read_text()
    assert "SALTED-SHA512-PBKDF2" in plist and "<integer>40000</integer>" in plist
    assert "FIRSTBOOT_SALT" in plist and "FIRSTBOOT_ENTROPY" in plist
    assert '"*"' not in plist


def test_the_console_does_not_need_ssh_to_reach_the_desktop():
    run = (HELPERS / "run.sh").read_text()
    assert "login-check.py" in run
    assert '[ "$DESKTOP_ONLY" = 1 ] || fail "no guest ssh' in run
    helper = (HELPERS / "login-check.py").read_text()
    assert "FIELD_LIGHT" in helper and "qmp-login.py" in helper


def test_login_check_sees_a_light_field_as_the_login_window():
    helper = load_bridge_like("login-check")
    light = bytes([230, 230, 230]) * 200 * 200
    dark = bytes([30, 30, 30]) * 200 * 200
    assert helper.field_mean(200, 200, light) > helper.FIELD_LIGHT
    assert helper.field_mean(200, 200, dark) < helper.FIELD_LIGHT
    assert helper.changed(dark, light) == 200 * 200
    assert helper.changed(dark, dark) == 0


def run_cli(tmp_path, args):
    env = dict(os.environ, SNAPINTOSH_HOME=str(tmp_path / "home"), HOME=str(tmp_path))
    return subprocess.run(["bash", str(CLI), *args], cwd=tmp_path, env=env, capture_output=True, text=True)


def inputs(tmp_path):
    disk = tmp_path / "macos.raw"
    disk.write_bytes(b"disk")
    aux = tmp_path / "aux.img"
    aux.write_bytes(b"aux")
    kdk = tmp_path / "kdk"
    kdk.mkdir()
    template = tmp_path / "golden-policy.img4"
    template.write_bytes(b"tpl")
    return disk, aux, kdk, template


def test_the_console_dry_run_prints_the_plan_and_writes_nothing(tmp_path):
    disk, aux, kdk, template = inputs(tmp_path)
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    result = run_cli(tmp_path, ["console", "--disk", str(disk), "--aux", str(aux), "--ecid", ECID,
                                "--kdk", str(kdk), "--template", str(template), "--dry-run"])
    assert result.returncode == 0, result.stderr
    assert "console plan (dry run, nothing is written)" in result.stdout
    assert "the offline pass is skipped" in result.stdout and "127.0.0.1:5900" in result.stdout
    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    assert after == before and not (tmp_path / "home").exists()


def test_the_console_refuses_a_port_or_an_ecid_that_is_wrong(tmp_path):
    disk, aux, kdk, template = inputs(tmp_path)
    common = ["console", "--disk", str(disk), "--aux", str(aux), "--ecid", ECID, "--kdk", str(kdk),
              "--template", str(template), "--dry-run"]
    bad_port = run_cli(tmp_path, [*common, "--vnc", "22"])
    assert bad_port.returncode == 2 and "--vnc" in bad_port.stderr
    bad_ecid = run_cli(tmp_path, ["console", "--disk", str(disk), "--aux", str(aux), "--ecid", "abc",
                                  "--kdk", str(kdk), "--template", str(template), "--dry-run"])
    assert bad_ecid.returncode == 2 and "ecid" in bad_ecid.stderr
