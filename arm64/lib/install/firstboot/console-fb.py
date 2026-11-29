#!/usr/bin/env python3
"""console-fb: put the guest's screen on the VM's own display and forward the VM's keys and pointer to the guest.

usage: console-fb.py --qmp SOCKET [--fb /dev/fb0] [--fps N] [--keyboard DEV] [--mouse DEV]

The osx-console unit runs this as root at every VM start. The pixels come from QMP screendump and go to /dev/fb0,
which is the VM's VGA: that framebuffer is what the Proxmox console shows, so no X server and no VNC client are in
the path. The guest screen is scaled down to fit the framebuffer and centred (the bochs framebuffer is 1280x800 and
the guest picks 1440x1080). Keys come from the runner's PS/2 keyboard, the pointer from its USB tablet; both are
forwarded with QMP input-send-event. Exits nonzero when the guest stops answering, so systemd restarts the unit.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import socket
import struct
import sys
import threading
import time

FB = "/dev/fb0"
QMP_TIMEOUT = 30
KEY_DEVICE_GLOB = "/dev/input/by-path/*-event-kbd"
MOUSE_DEVICE_GLOB = "/dev/input/by-path/*usb*-event-mouse"

# Linux KEY_* numbers to QEMU qcode names (include/linux/input-event-codes.h). Keys outside the map are ignored.
QCODES = {
    1: "esc", 2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0",
    12: "minus", 13: "equal", 14: "backspace", 15: "tab",
    16: "q", 17: "w", 18: "e", 19: "r", 20: "t", 21: "y", 22: "u", 23: "i", 24: "o", 25: "p",
    26: "bracket_left", 27: "bracket_right", 28: "ret", 29: "ctrl",
    30: "a", 31: "s", 32: "d", 33: "f", 34: "g", 35: "h", 36: "j", 37: "k", 38: "l",
    39: "semicolon", 40: "apostrophe", 41: "grave_accent", 42: "shift", 43: "backslash",
    44: "z", 45: "x", 46: "c", 47: "v", 48: "b", 49: "n", 50: "m",
    51: "comma", 52: "dot", 53: "slash", 54: "shift_r", 55: "kp_asterisk", 56: "alt", 57: "spc",
    58: "caps_lock", 59: "f1", 60: "f2", 61: "f3", 62: "f4", 63: "f5", 64: "f6", 65: "f7",
    66: "f8", 67: "f9", 68: "f10", 87: "f11", 88: "f12", 96: "kp_enter", 97: "ctrl_r", 100: "alt_r",
    102: "home", 103: "up", 104: "pgup", 105: "left", 106: "right", 107: "end", 108: "down",
    109: "pgdn", 110: "insert", 111: "delete", 119: "pause", 125: "meta_l", 126: "meta_r", 127: "power",
}
BTN_LEFT = 272
BTN_TOUCH = 330
EV_KEY, EV_ABS, EV_SYN = 1, 3, 0
ABS_X, ABS_Y = 0, 1
ABS_MAX = 32767


class Qmp:
    def __init__(self, path: str) -> None:
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(QMP_TIMEOUT)
        sock.connect(path)
        self.stream = sock.makefile("rw")
        self.stream.readline()
        self.lock = threading.Lock()
        self.cmd("qmp_capabilities")

    def cmd(self, name: str, **args):
        # the display loop and one reader per device share this connection: one command and its reply at a time
        with self.lock:
            return self._cmd(name, args)

    def _cmd(self, name: str, args: dict):
        self.stream.write(json.dumps({"execute": name, "arguments": args}) + "\n")
        self.stream.flush()
        while True:
            reply = json.loads(self.stream.readline())
            if "return" in reply:
                return reply["return"]
            if "error" in reply:
                raise RuntimeError("%s: %s" % (name, reply["error"]))

    def screendump(self, path: str) -> None:
        self.cmd("screendump", filename=path, format="ppm")

    def key(self, code: int, down: bool) -> None:
        name = QCODES.get(code)
        if name:
            self.cmd("input-send-event", events=[{"type": "key", "data": {"down": down, "key": {"type": "qcode", "data": name}}}])

    def abs(self, axis: int, value: int) -> None:
        axis_name = "x" if axis == ABS_X else "y"
        self.cmd("input-send-event", events=[{"type": "abs", "data": {"axis": axis_name, "value": value}}])

    def button(self, down: bool) -> None:
        self.cmd("input-send-event", events=[{"type": "btn", "data": {"down": down, "button": "left"}}])


def fb_geometry() -> tuple[int, int]:
    width, height = open("/sys/class/graphics/fb0/virtual_size").read().strip().split(",")
    return int(width), int(height)


def read_ppm(path: str) -> tuple[int, int, bytes]:
    with open(path, "rb") as handle:
        data = handle.read()
    header = data.split(b"\n", 3)
    width, height = map(int, header[1].split())
    return width, height, header[3]


def render(src: bytes, width: int, height: int, fb_width: int, fb_height: int) -> bytes:
    """Scale the guest frame to fit the framebuffer (nearest neighbour, integer steps) and centre it on black."""
    step = 1
    while step < 16 and (width // step > fb_width or height // step > fb_height):
        step += 1
    draw_width, draw_height = width // step, height // step
    left = max(0, (fb_width - draw_width) // 2)
    top = max(0, (fb_height - draw_height) // 2)
    frame = bytearray(fb_width * fb_height * 4)
    stride = fb_width * 4
    for row in range(min(draw_height, fb_height)):
        start = row * step * width * 3
        source = src[start:start + width * 3]
        red = source[0::3 * step]
        green = source[1::3 * step]
        blue = source[2::3 * step]
        count = min(len(blue), draw_width, fb_width - left)
        out = bytearray(count * 4)
        out[0:4 * count:4] = blue[:count]
        out[1:4 * count:4] = green[:count]
        out[2:4 * count:4] = red[:count]
        offset = (top + row) * stride + left * 4
        frame[offset:offset + 4 * count] = out
    return bytes(frame)


def show(qmp: Qmp, framebuffer, fps: float) -> None:
    path = "/dev/shm/osx-console.ppm"
    fb_width, fb_height = fb_geometry()
    delay = 1.0 / max(fps, 1.0)
    failures = 0
    while True:
        started = time.time()
        try:
            qmp.screendump(path)
            width, height, pixels = read_ppm(path)
        except (RuntimeError, OSError, ValueError) as error:
            print("console-fb: screendump failed: %s" % error, flush=True)
            failures += 1
            if failures >= 30:
                print("console-fb: the guest stopped answering; exiting so the unit restarts it", flush=True)
                raise SystemExit(1)
            time.sleep(1.0)
            continue
        failures = 0
        try:
            framebuffer.seek(0)
            framebuffer.write(render(pixels, width, height, fb_width, fb_height))
        except OSError as error:
            print("console-fb: framebuffer write failed: %s" % error, flush=True)
            time.sleep(delay)
            continue
        elapsed = time.time() - started
        if elapsed < delay:
            time.sleep(delay - elapsed)


def find_device(pattern: str) -> str:
    matches = sorted(glob.glob(pattern))
    return matches[0] if matches else ""


def abs_range(handle, axis: int) -> tuple[int, int]:
    """The device's ABS range (EVIOCGABS) so a tablet that does not report 0..32767 still maps to the QEMU range."""
    try:
        info = fcntl.ioctl(handle.fileno(), 0x80184540 + axis, b"\x00" * 24)
        _, low, high = struct.unpack("iii", info[:12])
        return low, high
    except OSError:
        return 0, ABS_MAX


def forward(qmp: Qmp, keyboard: str, mouse: str) -> None:
    """Read evdev events and send them to the guest. The keyboard is required; the pointer is optional."""
    handles = []
    if keyboard:
        handles.append((open(keyboard, "rb", buffering=0), "key"))
    if mouse:
        handles.append((open(mouse, "rb", buffering=0), "mouse"))
    for handle, role in handles:
        threading.Thread(target=_reader, args=(qmp, handle, role), daemon=True).start()


def read_event(handle) -> bytes:
    """One full evdev record: read() on a device file can return short, and a dropped fragment loses a key."""
    raw = handle.read(24)
    while raw and len(raw) < 24:
        more = handle.read(24 - len(raw))
        if not more:
            break
        raw += more
    return raw


def _reader(qmp: Qmp, handle, role: str) -> None:
    touch = False
    low_x, high_x = abs_range(handle, ABS_X) if role == "mouse" else (0, ABS_MAX)
    low_y, high_y = abs_range(handle, ABS_Y) if role == "mouse" else (0, ABS_MAX)
    while True:
        raw = read_event(handle)
        if len(raw) < 24:
            return
        _, _, kind, code, value = struct.unpack("<qqHHi", raw)
        try:
            if kind == EV_KEY and role == "key":
                qmp.key(code, value != 0)
            elif kind == EV_KEY and role == "mouse":
                if code in (BTN_LEFT, BTN_TOUCH):
                    touch = value != 0
                    qmp.button(touch)
            elif kind == EV_ABS and role == "mouse":
                low, high = (low_x, high_x) if code == ABS_X else (low_y, high_y)
                qmp.abs(code, ABS_MAX * (value - low) // max(1, high - low))
        except (RuntimeError, OSError):
            return


def main() -> int:
    qmp_path = ""
    keyboard = find_device(KEY_DEVICE_GLOB)
    mouse = find_device(MOUSE_DEVICE_GLOB)
    fps = 5.0
    args = sys.argv[1:]
    while args:
        flag = args.pop(0)
        if flag == "--qmp" and args:
            qmp_path = args.pop(0)
        elif flag == "--keyboard" and args:
            keyboard = args.pop(0)
        elif flag == "--mouse" and args:
            mouse = args.pop(0)
        elif flag == "--fps" and args:
            fps = float(args.pop(0))
    if not qmp_path:
        print("console-fb: --qmp is required", file=sys.stderr)
        return 2
    qmp = Qmp(qmp_path)
    forward(qmp, keyboard, mouse)
    framebuffer = open(FB, "r+b", buffering=0)
    show(qmp, framebuffer, fps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
