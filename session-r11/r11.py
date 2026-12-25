#!/usr/bin/python3
"""Revision 11 session checks, called by lib.sh and the step scripts; tested offline by test_r11.py.
Every subcommand is read-only and prints what it found; exit 0 means the check passed.

  guard-ok GUARD_JSON PROC RECORDED_INV MANAGER_INV MANAGER_PID WATTS
  status-ok STATUS_JSON PROC INV            fresh curve record of INV; prints cycle_seq
  recovered STATUS_JSON INV                 stopped, recovered, by INV
  rapl-cmp REFERENCE CURRENT [CAP_W]        equal to the reference, or equal except the package limits at CAP_W
  inhibit-review COPY PATTERN...            exactly these reasons, one line each
  rec-1b2 FILE                              the recorded 0x1B2 value (prints it)
  msr-1b2 MSR_PATH                          the current 0x1B2 value (prints it)
  t6 CYCLES INV MIN_S BOUNDARY_SEQ          T6r11 acceptance (exit 4: the log has not reached BOUNDARY_SEQ yet)
  guard-watts GUARD_JSON                    prints "mW window_s" from the guard record
  load-done JOURNAL_JSON START_US           the load's own "load complete" at least 289 s after its recorded start
                                            (the load counts 290 s in whole seconds of `date`); prints the seconds
"""
import bisect, json, math, os, re, statistics as st, struct, sys, time

FRESH_S = 3


def load(p):
    with open(p) as f:
        return json.load(f)


def alive_in(proc, pid, unit):
    try:
        with open(os.path.join(proc, str(pid), "cgroup")) as f:
            return f"/{unit}" in f.read()
    except OSError:
        return False


def fresh(rec, proc, unit):
    return 0 <= time.monotonic() - rec["mono"] < FRESH_S and alive_in(proc, rec["pid"], unit)


def guard_ok(path, proc, rec_inv, mgr_inv, mgr_pid, watts):
    g = load(path)
    return (rec_inv != "" and rec_inv == mgr_inv == g["invocation"] and mgr_pid not in ("", "0")
            and str(g["pid"]) == mgr_pid and fresh(g, proc, "prox-fan-guard.service") and g["ready"] is True
            and g["healthy"] is True and g.get("emergency") is None and g["guard_max_w"] == float(watts)
            and g["watts"] is not None and g["energy_age_s"] is not None and g["energy_age_s"] < 2)


def status_ok(path, proc, inv):
    s = load(path)
    ok = (s.get("invocation") == inv and s.get("mode") == "curve" and s.get("valid") is True
          and fresh(s, proc, "prox-fan.service") and s.get("cycle_dropped") == 0 and s.get("cycle_errors") == 0
          and isinstance(s.get("cycle_seq"), int) and not s.get("cycle_log_unavailable"))
    if ok:
        print(s["cycle_seq"])
    return ok


def recovered(path, inv):
    s = load(path)
    return s.get("mode") == "stopped" and s.get("recovered") is True and s.get("by") == inv


def flat(d, p=""):
    out = {}
    for k, v in d.items():
        if k in ("package_watts", "caps_missing"):
            continue
        out.update(flat(v, p + k + ".") if isinstance(v, dict) else {p + k: v})
    return out


PL_KEYS = {"pl1.watts", "pl1.raw", "pl2.watts", "pl2.raw", "msr_0x610",
           "zones.intel-rapl:0.long_term.power_limit_uw", "zones.intel-rapl:0.short_term.power_limit_uw"}
PL_MASK = ~(0x7FFF | (0x7FFF << 32))


def rapl_diff(ref, cur, cap=None):
    """The fields of two rapl records that differ; with a cap, except that the package limits must be exactly it."""
    a, b = flat(ref), flat(cur)
    skip = PL_KEYS if cap is not None else set()
    diff = {k: (a.get(k), b.get(k)) for k in sorted(set(a) | set(b)) if k not in skip and a.get(k) != b.get(k)}
    if cap is not None:
        w = float(cap)
        want = {"pl1.watts": w, "pl2.watts": w, "pl1.raw": round(w / b.get("pl1.unit_w", 0.125)),
                "pl2.raw": round(w / b.get("pl2.unit_w", 0.125)),
                "zones.intel-rapl:0.long_term.power_limit_uw": int(w * 1e6),
                "zones.intel-rapl:0.short_term.power_limit_uw": int(w * 1e6)}
        diff.update({k: (v, b.get(k)) for k, v in want.items() if b.get(k) != v})
        try:  # the MSR's other fields (enables, clamps, windows, lock) equal the reference's
            ma, mb = int(a["msr_0x610"], 16), int(b["msr_0x610"], 16)
            if ma & PL_MASK != mb & PL_MASK or mb & 0x7FFF != want["pl1.raw"] or (mb >> 32) & 0x7FFF != want["pl2.raw"]:
                diff["msr_0x610"] = (a["msr_0x610"], b["msr_0x610"])
        except (KeyError, TypeError, ValueError):
            diff["msr_0x610"] = (a.get("msr_0x610"), b.get("msr_0x610"))
    return diff


def rapl_cmp(ref_p, cur_p, cap=None):
    ref = load(ref_p)
    diff = rapl_diff(ref, load(cur_p), cap)
    print(f"fields {len(flat(ref))}; differences {diff}")
    return not diff


def inhibit_review(copy, pats):
    reasons = [l.split(" ", 1)[1] if " " in l else l for l in open(copy).read().splitlines()]
    used = set()
    for r in reasons:
        m = [i for i, p in enumerate(pats) if i not in used and re.fullmatch(p, r)]
        if not m:
            print(f"unexpected inhibit reason: {r}")
            return False
        used.add(m[0])
    if len(used) != len(pats):
        print(f"expected inhibit reasons missing: {[p for i, p in enumerate(pats) if i not in used]}")
        return False
    print(f"inhibit reviewed: {reasons}")
    return True


def rec_1b2(path):
    m = re.findall(r"0x1B2=(0x[0-9a-fA-F]+)", open(path).read())
    if len(m) != 1:
        print(f"{path}: {len(m)} recorded 0x1B2 values")
        return False
    print(hex(int(m[0], 16)))
    return True


def msr_1b2(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        os.lseek(fd, 0x1B2, os.SEEK_SET)  # the msr device reads the register at the file offset
        b = os.read(fd, 8)
    finally:
        os.close(fd)
    if len(b) != 8:
        return False
    print(hex(struct.unpack("<Q", b)[0]))
    return True


def guard_watts(path):
    g = load(path)
    if g.get("watts") is None or g.get("power_window_s") is None:
        return False
    print(int(round(g["watts"] * 1000)), g["power_window_s"])
    return True


def load_done(path, start_us):
    start = int(start_us)
    for line in open(path):
        e = json.loads(line)
        if e.get("MESSAGE") == "load complete":
            d = (int(e["__MONOTONIC_TIMESTAMP"]) - start) / 1e6
            print(f"{d:.1f}")
            return start > 0 and d >= 289
    print("no load complete record")
    return False


def admitted(load_json, ctl_json, start_us, n):
    """T7 outcome (b): the load invocation (started at start_us > 0) logged "workers started <n>" after its start,
    and the controller invocation then logged its end on the hot_c trip ("ending: <T>C >= hot_c: full speed")."""
    start = int(start_us)
    w = h = None
    for line in open(load_json):
        e = json.loads(line)
        if e.get("MESSAGE") == f"workers started {int(n)}" and int(e["__MONOTONIC_TIMESTAMP"]) > start:
            w = int(e["__MONOTONIC_TIMESTAMP"])
            break
    if w is not None:
        for line in open(ctl_json):
            e = json.loads(line)
            if re.fullmatch(r"ending: \d+C >= hot_c: full speed", str(e.get("MESSAGE"))) and int(e["__MONOTONIC_TIMESTAMP"]) > w:
                h = int(e["__MONOTONIC_TIMESTAMP"])
                break
    print(f"start {start} workers {w} trip {h}")
    return start > 0 and w is not None and h is not None


def t6(path, inv, min_s, boundary):
    """T6r11 acceptance over this invocation's records 1..boundary (r12 criteria, r13 144, r14 154)."""
    problems, recs = [], []
    for n, line in enumerate(open(path), 1):
        try:
            r = json.loads(line)
        except ValueError:
            problems.append(f"line {n} not JSON")
            continue
        if r.get("invocation") == inv:
            recs.append(r)
    if not recs or recs[-1]["seq"] < boundary:
        print(f"log reaches seq {recs[-1]['seq'] if recs else None}, boundary {boundary}")
        return 4
    recs = [r for r in recs if r["seq"] <= boundary]
    seq = [r["seq"] for r in recs]
    if seq != list(range(1, boundary + 1)):
        problems.append(f"sequence not 1..{boundary} ({len(seq)} records)")
    first = next((i for i, r in enumerate(recs) if r.get("mode") == "curve"), None)
    if first is None:
        print("never verified\nNUMERICAL CRITERIA FAIL")
        return 1
    cur = recs[first:]
    bad = [r["seq"] for r in cur if r.get("mode") != "curve" or r.get("valid") is not True
           or not isinstance(r.get("rpm"), (int, float)) or not isinstance(r.get("target_rpm"), (int, float))
           or not isinstance(r.get("obs_mono"), (int, float)) or not isinstance(r.get("temp_c"), (int, float))]
    if bad:
        problems.append(f"{len(bad)} curve-phase records not valid curve records (first seq {bad[0]})")
        badset = set(bad)
        cur = [r for r in cur if r["seq"] not in badset]
    if len(cur) < 2:
        print("too few curve records\nNUMERICAL CRITERIA FAIL")
        return 1
    m = [r["obs_mono"] for r in cur]
    gaps = [b - a for a, b in zip(m, m[1:])]
    if min(gaps) <= 0:
        problems.append("observation times not increasing")
    if max(gaps) > 2.5:
        problems.append(f"observation gap {max(gaps):.1f} s")
    span = m[-1] - m[0]
    if span < min_s:
        problems.append(f"curve span {span:.0f} s under {min_s:.0f} s")
    worst, worst_at, over, nwin = 0.0, None, 0, 0
    for i, r in enumerate(cur):
        if m[i] - m[0] < 300:
            continue
        j = bisect.bisect_right(m, m[i] - 300)
        win = cur[j:i + 1]
        nwin += 1
        mr = sum(x["rpm"] for x in win) / len(win)
        mt = sum(x["target_rpm"] for x in win) / len(win)
        d = abs(mr - mt) / mt
        over += d > 0.15
        if d > worst:
            worst, worst_at = d, (r.get("time"), round(mr), round(mt))
    sw, tsw, t, short = [], [], m[0] + 300, 0
    while t + 30 <= m[-1]:
        a, b = bisect.bisect_left(m, t), bisect.bisect_left(m, t + 30)
        w = cur[a:b]
        if len(w) < 27:
            short += 1
        else:
            sw.append(max(x["rpm"] for x in w) - min(x["rpm"] for x in w))
            tsw.append(max(x["target_rpm"] for x in w) - min(x["target_rpm"] for x in w))
        t += 30
    if short:
        problems.append(f"{short} 30 s windows with under 27 observations")
    if len(sw) < 50 and min_s >= 1800:
        problems.append(f"only {len(sw)} complete 30 s windows")
    nr = lambda v, q: sorted(v)[math.ceil(q * len(v)) - 1]
    med, p95 = (st.median(sw), nr(sw, 0.95)) if sw else (None, None)
    print(f"records {len(recs)} (seq 1-{boundary}), curve span {span:.0f} s, max gap {max(gaps):.1f} s, "
          f"transitions {cur[-1]['transitions'] - cur[0]['transitions']}")
    print(f"rolling 5-min windows {nwin}: worst tracking {worst:.1%} at {worst_at}; over 15 %: {over}")
    print(f"30 s windows {len(sw)}: fan peak-to-peak median {med} p95 {p95} (nearest rank); target peak-to-peak "
          f"median {st.median(tsw) if tsw else None} p95 {nr(tsw, 0.95) if tsw else None}")
    print(f"temperature {min(x['temp_c'] for x in cur)}-{max(x['temp_c'] for x in cur)} C; thermal-priority cycles "
          f"{sum(1 for x in cur if x.get('thermal_high'))}; mean fan {st.mean(x['rpm'] for x in cur):.0f}, "
          f"mean target {st.mean(x['target_rpm'] for x in cur):.0f}")
    for p in problems:
        print("EVIDENCE PROBLEM:", p)
    ok = not problems and nwin > 0 and worst <= 0.15 and med is not None and med <= 300 and p95 <= 600
    print("NUMERICAL CRITERIA", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(a):
    try:
        cmd = a[1]
        if cmd == "guard-ok":
            return 0 if guard_ok(*a[2:8]) else 1
        if cmd == "status-ok":
            return 0 if status_ok(*a[2:5]) else 1
        if cmd == "recovered":
            return 0 if recovered(*a[2:4]) else 1
        if cmd == "rapl-cmp":
            return 0 if rapl_cmp(*a[2:5]) else 1
        if cmd == "inhibit-review":
            return 0 if inhibit_review(a[2], a[3:]) else 1
        if cmd == "rec-1b2":
            return 0 if rec_1b2(a[2]) else 1
        if cmd == "msr-1b2":
            return 0 if msr_1b2(a[2]) else 1
        if cmd == "guard-watts":
            return 0 if guard_watts(a[2]) else 1
        if cmd == "load-done":
            return 0 if load_done(*a[2:4]) else 1
        if cmd == "admitted":
            return 0 if admitted(*a[2:6]) else 1
        if cmd == "t6":
            return t6(a[2], a[3], float(a[4]), int(a[5]))
    except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
        print(f"r11.py {a[1:2]}: {e!r}")
        return 1
    print(f"r11.py: unknown command {a[1:2]}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
