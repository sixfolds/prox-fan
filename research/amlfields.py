"""Minimal AML scanner: list OperationRegions and the named fields in each Field/IndexField.

Usage: python amlfields.py <table> [name ...]   (names filter the field output)
Read-only analysis of a copied ACPI table; no decompiler needed.
"""
import sys

SPACES = {0: "SystemMemory", 1: "SystemIO", 2: "PCI_Config", 3: "EmbeddedControl", 4: "SMBus",
          5: "SystemCMOS", 6: "PciBarTarget", 7: "IPMI", 8: "GPIO", 9: "GenericSerialBus", 10: "PCC"}


def pkglen(b, i):
    lead = b[i]
    n = lead >> 6
    if n == 0:
        return lead & 0x3F, i + 1
    v = lead & 0x0F
    for k in range(n):
        v |= b[i + 1 + k] << (4 + 8 * k)
    return v, i + 1 + n


def namestring(b, i):
    s = ""
    while b[i] in (0x5C, 0x5E):  # root / parent prefix
        s += chr(b[i]); i += 1
    if b[i] == 0x2E:  # DualNamePrefix
        segs, i = 2, i + 1
    elif b[i] == 0x2F:  # MultiNamePrefix
        segs, i = b[i + 1], i + 2
    elif b[i] == 0x00:
        return s, i + 1
    else:
        segs = 1
    parts = []
    for _ in range(segs):
        parts.append(b[i:i + 4].decode("ascii", "replace")); i += 4
    return s + ".".join(parts), i


def integer(b, i):
    op = b[i]
    if op == 0x00: return 0, i + 1
    if op == 0x01: return 1, i + 1
    if op == 0xFF: return 0xFFFFFFFF, i + 1
    if op == 0x0A: return b[i + 1], i + 2
    if op == 0x0B: return int.from_bytes(b[i + 1:i + 3], "little"), i + 3
    if op == 0x0C: return int.from_bytes(b[i + 1:i + 5], "little"), i + 5
    if op == 0x0E: return int.from_bytes(b[i + 1:i + 9], "little"), i + 9
    return None, i  # a non-constant TermArg; caller reports it as dynamic


def fieldlist(b, i, end):
    """Yield (name, bit_offset, bit_width) for named fields."""
    bit = 0
    while i < end:
        c = b[i]
        if c == 0x00:  # ReservedField
            n, i = pkglen(b, i + 1); bit += n
        elif c == 0x01:  # AccessField
            i += 3
        elif c == 0x03:  # ExtendedAccessField
            i += 4
        elif c == 0x02:  # ConnectField: skip NameString or BufferData conservatively
            _, i = namestring(b, i + 1)
        elif 0x41 <= c <= 0x5F:
            name = b[i:i + 4].decode("ascii", "replace")
            n, i = pkglen(b, i + 4)
            yield name, bit, n
            bit += n
        else:
            return


def scan(path, want):
    b = open(path, "rb").read()
    regions = {}
    i = 36  # skip table header
    while True:
        j = b.find(b"\x5b\x80", i)
        if j < 0: break
        try:
            name, k = namestring(b, j + 2)
            space = b[k]
            off, k2 = integer(b, k + 1)
            ln, _ = integer(b, k2) if off is not None else (None, k2)
            if len(name.split(".")[-1]) == 4 and space in SPACES:
                regions.setdefault(name.split(".")[-1], []).append((SPACES[space], off, ln, j))
        except Exception:
            pass
        i = j + 2
    print("== OperationRegions (EC/SMBus/IO only)")
    for n, lst in sorted(regions.items()):
        for sp, off, ln, pos in lst:
            if sp in ("EmbeddedControl", "SMBus", "SystemIO"):
                print(f"{n:6} {sp:16} off={off if off is None else hex(off)} len={ln if ln is None else hex(ln)} @0x{pos:x}")
    i = 36
    print("== Fields")
    while True:
        j = b.find(b"\x5b\x81", i)
        if j < 0: break
        try:
            plen, k = pkglen(b, j + 2)
            end = j + 2 + plen
            rname, k = namestring(b, k)
            flags = b[k]
            fields = list(fieldlist(b, k + 1, end))
            short = rname.split(".")[-1]
            sp = regions.get(short, [("?",)])[0][0]
            hit = [f for f in fields if not want or f[0] in want]
            if hit and (want or sp in ("EmbeddedControl", "SMBus")):
                print(f"-- Field({rname}) space={sp} flags=0x{flags:02x} @0x{j:x}")
                for n, bo, w in hit:
                    print(f"   {n} byte=0x{bo // 8:02x} bit={bo % 8} width={w}")
        except Exception:
            pass
        i = j + 2


if __name__ == "__main__":
    scan(sys.argv[1], set(sys.argv[2:]))
