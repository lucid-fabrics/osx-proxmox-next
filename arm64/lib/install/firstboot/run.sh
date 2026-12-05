#!/bin/bash
# firstboot: restored macOS disk to a running desktop, no Mac and no manual step.
#
# usage: run.sh --disk FILE --aux FILE --ecid N --kdk DIR --template FILE [--user U] [--password-file F]
#                [--secs N] [--work DIR] [--desktop-only] [--vnc PORT] [--ssh-state DIR]
# The LocalPolicy is built from the disk and aux; a single-user offline pass installs the sshd job, creates the
# account with its password hash and sets autologin; one normal boot then logs in (autologin, or the password typed at
# the login window), waits for Dock/Finder and takes a screendump.
# QEMU is left running on success, with VNC on loopback and the tunnel line printed.
# --offline-only stops after the offline pass (it writes the account, its password hash and autologin)
# --desktop-only skips the offline pass and boots the desktop it already prepared (the osx-console unit runs this on
# every VM start), keeps VNC on loopback without a password and waits for the guest to exit.
set -Eeuo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
SNAP_HOME=${SNAPINTOSH_HOME:-$HOME/.local/share/snapintosh}
PREFIX=${SNAPINTOSH_PREFIX:-$SNAP_HOME/prefix}
LIB=${SNAPINTOSH_LIB:-$HOME/.local/share/snapintosh/lib}
DISK=""; AUX=""; ECID=""; KDK=""; TEMPLATE=""; GUEST_USER=snap; PASSWORD_FILE=""; SECS=1500; WORK=$SNAP_HOME/firstboot
DESKTOP_ONLY=0; OFFLINE_ONLY=0; VNC_PORT=${VNC_PORT:-5900}; SSH_STATE=""
while [ $# -gt 0 ]; do
  case $1 in
    --disk) DISK=$2; shift ;;
    --aux) AUX=$2; shift ;;
    --ecid) ECID=$2; shift ;;
    --kdk) KDK=$2; shift ;;
    --template) TEMPLATE=$2; shift ;;
    --user) GUEST_USER=$2; shift ;;
    --password-file) PASSWORD_FILE=$2; shift ;;
    --secs) SECS=$2; shift ;;
    --work) WORK=$2; shift ;;
    --desktop-only) DESKTOP_ONLY=1 ;;
    --offline-only) OFFLINE_ONLY=1 ;;
    --vnc) VNC_PORT=$2; shift ;;
    --ssh-state) SSH_STATE=$2; shift ;;
    *) echo "firstboot: unknown argument $1" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$DISK" ] && [ -n "$AUX" ] && [ -n "$ECID" ] && [ -n "$KDK" ] && [ -n "$TEMPLATE" ] \
  || { echo "firstboot: --disk --aux --ecid --kdk --template are required" >&2; exit 2; }
PW=${SNAPINTOSH_GUEST_PASSWORD:-snaplab}
if [ -n "$PASSWORD_FILE" ]; then IFS= read -r PW < "$PASSWORD_FILE" || { echo "cannot read $PASSWORD_FILE" >&2; exit 2; }; fi
[ -n "$PW" ] || { echo "firstboot: the guest password is empty" >&2; exit 2; }
# The account and its password are written offline, in the single-user pass, as the ShadowHashData record that
# user-record.py builds on the host. Unlike the earlier ssh step it needs no guest sshd, and unlike a bare
# SALTED-SHA512-PBKDF2 dict the login session reads the hash.
[[ $VNC_PORT =~ ^[0-9]+$ ]] && [ "$VNC_PORT" -ge 5900 ] && [ "$VNC_PORT" -le 5999 ] \
  || { echo "firstboot: --vnc takes a port from 5900 to 5999" >&2; exit 2; }
QEMU=${FIRSTBOOT_QEMU:-$PREFIX/bin/qemu-system-aarch64}
SINGLE_QEMU=${FIRSTBOOT_SINGLE_QEMU:-$QEMU}
AMBROSIA=${FIRSTBOOT_AMBROSIA:-$LIB/install/ambrosia-m3.bin}
[ -s "$AMBROSIA" ] || AMBROSIA=$PREFIX/share/snapintosh/ambrosia/ambrosia.bin
HELPER=$PREFIX/share/snapintosh/27on86
[ -x "$QEMU" ] || { echo "QEMU not built at $QEMU (snapintosh build --m2b)" >&2; exit 2; }
[ -x "$SINGLE_QEMU" ] || { echo "single-user QEMU not executable: $SINGLE_QEMU" >&2; exit 2; }
[ -f "$DISK" ] || { echo "no disk: $DISK" >&2; exit 2; }
[ -f "$AUX" ] || { echo "no aux image: $AUX" >&2; exit 2; }
# Use the aux the caller supplied. It is the image the restore read; the run directory copy is rewritten by the
# restore and can carry boot objects that Ambrosia cannot map at the new xid (the fresh-runner wall).
[ -f "$TEMPLATE" ] || { echo "no policy template: $TEMPLATE" >&2; exit 2; }
[ -d "$KDK" ] || [ -f "$KDK" ] || { echo "no KDK at $KDK" >&2; exit 2; }
KEXT=$(find "$KDK" -type f -path '*/AppleVPBootPolicy.kext/Contents/MacOS/AppleVPBootPolicy' -print -quit 2>/dev/null || true)
[ -n "$KEXT" ] || { [ -f "$KDK" ] && KEXT=$KDK; }
[ -n "$KEXT" ] || { echo "no AppleVPBootPolicy kext under $KDK" >&2; exit 2; }
mkdir -p "$WORK/single" "$WORK/desktop" "$WORK/ssh-state"
chmod 700 "$WORK"
SSH_PORT=${SSH_PORT:-2222}; VNC_PORT=${VNC_PORT:-5900}

say() { echo "firstboot: $*"; }
fail() { say "$*" >&2; exit 1; }
ssh_root() {
  ssh -p "$SSH_PORT" -i "$WORK/ssh-state/id_ed25519" -o BatchMode=yes -o IdentitiesOnly=yes \
      -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$WORK/known_hosts" -o ConnectTimeout=8 root@127.0.0.1 "$@"
}
kill_pid() { local p=${1:-}; [ -n "$p" ] && kill "$p" 2>/dev/null || true; }
stop_all() {
  kill_pid "$(cat "$WORK/single/qemu.pid" 2>/dev/null || true)"
  kill_pid "$(cat "$WORK/single/memfd.pid" 2>/dev/null || true)"
  kill_pid "$(cat "$WORK/desktop/qemu.pid" 2>/dev/null || true)"
  kill_pid "$(cat "$WORK/desktop/memfd.pid" 2>/dev/null || true)"
  kill_pid "$(cat "$WORK/desktop/nbd.pid" 2>/dev/null || true)"
}
trap 'stop_all' ERR

values() { # DISK AUX MOUNT OUTFILE
  python3 -I "$HERE/read-values.py" "$1" "$2" "$ECID" "$3" > "$4"
  # shellcheck disable=SC1090
  . "$4"
}
policy() { # OUT TEMPLATE
  python3 -I "$LIB/install/mkpolicy-hack.py" --vuid "$VUID" --nsih "$NSIH" --nonce "$LPNH" --rpnh "$RPNH" \
    --spih "$SPIH" --template "$2" --key "$LIB/install/hackkey.pem" --kdk "$KEXT" --out "$1"
}

# The policy nonces and the guest pflash must come from the same aux: BootPolicy panics when the NVRAM
# nonces and the LocalPolicy disagree. Prefer the live run-directory aux, which the restore rewrote with this
# disk's nonces and volume group; fall back to the aux the caller supplied.
LIVE_AUX=$SNAP_HOME/install/runs/install/aux
AUX_EFF=$AUX
[ -s "$LIVE_AUX" ] && AUX_EFF=$LIVE_AUX
say "reading the policy inputs from $DISK and $AUX_EFF"
values "$DISK" "$AUX_EFF" "$WORK/single/preboot" "$WORK/single/values.sh"
say "building the LocalPolicy with $TEMPLATE"
policy "$WORK/policy.img4" "$TEMPLATE"
# The aux passed by the one-command path is the full 32 MiB image; the guest pflash wants the first 16 KiB dropped.
# A caller that already passes the dropped live aux is used as it is.
if [ "$(stat -c %s "$AUX_EFF")" -gt 33562780 ]; then
  dd if="$AUX_EFF" of="$WORK/single/aux" bs=16384 skip=1 status=none
else
  cp "$AUX_EFF" "$WORK/single/aux"
fi
eval "$(python3 -I "$HERE/patch-points.py" "$LIB/install/hackkey.pem")"

if [ "$DESKTOP_ONLY" = 0 ]; then
say "single-user offline pass (bound ${SECS}s)"
MODE=single ECID="$ECID" DISK="$DISK" AUX="$WORK/single/aux" QEMU="$SINGLE_QEMU" AMBROSIA="$AMBROSIA" RAM="${FIRSTBOOT_SINGLE_RAM:-6G}" \
  PATCH_FIND="$PATCH_FIND" PATCH_REPL="$PATCH_REPL" SINGLE_MEMFD="${FIRSTBOOT_SINGLE_MEMFD:-1}" \
  SNAPINTOSH_LIB="$LIB" VNC_PORT="" bash "$HERE/boot.sh" "$WORK/single" "$WORK/policy.img4" "$SECS"
qemu_pid=$(cat "$WORK/single/qemu.pid")
for _ in $(seq 1 300); do
  [ -S "$WORK/single/serial.sock" ] && break
  kill -0 "$qemu_pid" 2>/dev/null || fail "single-user QEMU exited before the serial socket (see $WORK/single/qemu.out)"
  sleep 1
done
[ -S "$WORK/single/serial.sock" ] || fail "no serial socket after 300s"
python3 -I "$HELPER/persist-sshd.py" "$WORK/single/serial.sock" "$WORK/ssh-state" \
  || fail "persist-sshd.py failed"
# The password hash is built here, where Python and a clean entropy source are known good, and the staged
# record carries it: the single-user shell has no DirectoryService and its scripts must stay POSIX sh.
printf '%s' "$PW" | python3 -I "$HERE/user-record.py" --user "$GUEST_USER" --out "$WORK/single/user-record.plist" \
  || { echo "firstboot: could not build the user record" >&2; exit 2; }
python3 -I - "$HERE/user-plist.sh" "$WORK/single/serial.sock" "$GUEST_USER" "$HELPER" "$WORK/single/offline.log" "$WORK/single/user-record.plist" <<'PY' \
  || fail "user-plist.sh failed"
import importlib.util, os, shlex, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("ps", os.path.join(sys.argv[4], "persist-sshd.py"))
ps = importlib.util.module_from_spec(spec); spec.loader.exec_module(ps)
sock = Path(sys.argv[2]); stage = ps.discover_stage(sock)
ps.upload(sock, stage, "user-plist.sh", open(sys.argv[1], "rb").read(), 0o700)
ps.upload(sock, stage, "user-record.plist", open(sys.argv[6], "rb").read(), 0o600)
proof = " FIRSTBOOT_PROOF=1" if os.environ.get("SNAPINTOSH_FIRSTBOOT_PROOF") == "1" else ""
cmd = "FIRSTBOOT_USER=%s FIRSTBOOT_RECORD=%s%s %s" % (
    shlex.quote(sys.argv[3]), shlex.quote(stage + "/user-record.plist"), proof, shlex.quote(stage + "/user-plist.sh"))
out = ps.run_serial(sock, cmd, timeout=300)
print(out)
open(sys.argv[5], "a").write(out)
if "user pass done" not in out: raise SystemExit(1)
PY

SNAPINTOSH_GUEST_PASSWORD="$PW" SNAPINTOSH_AUTOLOGIN_FORCE=1 python3 -I "$LIB/goldenctl.py" extra "$WORK/single/serial.sock" "$HELPER" "$LIB/guest" --user "$GUEST_USER" \
  || fail "golden phase 1 (autologin, sshd) failed"
# the guest halts itself; give it a bound, then ask QMP to quit
for _ in $(seq 1 180); do kill -0 "$qemu_pid" 2>/dev/null || break; sleep 1; done
if kill -0 "$qemu_pid" 2>/dev/null; then
  python3 -I - "$WORK/single/qmp.sock" <<'PY' || true
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.settimeout(10); s.connect(sys.argv[1]); f = s.makefile("rw"); f.readline()
for c in ("qmp_capabilities", "quit"):
    f.write(json.dumps({"execute": c}) + "\n"); f.flush(); f.readline()
PY
  sleep 3; kill "$qemu_pid" 2>/dev/null || true
fi
wait "$qemu_pid" 2>/dev/null || true
say "offline pass done"
if [ "$OFFLINE_ONLY" = 1 ]; then
  say "stopping after the offline pass"
  exit 0
fi
else
  # the offline pass already made the ssh key and the account; reuse its ssh state so the desktop boot can drive the guest
  [ -n "$SSH_STATE" ] || SSH_STATE=$SNAP_HOME/firstboot/ssh-state
  [ -s "$SSH_STATE/id_ed25519" ] || fail "no firstboot ssh key at $SSH_STATE (run firstboot first, or pass --ssh-state)"
  cp -a "$SSH_STATE/." "$WORK/ssh-state/"
  say "desktop only: reusing the firstboot ssh state at $SSH_STATE"
fi

# Guest vCPUs: the host's threads by default, 12 at most (the most the golden was benched with).
# TCG runs one thread per vCPU, so a fixed count oversubscribes small hosts and idles large ones. On a host with fast
# and slow cores only the fast threads count (boot.sh pins QEMU to them, see lib/hybridcpu.sh).
if [ -r "$LIB/hybridcpu.sh" ]; then . "$LIB/hybridcpu.sh"; else hybrid_threads() { nproc 2>/dev/null || echo "${1:-8}"; }; fi
if [ -z "${FIRSTBOOT_CPUS:-}" ]; then
  FIRSTBOOT_CPUS=$(hybrid_threads 8)
  [ "$FIRSTBOOT_CPUS" -ge 2 ] || FIRSTBOOT_CPUS=2
  [ "$FIRSTBOOT_CPUS" -le 12 ] || FIRSTBOOT_CPUS=12
fi

say "normal desktop boot (bound ${SECS}s)"
values "$DISK" "$AUX_EFF" "$WORK/desktop/preboot" "$WORK/desktop/values.sh"
policy "$WORK/desktop/policy.img4" "$TEMPLATE"
# Same pflash image as the single-user pass, so the desktop boot matches the policy nonces it was built with.
cp "$WORK/single/aux" "$WORK/desktop/aux"
MODE=desktop ECID="$ECID" DISK="$DISK" AUX="$WORK/desktop/aux" QEMU="$QEMU" AMBROSIA="$AMBROSIA" RAM="${FIRSTBOOT_RAM:-6G}" \
  CPUS="${FIRSTBOOT_CPUS:-8}" PATCH_FIND="$PATCH_FIND" PATCH_REPL="$PATCH_REPL" VNC_PORT="$VNC_PORT" \
  VNC_NO_PASS="${VNC_NO_PASS:-0}" SNAPINTOSH_LIB="$LIB" MEMFD_HOLD=86400 bash "$HERE/boot.sh" "$WORK/desktop" "$WORK/desktop/policy.img4" 0
qemu_pid=$(cat "$WORK/desktop/qemu.pid")
deadline=$(( $(date +%s) + SECS ))
up=0
ssh_bound=$(( $(date +%s) + (DESKTOP_ONLY == 0 ? SECS : 120) ))
while [ "$(date +%s)" -lt "$ssh_bound" ]; do
  kill -0 "$qemu_pid" 2>/dev/null || fail "desktop QEMU exited (see $WORK/desktop/qemu.out)"
  if ssh_root 'echo up' 2>/dev/null | grep -q up; then up=1; break; fi
  sleep 3
done
desk=0
if [ "$up" = 1 ]; then
  say "ssh up"
  passcmd=$(python3 -I -c 'import shlex,sys; print("dscl . -passwd /Users/%s %s" % (shlex.quote(sys.argv[1]), shlex.quote(sys.argv[2])))' "$GUEST_USER" "$PW")
  ssh_root "$passcmd" || say "warning: could not set the guest password"
  # shellcheck disable=SC2016  # expands in the guest shell, not here
  console=$(ssh_root 'who | grep console | awk "{print \$1}"' 2>/dev/null || true)
  if [ "$console" != "$GUEST_USER" ]; then
    say "typing the login password at the login window"
    for _ in 1 2 3; do
      # shellcheck disable=SC2016  # expands in the guest shell, not here
      [ "$(ssh_root 'who | grep console | awk "{print \$1}"' 2>/dev/null || true)" = "$GUEST_USER" ] && break
      # the login window can be late: typing into nothing leaves the session at login
      ssh_root 'pgrep -x loginwindow >/dev/null' 2>/dev/null || sleep 2
      python3 -I "$HERE/qmp-login.py" "$WORK/desktop/qmp.sock" "$PW" || say "warning: QMP login keys failed"
      sleep 5
    done
  fi
  while [ "$(date +%s)" -lt "$deadline" ]; do
    # shellcheck disable=SC2016  # expands in the guest shell, not here
    status=$(ssh_root 'echo C=$(who | grep console | awk "{print \$1}"); echo W=$(pgrep -x WindowServer); echo D=$(pgrep -x Dock); echo F=$(pgrep -x Finder)' 2>/dev/null || true)
    echo "$status" >> "$WORK/desktop/desktop.log"
    if echo "$status" | grep -qx "C=$GUEST_USER" && echo "$status" | grep -qE 'D=[0-9]+' && echo "$status" | grep -qE 'F=[0-9]+'; then desk=1; break; fi
    sleep 3
  done
else
  # console only: the guest sshd does not always answer on the lab disk, and autologin means no ssh is needed to log in.
  # Read the screen instead: a light field at the bottom centre is the login window, and after the password the frame
  # changes well past the clock's own repaint. A runner whose sshd does answer takes the branch above.
  [ "$DESKTOP_ONLY" = 1 ] || fail "no guest ssh within ${SECS}s (see $WORK/desktop/qemu.out)"
  say "no guest ssh; reading the login from the screen"
  python3 -I "$HERE/login-check.py" "$WORK/desktop/qmp.sock" "$PW" "$deadline" \
    || fail "the login window did not clear within ${SECS}s (see $WORK/desktop/desktop.log)"
  desk=1
fi
[ "$desk" = 1 ] || fail "Dock and Finder did not start within ${SECS}s (see $WORK/desktop/desktop.log)"
say "desktop session ready, taking a frame"
# The first screendump can land on the blank frame the login transition leaves behind; retry before giving up.
frame_ok=0
for _ in $(seq 1 12); do
  if python3 -I "$HERE/frame.py" "$WORK/desktop/qmp.sock" "$WORK/desktop/shot.ppm"; then frame_ok=1; break; fi
  sleep 5
done
[ "$frame_ok" = 1 ] || fail "the captured frame is black"
# The quiet profile the Linux golden applies, so an install that stops at firstboot gets the same guest
# (144 launchd labels off: measured drag +23 %, idle 5.3 -> 2.1 cores). Persistent from the next cold boot.
if [ "$DESKTOP_ONLY" = 0 ] && [ "$up" = 1 ]; then
  say "applying the quiet guest profile"
  if scp -q -P "$SSH_PORT" -i "$WORK/ssh-state/id_ed25519" -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
       "$LIB/guest/apply-quiet.sh" "root@127.0.0.1:/tmp/apply-quiet.sh" \
     && ssh_root "LABUSER=$GUEST_USER sh /tmp/apply-quiet.sh 2>&1 | tail -2"; then
    say "quiet profile applied"
  else
    say "warning: could not apply the quiet profile"
  fi
fi
if [ "$DESKTOP_ONLY" = 1 ]; then
  say "desktop ready; VNC on 127.0.0.1:$VNC_PORT, no password (loopback only)"
  say "waiting for the guest to exit (systemd restarts this and the console)"
  trap - ERR
  wait "$qemu_pid" || exit $?
  exit 0
fi
cat > "$WORK/desktop/vnc.txt" <<EOF
VNC: ssh -L $VNC_PORT:127.0.0.1:$VNC_PORT -i <runner key> snapintosh@<runner address>
     then open vnc://127.0.0.1:$VNC_PORT or vncviewer 127.0.0.1:$VNC_PORT
password: $WORK/desktop/vnc.pass
guest:    user $GUEST_USER, password from the password file (default snaplab)
EOF
cat "$WORK/desktop/vnc.txt"
say "desktop ready; QEMU left running in $WORK/desktop"
