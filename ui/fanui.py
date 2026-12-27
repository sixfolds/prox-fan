#!/usr/bin/env python3
"""A local web page for prox-fan: watch the fan and the temperature live, and work on the fan curve.

  py -3 ui/fanui.py                 start it with ui.json (see ui/README.md) and print the address
  py -3 ui/fanui.py --fake          the same page with a pretend machine: nothing is sent anywhere

It listens on 127.0.0.1, and with `listen` on one more address for the devices in `allow` only. It holds an SSH key of the machine, so every request is checked, only the fixed commands in
Ssh.command can be sent, and no text from a request reaches a shell.
"""
import argparse
import bisect
import calendar
import contextlib
import csv
import datetime
import hmac
import importlib.machinery
import importlib.util
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


pf = load("prox_fan_ui", os.path.join(HERE, "..", "bin", "prox-fan"))  # the controller's own checks and calculation, never its hardware
pf.log = lambda msg: None
pf.qualify = lambda *a: []  # the replay drives no hardware, so there is none to check

STALE_S = 10         # a reading older than this is not live (they come every 3 s)
SILENT_S = 30        # a connection without any line for this long is closed and opened again
KEEP_S = 24 * 3600 + 300
GAP_S = 20           # no reading for this long: the replay starts again after it
CSV_HEAD = ["utc", "cpu_c", "fan_rpm", "power_w", "cpu_busy_pct", "override", "control", "target_rpm", "ema_c", "thermal_high", "cpu_max_c", "demand_rpm"]
CONTROLS = ("bios", "dell", "software", "unknown")
MODES = {"full": "Enabled", "dell": "Disabled"}
FAN_SETS = {"curve": "The curve is", "return": "The choice is"}  # what the machine's own `fan` saves
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src data:; " \
      "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
PAGE = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}


class Refused(Exception):
    """An answer for the person at the page; nothing was changed."""


# the machine

class Ssh:
    def __init__(self, host, key):
        if not re.fullmatch(r"[A-Za-z0-9_][\w.-]*@[\w.:-]+", host):
            raise ValueError("host must look like user@address")
        if not os.path.isfile(key):
            raise ValueError("the SSH key file does not exist")
        self.host, self.key, self.proc = host, key, None
        with open(os.path.join(HERE, "host.py"), encoding="utf-8") as f:
            self.source = f.read()

    @staticmethod
    def command(verb, *args):
        """The complete list of what can be sent. Every argument is one of these fixed words or a number."""
        ok = {"stream": not args, "sessions": not args,
              "session": len(args) == 1 and re.fullmatch(r"\d{1,3}", args[0]),
              "mode": args in (("Enabled",), ("Disabled",)), "software": args in (("on",), ("off",)),
              "return": args in (("on",), ("off",)),
              "curve": len(args) >= 2 and all(re.fullmatch(r"\d+(\.\d+)?:\d+(\.\d+)?", a) for a in args)}
        if not ok.get(verb):
            raise ValueError("not a known command")
        return " ".join([f"/usr/local/sbin/fan {verb}" if verb in FAN_SETS else f"python3 -u - {verb}", *args])

    def argv(self, command):
        return ["ssh", "-T", "-i", self.key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", self.host, command]

    def clean(self, text):
        return text.replace(self.key, "(key)").strip()

    def lines(self):
        """The live stream; ends with an OSError that says why."""
        p = self.proc = subprocess.Popen(self.argv(self.command("stream")), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        try:
            with contextlib.suppress(OSError):  # ssh ended at once: its own message below says why
                p.stdin.write(self.source)
                p.stdin.close()
            yield from p.stdout
            raise OSError((self.clean(p.stderr.read()).splitlines() or ["the connection ended"])[-1])
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
            p.stderr.close()

    def drop(self):
        if self.proc:
            self.proc.kill()

    def run(self, verb, *args):
        """(exit status, output, error text) of one command; status None if it is not known how it ended."""
        try:
            r = subprocess.run(self.argv(self.command(verb, *args)), input="" if verb in FAN_SETS else self.source,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=200)
        except subprocess.TimeoutExpired:
            return None, "", "no answer in time"
        return (None if r.returncode == 255 else r.returncode), r.stdout, self.clean(r.stderr)


# readings

def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def epoch(text):
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def number(v, lo, hi):
    """v as a number if it is a plausible one, else None: an unreadable value is never shown as one."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return (int(v) if v == int(v) else v) if lo <= v <= hi else None


def row(d):
    """One reading as [time, C, RPM, W, busy %, controller, RPM asked for, highest C since the one before], from a stream sample or a CSV line. ValueError if it has no time.
    What the software asks for can be more than the target of its curve, while it is hot."""
    control = d.get("control")
    if control not in CONTROLS:  # a log without that column: made while no fan software ran
        control = {"Enabled": "bios", "Disabled": "dell"}.get(d.get("override"), "unknown")
    try:
        t = epoch(d["utc"])
    except (KeyError, TypeError) as e:
        raise ValueError("no time") from e
    return [t, number(d.get("cpu_c"), 5, 125), number(d.get("fan_rpm"), 0, 20000), number(d.get("power_w"), 0, 1000),
            number(d.get("cpu_busy_pct"), 0, 100), control, number(d.get("demand_rpm") or d.get("target_rpm"), 0, 20000), number(d.get("cpu_max_c"), 5, 125)]


def csv_rows(lines, since):
    rows = []
    for d in csv.DictReader(lines):
        try:
            r = row(d)
        except ValueError:  # the line that was being written when it stopped
            continue
        if r[0] >= since:
            rows.append(r)
    return rows


def read_csv(path, since):
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return csv_rows(f, since)


def write_atomic(path, obj):
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
    os.replace(path + ".new", path)


class Live:
    """What the page shows: the last day of readings and the newest slow items."""
    def __init__(self, machine, data, history=()):
        self.machine, self.data, self.lock = machine, data, threading.Lock()
        self.rows, self.sample, self.slow, self.journal = [], None, None, []
        self.at = self.slow_at = None  # when the last reading and the last slow items arrived (monotonic)
        self.heard, self.error, self.bad_lines, self.stopped = time.monotonic(), "connecting", 0, False
        since = time.time() - KEEP_S
        for day in self.days():
            if epoch(f"{day}T23:59:59Z") >= since:
                self.rows += read_csv(self.day_file(day), since)
        for path in history:
            try:
                self.fill(read_csv(path, since))
            except OSError as e:
                print(f"history not loaded: {e.strerror}", file=sys.stderr)
        self.rows.sort(key=lambda r: r[0])

    def fill(self, rows):
        """Another log only fills the holes."""
        have = {r[0] // 6 + i for r in self.rows for i in (-1, 0, 1)}
        self.rows = sorted(self.rows + [r for r in rows if r[0] // 6 not in have], key=lambda r: r[0])

    def day_file(self, day):
        return os.path.join(self.data, f"samples-{day}.csv")

    def days(self):
        return sorted(m[1] for m in (re.fullmatch(r"samples-(\d{4}-\d\d-\d\d)\.csv", n) for n in os.listdir(self.data)) if m)

    def save(self, d):
        # shortcut: daily files (about 2 MB each) are never deleted; add a limit when the folder grows too large
        s, line = d.get("status") or {}, io.StringIO()
        out = csv.writer(line, lineterminator="\n")
        extra = [d.get("control"), s.get("target_rpm"), s.get("ema_c"), s.get("thermal_high"), d.get("cpu_max_c"), s.get("demand_rpm")]
        with open(self.day_file(d["utc"][:10]), "ab+") as f:
            end = f.seek(0, os.SEEK_END)
            if not end:
                out.writerow(CSV_HEAD)
            else:
                f.seek(end - 1)
                if f.read(1) != b"\n":  # an earlier run stopped in the middle of a line
                    line.write("\n")
            out.writerow([d.get(k) for k in CSV_HEAD[:6]] + extra)
            f.write(line.getvalue().encode())

    def take(self, line):
        """One line of the stream. A line that is not understood is counted and changes nothing."""
        try:
            d = json.loads(line)
            kind = d["type"]
            if kind == "sample":
                r = row(dict(d, **{k: (d.get("status") or {}).get(k) for k in ("target_rpm", "demand_rpm")}))
            elif kind == "past":
                rows = csv_rows(d["csv"].splitlines(), time.time() - KEEP_S)
        except (ValueError, KeyError, TypeError, AttributeError):
            self.bad_lines += 1
            return
        with self.lock:
            self.heard, self.error = time.monotonic(), None
            if kind == "sample":
                self.at, self.sample = self.heard, dict(d, cpu_c=r[1], fan_rpm=r[2], power_w=r[3], cpu_busy_pct=r[4], control=r[5])
                if not self.rows or r[0] > self.rows[-1][0]:
                    self.rows.append(r)
                del self.rows[:bisect.bisect_left(self.rows, r[0] - KEEP_S, key=lambda x: x[0])]
            elif kind == "slow":
                self.slow, self.slow_at = d, self.heard
            elif kind == "journal":
                self.journal = d.get("rows")
            elif kind == "past":
                self.fill(rows)
        if kind == "sample":
            try:
                self.save(d)
            except OSError as e:
                self.error = f"readings are not being saved: {e.strerror}"

    def follow(self):
        wait = 2
        while not self.stopped:
            self.heard = time.monotonic()
            try:
                for line in self.machine.lines():
                    self.take(line)
                    wait = 2
            except Exception as e:  # whatever it was: the page shows it as not live, and it tries again
                self.error = str(e) or type(e).__name__
            for _ in range(wait):
                if not self.stopped:
                    time.sleep(1)
            wait = min(30, wait * 2)

    def watch(self):
        """Ends a connection that is open but silent, so that follow() opens a new one."""
        while not self.stopped:
            time.sleep(5)
            if time.monotonic() - self.heard > SILENT_S:
                self.machine.drop()

    def now(self, since):
        with self.lock:
            clock = time.monotonic()
            age = None if self.at is None else round(clock - self.at, 1)
            return {"now": time.time(), "age": age, "live": age is not None and age <= STALE_S, "stale_s": STALE_S, "full_rpm": pf.FULL_RPM_MIN, "error": self.error,
                    "slow_age": None if self.slow_at is None else round(clock - self.slow_at, 1), "sample": self.sample, "slow": self.slow,
                    "rows": self.rows[bisect.bisect_right(self.rows, since, key=lambda x: x[0]):]}


def events(rows, run, changes):
    """What happened, newest first, as {t, kind, ...}: rests after heat and the end of the last run, changes of control in the readings, and what was changed from this page."""
    out, near = [], []
    for r in (run or {}).get("rests") or []:
        out.append({"t": stamp(r["time"]), "kind": "hot", "reason": r.get("reason"), "after": r.get("full_after_s")})
        if r.get("returned"):
            out.append({"t": stamp(r["returned"]), "kind": "back"})
    if run and run.get("end") is not None:
        out.append({"t": stamp(run["time"]), "kind": "end", "reason": run.get("reason")})
    near = [e["t"] for e in out]
    for a, b in zip(rows, rows[1:]):
        if a[5] != b[5] and not any(abs(b[0] - t) < 30 for t in near):  # those have a better reason already
            out.append({"t": b[0], "kind": b[5], "was": a[5]})
    for c in changes:
        out.append({"t": epoch(c["utc"]), "kind": "change", "what": c["what"], "message": c["message"], "output": c.get("output")})
    return sorted(out, key=lambda e: -e["t"])[:300]


def stamp(text):
    return datetime.datetime.fromisoformat(text).timestamp()


# the curve

def parse_curve(value):
    """A curve from a request as plain numbers, or Refused. Only the result of this is ever used."""
    if not isinstance(value, list) or not 2 <= len(value) <= 12:
        raise Refused("A curve needs 2 to 12 points.")
    curve = []
    for p in value:
        if not (isinstance(p, list) and len(p) == 2 and all(pf.is_num(x) for x in p)):
            raise Refused("Every point needs a temperature and a fan speed, as numbers.")
        if not (0 <= p[0] <= 110 and 0 <= p[1] <= 10000):
            raise Refused("Temperatures must be 0 to 110 C and fan speeds 0 to 10,000 RPM.")
        curve.append([int(x) if x == int(x) else round(x, 1) for x in p])
    return curve


def config(slow, curve=None):
    """The machine's settings with the project's defaults, as prox-fan reads them; with a `curve`, the everyday settings that `fan curve` would save."""
    own = (slow or {}).get("config") or {}
    cfg = dict(pf.DEFAULTS, **{k: v for k, v in own.items() if k in pf.DEFAULTS})
    if curve is None:
        return cfg
    return dict(pf.everyday(cfg) if cfg["levels"] else cfg, curve=curve)


def check(cfg):
    """Why prox-fan itself would refuse these settings, or None."""
    try:
        pf.validate(cfg)
    except (ValueError, TypeError, KeyError) as e:
        return str(e)


class Recorded:
    """In place of the hardware: the recorded temperature."""
    t = None

    def temp(self):
        return self.t

    def rpm(self):
        return 0  # the replay asks for a speed; it does not say what the fan does

    def get_ovr(self):
        return False


_replay = threading.Lock()


def replay(cfg, rows):
    """[[time, RPM asked for]] by the controller's own code (smoothing, thermal priority, curve, limits on change), run over recorded
    temperatures in its 1 s steps, with a straight line between readings. None marks a hole in the readings."""
    out, last, c = [], None, None
    with _replay:  # the module's clock is shared
        real, sim = pf.clock, [0.0]
        pf.clock = lambda: sim[0]
        try:
            for t, temp in ((r[0], r[1]) for r in rows if r[1] is not None):
                if last is None or t - last[0] > GAP_S:
                    if last:
                        out.append([last[0] + 1, None])
                    sim[0], hw = float(t), Recorded()
                    c = pf.Controller(hw, cfg, {})
                    c._write = lambda fn: False  # it asks for a speed and writes nothing
                    lo, hi = c.levels
                    c.cur_state, c.pos = hi[0], hi[1]
                    c.target = c.demand = min(max(pf.interp(cfg["curve"], temp), lo[1]), hi[1])  # as if it had been running
                    steps = [(t, temp)]
                else:
                    n = t - last[0]
                    steps = [(last[0] + i, last[1] + (temp - last[1]) * i / n) for i in range(1, n + 1)]
                for at, value in steps:
                    hw.t = value
                    dt, sim[0] = at - sim[0], float(at)
                    c.valid = c._read(sim[0], dt)
                    c._thermal(sim[0])
                    c._modulate(dt)
                out.append([t, round(c.demand)])
                last = (t, temp)
        finally:
            pf.clock = real
    return out


class Curves:
    """Presets, in the data folder. The draft belongs to each browser; one from before that is still given to it once."""
    def __init__(self, data):
        self.path, self.lock = os.path.join(data, "curves.json"), threading.Lock()
        self.saved = {"draft": None, "presets": {}}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.saved.update(json.load(f))

    def preset(self, name, curve):
        if not (isinstance(name, str) and 1 <= len(name.strip()) <= 40 and name.isprintable()):
            raise Refused("A preset needs a name of 1 to 40 letters.")
        with self.lock:
            if curve is None:
                self.saved["presets"].pop(name.strip(), None)
            else:
                self.saved["presets"][name.strip()] = curve
            write_atomic(self.path, self.saved)

    def builtin(self, slow):
        cfg = config(slow)
        out = {} if cfg["levels"] else {"Project default": pf.DEFAULTS["curve"]}  # slower than everyday use allows
        if slow and slow.get("config") is not None and (cfg["heat_yields"] or not cfg["levels"]):  # else none was saved: `fan on` takes the default of the version there
            out["On the machine now"] = cfg["curve"]
        if cfg["levels"]:
            lo, hi = sorted(l[1] for l in cfg["levels"])
            out["Quiet"] = pf.everyday_floor(cfg["levels"])  # the slowest that is allowed
            out["Balanced"] = pf.everyday(dict(cfg, heat_yields=False))["curve"]
            out["Cool"] = [[50, max(lo, 1500)], [58, max(lo, 2000)], [70, min(hi, 3650)], [74, hi]]
        return out

    @staticmethod
    def returns(slow):
        """Would the curve come back by itself after heat, by the machine's settings? None: not known."""
        cfg = config(slow)
        return pf.everyday(cfg)["auto_return"] if cfg["levels"] else None


# changes

class Changes:
    """The only things this program changes on the machine, one at a time, each written to changes.jsonl."""
    def __init__(self, machine, live, data):
        self.machine, self.live, self.path, self.busy = machine, live, os.path.join(data, "changes.jsonl"), threading.Lock()

    def log(self, what, result):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"utc": utc(time.time()), "what": what, **result}) + "\n")

    def recent(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path, encoding="utf-8") as f:
            return [json.loads(line) for line in f.read().splitlines()[-200:] if line.endswith("}")]

    def do(self, what, verb, *args):
        if not self.busy.acquire(blocking=False):
            raise Refused("Another change is still running. Wait for it to end.")
        try:
            rc, out, err = self.machine.run(verb, *args)
            result = self.judge(verb, args, rc, out, err)
            try:
                self.log(what, result)
            except OSError as e:
                result["message"] += f" It is not in the log here: {e.strerror}."
            return result
        finally:
            self.busy.release()

    @staticmethod
    def judge(verb, args, rc, out, err):
        """{ok, message, output}: what is known after the command."""
        lost = {"ok": False, "message": "It is not known whether this changed anything: the machine did not answer. Look at the live state.", "output": err, "unknown": True}
        if rc is None:
            return lost
        if verb in FAN_SETS:
            return {"ok": rc == 0, "output": (out + ("\n" if out and err else "") + err).strip(),
                    "message": f"{FAN_SETS[verb]} saved on the machine. It is used the next time the curve starts."
                    if rc == 0 else f"The `fan` command on the machine is older and has no `fan {verb}` yet. Nothing was changed." if rc == 2 else "The machine refused it. Nothing was changed."}
        try:
            r = json.loads(out)
        except ValueError:
            return lost
        if r.get("refused"):
            return {"ok": False, "message": f"Refused, nothing was changed: {r['refused']}.", "output": ""}
        if verb == "software":
            return {"ok": r["ok"], "output": r.get("output", ""), "message": r.get("error") or
                    (f"`fan {args[0]}` ended well." if r["ok"] else f"`fan {args[0]}` did not end well.")}
        read_back = r.get("after") or "nothing readable"
        text = f"Asked for {args[0]}. Reads back {read_back} (before: {r.get('before') or 'unreadable'})."
        if not r["ok"]:
            text = "The change is NOT confirmed. " + text
        return {"ok": r["ok"], "message": text, "output": r.get("error") or ""}


# the web server

class App:
    def __init__(self, machine, data, history=()):
        os.makedirs(data, exist_ok=True)
        self.machine, self.token = machine, secrets.token_urlsafe(32)
        self.live, self.curves = Live(machine, data, history), Curves(data)
        self.changes = Changes(machine, self.live, data)

    def start(self):
        for loop in (self.live.follow, self.live.watch):
            threading.Thread(target=loop, daemon=True).start()

    def stop(self):
        self.live.stopped = True
        self.machine.drop()

    def ask(self, verb, *args):
        rc, out, err = self.machine.run(verb, *args)
        try:
            return json.loads(out) if rc == 0 else {"error": err or "the machine did not answer"}
        except ValueError:
            return {"error": "the machine's answer was not understood"}

    def get(self, path, query):
        if path == "/api/now":
            m = re.fullmatch(r"since=(\d{1,12})", query)
            return self.live.now(int(m[1]) if m else 0)
        if path == "/api/curves":
            return dict(self.curves.saved, builtin=self.curves.builtin(self.live.slow), returns=self.curves.returns(self.live.slow))
        if path == "/api/journal":
            return {"rows": self.live.journal}
        if path == "/api/events":
            with self.live.lock:
                rows, slow = list(self.live.rows), self.live.slow or {}
            return {"events": events(rows, slow.get("last_run"), self.changes.recent())}
        if path == "/api/days":
            return {"days": self.live.days()}
        if path == "/api/sessions":
            return self.ask("sessions")
        m = re.fullmatch(r"/api/sessions/(\d{1,3})", path)
        return self.ask("session", m[1]) if m else None

    def judged(self, value):
        """The curve of a request as numbers, its settings, and why it is refused (None: it is good)."""
        curve = parse_curve(value)
        cfg = config(self.live.slow, curve)
        return curve, cfg, check(cfg)

    def post(self, path, body):
        if path == "/api/draft":
            curve, cfg, why = self.judged(body.get("curve"))
            answer, seconds = {"ok": why is None, "reason": why}, body.get("seconds")
            if why is None and pf.is_num(seconds):
                if cfg["levels"] is None:
                    answer["replay_note"] = "No replay: the machine's settings are not read yet, or the fan is not calibrated."
                else:
                    start = time.time() - min(seconds, KEEP_S)
                    with self.live.lock:
                        rows = [r for r in self.live.rows if r[0] >= start]
                    answer["replay"] = replay(cfg, rows)
            return answer
        if path == "/api/preset":
            curve = body.get("curve")
            if curve is not None:
                curve, _, why = self.judged(curve)
                if why:
                    raise Refused(f"Not saved: {why}.")
            self.curves.preset(body.get("name"), curve)
            return {"ok": True}
        if path == "/api/mode":
            name = body.get("mode")
            if name not in ("full", "dell"):
                raise Refused("Not a fan mode.")
            return self.changes.do("Fan mode: " + {"full": "Full speed", "dell": "Dell automatic"}[name], "mode", MODES[name])
        if path == "/api/curve":
            curve, _, why = self.judged(body.get("curve"))
            if why:
                raise Refused(f"Not sent to the machine: {why}.")
            points = [f"{t}:{r}" for t, r in curve]
            return self.changes.do("Save curve: " + " ".join(points), "curve", *points)
        if path == "/api/return":
            state = body.get("state")
            if state not in ("on", "off"):
                raise Refused("Not on or off.")
            return self.changes.do("After heat: " + {"on": "the curve comes back by itself", "off": "stay at full speed"}[state], "return", state)
        if path == "/api/software":
            state = body.get("state")
            if state not in ("on", "off"):
                raise Refused("Not on or off.")
            if state == "on":  # shortcut: refused outright, until revision 14 is approved to run without somebody watching it
                raise Refused("The curve may only be started in a watched run until it is approved.")
            return self.changes.do("Stop the curve: full speed", "software", state)
        return None


class Handler(BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version, timeout = "HTTP/1.1", "fanui", "", 60

    def log_message(self, *a):
        pass

    def answer(self, status, body, kind="application/json", extra=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for k, v in (("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), ("Content-Security-Policy", CSP), *extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, status, why):
        self.close_connection = True  # a body that was not read must not become the next request
        self.answer(status, {"ok": False, "message": why}, extra=[("Connection", "close")])

    def allowed(self):
        """The page's own requests only. Host stops DNS rebinding; Origin and the token stop other sites."""
        host, port = self.headers.get("Host", ""), self.server.server_address[1]
        if host not in [f"{name}:{port}" for name in self.server.names]:
            return False
        if self.command == "POST":
            return (self.headers.get("Origin") == f"http://{host}"
                    and hmac.compare_digest(self.headers.get("X-Token", "").encode(), self.server.app.token.encode()))
        return self.path == "/" or self.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none")

    def do_GET(self):
        if not self.allowed():
            return self.refuse(403, "This request is not from the page.")
        path, _, query = self.path.partition("?")
        app = self.server.app
        if path in PAGE:
            name, kind = PAGE[path]
            with open(os.path.join(HERE, name), "rb") as f:
                return self.answer(200, f.read().replace(b"{{TOKEN}}", app.token.encode()), kind)
        m = re.fullmatch(r"/csv/(\d{4}-\d\d-\d\d)", path)
        if m and m[1] in app.live.days():
            with open(app.live.day_file(m[1]), "rb") as f:
                return self.answer(200, f.read(), "text/csv", [("Content-Disposition", f'attachment; filename="samples-{m[1]}.csv"')])
        result = app.get(path, query)
        return self.refuse(404, "Not found.") if result is None else self.answer(200, result)

    def do_POST(self):
        if not self.allowed():
            return self.refuse(403, "This request is not from the page. Load the page again.")
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > 10_000:
            return self.refuse(413, "Too large.")
        try:
            body = json.loads(self.rfile.read(int(length)))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.refuse(400, "Not understood.")
        try:
            result = self.server.app.post(self.path, body)
        except Refused as e:
            return self.answer(409, {"ok": False, "message": str(e)})
        except OSError as e:
            return self.answer(500, {"ok": False, "message": f"This computer could not do that: {e.strerror}. Look at the live state."})
        return self.refuse(404, "Not found.") if result is None else self.answer(200, result)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = allow_reuse_port = False  # on Windows these would let a second program take the same port

    def __init__(self, app, port, address="127.0.0.1", allow=()):
        self.app, self.allow = app, frozenset(allow)
        self.names = (address, "localhost") if address == "127.0.0.1" else (address,)
        super().__init__((address, port), Handler)

    def verify_request(self, request, client_address):
        """On another address only the named devices and this computer itself get an answer; any other connection is closed unread."""
        own = self.server_address[0]
        ok = own == "127.0.0.1" or client_address[0] == own or client_address[0] in self.allow
        if not ok:
            print(f"refused: {client_address[0]} is not in allow", flush=True)
        return ok

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.bind(self.server_address)  # without HTTPServer's name lookup, which can take seconds
        self.server_address = self.socket.getsockname()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):  # a closed browser tab is no error
            super().handle_error(request, client_address)


def other_address(cfg):
    """(address, devices) of the settings `listen` and `allow`, or None. Both must be single, plain IPv4 addresses."""
    listen, allow = cfg.get("listen"), cfg.get("allow")
    if listen is None and allow is None:
        return None
    if not isinstance(allow, list) or not allow:
        raise ValueError("listen needs allow: the addresses of the devices that may open the page")
    for x in (listen, *allow):
        if ipaddress.IPv4Address(x).is_unspecified or not isinstance(x, str):
            raise ValueError("listen and allow need single addresses")
    return listen, allow


def find_config():
    """.tmp/proxfan/ui-data/ui.json in the nearest folder above this repository that has it."""
    folder = HERE
    while True:
        path = os.path.join(folder, ".tmp", "proxfan", "ui-data", "ui.json")
        if os.path.isfile(path) or os.path.dirname(folder) == folder:
            return path if os.path.isfile(path) else None
        folder = os.path.dirname(folder)


def main():
    a = argparse.ArgumentParser(description="Local web page for prox-fan.")
    a.add_argument("--config", help="settings file (see ui.example.json)")
    a.add_argument("--host", help="user@address of the machine")
    a.add_argument("--key", help="SSH key file")
    a.add_argument("--data", help="folder for the recorded readings, drafts and changes")
    a.add_argument("--port", type=int, help="default 8790")
    a.add_argument("--fake", action="store_true", help="a pretend machine; needs --data")
    a = a.parse_args()
    path = a.config or (None if a.fake else find_config())
    cfg = {}
    if path:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    data = a.data or cfg.get("data") or (os.path.dirname(os.path.abspath(path)) if path else None)
    host, key = a.host or cfg.get("host"), a.key or cfg.get("key")
    if not data or not a.fake and not (host and key):
        sys.exit("No settings. Copy ui/ui.example.json to a folder outside the repository, fill it in and use --config (see ui/README.md).")
    try:
        if a.fake:
            machine = load("fanui_fake", os.path.join(HERE, "fake.py")).Fake()
        else:
            machine = Ssh(host, key)
        app = App(machine, data, [] if a.fake else cfg.get("history", []))
        port, other = a.port or cfg.get("port", 8790), other_address(cfg)
        server = Server(app, port)
        second = Server(app, port, *other) if other else None
    except (OSError, ValueError) as e:
        sys.exit(f"Not started: {e}")
    app.start()
    print(f"prox-fan page: http://127.0.0.1:{server.server_address[1]}/  (Ctrl+C stops it)" + ("  PRETEND MACHINE" if a.fake else ""), flush=True)
    if second:
        threading.Thread(target=second.serve_forever, daemon=True).start()
        print(f"for {', '.join(other[1])}: http://{other[0]}:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()


if __name__ == "__main__":
    main()
