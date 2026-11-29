#!/usr/bin/env python3
"""login-check: read the guest screen on a runner whose sshd does not answer, and log in if the login window is up.

usage: login-check.py QMP_SOCKET PASSWORD DEADLINE_SECONDS

Takes a QMP screendump. A light field at the bottom centre is the login window's password field: then the password is
typed with qmp-login.py and the screen is polled until it changes well past the clock's own repaint. Without that field
the desktop is already up (autologin), and the check returns at once. Exit 0 when the desktop is up, 1 when the frame
never changed, 2 on bad use. This is the console's fallback for `snapintosh console`; a runner whose sshd answers is
handled by ssh in run.sh and never calls this.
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
FIELD_LIGHT = 160          # the password field is a light pill (about 184); the wallpaper under it is about 90
CHANGE_SHARE = 50          # the desktop replaces the login window: more than 1/50 of the pixels differ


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


def field_mean(width: int, height: int, data: bytes) -> float:
    box = [(data[(y * width + x) * 3] + data[(y * width + x) * 3 + 1] + data[(y * width + x) * 3 + 2]) / 3.0
           for y in range(int(height * 0.86), int(height * 0.90))
           for x in range(int(width * 0.44), int(width * 0.56))]
    return sum(box) / len(box) if box else 0.0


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
            if frame_mean(width, height, before) > 2.0:
                break
        except (OSError, RuntimeError, ValueError) as error:
            print("login-check: no frame yet: %s" % error, flush=True)
        time.sleep(5)
    if not before or frame_mean(width, height, before) <= 2.0:
        print("login-check: the guest screen stayed black", flush=True)
        return 1
    if field_mean(width, height, before) <= FIELD_LIGHT:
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
