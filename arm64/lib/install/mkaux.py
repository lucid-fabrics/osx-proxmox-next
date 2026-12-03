#!/usr/bin/env python3
# Write a vmapple auxiliary storage (aux.img) with no Mac: Virtualization.framework's
# 16 KiB header, NVRAM's two CHRP banks and the ean storage holding the SFR manifest.
#
# SPDX-License-Identifier: GPL-2.0-or-later
# usage: mkaux.py --out FILE --sfr FILE [--ecid N] [--trimmed]
#
# Layout: reims-restore's crates/reims-restore/src/aux_storage.rs, with the region offsets
# from the device tree (NVRAM 1 MiB at 0xA00000 as two 512 KiB banks, the ean storage 6 MiB
# at 0x1A00000). The SFR manifest is the restore bundle's apticket.der: the erase identity's
# ticket from TSS, which the restore writes through this file.
import argparse
import hashlib
import struct
import sys
import uuid
import zlib

SIZE = 32 << 20
HEADER_LEN = 16 << 10
MAGIC = bytes([0xA5, 0xD5, 0xB3, 0xFE, 0x97, 0xAD, 0x1D, 0x27])

NVRAM_AT = 0xA00000
BANK = 0x80000
COMMON_AT = 0x20
SYSTEM_AT = 0x60000

EAN_AT = 0x1A00000
EAN_LEN = 0x600000
EAN_MAGIC = 0xEAEAEAEA
EAN_ENTRIES_AT = 0x1EC
EAN_HEADER_CRC_AT = 0xFFC
EAN_PAGE = 0x1000
APTK_FIELD_0C = 1
APFS_TYPE = uuid.UUID("7c3457ef-0000-11aa-aa11-00306543ecac")

BOOP_STORAGE_MISC = bytearray(24)
BOOP_STORAGE_MISC[0] = 1
BOOP_STORAGE_MISC[1] = 1
BOOP_STORAGE_MISC[12] = 1
BOOP_STORAGE_MISC = bytes(BOOP_STORAGE_MISC)


def adler32(data):
    a, b = 1, 0
    for chunk in (data[i:i + 5552] for i in range(0, len(data), 5552)):
        for x in chunk:
            a += x
            b += a
        a %= 65521
        b %= 65521
    return (b << 16) | a


def guid_bytes(u):
    """A UUID in GPT's on-disk order: time fields little-endian, the rest big."""
    return (u.time_low.to_bytes(4, "little") + u.time_mid.to_bytes(2, "little") +
            u.time_hi_version.to_bytes(2, "little") +
            u.bytes[8:10] + u.bytes[10:16])


def as_stored(u):
    return str(uuid.UUID(bytes=guid_bytes(u))).upper()


def boot_volume(container, group):
    return "%s:%s:%s" % (as_stored(APFS_TYPE), as_stored(container), str(group).upper())


def escape(value):
    """NVRAM's value encoding: a run of up to 127 zero or 0xFF bytes is 0xFF, its count,
    with the top bit set for 0xFF; every other byte stays."""
    out = bytearray()
    i = 0
    while i < len(value):
        b = value[i]
        if b in (0, 0xFF):
            n = 1
            while i + n < len(value) and value[i + n] == b and n < 0x7F:
                n += 1
            out += bytes([0xFF, n | (0x80 if b == 0xFF else 0)])
            i += n
        else:
            out.append(b)
            i += 1
    return bytes(out)


def chrp_header(sig, name, length):
    h = bytearray(16)
    h[0] = sig
    h[2:4] = min(length // 16, 0xFFFF).to_bytes(2, "little")
    h[4:4 + len(name)] = name.encode()
    s = h[0]
    for x in h[2:16]:
        s += x
        s = (s & 0xFF) + (s >> 8)
    h[1] = s & 0xFF
    return h


def partition(buf, sig, name, entries):
    buf[:16] = chrp_header(sig, name, len(buf))
    o = 16
    for key, value in entries:
        entry = key.encode() + b"=" + escape(value) + b"\0"
        if o + len(entry) > len(buf):
            raise ValueError("%s partition has no room for %s" % (name, key))
        buf[o:o + len(entry)] = entry
        o += len(entry)


def policy_nonces(ecid):
    seed = ("snapintosh-aux-%d" % ecid).encode()
    return [hashlib.sha256(seed + b"nonce" + bytes([i])).digest()[:16] for i in range(7)]


def nvram(ecid):
    nonces = policy_nonces(ecid)
    container = uuid.UUID(bytes=hashlib.sha256(str(ecid).encode() + b"container").digest()[:16])
    group = uuid.UUID(bytes=hashlib.sha256(str(ecid).encode() + b"group").digest()[:16])
    common = [
        ("restore-perform-shutdown", b"SHUTDOWN"),
        ("restore-outcome", b"initial_engine_success"),
    ]
    system = [
        ("auto-boot", b"true"),
        ("boop-storage-nonces", b"".join(nonces)),
        ("boop-storage-misc", BOOP_STORAGE_MISC),
        ("boot-volume", boot_volume(container, group).encode()),
        ("boot-args", b""),
        ("bootdelay", b"0"),
    ]
    return common, system


def bank(common, system, generation):
    b = bytearray(BANK)
    b[:16] = chrp_header(0x5A, "nvram", 0x20)  # the bank header's size field is 2, not the bank length
    partition(memoryview(b)[COMMON_AT:SYSTEM_AT], 0x71, "common", common)
    partition(memoryview(b)[SYSTEM_AT:], 0x70, "system", system)
    b[0x14:0x18] = generation.to_bytes(4, "little")
    b[0x10:0x14] = adler32(b[0x14:]).to_bytes(4, "little")
    return b


def ean(sfr):
    slot = (len(sfr) + EAN_PAGE - 1) // EAN_PAGE * EAN_PAGE
    if slot == 0 or EAN_PAGE + slot > EAN_LEN:
        raise ValueError("an SFR manifest of %d bytes doesn't fit the ean storage" % len(sfr))
    end = EAN_PAGE + slot
    e = bytearray(end)
    e[EAN_PAGE:EAN_PAGE + len(sfr)] = sfr
    e[0:20] = struct.pack("<5I", 1, EAN_MAGIC, 1, EAN_LEN, end)
    tag = int.from_bytes(b"aptk", "big")
    crc = zlib.crc32(e[EAN_PAGE:end])
    e[EAN_ENTRIES_AT:EAN_ENTRIES_AT + 24] = struct.pack("<6I", tag, EAN_PAGE, slot,
                                                        APTK_FIELD_0C, crc, 0)
    e[EAN_HEADER_CRC_AT:EAN_HEADER_CRC_AT + 4] = struct.pack("<I", zlib.crc32(e[:EAN_HEADER_CRC_AT]))
    return bytes(e)


def trimmed(ecid, sfr):
    common, system = nvram(ecid)
    a = bytearray(SIZE)
    a[NVRAM_AT:NVRAM_AT + BANK] = bank(common, system, 2)
    a[NVRAM_AT + BANK:NVRAM_AT + 2 * BANK] = bank(common, system, 1)
    region = ean(sfr)
    a[EAN_AT:EAN_AT + len(region)] = region
    return bytes(a)


def vz_header():
    h = bytearray(HEADER_LEN)
    h[:8] = MAGIC
    h[8:12] = (2).to_bytes(4, "little")
    h[0x10:0x14] = (1).to_bytes(4, "little")
    return bytes(h)


def cpio_member(bundle, name):
    """A member of a newc cpio, the restore bundle's format."""
    o = 0
    while True:
        if bundle[o:o + 6] != b"070701":
            raise ValueError("not a newc cpio")
        f = [int(bundle[o + 6 + 8 * i:o + 14 + 8 * i], 16) for i in range(13)]
        size, nsz = f[6], f[11]
        member = bundle[o + 110:o + 110 + nsz - 1].decode()
        o += 110 + nsz
        o += -o % 4
        data = bundle[o:o + size]
        o += size
        o += -o % 4
        if member == name:
            return data
        if member == "TRAILER!!!":
            raise ValueError("no %s in the bundle" % name)


def main():
    ap = argparse.ArgumentParser(description="write a Mac-free vmapple auxiliary storage")
    ap.add_argument("--out", required=True)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sfr", help="the SFR manifest (an IM4M, the bundle's apticket.der)")
    src.add_argument("--sfr-bundle", help="the restore cpio, whose apticket.der is the manifest")
    ap.add_argument("--ecid", type=int, default=0, help="seed the nonces and UUIDs")
    ap.add_argument("--trimmed", action="store_true", help="write the 32 MiB QEMU image only")
    a = ap.parse_args()
    if a.sfr:
        sfr = open(a.sfr, "rb").read()
    else:
        sfr = cpio_member(open(a.sfr_bundle, "rb").read(), "apticket.der")
    image = trimmed(a.ecid, sfr)
    if not a.trimmed:
        image = vz_header() + image
    with open(a.out, "wb") as f:
        f.write(image)
    print("wrote %s %d bytes (ecid %d)" % (a.out, len(image), a.ecid))


if __name__ == "__main__":
    sys.exit(main())
