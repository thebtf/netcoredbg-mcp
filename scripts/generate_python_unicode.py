"""Generate the pinned Unicode 15.0 asset used by the managed Python-compatible regex engine.

Provenance: CPython 3.12.12 (unicodedata 15.0.0, _sre tables) plus unicode.org
NameAliases.txt (https://www.unicode.org/Public/15.0.0/ucd/NameAliases.txt).
Run with CPython 3.12.12: generate_python_unicode.py OUTPUT NameAliases.txt.
The product installs and runs the committed asset without invoking this tool.

Layout (little endian):
  "PYUNIZ\0\0" | u32 uncompressed length | zlib
  uncompressed: "PYUNI15\0" | u32 flagRuns | u32 lowerRuns | u32 nameCount | u32 blobLength | u32 extraCaseCount
    flags  : (varint gap, u8 value) * flagRuns   -- per-code-point \\w/\\s/\\d bits
    lowers : (varint gap, varint lower) * lowerRuns
    cases  : (varint lower, varint count, count * varint codePoint) * extraCaseCount
    names  : nameCount * (u32 blobOffset, u32 codePoint)
    blob   : utf-8 name bytes
"""
from __future__ import annotations

import hashlib
import importlib
import struct
import sys
import unicodedata
import zlib
from pathlib import Path

_sre = importlib.import_module("_sre")

FLAG_WORD, FLAG_SPACE, FLAG_DIGIT = 1, 2, 4
FLAG_ID_START, FLAG_ID_CONTINUE = 8, 16


def flags_for(cp: int) -> int:
    ch = chr(cp)
    value = 0
    # SRE_CATEGORY_UNI_WORD is Py_UNICODE_ISALNUM plus underscore.
    if ch.isalnum() or ch == "_":
        value |= FLAG_WORD
    if ch.isspace():
        value |= FLAG_SPACE
    if ch.isdecimal():
        value |= FLAG_DIGIT
    if ch.isidentifier():
        value |= FLAG_ID_START | FLAG_ID_CONTINUE
    elif ("a" + ch).isidentifier():
        value |= FLAG_ID_CONTINUE
    return value


def write_varint(out: bytearray, value: int) -> None:
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return


def main() -> None:
    target = Path(sys.argv[1])
    aliases = Path(sys.argv[2]).read_bytes()
    if hashlib.sha256(aliases).hexdigest() != "3e39509e8fae3e5d50ba73759d0b97194501d14a9c63107a6372a46b38be18e8":
        raise SystemExit("Unexpected NameAliases.txt: use the unmodified Unicode 15.0.0 file")
    if (sys.implementation.name, sys.version_info[:3], unicodedata.unidata_version) != (
        "cpython", (3, 12, 12), "15.0.0"
    ):
        raise SystemExit("Use CPython 3.12.12 with Unicode 15.0.0")

    from re._casefix import _EXTRA_CASES

    flags = bytearray()
    flag_runs = 0
    start = 0
    current = 0  # every surrogate stays at 0 and is never looked up
    for cp in range(0x110000):
        value = 0 if 0xD800 <= cp <= 0xDFFF else flags_for(cp)
        if value != current:
            write_varint(flags, cp - start)
            flags.append(current)
            flag_runs += 1
            start, current = cp, value
    write_varint(flags, 0x110000 - start)
    flags.append(current)
    flag_runs += 1

    lowers = bytearray()
    lower_runs = 0
    previous = -1
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        low = _sre.unicode_tolower(cp)
        if low != cp:
            write_varint(lowers, cp - previous - 1)
            write_varint(lowers, low)
            previous = cp
            lower_runs += 1

    names: dict[str, int] = {}
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        try:
            names[unicodedata.name(chr(cp))] = cp
        except ValueError:
            continue
    for line in aliases.decode("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(";")
        names[fields[1].strip()] = int(fields[0], 16)

    ordered = sorted(names.items())
    cases = bytearray()
    for lower, extras in sorted(_EXTRA_CASES.items()):
        write_varint(cases, lower)
        write_varint(cases, len(extras))
        for extra in extras:
            write_varint(cases, extra)
    blob = bytearray()
    entries = bytearray()
    offset = 0
    for name, cp in ordered:
        encoded = name.encode("utf-8")
        entries += struct.pack("<II", offset, cp)
        blob += encoded
        offset += len(encoded)

    payload = (
        struct.pack("<8sIIIII", b"PYUNI15\0", flag_runs, lower_runs, len(ordered), len(blob), len(_EXTRA_CASES))
        + bytes(flags)
        + bytes(lowers)
        + bytes(cases)
        + bytes(entries)
        + bytes(blob)
    )
    target.write_bytes(b"PYUNIZ\0\0" + struct.pack("<I", len(payload)) + zlib.compress(payload, 9))
    print(
        f"names={len(ordered)} flagRuns={flag_runs} lowerRuns={lower_runs} "
        f"payload={len(payload)} asset={target.stat().st_size}"
    )


if __name__ == "__main__":
    main()
