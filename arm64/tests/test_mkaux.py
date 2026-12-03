#!/usr/bin/env python3
"""Offline unit tests for lib/install/mkaux.py: the VZ header, the two NVRAM banks and the
ean storage with its aptk entry. Run: python3 -I tests/test_mkaux.py"""
import importlib.util
import os
import struct
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, "..", "lib", "install", path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mk = load("mkaux", "mkaux.py")
mb = load("mkbundle", "mkbundle.py")


def unescape(value):
    out = bytearray()
    i = 0
    while i < len(value):
        if value[i] == 0xFF:
            fill = 0xFF if value[i + 1] & 0x80 else 0
            out += bytes([fill]) * (value[i + 1] & 0x7F)
            i += 2
        else:
            out.append(value[i])
            i += 1
    return bytes(out)


def entries(part):
    out = {}
    for entry in part.split(b"\0"):
        if entry:
            key, _, value = entry.partition(b"=")
            out[key.decode()] = unescape(value)
    return out


def partitions(bank):
    found, o = {}, 0x20
    for _ in range(2):
        units = int.from_bytes(bank[o + 2:o + 4], "little")
        found[bank[o + 4:o + 16].rstrip(b"\0").decode()] = (bank[o], bank[o + 16:o + units * 16])
        o += units * 16
    return found


def main():
    assert mk.escape(b"\0" * 24) == b"\xff\x18", mk.escape(b"\0" * 24)
    assert mk.escape(b"\xff" * 24) == b"\xff\x98", mk.escape(b"\xff" * 24)
    assert unescape(mk.escape(bytes(range(256)))) == bytes(range(256))
    assert mk.boot_volume(mk.APFS_TYPE, mk.APFS_TYPE).split(":")[0] == "EF57347C-0000-AA11-AA11-00306543ECAC"

    sfr = b"IM4M" + bytes(5632)
    image = mk.trimmed(1234, sfr)
    assert len(image) == mk.SIZE
    for i, gen in ((0, 2), (1, 1)):
        bank = image[mk.NVRAM_AT + i * mk.BANK:mk.NVRAM_AT + (i + 1) * mk.BANK]
        assert bank[0] == 0x5A and bank[4:9] == b"nvram"
        assert bank[2:4] == b"\x02\x00" and bank[:4] == bytes.fromhex("5a820200")
        assert int.from_bytes(bank[0x10:0x14], "little") == zlib.adler32(bank[0x14:])
        assert int.from_bytes(bank[0x14:0x18], "little") == gen
        parts = partitions(bank)
        assert set(parts) == {"common", "system"}, parts.keys()
        common = entries(parts["common"][1])
        assert common["restore-outcome"] == b"initial_engine_success"
        system = entries(parts["system"][1])
        assert system["auto-boot"] == b"true" and system["bootdelay"] == b"0"
        assert len(system["boop-storage-nonces"]) == 7 * 16
        assert len(system["boop-storage-misc"]) == 24
        assert len(system["boot-volume"]) == 110
        assert system["boot-args"] == b""

    ean = image[mk.EAN_AT:mk.EAN_AT + mk.EAN_LEN]
    assert struct.unpack("<5I", ean[:20]) == (1, mk.EAN_MAGIC, 1, mk.EAN_LEN, mk.EAN_PAGE * 3)
    tag, off, slot, field, crc, zero = struct.unpack("<4sIIIII", ean[mk.EAN_ENTRIES_AT:mk.EAN_ENTRIES_AT + 24])
    assert tag == b"ktpa" and off == mk.EAN_PAGE and slot == mk.EAN_PAGE * 2 and field == 1 and zero == 0
    assert crc == zlib.crc32(bytes(sfr).ljust(mk.EAN_PAGE * 2, b"\0"))
    assert ean[mk.EAN_PAGE:mk.EAN_PAGE + len(sfr)] == sfr
    assert ean[mk.EAN_PAGE + len(sfr):mk.EAN_PAGE + slot].strip(b"\0") == b""
    assert struct.unpack("<I", ean[mk.EAN_HEADER_CRC_AT:mk.EAN_HEADER_CRC_AT + 4])[0] == \
        zlib.crc32(ean[:mk.EAN_HEADER_CRC_AT])

    full = mk.vz_header() + image
    assert full[:8] == mk.MAGIC and full[8:12] == (2).to_bytes(4, "little")
    assert full[0x10:0x14] == (1).to_bytes(4, "little")
    assert len(full) == mk.HEADER_LEN + mk.SIZE

    bundle = mb.newc([("apticket.der", sfr, 0o100644), ("nonce", b"n" * 32, 0o100644)])
    assert mk.cpio_member(bundle, "apticket.der") == sfr
    assert mk.cpio_member(bundle, "nonce") == b"n" * 32
    print("ok")


if __name__ == "__main__":
    main()
