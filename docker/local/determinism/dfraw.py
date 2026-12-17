# AP_FLAKE8_CLEAN
"""Minimal raw DataFlash (.BIN) reader for byte-exact log comparison.

Keeps each record's raw payload bytes so two logs can be compared
bit-for-bit; decodes fields only on demand.

A copy of FC-PM's forensics-tools dfraw.py, with read_log's loop moved
into parse_bytes, each record's byte offset added to its tuple, and a
record whose FMT Length is below 3 resynced past like an unknown ID.
"""

import struct

FMT_ID = 128
HEAD = b"\xa3\x95"

FORMAT_TO_STRUCT = {
    "a": ("64s", None),
    "b": ("b", None),
    "B": ("B", None),
    "g": ("e", None),
    "h": ("h", None),
    "H": ("H", None),
    "i": ("i", None),
    "I": ("I", None),
    "f": ("f", None),
    "n": ("4s", None),
    "N": ("16s", None),
    "Z": ("64s", None),
    "c": ("h", 0.01),
    "C": ("H", 0.01),
    "e": ("i", 0.01),
    "E": ("I", 0.01),
    "L": ("i", 1.0e-7),
    "d": ("d", None),
    "M": ("b", None),
    "q": ("q", None),
    "Q": ("Q", None),
}


class Fmt:
    __slots__ = ("mid", "length", "name", "fmt", "cols", "st", "mults",
                 "time_off")

    def __init__(self, mid, length, name, fmt, cols):
        self.mid = mid
        self.length = length
        self.name = name
        self.fmt = fmt
        self.cols = cols
        self.st = struct.Struct("<" + "".join(FORMAT_TO_STRUCT[c][0] for c in fmt))
        self.mults = [FORMAT_TO_STRUCT[c][1] for c in fmt]
        self.time_off = None
        if cols and cols[0] == "TimeUS" and fmt and fmt[0] == "Q":
            self.time_off = 0

    def decode(self, payload):
        vals = list(self.st.unpack(payload[:self.st.size]))
        out = []
        for c, v, m in zip(self.fmt, vals, self.mults):
            if isinstance(v, bytes):
                v = v.rstrip(b"\x00").decode("latin-1")
            elif m is not None:
                v = v * m
            out.append(v)
        return dict(zip(self.cols, out))


def parse_bytes(data: bytes, tmax_us=None, slack_us=5_000_000) -> tuple[dict, list, int]:
    """Return (fmts_by_name, records, resyncs) where records is a list of
    (index, TimeUS or None, name, payload bytes, byte offset) in file order.

    Stops once a record's TimeUS exceeds tmax_us + slack_us.
    """
    fmts = {FMT_ID: Fmt(FMT_ID, 89, "FMT", "BBnNZ",
                        ["Type", "Length", "Name", "Format", "Columns"])}
    by_name = {"FMT": fmts[FMT_ID]}
    records = []
    pos = 0
    n = len(data)
    resyncs = 0
    idx = 0
    limit = None if tmax_us is None else tmax_us + slack_us
    while pos + 3 <= n:
        if data[pos] != 0xA3 or data[pos + 1] != 0x95:
            nxt = data.find(HEAD, pos + 1)
            if nxt < 0:
                break
            resyncs += 1
            pos = nxt
            continue
        mid = data[pos + 2]
        fm = fmts.get(mid)
        if fm is None or fm.length < 3:    # a Length below 3 would never advance: resync as for an unknown ID
            nxt = data.find(HEAD, pos + 1)
            if nxt < 0:
                break
            resyncs += 1
            pos = nxt
            continue
        end = pos + fm.length
        if end > n:
            break
        payload = data[pos + 3:end]
        if mid == FMT_ID:
            d = fm.decode(payload)
            cols = [c for c in d["Columns"].split(",") if c] if d["Columns"] else []
            nf = Fmt(d["Type"], d["Length"], d["Name"], d["Format"], cols)
            fmts[d["Type"]] = nf
            by_name[d["Name"]] = nf
            t = None
        else:
            t = None
            if fm.time_off is not None and len(payload) >= 8:
                t = struct.unpack_from("<Q", payload, 0)[0]
        records.append((idx, t, fm.name, payload, pos))
        idx += 1
        pos = end
        if limit is not None and t is not None and t > limit:
            break
    return by_name, records, resyncs


def read_log(path, tmax_us=None, slack_us=5_000_000):
    """parse_bytes of the file at path."""
    with open(path, "rb") as f:
        data = f.read()
    return parse_bytes(data, tmax_us, slack_us)
