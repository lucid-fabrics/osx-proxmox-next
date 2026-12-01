#!/usr/bin/env python3
"""login-check: read the guest screen on a runner whose sshd does not answer, and log in if the login window is up.

usage: login-check.py QMP_SOCKET PASSWORD DEADLINE_SECONDS

Waits for a real frame (a blank boot frame reads as black and used to be accepted), then looks for the login
window's password pill at the bottom centre. Without it the desktop is already up (autologin), and the check
returns at once. With it the password is typed with qmp-login.py and the screen is polled until it changes well
past the clock's own repaint. Exit 0 when the desktop is up, 1 when the frame never changed, 2 on bad use. This
is the console's fallback for `snapintosh console`; a runner whose sshd answers is handled by ssh in run.sh.
"""
from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = "/dev/shm/osx-login-check.ppm"
MIN_MEAN = 20.0            # a boot frame that is mostly black reads 0.6 to 2.6; the login window reads 84
PILL_PEAK = 230            # the password pill is near white (255); the desktop wallpaper under it peaks about 190
PILL_SHARE = 12.0          # and it covers more than 12% of the pill box; the wallpaper covers under 8%
CHANGE_SHARE = 100         # the desktop replaces the login window: more than 1/100 of the pixels differ


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def shot(qmp_path: str, out: str) -> None:
    frame = load("frame")
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(30)
    connection.connect(qmp_path)
    stream = connection.makefile("rw")
    stream.readline()
    frame.qmp(stream, "qmp_capabilities")
    frame.qmp(stream, "screendump", filename=out, format="ppm")


def pixels(path: str) -> tuple[int, int, bytes]:
    part = open(path, "rb").read().split(b"\n", 3)
    width, height = map(int, part[1].split())
    return width, height, part[3]


def frame_mean(width: int, height: int, data: bytes) -> float:
    stride = 3 * max(1, (width * height) // 100000)
    return sum(data[i] for i in range(0, len(data), stride)) / max(1, len(range(0, len(data), stride)))


def field_stats(width: int, height: int, data: bytes) -> tuple[float, float, int]:
    """mean brightness, share of near-white pixels and peak brightness of the password pill box"""
    values = [(data[(y * width + x) * 3] + data[(y * width + x) * 3 + 1] + data[(y * width + x) * 3 + 2]) / 3.0
              for y in range(int(height * 0.87), int(height * 0.91))
              for x in range(int(width * 0.45), int(width * 0.52))]
    if not values:
        return 0.0, 0.0, 0
    light = sum(1 for value in values if value > 150) * 100.0 / len(values)
    return sum(values) / len(values), light, int(max(values))


def login_window(width: int, height: int, data: bytes) -> bool:
    _, light, peak = field_stats(width, height, data)
    return peak >= PILL_PEAK and light >= PILL_SHARE


def changed(before: bytes, after: bytes) -> int:
    return sum(1 for i in range(0, min(len(before), len(after)), 3)
               if abs(before[i] - after[i]) + abs(before[i + 1] - after[i + 1]) + abs(before[i + 2] - after[i + 2]) > 24)


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: login-check.py QMP_SOCKET PASSWORD DEADLINE_SECONDS", file=sys.stderr)
        return 2
    qmp_path, password, deadline = sys.argv[1], sys.argv[2], int(sys.argv[3])
    width = height = 0
    before = b""
    while time.time() < deadline:
        try:
            shot(qmp_path, PROBE)
            width, height, before = pixels(PROBE)
            if frame_mean(width, height, before) > MIN_MEAN:
                break
        except (OSError, RuntimeError, ValueError) as error:
            print("login-check: no frame yet: %s" % error, flush=True)
        time.sleep(5)
    if not before or frame_mean(width, height, before) <= MIN_MEAN:
        print("login-check: the guest screen stayed black", flush=True)
        return 1
    if not login_window(width, height, before):
        print("login-check: desktop is up", flush=True)
        return 0
    print("login-check: login window, typing the password", flush=True)
    subprocess.run([sys.executable, "-I", os.path.join(HERE, "qmp-login.py"), qmp_path, password])
    threshold = width * height / CHANGE_SHARE
    while time.time() < deadline:
        time.sleep(5)
        try:
            shot(qmp_path, PROBE)
            _, _, now = pixels(PROBE)
        except (OSError, RuntimeError, ValueError):
            continue
        if changed(before, now) > threshold:
            print("login-check: the login window cleared", flush=True)
            return 0
    print("login-check: the login window did not clear", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
