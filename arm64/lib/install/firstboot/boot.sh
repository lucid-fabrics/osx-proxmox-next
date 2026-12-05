#!/bin/bash
# Boot the restored macOS disk for the firstboot flow.
#
# usage: boot.sh WORK POLICY [SECS]      (MODE=single|desktop, 0 SECS means no timeout)
# env: ECID, DISK, AUX, QEMU, QIMG, QNBD, AMBROSIA, PATCH_FIND, PATCH_REPL, RAM, CPUS, PORT, VNC_PORT,
#      SNAP_PCACHE_DIR (empty turns the translation cache off), SNAP_PCMODE (rw or ro)
#
# single:  raw disk over the single-user serial console, RAM backend ram (or memfd when SINGLE_MEMFD=1).
# desktop: qcow2 overlay served over NBD, memfd RAM, local-policy.img4 and KeepAppleGfx. MODE=desktop leaves QEMU
#          running and returns; the caller waits for ssh, the Dock and Finder, and takes a screendump.
set -eu
W=${1:?work directory}; POL=${2:?policy}; SECS=${3:-1500}
MODE=${MODE:-single}
SNAP_HOME=${SNAPINTOSH_HOME:-$HOME/.local/share/snapintosh}
PREFIX=${SNAPINTOSH_PREFIX:-$SNAP_HOME/prefix}
LIB=${SNAPINTOSH_LIB:-$HOME/.local/share/snapintosh/lib}
QEMU=${QEMU:-$PREFIX/bin/qemu-system-aarch64}
QIMG=${QIMG:-$(dirname "$QEMU")/qemu-img}
QNBD=${QNBD:-$(dirname "$QEMU")/qemu-nbd}
AMBROSIA=${AMBROSIA:-$PREFIX/share/snapintosh/ambrosia/ambrosia.bin}
ECID=${ECID:?ECID is not set}; DISK=${DISK:?DISK is not set}; AUX=${AUX:?AUX is not set}
# Default vCPUs and render threads follow the host's threads: TCG runs one thread per vCPU, so the guest
# oversubscribes a host with fewer threads and leaves a larger one idle. 12 is the most the golden was benched with.
# On a host with fast and slow cores QEMU is pinned to the fast ones and only they count (lib/hybridcpu.sh); inside a VM that
# layout is invisible and nothing changes.
if [ -r "$LIB/hybridcpu.sh" ]; then . "$LIB/hybridcpu.sh"; else hybrid_threads() { nproc 2>/dev/null || echo "${1:-8}"; }; hybrid_pin_cpus() { :; }; fi
HOST_THREADS=$(hybrid_threads 8)
PIN_CPUS=$(hybrid_pin_cpus); pin=(); [ -z "$PIN_CPUS" ] || pin=(taskset -c "$PIN_CPUS")
[ "$HOST_THREADS" -ge 2 ] || HOST_THREADS=2
if [ "${CPUS:-}" = "" ]; then CPUS=$HOST_THREADS; [ "$CPUS" -le 12 ] || CPUS=12; fi
# max advertises SVE and SME, which no Apple machine in this flow has, so macOS dispatches to SVE code paths that TCG
# runs through slow helpers: on the 13980HX lab runner, removing both took the guest boot from 93 s to 55-60 s to ssh.
CPU=${SNAP_CPU:-max,sve=off,sme=off}
LP_THREADS=$HOST_THREADS; [ "$LP_THREADS" -le 8 ] || LP_THREADS=8
RAM=${RAM:-6G}; PORT=${PORT:-2222}; VNC_PORT=${VNC_PORT:-5900}
# Translation cache: a pack of translated blocks keyed to the QEMU binary. Warm boots are faster (88 s to the
# desktop against 92 s uncached on the lab runner), but a read-write open checks the whole pack before the first
# translation and cost 10 s at 2.3 GiB and 27 s at 2.45 GiB in that test, against about 0.5 s read-only. So
# write the pack only while none exists and read it after; SNAP_PCACHE_DIR= turns the cache off, SNAP_PCMODE
# overrides the pick (a pack from another QEMU binary is ignored until one boot with rw rewrites it).
PCACHE=${SNAP_PCACHE_DIR-$SNAP_HOME/pcache}
if [ -z "$PCACHE" ]; then
  PCMODE=""
elif [ -n "${SNAP_PCMODE:-}" ]; then
  PCMODE=$SNAP_PCMODE
elif ls "$PCACHE"/*.pack >/dev/null 2>&1; then
  PCMODE=ro
else
  PCMODE=rw
fi
[ -z "$PCACHE" ] || mkdir -p "$PCACHE"
PATCH_FIND=${PATCH_FIND:?PATCH_FIND is not set}; PATCH_REPL=${PATCH_REPL:?PATCH_REPL is not set}
export SNAP_IOFENCE_PATCH=${SNAP_IOFENCE_PATCH:-1}
export LP_NUM_THREADS=${LP_NUM_THREADS:-$LP_THREADS} REIMS_VGPU_WINDOW=0 M2V_INPLACE_RT=${M2V_INPLACE_RT:-1} REIMS_VGPU_LOG=${REIMS_VGPU_LOG:-warn}
MESA=${SNAPINTOSH_MESA:-$SNAP_HOME/mesa}
for f in "$MESA"/share/vulkan/icd.d/lvp_icd*.json; do
  [ -f "$f" ] && { export VK_ICD_FILENAMES=$f; export LD_LIBRARY_PATH="$MESA/lib/x86_64-linux-gnu:$MESA/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; break; }
done
mkdir -p "$W/b"
b64() { python3 -I -c 'import base64,sys;print(base64.b64encode(bytes.fromhex(sys.argv[1])).decode())' "$1"; }
cat > "$W/b/config.plist" <<EOP
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>BootArgs</key>
  <string>$(if [ "$MODE" = single ]; then echo "-s -v serial=11"; else echo "-v serial=11"; fi)</string>
  <key>Chosen</key><dict><key>internal-use-only-unit</key><integer>1</integer></dict>
  <key>Asmb</key><dict><key>lp-sip0</key><integer>127</integer></dict>
  <key>Graphics</key><dict><key>KeepAppleGfx</key><true/></dict>
  <key>Kernel</key><dict><key>Patch</key><array>
  <dict>
    <key>Identifier</key><string>com.apple.security.AppleVPBootPolicy</string>
    <key>Find</key><data>$(b64 "$PATCH_FIND")</data>
    <key>Replace</key><data>$(b64 "$PATCH_REPL")</data>
    <key>Count</key><integer>1</integer>
    <key>Expect</key><integer>1</integer>
  </dict>
  </array></dict>
</dict>
</plist>
EOP
cp "$POL" "$W/b/local-policy.img4"
(cd "$W/b" && printf '%s\n' config.plist local-policy.img4 | cpio -o -H newc --quiet > "$W/bundle.cpio")

RNDM=""
if [ "${NO_RND:-0}" != 1 ]; then
  set +e
  timeout 8 "$QEMU" -machine "vmapple,rnd=0x4d32b1a7" -accel tcg -display none -S -nodefaults -serial none -monitor none >"$W/rndtest.out" 2>&1
  set -e
  grep -q "Property 'vmapple-machine.rnd' not found" "$W/rndtest.out" || RNDM=",rnd=0x4d32b1a7"
fi
echo "mode=$MODE qemu=$QEMU ram=$RAM cpus=$CPUS rnd='${RNDM}'${PIN_CPUS:+ pin=$PIN_CPUS}" > "$W/boot.log"
rm -f "$W/serial.sock" "$W/qmp.sock" "$W/serial.log" "$W/nbd.sock" "$W/memfd.path"
date +%s.%N > "$W/start"
cmd=("$QEMU" -accel "tcg,tb-size=2047${PCACHE:+,pcache=$PCACHE,pcache-mode=$PCMODE}"
  -machine "vmapple,uuid=$ECID,memory-backend=ram0,ambrosia=on$RNDM"
  -bios "$AMBROSIA"
  -device "loader,file=$W/bundle.cpio,addr=0x120000000,force-raw=on"
  -cpu "$CPU" -smp "$CPUS" -m "$RAM"
  -display none -monitor none -parallel none)
if [ "$MODE" = single ]; then
  if [ "${SINGLE_MEMFD:-0}" = 1 ]; then
    python3 -I "$LIB/memfdhold.py" "$RAM" "$W/memfd.path" "$((SECS + 120))" >/dev/null 2>&1 &
    memfd_pid=$!; echo "$memfd_pid" > "$W/memfd.pid"
    for _ in $(seq 1 200); do [ -s "$W/memfd.path" ] && break; sleep 0.1; done
    cmd+=(-object "memory-backend-file,id=ram0,size=$RAM,mem-path=$(cat "$W/memfd.path"),share=on,align=2M")
  else
    cmd+=(-object "memory-backend-ram,id=ram0,size=$RAM")
  fi
  cmd+=(-chardev "socket,id=ser0,path=$W/serial.sock,server=on,wait=off,logfile=$W/serial.log,logappend=off"
        -serial "chardev:ser0" -qmp "unix:$W/qmp.sock,server=on,wait=off")
else
  [ -f "$W/root.qcow2" ] || "$QIMG" create -q -f qcow2 -b "$DISK" -F raw "$W/root.qcow2"
  "$QNBD" -k "$W/nbd.sock" -f qcow2 --shared=0 -t "$W/root.qcow2" --fork --pid-file="$W/nbd.pid"
  for _ in $(seq 1 200); do [ -S "$W/nbd.sock" ] && break; sleep 0.1; done
  [ -S "$W/nbd.sock" ] || { echo "qemu-nbd did not make $W/nbd.sock" >&2; exit 1; }
  python3 -I "$LIB/memfdhold.py" "$RAM" "$W/memfd.path" "${MEMFD_HOLD:-86400}" >/dev/null 2>&1 &
  memfd_pid=$!; echo "$memfd_pid" > "$W/memfd.pid"
  for _ in $(seq 1 200); do [ -s "$W/memfd.path" ] && break; sleep 0.1; done
  cmd+=(-object "memory-backend-file,id=ram0,size=$RAM,mem-path=$(cat "$W/memfd.path"),share=on,align=2M"
        -serial "file:$W/serial.log" -qmp "unix:$W/qmp.sock,server=on,wait=off")
  if [ -n "${VNC_PORT:-}" ]; then
    if [ "${VNC_NO_PASS:-0}" = 1 ]; then
      cmd+=(-L "$PREFIX/share/qemu" -vnc "127.0.0.1:$((VNC_PORT - 5900))")
    else
      python3 -I -c 'import secrets,string;print("".join(secrets.choice(string.ascii_letters+string.digits) for _ in range(10)))' > "$W/vnc.pass"
      chmod 600 "$W/vnc.pass"
      cmd+=(-L "$PREFIX/share/qemu" -object "secret,id=vncsec,file=$W/vnc.pass"
            -vnc "127.0.0.1:$((VNC_PORT - 5900)),password-secret=vncsec")
    fi
  fi
fi
cmd+=(-drive "if=pflash,format=raw,file.filename=$AUX,file.locking=off"
      -drive "if=pflash,format=raw,file.filename=$DISK,file.locking=off"
      -drive "if=none,format=raw,file.filename=$AUX,file.locking=off,id=aux"
      -device "vmapple-virtio-blk-pci,variant=aux,drive=aux,share-rw=on"
      -drive "if=none,format=raw,file.filename=$DISK,file.locking=off,id=root"
      -device "vmapple-virtio-blk-pci,variant=root,drive=root,share-rw=on"
      -netdev "user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:$PORT-:22"
      -device "virtio-net-pci,netdev=net0,romfile=,mac=52:54:00:76:61:70")
if [ "$MODE" = desktop ]; then
  # the disk is served over NBD and the RAM is a memfd: replace the raw root drive with the NBD drive
  cmd=("${cmd[@]:0:${#cmd[@]}}")
  # build the final argv explicitly for clarity: drop the raw root file entries and use the NBD entries
  cmd=("$QEMU" -accel "tcg,tb-size=2047${PCACHE:+,pcache=$PCACHE,pcache-mode=$PCMODE}"
    -machine "vmapple,uuid=$ECID,memory-backend=ram0,ambrosia=on$RNDM"
    -bios "$AMBROSIA" -device "loader,file=$W/bundle.cpio,addr=0x120000000,force-raw=on"
    -cpu "$CPU" -smp "$CPUS" -m "$RAM"
    -object "memory-backend-file,id=ram0,size=$RAM,mem-path=$(cat "$W/memfd.path"),share=on,align=2M"
    -display none -monitor none -parallel none
    -serial "file:$W/serial.log" -qmp "unix:$W/qmp.sock,server=on,wait=off"
    -drive "if=pflash,format=raw,file.filename=$AUX,file.locking=off"
    -drive "if=pflash,format=raw,file.driver=nbd,file.server.type=unix,file.server.path=$W/nbd.sock"
    -drive "if=none,format=raw,file.filename=$AUX,file.locking=off,id=aux"
    -device "vmapple-virtio-blk-pci,variant=aux,drive=aux,share-rw=on"
    -drive "if=none,format=raw,file.driver=nbd,file.server.type=unix,file.server.path=$W/nbd.sock,id=root"
    -device "vmapple-virtio-blk-pci,variant=root,drive=root,share-rw=on"
    -netdev "user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:$PORT-:22"
    -device "virtio-net-pci,netdev=net0,romfile=,mac=52:54:00:76:61:70")
  if [ -n "${VNC_PORT:-}" ]; then
    if [ "${VNC_NO_PASS:-0}" = 1 ]; then
      cmd+=(-L "$PREFIX/share/qemu" -vnc "127.0.0.1:$((VNC_PORT - 5900))")
    else
      cmd+=(-L "$PREFIX/share/qemu" -object "secret,id=vncsec,file=$W/vnc.pass"
            -vnc "127.0.0.1:$((VNC_PORT - 5900)),password-secret=vncsec")
    fi
  fi
fi
if [ "$SECS" = 0 ]; then
  "${pin[@]}" "${cmd[@]}" >"$W/qemu.out" 2>&1 &
else
  "${pin[@]}" timeout "$SECS" "${cmd[@]}" >"$W/qemu.out" 2>&1 &
fi
echo $! > "$W/qemu.pid"
# The RAM memfd is held for the life of this QEMU. A holder left behind keeps the whole guest RAM alive for
# MEMFD_HOLD seconds (86400 here), and back-to-back boots then run the host out of memory: stop it with the QEMU
# it serves. Single-user mode without SINGLE_MEMFD has no holder.
if [ -n "${memfd_pid:-}" ]; then
  qemu_pid=$(cat "$W/qemu.pid")
  ( while kill -0 "$qemu_pid" 2>/dev/null; do sleep 5; done; kill "$memfd_pid" 2>/dev/null ) &
fi
for _ in $(seq 1 240); do [ -S "$W/qmp.sock" ] && break; sleep 0.5; done
echo "pid $(cat "$W/qemu.pid") qmp $W/qmp.sock serial $W/serial.sock nbd $W/nbd.sock"
