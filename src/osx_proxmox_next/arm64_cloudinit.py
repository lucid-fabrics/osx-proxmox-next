"""The runner VM's cloud-init files for the macOS 27 arm64 (beta) target.

A cloud-config (vendor data, so Proxmox's own user and key settings still apply) with the setup script, the console
unit and the two scripts it runs. The setup script only fetches the arm64/ tree, installs what
`snapintosh build --deps --apt` lists and runs `snapintosh`; the knowledge of how to build lives there, not here.
The console unit is what makes Proxmox's Start button the entry point: at every VM boot it waits for the network and
the disk, boots the guest desktop and shows it full screen on the VM's own display. No password and no key is
written into any of these files."""

from __future__ import annotations

from shlex import quote

from .arm64 import (
    INSTALL_AUX,
    INSTALL_DISK,
    RUNNER_USER,
    UPLOAD_AUX,
    UPLOAD_BUNDLE,
    UPLOAD_CACHE,
    UPLOAD_IPSW,
    UPLOAD_KDK,
    UPLOAD_RAMDISK,
    UPLOAD_RESTORE_AMBROSIA,
    UPLOAD_PASSWORD,
    UPLOAD_TEMPLATE,
    Arm64Config,
)

__all__ = ["CONSOLE_BRIDGE", "CONSOLE_QMP", "CONSOLE_START_PATH", "CONSOLE_UNIT_PATH", "INSTALL_DIR", "LOG_PATH",
           "STATUS_PATH", "render_cloud_init", "render_console_unit", "render_console_start", "render_setup_script"]

INSTALL_DIR = "/opt/osx-next-arm64"
LOG_PATH = "/var/log/osx-next-arm64.log"
STATUS_PATH = "/var/lib/osx-next-arm64/status"
SETUP_PATH = "/usr/local/sbin/osx-next-arm64-setup"
CONSOLE_START_PATH = "/usr/local/sbin/osx-console-start"
CONSOLE_UNIT_PATH = "/etc/systemd/system/osx-console.service"
CONSOLE_BRIDGE = f"{INSTALL_DIR}/lib/install/firstboot/console-fb.py"
CONSOLE_WORK = f"/home/{RUNNER_USER}/.local/share/snapintosh/console"
CONSOLE_QMP = f"{CONSOLE_WORK}/desktop/qmp.sock"

# The console unit: every VM start boots the guest desktop and puts it on the VM's display. It waits for the network
# and the disk (both in the unit and in the script, so a slow boot or a late upload cannot start it half ready), and
# Restart=always brings the guest and the viewer back when the guest exits.
_CONSOLE_UNIT = """\
[Unit]
Description=macOS 27 guest desktop on the VM console
Wants=network-online.target
After=network-online.target local-fs.target
ConditionPathExists={disk}

[Service]
Type=simple
ExecStart=/usr/local/sbin/osx-console-start
Restart=always
RestartSec=15
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
"""

# The start script runs as root from the unit. It waits for the network and the disk, boots the guest as the runner
# user with `snapintosh console`, then runs the framebuffer bridge: the guest screen comes from the guest's loopback
# VNC or, if that is down, from a QMP screendump, and goes to /dev/fb0, which is the VM's VGA and what the Proxmox
# console shows. No X server and no VNC client are in that path. The bridge also forwards the VM's keys and pointer
# to the guest, and maps them through the same fit as the picture, so a click lands where the pointer is.
_CONSOLE_START = """\
#!/bin/bash
# Written by osx-proxmox-next: the VM start path. Waits for the network and the disk, boots the macOS guest desktop,
# then puts the guest screen on the VM's own display and forwards its keys and pointer. systemd restarts this when
# the guest exits.
set -Eeuo pipefail
export HOME=/root
say() {{ echo "osx-console: $1"; logger -t osx-console "$1" 2>/dev/null || true; }}
for _ in $(seq 1 180); do ip route get 1.1.1.1 >/dev/null 2>&1 && break; sleep 2; done
for _ in $(seq 1 180); do [ -s {disk} ] && break; sleep 2; done
[ -s {disk} ] || {{ say "no disk at {disk}"; exit 1; }}
# a restart may find the guest QEMU, the nbd server and the memory holder a killed attempt left behind; clear them
# so the ports are free and the qcow2 overlay is not locked. The QMP socket file of a killed QEMU lingers: remove it,
# or the bridge below connects to the dead socket before boot.sh has started the new QEMU. The overlay is rebuilt
# too: an old one layers guest state from a previous start over the disk firstboot prepared (a password hash from
# before, an autologin that no longer matches), and the desktop never logs in.
runuser -l {user} -c 'pkill -x qemu-system-aar || true; pkill -x qemu-nbd || true; pkill -f "memfdhold[.]py" || true' 2>/dev/null || true
rm -f {qmp} {overlay}
say "booting the guest desktop"
runuser -l {user} -c {console_cmd} &
boot=$!
trap 'kill "$boot" 2>/dev/null || true' EXIT
qmp={qmp}
for _ in $(seq 1 300); do
  kill -0 "$boot" 2>/dev/null || {{ wait "$boot"; exit $?; }}
  [ -S "$qmp" ] && break
  sleep 1
done
[ -S "$qmp" ] || {{ say "no guest QMP socket at $qmp"; exit 1; }}
# the guest owns the VGA now: take the kernel console off it so a message cannot paint over the guest screen
for vt in /sys/class/vtconsole/vtcon*/bind; do [ -e "$vt" ] && echo 0 > "$vt" 2>/dev/null || true; done
say "starting the console framebuffer"
python3 -I {bridge} --qmp "$qmp" --vnc "127.0.0.1:5900" &
view=$!
if wait -n "$boot" "$view"; then rc=0; else rc=$?; fi
kill "$boot" "$view" 2>/dev/null || true
exit "$rc"
"""

_SETUP = """\
#!/bin/bash
# Written by osx-proxmox-next for the macOS 27 arm64 (beta) runner. Progress: {status}, log: {log}.
set -Eeuo pipefail
export HOME=/root   # systemd-run starts this without one, and snapintosh refuses to run without it
exec >>{log} 2>&1
mkdir -p "$(dirname {status})"
say() {{ echo "$1" > {status}; echo "== $1"; }}
trap 'say "failed: $BASH_COMMAND"' ERR

as_user() {{ runuser -l {user} -c "$*"; }}
snap_home=/home/{user}/.local/share/snapintosh

say fetching-source
mkdir -p {install}
archive=$(mktemp)
curl -fL -sS --retry 3 -o "$archive" {url}
echo {sha}"  $archive" | sha256sum -c - || {{ echo "the source archive does not match its checksum, nothing was unpacked" >&2; exit 1; }}
tar -xzf "$archive" -C {install} --strip-components=2 --wildcards '*/arm64/*'
rm -f "$archive"
chown -R {user}:{user} {install}

say adding-swap
# a safety net for the Rust half of the build (rustc peaks near 3.5 GB); the cloud image has no swap
if ! swapon --show --noheadings | grep -q .; then
  {{ fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null \
    && swapon /swapfile; }} || echo "no swap file: continuing without"
fi
# both files stay after the reboot into the full kernel, where the console needs the headroom too
if [ -e /swapfile ] && ! grep -q '^/swapfile ' /etc/fstab 2>/dev/null; then
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
# a second file is the safety net the restore needs: 6 GiB guest, m2bhost and the QEMU stack on a 10 GiB runner
if [ ! -e /swap2 ]; then
  {{ fallocate -l 6G /swap2 && chmod 600 /swap2 && mkswap /swap2 >/dev/null && swapon /swap2; }} \
    || echo "no second swap file: continuing with the first"
fi
if [ -e /swap2 ] && ! grep -q '^/swap2 ' /etc/fstab 2>/dev/null; then
  echo '/swap2 none swap sw 0 0' >> /etc/fstab
fi

say installing-packages
export DEBIAN_FRONTEND=noninteractive
apt-get update
packages=$({snap} build --deps --apt)
[ -n "$packages" ] || {{ echo "snapintosh listed no packages" >&2; exit 1; }}
apt-get install -y --no-install-recommends $packages
as_user 'command -v rustup >/dev/null || {{ set -o pipefail; curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal; }}'

say building
as_user {envs}{snap} build --m2b -j "$(nproc)"
as_user {snap} build --only mesa

# The inputs the Proxmox host uploads can arrive after the build. Wait for them, but only for a bounded time, then say
# which file never showed up. The installer and firstboot paths below are absolute and independent of the caller.
firstboot_aux={aux}
firstboot_ipsw={ipsw}
firstboot_kdk={kdk}
firstboot_template={template}
firstboot_password={password}
restore_bundle={bundle}
restore_ramdisk={ramdisk}
restore_ambrosia={ambrosia}
restore_cache={cache}
wait_for() {{
  local f=$1 what=$2 i=0 limit=${{SNAPINTOSH_INPUT_WAIT:-1800}}
  while [ ! -e "$f" ]; do
    [ "$i" -lt "$limit" ] || {{ echo "no $what at $f after $limit s" >&2; exit 1; }}
    sleep 5; i=$((i + 5))
  done
}}
say waiting-for-inputs
wait_for "$firstboot_aux" "aux image"
[ -z "$firstboot_ipsw" ] || wait_for "$firstboot_ipsw" "IPSW"
[ -z "$firstboot_kdk" ] || wait_for "$firstboot_kdk" "KDK directory"
[ -z "$firstboot_template" ] || wait_for "$firstboot_template" "policy template"
[ -z "$firstboot_password" ] || wait_for "$firstboot_password" "password file"
[ -z "$restore_bundle" ] || wait_for "$restore_bundle" "restore bundle"
[ -z "$restore_ramdisk" ] || wait_for "$restore_ramdisk" "restore ramdisk"
[ -z "$restore_ambrosia" ] || wait_for "$restore_ambrosia" "restore Ambrosia"
[ -z "$restore_cache" ] || wait_for "$restore_cache" "TSS cache"
if [ -z "$firstboot_ipsw" ] && ! compgen -G "$snap_home/dl/*.ipsw" >/dev/null; then
  say fetching-ipsw
  as_user '{snap} fetch --build 26B131'
fi

say installing-macos
if [ -z "$firstboot_ipsw" ] && ! as_user 'ls "$HOME/.local/share/snapintosh/dl"/*.ipsw >/dev/null 2>&1'; then
  say install-pending
else
  # The restore is the long step: give it the runner's threads (12 at most), not a fixed 12 that oversubscribes a small VM.
  install_cpus=$(nproc 2>/dev/null || echo 12)
  [ "$install_cpus" -ge 2 ] || install_cpus=2
  [ "$install_cpus" -le 12 ] || install_cpus=12
  rc=0
  as_user env RAM=6G CPUS=$install_cpus BUNDLE="$restore_bundle" RAMDISK="$restore_ramdisk" AMBROSIA="$restore_ambrosia" \
    {snap} install{install_args}{cache_arg} || rc=$?
  case $rc in
    0) ;;
    3) say install-pending ;;
    *) say "failed: snapintosh install exited $rc"; exit "$rc" ;;
  esac
  if [ -n "$firstboot_kdk" ]; then
    say firstboot
    as_user {snap} firstboot{firstboot_args}
    say ready
    # firstboot left its desktop QEMU running on a qcow2 overlay; stop it before the reboot so the disk is quiet
    as_user 'pkill -x qemu-system-aar || true'
    sync
  else
    say installed
  fi
fi

# The cloud kernel has no bochs DRM: no /dev/dri and no framebuffer, so the console viewer cannot reach the VM's VGA.
# Install the full kernel, drop the cloud one (the top grub entry follows the newest kernel) and reboot into it.
say switching-kernel
cloud=$(dpkg-query -W -f '${{Package}}\n' 'linux-image-*-cloud-amd64' 2>/dev/null || true)
[ -z "$cloud" ] || apt-get purge -y $cloud linux-image-cloud-amd64 || echo "could not remove the cloud kernel: continuing"
[ -z "$firstboot_kdk" ] || systemctl enable osx-console.service
sync
say console-ready
systemctl reboot
"""


def render_console_unit(config: Arm64Config) -> str:
    """The osx-console unit: every VM start boots the guest desktop and shows it on the VM's display."""
    return _CONSOLE_UNIT.format(disk=quote(runner_disk(config)))


def render_console_start(config: Arm64Config) -> str:
    """The root start script: wait for the network and the disk, run `snapintosh console`, then the framebuffer bridge."""
    parts = ["--disk", quote(runner_disk(config)), "--aux", quote(runner_aux(config)),
             "--ecid", quote(config.ecid or "0"), "--kdk", quote(UPLOAD_KDK), "--template", quote(UPLOAD_TEMPLATE),
             "--user", quote(config.guest_user), "--vnc", "5900", "--work", quote(CONSOLE_WORK)]
    if config.password_file:
        parts.extend(["--password-file", quote(UPLOAD_PASSWORD)])
    console_cmd = quote(f"{INSTALL_DIR}/snapintosh console " + " ".join(parts))
    return _CONSOLE_START.format(disk=quote(runner_disk(config)), user=RUNNER_USER, console_cmd=console_cmd,
                                 qmp=quote(CONSOLE_QMP), bridge=quote(CONSOLE_BRIDGE),
                                 overlay=quote(f"{CONSOLE_WORK}/desktop/root.qcow2"))

def _renderer_env(config: Arm64Config) -> str:
    """`env RENDERER_URL=... RENDERER_SHA256=... ` when the build reads the renderer from somewhere else, else nothing."""
    if not config.renderer_url:
        return ""
    return f"env {quote('RENDERER_URL=' + config.renderer_url)} {quote('RENDERER_SHA256=' + config.renderer_sha256)} "


def runner_aux(config: Arm64Config) -> str:
    """The aux image the install and firstboot read on the runner: the uploaded one wins, else the runner path."""
    if config.aux_file:
        return UPLOAD_AUX
    return config.aux or INSTALL_AUX


def runner_disk(config: Arm64Config) -> str:
    return config.disk_target or INSTALL_DISK


def runner_ipsw(config: Arm64Config) -> str:
    return UPLOAD_IPSW if config.ipsw_file else config.ipsw


def _install_args(config: Arm64Config) -> str:
    """The Mac-free install's inputs as arguments, plus --tss so Apple's TSS answers are allowed."""
    parts: list[str] = []
    for flag, value in (("--ipsw", runner_ipsw(config)), ("--aux", runner_aux(config) if config.aux_file or config.aux else ""),
                        ("--disk", config.disk_target)):
        if value:
            parts.extend([flag, quote(value)])
    if config.ecid:
        parts.extend(["--ecid", quote(config.ecid)])
    parts.append("--tss")
    return " " + " ".join(parts)


def firstboot_args(config: Arm64Config) -> str:
    """The firstboot command after a successful restore, or "" when the local Apple inputs were not supplied."""
    if not (config.kdk_dir and config.template_file):
        return ""
    parts = ["--disk", quote(runner_disk(config)), "--aux", quote(runner_aux(config)),
             "--ecid", quote(config.ecid or "0"), "--kdk", quote(UPLOAD_KDK), "--template", quote(UPLOAD_TEMPLATE),
             "--user", quote(config.guest_user)]
    if config.password_file:
        parts.extend(["--password-file", quote(UPLOAD_PASSWORD)])
    return " " + " ".join(parts)


def render_setup_script(config: Arm64Config) -> str:
    aux = UPLOAD_AUX if config.aux_file else ""
    ipsw = runner_ipsw(config)
    kdk = UPLOAD_KDK if config.kdk_dir else ""
    template = UPLOAD_TEMPLATE if config.template_file else ""
    password = UPLOAD_PASSWORD if config.password_file else ""
    bundle = UPLOAD_BUNDLE if config.bundle_file else ""
    ramdisk = UPLOAD_RAMDISK if config.ramdisk_file else ""
    ambrosia = UPLOAD_RESTORE_AMBROSIA if config.restore_ambrosia_file else ""
    cache = UPLOAD_CACHE if config.cache_dir else ""
    cache_arg = " --cache " + quote(UPLOAD_CACHE) if config.cache_dir else ""
    return _SETUP.format(status=quote(STATUS_PATH), log=quote(LOG_PATH), install=quote(INSTALL_DIR),
                         url=quote(config.archive_url), sha=quote(config.source_sha256), user=RUNNER_USER,
                         envs=_renderer_env(config), install_args=_install_args(config),
                         firstboot_args=firstboot_args(config), aux=quote(aux or runner_aux(config)), cache_arg=cache_arg,
                         ipsw=quote(ipsw), kdk=quote(kdk), template=quote(template), password=quote(password),
                         bundle=quote(bundle), ramdisk=quote(ramdisk), ambrosia=quote(ambrosia), cache=quote(cache),
                         snap=quote(f"{INSTALL_DIR}/snapintosh"))


def _indent(text: str, pad: str) -> str:
    return "".join(f"{pad}{line}\n" if line else "\n" for line in text.splitlines())


def render_cloud_init(config: Arm64Config) -> str:
    """The cloud-config that makes the runner build the beta on its first boot and shows the desktop on every start."""
    text = (
        "#cloud-config\n"
        "package_update: false\n"
        "packages:\n"
        "  - curl\n"
        "  - ca-certificates\n"
        "  - tar\n"
        "  - qemu-guest-agent\n"
        # the VM console: the full kernel is what gives the VGA a bochs DRM framebuffer (/dev/fb0); no X is needed
        "  - linux-image-amd64\n"
        "write_files:\n"
        f"  - path: {SETUP_PATH}\n"
        "    permissions: '0755'\n"
        "    content: |\n"
        f"{_indent(render_setup_script(config), '      ')}"
    )
    if firstboot_args(config):
        text += (
            f"  - path: {CONSOLE_UNIT_PATH}\n"
            "    permissions: '0644'\n"
            "    content: |\n"
            f"{_indent(render_console_unit(config), '      ')}"
            f"  - path: {CONSOLE_START_PATH}\n"
            "    permissions: '0755'\n"
            "    content: |\n"
            f"{_indent(render_console_start(config), '      ')}"
        )
    text += "runcmd:\n  - [systemctl, enable, --now, qemu-guest-agent]\n"
    if firstboot_args(config):
        text += "  - [systemctl, enable, osx-console.service]\n"
    text += f"  - [systemd-run, --unit=osx-next-arm64, --no-block, {SETUP_PATH}]\n"
    return text
