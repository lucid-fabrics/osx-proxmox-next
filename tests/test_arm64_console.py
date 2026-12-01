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
    CONSOLE_WORK,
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
    assert f"rm -f {CONSOLE_QMP} {CONSOLE_WORK}/desktop/root.qcow2" in script
    assert f"python3 -I {CONSOLE_BRIDGE} --qmp \"$qmp\" --vnc \"127.0.0.1:5900\"" in script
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


def test_the_bridge_reads_whole_evdev_records_from_short_reads():
    bridge = load_bridge()
    payload = bytes(range(24))

    class Chunks:
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def read(self, size):
            return self.chunks.pop(0) if self.chunks else b""

    pieces = [payload[0:5], payload[5:10], payload[10:15], payload[15:22], payload[22:24]]
    assert bridge.read_event(Chunks(pieces)) == payload
    assert bridge.read_event(Chunks([payload[0:10]])) == payload[0:10]


def test_the_pointer_is_mapped_through_the_same_fit_as_the_picture():
    bridge = load_bridge()
    middle = bridge.ABS_MAX * 960 // 1919
    right_edge = 1680 * bridge.ABS_MAX // 1919
    # contain: the 1440x1080 guest sits at x 240..1680 in the 1920x1080 framebuffer
    assert bridge.to_guest(0, 1920, 1080, 1440, 1080, bridge.ABS_X, "contain") == 0
    assert bridge.to_guest(bridge.ABS_MAX, 1920, 1080, 1440, 1080, bridge.ABS_X, "contain") == 1439
    assert bridge.to_guest(middle, 1920, 1080, 1440, 1080, bridge.ABS_X, "contain") == 719
    assert bridge.to_guest(right_edge, 1920, 1080, 1440, 1080, bridge.ABS_X, "contain") == 1439
    # cover keeps the same width for this guest, so the same pixel lands where the picture is
    assert bridge.to_guest(middle, 1920, 1080, 1440, 1080, bridge.ABS_X, "cover") == 719
    assert bridge.to_guest(right_edge, 1920, 1080, 1440, 1080, bridge.ABS_X, "cover") == 1259
    # a small guest is never stretched past its own pixels
    assert bridge.to_guest(bridge.ABS_MAX, 1920, 1080, 640, 480, bridge.ABS_X, "contain") == 639


def test_the_fallback_pointer_uses_the_geometry_that_render_draws():
    bridge = load_bridge()
    # 1440x1080 into 1280x800 is drawn at step 2, 720x540, centred at 280,130
    assert bridge.contain_geometry(1440, 1080, 1280, 800) == (2, 280, 130)
    assert bridge.to_guest(0, 1280, 800, 1440, 1080, bridge.ABS_X, "contain", True) == 0
    assert bridge.to_guest(bridge.ABS_MAX, 1280, 800, 1440, 1080, bridge.ABS_X, "contain", True) == 1438
    middle = 640 * bridge.ABS_MAX // 1279
    assert abs(bridge.to_guest(middle, 1280, 800, 1440, 1080, bridge.ABS_X, "contain", True) - 720) <= 2


def test_the_bridge_forwards_left_right_and_middle_clicks():
    bridge = load_bridge()
    sent = []
    qmp = object.__new__(bridge.Qmp)
    qmp.cmd = lambda name, **args: sent.append(args["events"][0]["data"])
    qmp.button(bridge.BTN_LEFT, True)
    qmp.button(bridge.BTN_RIGHT, True)
    qmp.button(bridge.BTN_MIDDLE, True)
    qmp.button(bridge.BTN_TOUCH, True)
    assert [item["button"] for item in sent] == ["left", "right", "middle", "left"]

    rfb = object.__new__(bridge.Rfb)
    rfb.button_mask = 0
    rfb._pointer = lambda: None
    rfb.button(bridge.BTN_RIGHT, True)
    assert rfb.button_mask == bridge.BUTTON_RIGHT
    rfb.button(bridge.BTN_MIDDLE, True)
    assert rfb.button_mask == bridge.BUTTON_RIGHT | bridge.BUTTON_MIDDLE
    rfb.button(bridge.BTN_RIGHT, False)
    assert rfb.button_mask == bridge.BUTTON_MIDDLE


def test_the_bridge_serialises_qmp_commands_between_the_viewer_and_the_readers():
    import threading
    import time

    bridge = load_bridge()
    qmp = object.__new__(bridge.Qmp)
    qmp.lock = threading.Lock()
    active: list[int] = []
    peak: list[int] = []

    def fake(name, args):
        active.append(1)
        peak.append(len(active))
        time.sleep(0.02)
        active.pop()
        return name

    qmp._cmd = fake
    threads = [threading.Thread(target=qmp.cmd, args=("c%d" % i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert max(peak) == 1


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


def test_the_offline_pass_writes_the_password_record_and_autologin():
    run = (HELPERS / "run.sh").read_text()
    assert "user-record.py" in run and "FIRSTBOOT_RECORD" in run
    assert "printf '%s' \"$PW\" |" in run
    assert '"user-password"' not in run
    assert "SNAPINTOSH_AUTOLOGIN_FORCE=1" in run and "goldenctl.py\" extra" in run
    plist = (HELPERS / "user-plist.sh").read_text()
    assert "FIRSTBOOT_RECORD" in plist and 'cp "$R" "$F"' in plist
    assert "com.apple.SetupAssistant" in plist and "FIRSTBOOT_PROOF" in plist
    assert "pbkdf2" not in plist.lower() and '"*"' not in plist


def test_the_user_record_carries_the_shadow_hash_a_login_reads():
    helper = load_bridge_like("user-record")
    import hashlib
    import plistlib

    record = helper.record("snap", b"snaplab")
    assert record["name"] == ["snap"] and record["uid"] == ["501"] and record["gid"] == ["20"]
    assert record["passwd"] == ["********"]
    assert ";ShadowHash;" in record["authentication_authority"][0]
    inner = plistlib.loads(record["ShadowHashData"][0])
    hashed = inner["SALTED-SHA512-PBKDF2"]
    assert hashed["iterations"] == helper.ITERATIONS == 40000
    assert len(hashed["salt"]) == helper.SALT_BYTES == 32
    assert len(hashed["entropy"]) == helper.ENTROPY_BYTES == 128
    assert hashlib.pbkdf2_hmac("sha512", b"snaplab", hashed["salt"], 40000, 128) == hashed["entropy"]


def test_user_record_reads_the_password_from_stdin_and_writes_the_file(tmp_path):
    import plistlib

    out = tmp_path / "user-record.plist"
    check = subprocess.run(["python3", "-I", str(HELPERS / "user-record.py"), "--user", "snap",
                            "--out", str(out)], input="snaplab", text=True, capture_output=True)
    assert check.returncode == 0, check.stderr
    record = plistlib.loads(out.read_bytes())
    assert record["home"] == ["/Users/snap"] and record["shell"] == ["/bin/zsh"]
    assert "ShadowHashData" in record


def test_the_console_does_not_need_ssh_to_reach_the_desktop():
    run = (HELPERS / "run.sh").read_text()
    assert "login-check.py" in run
    assert '[ "$DESKTOP_ONLY" = 1 ] || fail "no guest ssh' in run
    helper = (HELPERS / "login-check.py").read_text()
    assert "MIN_MEAN" in helper and "login_window" in helper and "qmp-login.py" in helper


def _frame_with_pill(width: int, height: int, pill: bool) -> bytes:
    data = bytearray(bytes([90, 90, 90]) * width * height)
    if pill:
        for y in range(int(height * 0.87), int(height * 0.91)):
            for x in range(int(width * 0.45), int(width * 0.52)):
                i = (y * width + x) * 3
                data[i] = data[i + 1] = data[i + 2] = 250
    return bytes(data)


def test_login_check_sees_the_password_pill_as_the_login_window():
    helper = load_bridge_like("login-check")
    login = _frame_with_pill(200, 200, True)
    desktop = _frame_with_pill(200, 200, False)
    black = bytes([0, 0, 0]) * 200 * 200
    assert helper.login_window(200, 200, login)
    assert not helper.login_window(200, 200, desktop)
    assert helper.frame_mean(200, 200, login) > helper.MIN_MEAN
    assert helper.frame_mean(200, 200, black) < helper.MIN_MEAN
    assert helper.changed(black, login) == 200 * 200
    assert helper.changed(black, black) == 0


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
