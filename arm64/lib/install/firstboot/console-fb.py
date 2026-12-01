#!/usr/bin/env python3
"""console-fb: put the guest's screen on the VM's own display and forward the VM's keys and pointer to the guest.

usage: console-fb.py [--qmp SOCKET] [--vnc PORT] [--fb /dev/fb0] [--fit cover|contain|stretch]
                     [--vt /dev/tty1] [--fps N] [--keyboard DEV] [--mouse DEV]

The osx-console unit runs this as root at every VM start. The fast path is a VNC RFB client on the guest QEMU's
loopback VNC server: the server sends only the rectangles that changed, and each one is written straight to
/dev/fb0, which is the VM's VGA and what the Proxmox console shows. Keys and the absolute pointer go back over
the same RFB connection, so input needs no QMP round trip. The guest frame is fitted inside the framebuffer
(contain by default: aspect kept, nothing cropped, bars on the sides) and vt1 is put into graphics mode, so Linux
does not draw a text cursor or messages over the frame. The guest cursor is composited at the pointer position,
also when the frame is scaled. If VNC is not available, the old QMP screendump path runs instead.
The guest frame is also the only thing on the display, so no X server and no VNC client are in the path. Exits
nonzero when the guest stops answering, so systemd restarts the unit.
"""
from __future__ import annotations

import fcntl
import glob
import json
import math
import mmap
import os
import select
import socket
import struct
import sys
import threading
import time

FB = "/dev/fb0"
QMP_TIMEOUT = 30
KEY_DEVICE_GLOB = "/dev/input/by-path/*-event-kbd"
MOUSE_DEVICE_GLOB = "/dev/input/event*"
VNC_HOST = "127.0.0.1"
VNC_PORT = 5900
FB_BYTES_PER_PIXEL = 4

# The RFB pixel format we ask QEMU for: 32 bpp, depth 24, little-endian, BGRX (bytes B, G, R, 0), which is what
# /dev/fb0 holds on the bochs VGA.
RFB_PIXEL_FORMAT = struct.pack(">BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
ENC_RAW = 0
ENC_COPYRECT = 1
ENC_DESKTOPRESIZE = -223
ENC_POINTER_POS = -232
ENC_RICH_CURSOR = -239
ENC_POINTER_TYPE = -257
ENCODINGS = (ENC_RAW, ENC_COPYRECT, ENC_DESKTOPRESIZE, ENC_POINTER_POS, ENC_RICH_CURSOR, ENC_POINTER_TYPE)
MSG_SET_PIXEL_FORMAT = 0
MSG_SET_ENCODINGS = 2
MSG_FB_UPDATE_REQUEST = 3
MSG_KEY_EVENT = 4
MSG_POINTER_EVENT = 5
MSG_FB_UPDATE = 0

# Linux console ioctls (include/uapi/linux/kd.h). KD_GRAPHICS stops fbcon drawing text and its cursor on vt1.
KD_GRAPHICS = 1
KDSETMODE = 0x4B3A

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

# X11 keysyms for the qcodes: RFB key events carry keysyms, not qcodes. Single-letter and digit names are their
# ASCII keysyms, which QEMU translates with the shift state it tracks from the Shift key events.
_QCODE_KEYSYMS = {
    "esc": 0xFF1B, "minus": 0x2D, "equal": 0x3D, "backspace": 0xFF08, "tab": 0xFF09,
    "bracket_left": 0x5B, "bracket_right": 0x5D, "ret": 0xFF0D, "ctrl": 0xFFE3,
    "semicolon": 0x3B, "apostrophe": 0x27, "grave_accent": 0x60, "shift": 0xFFE1, "backslash": 0x5C,
    "shift_r": 0xFFE2, "kp_asterisk": 0xFFAA, "alt": 0xFFE9, "spc": 0x20, "caps_lock": 0xFFE5,
    "f1": 0xFFBE, "f2": 0xFFBF, "f3": 0xFFC0, "f4": 0xFFC1, "f5": 0xFFC2, "f6": 0xFFC3,
    "f7": 0xFFC4, "f8": 0xFFC5, "f9": 0xFFC6, "f10": 0xFFC7, "f11": 0xFFC8, "f12": 0xFFC9,
    "kp_enter": 0xFF8D, "ctrl_r": 0xFFE4, "alt_r": 0xFFE8, "home": 0xFF50, "up": 0xFF52,
    "pgup": 0xFF55, "left": 0xFF51, "right": 0xFF53, "end": 0xFF57, "down": 0xFF54, "pgdn": 0xFF56,
    "insert": 0xFF63, "delete": 0xFFFF, "pause": 0xFF13, "meta_l": 0xFFEB, "meta_r": 0xFFEC,
    "power": 0xFF0D, "comma": 0x2C, "dot": 0x2E, "slash": 0x2F,
}
KEYSYMS = {}
for _code, _name in QCODES.items():
    if len(_name) == 1 and _name.isalnum():
        KEYSYMS[_code] = ord(_name)
    elif _name in _QCODE_KEYSYMS:
        KEYSYMS[_code] = _QCODE_KEYSYMS[_name]

BTN_LEFT = 272
BTN_RIGHT = 273
BTN_MIDDLE = 274
BTN_TOUCH = 330
BUTTON_LEFT = 0x01
BUTTON_MIDDLE = 0x02
BUTTON_RIGHT = 0x04
_BUTTON_BITS = {BTN_LEFT: BUTTON_LEFT, BTN_RIGHT: BUTTON_RIGHT, BTN_MIDDLE: BUTTON_MIDDLE, BTN_TOUCH: BUTTON_LEFT}
_QMP_BUTTONS = {BTN_LEFT: "left", BTN_RIGHT: "right", BTN_MIDDLE: "middle", BTN_TOUCH: "left"}
EV_KEY, EV_ABS, EV_SYN, EV_REL = 1, 3, 0, 2
ABS_X, ABS_Y = 0, 1
REL_X, REL_Y = 0, 1
ABS_MAX = 32767
RELATIVE_ORIGIN = 0x7FFF


class Qmp:
    def __init__(self, path: str, fb: str = FB) -> None:
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(QMP_TIMEOUT)
        sock.connect(path)
        self.stream = sock.makefile("rw")
        self.stream.readline()
        self.lock = threading.Lock()
        self.target_x = 0
        self.target_y = 0
        self.fb_width, self.fb_height = fb_geometry(fb)
        self.guest_width = 0
        self.guest_height = 0
        self.fit = "contain"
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
        if self.guest_width and self.guest_height:
            span = (self.guest_width if axis == ABS_X else self.guest_height) - 1
            pixel = to_guest(value, self.fb_width, self.fb_height, self.guest_width, self.guest_height, axis,
                             self.fit, self.fit == "contain")
            value = pixel * ABS_MAX // max(1, span)
        self.cmd("input-send-event", events=[{"type": "abs", "data": {"axis": axis_name, "value": value}}])

    def rel(self, axis: int, value: int) -> None:
        if axis == REL_X:
            self.target_x = max(0, min(ABS_MAX, self.target_x + value))
            self.abs(ABS_X, self.target_x)
        else:
            self.target_y = max(0, min(ABS_MAX, self.target_y + value))
            self.abs(ABS_Y, self.target_y)

    def button(self, code: int, down: bool) -> None:
        name = _QMP_BUTTONS.get(code)
        if name:
            self.cmd("input-send-event", events=[{"type": "btn", "data": {"down": down, "button": name}}])


def fb_geometry(fb: str = FB) -> tuple[int, int]:
    name = os.path.basename(fb)
    width, height = open("/sys/class/graphics/%s/virtual_size" % name).read().strip().split(",")
    return int(width), int(height)


def set_graphics_mode(path: str = "/dev/tty1") -> bool:
    """Put the virtual terminal into KD_GRAPHICS so fbcon draws no text or cursor over the frame."""
    try:
        handle = os.open(path, os.O_RDWR)
        try:
            fcntl.ioctl(handle, KDSETMODE, KD_GRAPHICS)
            return True
        finally:
            os.close(handle)
    except OSError:
        return False


def transform(guest_width: int, guest_height: int, fb_width: int, fb_height: int,
              fit: str = "cover") -> tuple[float, float, float, float]:
    """Scale and offset that map a guest pixel to a framebuffer pixel.

    cover fills the framebuffer and crops the overhang, contain fits inside it with black bars, stretch fills it
    with independent x and y scales. An exact match is 1:1 with no offset, which is the desktop case.
    """
    if guest_width <= 0 or guest_height <= 0:
        return 1.0, 1.0, 0.0, 0.0
    if guest_width == fb_width and guest_height == fb_height:
        return 1.0, 1.0, 0.0, 0.0
    if fit == "stretch":
        return fb_width / guest_width, fb_height / guest_height, 0.0, 0.0
    pick = max if fit == "cover" else min
    scale_x = scale_y = pick(fb_width / guest_width, fb_height / guest_height)
    return scale_x, scale_y, (fb_width - guest_width * scale_x) / 2.0, (fb_height - guest_height * scale_y) / 2.0


def contain_geometry(guest_width: int, guest_height: int, fb_width: int, fb_height: int) -> tuple[int, int, int]:
    """The integer step and the left and top offsets render() uses for a contained frame."""
    step = 1
    while step < 16 and (guest_width // step > fb_width or guest_height // step > fb_height):
        step += 1
    draw_width, draw_height = guest_width // step, guest_height // step
    return step, max(0, (fb_width - draw_width) // 2), max(0, (fb_height - draw_height) // 2)


def to_guest(value: int, fb_width: int, fb_height: int, guest_width: int, guest_height: int,
             axis: int, fit: str = "contain", integer: bool = False) -> int:
    """The guest pixel a pointer value points at, through the same transform that places the picture.

    integer follows the contained frame render() draws for the QMP fallback; the VNC path scales every pixel
    through transform(), so it passes False.
    """
    fb_span = (fb_width if axis == ABS_X else fb_height) - 1
    guest_span = (guest_width if axis == ABS_X else guest_height) - 1
    if fb_span < 1 or guest_span < 1:
        return 0
    if integer and fit == "contain":
        step, left, top = contain_geometry(guest_width, guest_height, fb_width, fb_height)
        span = (guest_width // step if axis == ABS_X else guest_height // step) - 1
        offset = left if axis == ABS_X else top
        drawn = value * fb_span // ABS_MAX
        return max(0, min(guest_span, (max(0, min(span, drawn - offset))) * step))
    scale_x, scale_y, off_x, off_y = transform(guest_width, guest_height, fb_width, fb_height, fit)
    scale, offset = (scale_x, off_x) if axis == ABS_X else (scale_y, off_y)
    pixel = int((value * fb_span // ABS_MAX - offset) / scale) if scale else 0
    return max(0, min(guest_span, pixel))


def render(src: bytes, width: int, height: int, fb_width: int, fb_height: int, fit: str = "contain") -> bytes:
    """Scale a PPM frame (RGB) to the framebuffer (BGRX), as the QMP fallback path needs.

    contain picks the largest integer step that fits and centres the frame on black, which is what the old fallback
    did and what keeps a frame at this rate; cover and stretch take the general per-pixel path.
    """
    if fit == "contain" and width > 0 and height > 0:
        step, left, top = contain_geometry(width, height, fb_width, fb_height)
        draw_width, draw_height = width // step, height // step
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
    frame = bytearray(fb_width * fb_height * 4)
    scale_x, scale_y, off_x, off_y = transform(width, height, fb_width, fb_height, fit)
    stride = fb_width * 4
    for y in range(fb_height):
        source_y = int((y - off_y) / scale_y) if scale_y else 0
        if source_y < 0 or source_y >= height:
            continue
        source_row = src[source_y * width * 3:(source_y + 1) * width * 3]
        out = bytearray(stride)
        for x in range(fb_width):
            source_x = int((x - off_x) / scale_x) if scale_x else 0
            if source_x < 0 or source_x >= width:
                continue
            i = source_x * 3
            out[x * 4:x * 4 + 4] = bytes((source_row[i + 2], source_row[i + 1], source_row[i], 0))
        frame[y * stride:(y + 1) * stride] = out
    return bytes(frame)


def blit_rect(shadow, guest_width: int, guest_height: int, rect: tuple[int, int, int, int],
              target, fb_width: int, fb_height: int,
              scale_x: float, scale_y: float, off_x: float, off_y: float) -> None:
    """Write one dirty guest rectangle to the framebuffer shadow, scaled and clipped by the transform.

    The target is the mmap of /dev/fb0: writes go into the driver's shadow buffer, and the caller flushes the
    mapping afterwards, which makes the bochs driver copy the damaged pages to the VGA memory.
    """
    rx, ry, rw, rh = rect
    x0 = max(0, int(math.floor(rx * scale_x + off_x)))
    x1 = min(fb_width, int(math.ceil((rx + rw) * scale_x + off_x)))
    y0 = max(0, int(math.floor(ry * scale_y + off_y)))
    y1 = min(fb_height, int(math.ceil((ry + rh) * scale_y + off_y)))
    if x0 >= x1 or y0 >= y1:
        return
    stride = fb_width * 4
    if scale_x == 1.0 and scale_y == 1.0 and off_x == 0.0 and off_y == 0.0:
        for row in range(rh):
            source = (ry + row) * guest_width * 4 + rx * 4
            offset = (ry + row) * stride + rx * 4
            target[offset:offset + rw * 4] = shadow[source:source + rw * 4]
        return
    for y in range(y0, y1):
        source_y = int((y - off_y) / scale_y) if scale_y else 0
        if source_y < ry:
            source_y = ry
        if source_y >= ry + rh:
            source_y = ry + rh - 1
        out = bytearray((x1 - x0) * 4)
        for x in range(x0, x1):
            source_x = int((x - off_x) / scale_x) if scale_x else 0
            if source_x < rx:
                source_x = rx
            if source_x >= rx + rw:
                source_x = rx + rw - 1
            i = (source_y * guest_width + source_x) * 4
            o = (x - x0) * 4
            out[o:o + 4] = shadow[i:i + 4]
        offset = y * stride + x0 * 4
        target[offset:offset + len(out)] = out


class Cursor:
    """A guest cursor sent by the RFB server as RichCursor, composited over the framebuffer at the pointer."""

    def __init__(self) -> None:
        self.width = 0
        self.height = 0
        self.pixels = b""
        self.mask = b""
        self.hot_x = 0
        self.hot_y = 0
        self.x = 0
        self.y = 0
        self.moved = False
        self.drawn = None

    def shape(self, width: int, height: int, pixels: bytes, mask: bytes, hot_x: int = 0, hot_y: int = 0) -> None:
        self.width, self.height, self.pixels, self.mask = width, height, pixels, mask
        self.hot_x, self.hot_y = hot_x, hot_y

    def move(self, x: int, y: int) -> None:
        self.x, self.y = x, y
        self.moved = True

    def restore(self, target) -> None:
        if self.drawn is None:
            return
        width, height, x0, y0, fb_width, saved = self.drawn
        stride = width * 4
        for row in range(height):
            offset = (y0 + row) * fb_width * 4 + x0 * 4
            target[offset:offset + stride] = saved[row * stride:(row + 1) * stride]
        self.drawn = None

    def draw(self, target, fb_width: int, fb_height: int, x: int, y: int) -> None:
        if self.width <= 0 or self.height <= 0 or not self.pixels:
            return
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(x + self.width, fb_width)
        y1 = min(y + self.height, fb_height)
        if x0 >= x1 or y0 >= y1:
            return
        mask_stride = (self.width + 7) // 8
        saved = bytearray()
        for row_y in range(y0, y1):
            row = bytearray()
            for col_x in range(x0, x1):
                i = (row_y * fb_width + col_x) * 4
                underlying = target[i:i + 4]
                saved.extend(underlying)
                lx, ly = col_x - x, row_y - y
                masked = self.mask[ly * mask_stride + lx // 8] >> (7 - (lx % 8)) & 1
                row.extend(self.pixels[(ly * self.width + lx) * 4:(ly * self.width + lx + 1) * 4] if masked else underlying)
            offset = (row_y * fb_width + x0) * 4
            target[offset:offset + len(row)] = row
        self.drawn = (x1 - x0, y1 - y0, x0, y0, fb_width, bytes(saved))


class Rfb:
    """A minimal RFB client: dirty rectangles to /dev/fb0 and keys and absolute pointer back on one connection."""

    def __init__(self, host: str = VNC_HOST, port: int = VNC_PORT, fb: str = FB) -> None:
        self.sock = socket.create_connection((host, port), 10)
        self.send_lock = threading.Lock()
        self._buffer = b""
        self.fit = "contain"
        self.fb_width, self.fb_height = fb_geometry(fb)
        version = self._read(12)
        if not version.startswith(b"RFB "):
            raise RuntimeError("not an RFB server")
        self._send(b"RFB 003.008\n")
        count = self._read(1)[0]
        types = self._read(count)
        if 1 not in types:
            raise RuntimeError("the VNC server wants authentication (security types %s)" % list(types))
        self._send(bytes([1]))
        result = struct.unpack(">I", self._read(4))[0]
        if result != 0:
            raise RuntimeError("VNC authentication failed")
        self._send(bytes([1]))  # ClientInit, shared
        self.width = struct.unpack(">H", self._read(2))[0]
        self.height = struct.unpack(">H", self._read(2))[0]
        self._read(16)  # the server's pixel format; the one we ask for is sent back with the encodings
        name_length = struct.unpack(">I", self._read(4))[0]
        self.name = self._read(name_length).decode("utf-8", "replace")
        self.absolute = False
        self.target_x = self.width // 2
        self.target_y = self.height // 2
        self.last_x = 0
        self.last_y = 0
        self.button_mask = 0
        self._set_pixel_format()
        self._set_encodings()
        # the first request is non-incremental: QEMU sends the current frame, then incremental requests carry
        # only the rectangles that changed
        self.request(0)
        self.sock.settimeout(None)   # the message loop waits with select instead, so a body read never times out

    def _read(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("the VNC server closed the connection")
            self._buffer += chunk
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def _send(self, data: bytes) -> None:
        with self.send_lock:
            self.sock.sendall(data)

    def _set_pixel_format(self) -> None:
        self._send(struct.pack(">Bxxx", MSG_SET_PIXEL_FORMAT) + RFB_PIXEL_FORMAT)

    def _set_encodings(self) -> None:
        self._send(struct.pack(">BxH", MSG_SET_ENCODINGS, len(ENCODINGS)) +
                   b"".join(struct.pack(">i", encoding) for encoding in ENCODINGS))

    def request(self, incremental: int = 1) -> None:
        self._send(struct.pack(">BBHHHH", MSG_FB_UPDATE_REQUEST, incremental, 0, 0, self.width, self.height))

    def key(self, code: int, down: bool) -> None:
        keysym = KEYSYMS.get(code)
        if keysym is not None:
            self._send(struct.pack(">BBxxI", MSG_KEY_EVENT, int(bool(down)), keysym))

    def _pointer(self) -> None:
        if self.absolute:
            x, y = self.target_x, self.target_y
        else:
            delta_x = self.target_x - self.last_x
            delta_y = self.target_y - self.last_y
            x = max(0, min(0xFFFF, RELATIVE_ORIGIN + delta_x))
            y = max(0, min(0xFFFF, RELATIVE_ORIGIN + delta_y))
        self.last_x, self.last_y = self.target_x, self.target_y
        self._send(struct.pack(">BBHH", MSG_POINTER_EVENT, self.button_mask, x, y))

    def abs(self, axis: int, value: int) -> None:
        pixel = to_guest(value, self.fb_width, self.fb_height, self.width, self.height, axis, self.fit)
        if axis == ABS_X:
            self.target_x = pixel
        else:
            self.target_y = pixel
        self._pointer()

    def rel(self, axis: int, value: int) -> None:
        span = (self.width if axis == REL_X else self.height) - 1
        if axis == REL_X:
            self.target_x = max(0, min(span, self.target_x + value))
        else:
            self.target_y = max(0, min(span, self.target_y + value))
        self._pointer()

    def button(self, code: int, down: bool) -> None:
        bit = _BUTTON_BITS.get(code)
        if bit is None:
            return
        self.button_mask = (self.button_mask | bit) if down else (self.button_mask & ~bit)
        self._pointer()

    def next_update(self) -> list:
        """Read one FramebufferUpdate and return its rectangles; server messages we do not use are skipped."""
        while True:
            if not self._buffer and not select.select([self.sock], [], [], 0.05)[0]:
                raise socket.timeout("no RFB message")   # between messages only, never inside one
            kind = self._read(1)[0]
            if kind == MSG_FB_UPDATE:
                break
            if kind == 1:  # SetColourMapEntries
                _, _, count = struct.unpack(">BHH", self._read(5))
                self._read(count * 6)
            elif kind == 2:  # Bell
                continue
            elif kind == 3:  # ServerCutText
                length = struct.unpack(">xxxI", self._read(7))[0]
                self._read(length)
            else:
                raise RuntimeError("unknown RFB server message %d" % kind)
        rectangles = []
        count = struct.unpack(">xH", self._read(3))[0]
        for _ in range(count):
            x, y, width, height, encoding = struct.unpack(">HHHHi", self._read(12))
            if encoding == ENC_RAW:
                rectangles.append(("raw", x, y, width, height, self._read(width * height * 4)))
            elif encoding == ENC_COPYRECT:
                source_x, source_y = struct.unpack(">HH", self._read(4))
                rectangles.append(("copy", x, y, width, height, source_x, source_y))
            elif encoding == ENC_DESKTOPRESIZE:
                rectangles.append(("size", width, height))
            elif encoding == ENC_POINTER_POS:
                rectangles.append(("pos", x, y))
            elif encoding == ENC_POINTER_TYPE:
                self.absolute = bool(x)
                self.last_x = self.last_y = 0
                rectangles.append(("type", bool(x)))
            elif encoding == ENC_RICH_CURSOR:
                pixels = self._read(width * height * 4)
                mask = self._read(((width + 7) // 8) * height)
                rectangles.append(("cursor", width, height, pixels, mask, x, y))
            else:
                raise RuntimeError("unknown RFB encoding %d" % encoding)
        return rectangles


def clear_framebuffer(target, fb_width: int, fb_height: int) -> None:
    target[0:fb_width * fb_height * 4] = bytes(fb_width * fb_height * 4)


def show_rfb(rfb: Rfb, target, fit: str = "contain") -> None:
    """Apply RFB dirty rectangles to the framebuffer and keep the guest cursor composited at the pointer."""
    fb_width, fb_height = rfb.fb_width, rfb.fb_height
    guest_width, guest_height = rfb.width, rfb.height
    shadow = bytearray(guest_width * guest_height * 4)
    scale_x, scale_y, off_x, off_y = transform(guest_width, guest_height, fb_width, fb_height, fit)
    cursor = Cursor()
    cursor_at = None
    last_target = None
    clear_framebuffer(target, fb_width, fb_height)
    target.flush()
    while True:
        try:
            rectangles = rfb.next_update()
        except socket.timeout:
            rectangles = []
        touched = False
        resized = False
        for rectangle in rectangles:
            kind = rectangle[0]
            if kind == "size":
                if cursor.drawn:
                    cursor.restore(target)
                guest_width, guest_height = rectangle[1], rectangle[2]
                rfb.width, rfb.height = guest_width, guest_height
                shadow = bytearray(guest_width * guest_height * 4)
                scale_x, scale_y, off_x, off_y = transform(guest_width, guest_height, fb_width, fb_height, fit)
                # a resize leaves the old frame on the framebuffer; clear it and ask for a full frame, or the
                # first incremental update paints only the rectangles that changed over stale pixels
                clear_framebuffer(target, fb_width, fb_height)
                resized = True
                touched = True
            elif kind == "raw":
                _, x, y, width, height, pixels = rectangle
                if cursor.drawn:
                    cursor.restore(target)
                for row in range(height):
                    start = (y + row) * guest_width * 4 + x * 4
                    shadow[start:start + width * 4] = pixels[row * width * 4:(row + 1) * width * 4]
                blit_rect(shadow, guest_width, guest_height, (x, y, width, height), target,
                          fb_width, fb_height, scale_x, scale_y, off_x, off_y)
                touched = True
            elif kind == "copy":
                _, x, y, width, height, source_x, source_y = rectangle
                if cursor.drawn:
                    cursor.restore(target)
                rows = [bytes(shadow[(source_y + row) * guest_width * 4 + source_x * 4:
                                     (source_y + row) * guest_width * 4 + (source_x + width) * 4])
                        for row in range(height)]
                for row, data in enumerate(rows):
                    start = (y + row) * guest_width * 4 + x * 4
                    shadow[start:start + width * 4] = data
                blit_rect(shadow, guest_width, guest_height, (x, y, width, height), target,
                          fb_width, fb_height, scale_x, scale_y, off_x, off_y)
                touched = True
            elif kind == "cursor":
                cursor.shape(rectangle[1], rectangle[2], rectangle[3], rectangle[4], rectangle[5], rectangle[6])
                touched = True
            elif kind == "pos":
                cursor.move(rectangle[1], rectangle[2])
                touched = True
        rfb.request(0 if resized else 1)
        # the server's PointerPos wins until the pointer we inject moves; a stale position never sticks
        pointer = (rfb.target_x, rfb.target_y)
        if pointer != last_target:
            cursor.moved = False
            last_target = pointer
        pos_x, pos_y = (cursor.x, cursor.y) if cursor.moved else pointer
        dot_x = int(pos_x * scale_x + off_x)
        dot_y = int(pos_y * scale_y + off_y)
        if touched or (cursor.width and cursor_at != (dot_x, dot_y)) or cursor.drawn is not None:
            cursor.restore(target)
            if cursor.width:
                cursor.draw(target, fb_width, fb_height, dot_x - cursor.hot_x, dot_y - cursor.hot_y)
                cursor_at = (dot_x, dot_y)
            touched = True
        if touched:
            target.flush()


def show_qmp(qmp: Qmp, target, fps: float, fit: str = "contain") -> None:
    path = "/dev/shm/osx-console.ppm"
    fb_width, fb_height = qmp.fb_width, qmp.fb_height
    qmp.fit = fit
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
        qmp.guest_width, qmp.guest_height = width, height
        try:
            target[:] = render(pixels, width, height, fb_width, fb_height, fit)
            target.flush()
        except (OSError, ValueError) as error:
            print("console-fb: framebuffer write failed: %s" % error, flush=True)
            time.sleep(delay)
            continue
        elapsed = time.time() - started
        if elapsed < delay:
            time.sleep(delay - elapsed)


def read_ppm(path: str) -> tuple[int, int, bytes]:
    with open(path, "rb") as handle:
        data = handle.read()
    header = data.split(b"\n", 3)
    width, height = map(int, header[1].split())
    return width, height, header[3]


def find_device(pattern: str) -> str:
    matches = sorted(glob.glob(pattern))
    return matches[0] if matches else ""


def find_devices(pattern: str) -> list[str]:
    return sorted({os.path.realpath(path) for path in glob.glob(pattern)})


def abs_range(handle, axis: int) -> tuple[int, int]:
    """The device's ABS range (EVIOCGABS) so a tablet that does not report 0..32767 still maps to the QEMU range."""
    try:
        info = fcntl.ioctl(handle.fileno(), 0x80184540 + axis, b"\x00" * 24)
        _, low, high = struct.unpack("iii", info[:12])
        return low, high
    except OSError:
        return 0, ABS_MAX


def forward(sender, keyboard: str, mice) -> None:
    """Read evdev events and send them to the guest. The keyboard is required; the pointers are optional."""
    handles = []
    if keyboard:
        handles.append((open(keyboard, "rb", buffering=0), "key"))
    if isinstance(mice, str):
        mice = [mice] if mice else []
    for mouse in mice:
        if mouse:
            handles.append((open(mouse, "rb", buffering=0), "mouse"))
    for handle, role in handles:
        threading.Thread(target=_reader, args=(sender, handle, role), daemon=True).start()


def read_event(handle) -> bytes:
    """One full evdev record: read() on a device file can return short, and a dropped fragment loses a key."""
    raw = handle.read(24)
    while raw and len(raw) < 24:
        more = handle.read(24 - len(raw))
        if not more:
            break
        raw += more
    return raw


def _reader(sender, handle, role: str) -> None:
    low_x, high_x = abs_range(handle, ABS_X) if role == "mouse" else (0, ABS_MAX)
    low_y, high_y = abs_range(handle, ABS_Y) if role == "mouse" else (0, ABS_MAX)
    while True:
        raw = read_event(handle)
        if len(raw) < 24:
            return
        _, _, kind, code, value = struct.unpack("<qqHHi", raw)
        try:
            if kind == EV_KEY and role == "key":
                sender.key(code, value != 0)
            elif kind == EV_KEY and role == "mouse":
                if code in _BUTTON_BITS:
                    sender.button(code, value != 0)
            elif kind == EV_ABS and role == "mouse":
                low, high = (low_x, high_x) if code == ABS_X else (low_y, high_y)
                sender.abs(code, ABS_MAX * (value - low) // max(1, high - low))
            elif kind == EV_REL and role == "mouse":
                sender.rel(code, value)
        except (RuntimeError, OSError):
            return


def parse_args(argv: list[str]) -> dict:
    options = {"qmp": "", "vnc": "", "fb": FB, "fit": "contain", "vt": "/dev/tty1", "fps": 5.0,
               "keyboard": find_device(KEY_DEVICE_GLOB), "mouse": find_devices(MOUSE_DEVICE_GLOB)}
    args = list(argv)
    while args:
        flag = args.pop(0)
        if flag in ("--qmp", "--vnc", "--fb", "--fit", "--vt", "--keyboard", "--mouse", "--fps") and args:
            value = args.pop(0)
            options[flag.lstrip("-")] = float(value) if flag == "--fps" else value
    return options


def main() -> int:
    options = parse_args(sys.argv[1:])
    vnc = str(options["vnc"])
    if vnc and ":" in vnc:
        host, _, port = vnc.partition(":")
        vnc_host, vnc_port = host or VNC_HOST, int(port)
    else:
        vnc_host, vnc_port = VNC_HOST, int(vnc or VNC_PORT)
    if set_graphics_mode(str(options["vt"])):
        print("console-fb: vt in graphics mode", flush=True)
    # mmap the framebuffer: the bochs DRM fbdev is a shadow buffer whose dirty pages reach the VGA on msync,
    # which is what flush() does, so a dirty rectangle is one slice write plus one flush
    fb_path = str(options["fb"])
    fb_width, fb_height = fb_geometry(fb_path)
    fb_handle = os.open(fb_path, os.O_RDWR)
    target = mmap.mmap(fb_handle, fb_width * fb_height * 4, prot=mmap.PROT_READ | mmap.PROT_WRITE)
    if options["vnc"]:
        try:
            rfb = Rfb(vnc_host, vnc_port, fb_path)
            rfb.fit = str(options["fit"])
            print("console-fb: VNC %dx%d" % (rfb.width, rfb.height), flush=True)
            forward(rfb, str(options["keyboard"]), options["mouse"])
            show_rfb(rfb, target, str(options["fit"]))
            return 0
        except (OSError, RuntimeError, ValueError) as error:
            print("console-fb: VNC failed, falling back to QMP screendump: %s" % error, flush=True)
    if not options["qmp"]:
        print("console-fb: --qmp or --vnc is required", file=sys.stderr)
        return 2
    qmp = Qmp(str(options["qmp"]), fb_path)
    forward(qmp, str(options["keyboard"]), options["mouse"])
    show_qmp(qmp, target, float(options["fps"]), str(options["fit"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
