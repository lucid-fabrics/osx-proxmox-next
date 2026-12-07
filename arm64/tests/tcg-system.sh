#!/usr/bin/env bash
# Run the series' bare-metal TCG tests against a patched QEMU binary.
#
#   tests/tcg-system.sh QEMU_BIN [QEMU_TREE]
#
# QEMU_TREE is the patched source tree (default: the tree `snapintosh build` leaves under
# ${XDG_DATA_HOME:-~/.local/share}/snapintosh/src/qemu). The tests are built with clang and ld.lld for
# aarch64-none-elf (no cross gcc or Docker needed, which is why `make check-tcg` is not the path here) and
# each one must print OK and exit 0. A patch that changes accel/tcg or target/arm/tcg must pass this before
# it lands: asid-retain and jc-alias are the tests that catch a translation reused after its mapping changed
# (patches 0025 to 0027 of the first jump cache series passed every boot check and broke both).
#
# No clang, ld.lld or QEMU_TREE: exits 77 (skipped), unless TCG_SYSTEM_REQUIRED=1, which makes it exit 1.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
QEMU=${1:-}
TREE=${2:-${XDG_DATA_HOME:-$HOME/.local/share}/snapintosh/src/qemu}
SYS=$TREE/tests/tcg/aarch64/system
# test name, extra QEMU arguments
TESTS="asid-retain|-smp 4
jc-alias|-smp 1
tlb-range-scan|-smp 1
ldst-live|-smp 1"

skip() { echo "tcg-system: $*" >&2; [ "${TCG_SYSTEM_REQUIRED:-0}" = 1 ] && exit 1; exit 77; }
[ -x "$QEMU" ] || { echo "usage: $0 QEMU_BIN [QEMU_TREE]" >&2; exit 2; }
[ -d "$SYS" ] || skip "no patched QEMU tree at $TREE"
command -v clang >/dev/null || skip "clang is needed"
command -v ld.lld >/dev/null || skip "ld.lld is needed"
# the tests live in the series: every one listed here must be in a patch, or the series lost it
while IFS= read -r t; do
  grep -qh "tests/tcg/aarch64/system/${t%%|*}.c" "$HERE"/patches/qemu/*.patch || { echo "tcg-system: ${t%%|*} is not in patches/qemu" >&2; exit 1; }
done <<EOF
$TESTS
EOF

W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
CF="--target=aarch64-none-elf -march=armv8.5-a -ffreestanding -fno-builtin -nostdlib -O0 -I $TREE/tests/tcg/minilib"
# shellcheck disable=SC2086
clang $CF -c "$SYS/boot.S" -o "$W/boot.o" && clang $CF -c "$TREE/tests/tcg/minilib/printf.c" -o "$W/printf.o" || exit 1

fail=0
while IFS= read -r t; do
  name=${t%%|*}; args=${t#*|}
  # shellcheck disable=SC2086
  if ! clang $CF -c "$SYS/$name.c" -o "$W/$name.o" || ! ld.lld -T "$SYS/kernel.ld" -o "$W/$name" "$W/boot.o" "$W/$name.o" "$W/printf.o"; then
    echo "FAIL  $name (build)"; fail=1; continue
  fi
  # shellcheck disable=SC2086
  timeout 300 "$QEMU" -M virt -cpu max $args -m 512M -display none -nic none \
    -semihosting-config enable=on,target=native,chardev=output -chardev stdio,id=output \
    -kernel "$W/$name" </dev/null >"$W/$name.out" 2>&1
  rc=$?
  if [ $rc -eq 0 ] && grep -qx OK "$W/$name.out"; then
    echo "pass  $name"
  else
    echo "FAIL  $name (exit $rc)"; grep -v '^P1' "$W/$name.out" | tail -n 14 | sed 's/^/      /'; fail=1
  fi
done <<EOF
$TESTS
EOF
exit $fail
