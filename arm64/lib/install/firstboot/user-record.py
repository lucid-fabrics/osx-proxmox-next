#!/usr/bin/env python3
"""user-record: build the dslocal user plist with the password hash the login window checks.

usage: user-record.py --user U --out FILE [--uid N] [--gid N] [--generateduid GUID]
The password is read from stdin, never the command line. The record carries ShadowHashData, the binary plist
macOS writes for SALTED-SHA512-PBKDF2; a bare SALTED-SHA512-PBKDF2 dict (the earlier offline pass) is not read
by a login session on 26B131 and the typed password is rejected.

The single-user shell has no DirectoryService, so dscl -f cannot set the hash (eDSUnknownNodeName), and the
password must not wait for the guest sshd, which does not always answer.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import re
import sys
import uuid

ITERATIONS = 40000
SALT_BYTES = 32
ENTROPY_BYTES = 128
SHADOW_HASH = "SALTED-SHA512-PBKDF2"
LOGIN_SHELL = "/bin/zsh"
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# the authority string dscl writes: it tells authentication to read the hashes from ShadowHashData
AUTHORITY = ";ShadowHash;HASHLIST:<%s,SRP>" % SHADOW_HASH


def record(user: str, password: bytes, uid: int = 501, gid: int = 20, generateduid: str = "") -> dict:
    if not USER_RE.fullmatch(user):
        raise ValueError("invalid user %r" % user)
    if not password:
        raise ValueError("the password is empty")
    salt = os.urandom(SALT_BYTES)
    entropy = hashlib.pbkdf2_hmac("sha512", password, salt, ITERATIONS, ENTROPY_BYTES)
    hashed = {"entropy": entropy, "iterations": ITERATIONS, "salt": salt}
    shadow = plistlib.dumps({SHADOW_HASH: hashed}, fmt=plistlib.FMT_BINARY)
    return {
        "name": [user],
        "uid": [str(uid)],
        "gid": [str(gid)],
        "home": ["/Users/" + user],
        "shell": [LOGIN_SHELL],
        "realname": [user],
        "generateduid": [generateduid or str(uuid.uuid4()).upper()],
        "passwd": ["********"],
        "authentication_authority": [AUTHORITY],
        "ShadowHashData": [shadow],
        SHADOW_HASH: hashed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--uid", type=int, default=501)
    parser.add_argument("--gid", type=int, default=20)
    parser.add_argument("--generateduid", default="")
    args = parser.parse_args()
    password = sys.stdin.buffer.readline()
    if password.endswith(b"\n"):
        password = password[:-1]
    data = plistlib.dumps(record(args.user, password, args.uid, args.gid, args.generateduid),
                          fmt=plistlib.FMT_XML, sort_keys=True)
    with open(args.out, "wb") as handle:
        handle.write(data)
    os.chmod(args.out, 0o600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
