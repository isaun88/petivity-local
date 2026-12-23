#!/usr/bin/env python3
"""Patch the stock feeder binary's built-in CA PEM slots with a compact local CA.

The stock MQTT client verifies the broker cert against a CA certificate compiled
into the feeder binary (BIO_new_mem_buf on a built-in PEM), not against
/oem/usr/lib/AmazonRootCA1.pem.  The binary contains two identical copies of
AmazonRootCA1.pem, each in a 1192-byte slot (1188-byte PEM incl. trailing
newline + NUL + 3 zero padding bytes).  A local ECDSA P-256 CA PEM (~631 bytes)
fits in the same slot.

Usage:
  python patch_builtin_ca.py <original_feeder> <local_ca_pem> <output_feeder>
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

PEM_RE = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n.*?-----END CERTIFICATE-----\r?\n", re.DOTALL)


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__)
        return 2
    src = Path(sys.argv[1]).read_bytes()
    ca = Path(sys.argv[2]).read_bytes()
    out_path = Path(sys.argv[3])

    if not ca.startswith(b"-----BEGIN CERTIFICATE-----\n") or not ca.rstrip().endswith(b"-----END CERTIFICATE-----"):
        print("ERROR: local CA is not a single PEM certificate", file=sys.stderr)
        return 1
    if not ca.endswith(b"\n"):
        ca += b"\n"

    matches = list(PEM_RE.finditer(src))
    if not matches:
        print("ERROR: no embedded PEM certificates found in binary", file=sys.stderr)
        return 1

    patched = bytearray(src)
    regions = []
    for m in matches:
        start, end = m.start(), m.end()
        orig_len = end - start
        # slot: original PEM + NUL terminator + 3-byte alignment padding
        slot_len = orig_len + 4
        if patched[start + orig_len:start + slot_len] != b"\x00" * 4:
            print(f"ERROR: expected 4 zero padding bytes after PEM at {start:#x}", file=sys.stderr)
            return 1
        if len(ca) + 1 > slot_len:
            print(f"ERROR: local CA ({len(ca)} bytes) does not fit slot at {start:#x} ({slot_len} bytes)", file=sys.stderr)
            return 1
        block = ca + b"\x00" * (slot_len - len(ca))
        patched[start:start + slot_len] = block
        regions.append((start, start + slot_len))
        print(f"replacing embedded PEM at file offset {start:#x} ({orig_len} bytes) in slot {slot_len} bytes")

    # Ensure only bytes inside the patched slots changed.
    changed = [i for i in range(len(src)) if src[i] != patched[i]]
    assert changed, "nothing changed?"
    for i in changed:
        if not any(a <= i < b for a, b in regions):
            print(f"ERROR: change escaped slot at {i:#x}", file=sys.stderr)
            return 1

    out_path.write_bytes(patched)
    print(f"wrote {out_path} ({len(patched)} bytes)")
    print(f"original sha256: {hashlib.sha256(src).hexdigest()}")
    print(f"patched  sha256: {hashlib.sha256(bytes(patched)).hexdigest()}")
    # sanity: all embedded cases are now our CA
    found = list(PEM_RE.finditer(bytes(patched)))
    print(f"embedded PEMs after patch: {len(found)}")
    for m in found:
        print("  at", hex(m.start()), "len", m.end() - m.start(), "matches CA:", m.group(0) == ca)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
