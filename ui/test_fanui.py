"""Tests for the local page: a pretend machine and a web server on a free local port. Nothing leaves this computer.
Run: python3 -m unittest -v ui/test_fanui.py"""
import collections
import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ui, fake = load("fanui", "fanui.py"), load("fanui_fake", "fake.py")
GOOD = [[45, 2500], [60, 3600], [70, 4017]]


def sample(t, **kw):
    return dict({"type": "sample", "utc": ui.utc(t), "cpu_c": 61.0, "fan_rpm": 1800, "power_w": 24.1, "cpu_busy_pct": 3.0,
                 "override": "Disabled", "control": "dell", "status": None, "guard": None}, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data, self.fake = tmp.name, fake.Fake()
        self.fake.host.sleep = lambda s: None
        self.app = ui.App(self.fake, self.data)

    def slow(self):
        self.app.live.take(json.dumps(self.fake.host.slow(self.fake.help)))


class Log(Base):
    def test_the_log_on_the_machine_fills_the_holes_of_the_page(self):
        h, logs = self.fake.host, tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        h.LOGS = logs.name
        h.log(2)
        name = os.listdir(logs.name)[0]
        path = os.path.join(logs.name, name)
        with open(path, "a") as f:
            f.write("2026-01-01T0")  # stopped in the middle of a line
        h.log(1)
        with open(path) as f:
            text = f.read()
        lines = text.splitlines()
        self.assertEqual((lines[0], len(lines)), (",".join(h.LOG_HEAD), 5))
        first = dict(zip(h.LOG_HEAD, lines[1].split(",")))
        self.assertGreaterEqual(float(first["cpu_max_c"]), float(first["cpu_c"]))
        self.fake.files[f"{logs.name}/{name}"] = text
        self.assertEqual(self.app.live.rows, [])
        self.app.live.take(json.dumps(h.past()))
        self.assertGreaterEqual(len(self.app.live.rows), 1)
        self.assertEqual(self.app.live.bad_lines, 0)


    def test_the_log_never_fills_the_disk(self):
        h, logs = self.fake.host, tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        h.LOGS, h.KEEP_DAYS = logs.name, 3
        for d in range(1, 6):
            open(os.path.join(logs.name, f"fan-2026-01-0{d}.csv"), "w").close()
        most, real = [], h.shutil.disk_usage
        self.addCleanup(setattr, h.shutil, "disk_usage", real)
        h.shutil.disk_usage = lambda path: most.append(len(os.listdir(logs.name))) or real(path)
        h.log(2)  # begins a new day
        self.assertEqual(most[-1], 3)
        self.assertEqual(most[0], 2)  # the last old one had gone before the new file came
        left = sorted(os.listdir(logs.name))
        self.assertEqual((len(left), left[:2]), (3, ["fan-2026-01-04.csv", "fan-2026-01-05.csv"]))
        Usage = collections.namedtuple("Usage", "free")
        day, full = os.path.join(logs.name, left[-1]), Usage(h.MIN_FREE + h.APPEND - 1)  # the line itself may not take the last of it either
        with open(day) as f:
            before = f.read()
        h.shutil.disk_usage = lambda path: full  # another program filled it, in the middle of a day
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            h.log(2)
        self.assertEqual(os.listdir(logs.name), left[-1:])  # never the day that is written
        with open(day) as f:
            self.assertEqual(f.read(), before)
        with contextlib.redirect_stdout(said):
            h.log(1)
            h.shutil.disk_usage = lambda path: Usage(h.MIN_FREE + h.APPEND)
            h.log(1)
        self.assertEqual(said.getvalue().count("NOT logging"), 2)  # once for each time it was started
        with open(day) as f:
            self.assertEqual(len(f.read().splitlines()), len(before.splitlines()) + 1)

    def test_a_log_that_stopped_is_seen(self):
        h, logs, other = self.fake.host, tempfile.TemporaryDirectory(), self.fake.host.find
        self.addCleanup(logs.cleanup)
        h.LOGS = logs.name
        h.find = lambda p: [f"{logs.name}/{x}" for x in sorted(os.listdir(logs.name))] if p.startswith(logs.name) else other(p)
        self.assertIsNone(h.slow(None)["logged_s"])
        path = logs.name + "/fan-2026-01-05.csv"
        open(path, "w").close()
        os.utime(path, (time.time() - 100,) * 2)
        self.assertTrue(95 <= h.slow(None)["logged_s"] <= 130)


class Readings(Base):
    def test_values_and_stale(self):
        live, t = self.app.live, int(time.time())
        self.assertFalse(live.now(0)["live"])  # nothing yet is not live
        live.take(json.dumps(sample(t)))
        now = live.now(0)
        self.assertTrue(now["live"])
        self.assertEqual(now["rows"], [[t, 61, 1800, 24.1, 3, "dell", None, None]])
        self.assertEqual(now["full_rpm"], ui.pf.FULL_RPM_MIN)
        live.at -= ui.STALE_S + 1
        self.assertFalse(live.now(0)["live"])

    def test_bad_lines_and_values(self):
        live, t = self.app.live, int(time.time())
        for line in ("", "nonsense", "[1]", "{}", '{"type": "sample"}', '{"type": "sample", "utc": "yesterday"}', "null"):
            live.take(line)
        self.assertEqual((live.bad_lines, live.rows, live.now(0)["live"]), (7, [], False))
        live.take(json.dumps(sample(t, cpu_c=None, fan_rpm=65535, power_w="x", override="?", control="?")))
        self.assertEqual(live.rows, [[t, None, None, None, 3, "unknown", None, None]])
        live.take(json.dumps(sample(t + 3, control="software", cpu_max_c=88, status={"target_rpm": 3000, "demand_rpm": 4017})))  # hot: more than the curve
        self.assertEqual(live.rows[-1][5:], ["software", 4017, 88])
        again = ui.App(self.fake, self.data).live
        self.assertEqual(again.rows[-1][5:], ["software", 4017, 88])

    def test_history_survives_a_restart(self):
        t = int(time.time()) // 6 * 6 - 60
        self.app.live.take(json.dumps(sample(t)))
        path = self.app.live.day_file(ui.utc(t)[:10])
        with open(path, "a") as f:
            f.write("2026-12-")  # stopped in the middle of a line
        log = os.path.join(self.data, "log.csv")
        with open(log, "w") as f:
            f.write("utc,cpu_c,fan_rpm,power_w,cpu_busy_pct,override\n")
            f.write(f"{ui.utc(t + 1)},50,5600,20,1,Enabled\n{ui.utc(t - 40)},43,5607,20.8,2.2,Enabled\n")
        again = ui.App(self.fake, self.data, [log, log + ".missing"]).live
        self.assertEqual([r[0] for r in again.rows], [t - 40, t])  # the log fills the hole, the own reading wins
        self.assertEqual(again.rows[0][5], "bios")
        again.take(json.dumps(sample(t + 3)))
        with open(path) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0].split(",")[:6], ["utc", "cpu_c", "fan_rpm", "power_w", "cpu_busy_pct", "override"])
        self.assertTrue(lines[-1].startswith(ui.utc(t + 3)))

    def test_silent_or_broken_connection_is_opened_again(self):
        opened = []

        class Broken:
            def lines(self):
                opened.append(1)
                if len(opened) == 2:
                    self.live.stopped = True
                raise OSError("no route")
        live = ui.Live(Broken(), self.data)
        Broken.live, real = live, ui.time.sleep
        ui.time.sleep = lambda s: None
        try:
            live.follow()
        finally:
            ui.time.sleep = real
        self.assertEqual((len(opened), live.now(0)["error"], live.now(0)["live"]), (2, "no route", False))


class Machine(Base):
    """host.py's own code."""
    def reading(self):
        h = self.fake.host
        return h.reading(h.counters(), {})[1]

    def test_who_controls(self):
        h = self.fake.host
        self.assertEqual(self.reading()["control"], "dell")
        self.fake.files[h.OVR] = "Enabled"
        self.assertEqual(self.reading()["control"], "bios")
        self.fake.files[h.OVR] = "Disabled"
        self.fake.files[h.STATE + "/manual-owner"] = '{"state": "held"}'
        self.assertEqual(self.reading()["control"], "unknown")
        rec = {"mode": "curve", "pid": 7, "mono": time.monotonic(), "target_rpm": 2000}
        self.fake.files[h.RUN + "/status.json"] = json.dumps(rec)
        self.fake.files["/proc/7/cgroup"] = "0::/system.slice/prox-fan.service"
        self.assertEqual((self.reading()["control"], self.reading()["status"]["target_rpm"]), ("software", 2000))
        self.fake.files["/proc/7/cgroup"] = "0::/system.slice/other.service"  # the number was given to another program
        self.assertIsNone(self.reading()["status"])
        self.fake.files["/proc/7/cgroup"] = "0::/system.slice/prox-fan.service"
        self.fake.files[h.RUN + "/status.json"] = json.dumps(dict(rec, mono=time.monotonic() - 60))
        self.assertIsNone(self.reading()["status"])  # an old record is never live
        del self.fake.files[h.OVR]
        self.assertEqual((self.reading()["override"], self.reading()["control"]), (None, "unknown"))

    def test_lost_sensor(self):
        del self.fake.files[fake.HWMON + "/hwmon2/fan1_input"]
        r = self.reading()
        self.assertEqual((r["fan_rpm"], r["cpu_c"] is not None), (None, True))

    def test_mode_reads_back(self):
        r = self.app.changes.do("t", "mode", "Enabled")
        self.assertTrue(r["ok"])
        self.assertIn("Reads back Enabled (before: Disabled)", r["message"])
        self.assertEqual(self.app.changes.recent()[0]["message"], r["message"])

    def test_read_back_failure(self):
        self.fake.stuck = True
        r = self.app.changes.do("t", "mode", "Enabled")
        self.assertFalse(r["ok"])
        self.assertIn("NOT confirmed", r["message"])
        self.assertIn("Reads back Disabled", r["message"])

    def test_mode_refused_while_a_unit_is_active_or_systemd_is_silent(self):
        for active, systemd in ((["prox-fan-guard.service"], True), (["s14-step.service"], True), ([], False)):
            self.fake.active, self.fake.systemd = active, systemd
            for value in ("Enabled", "Disabled"):
                self.fake.files[self.fake.host.OVR] = "as it was"
                r = self.app.changes.do("t", "mode", value)
                self.assertFalse(r["ok"])
                self.assertIn("Refused, nothing was changed", r["message"])
                self.assertEqual(self.fake.files[self.fake.host.OVR], "as it was")

    def test_software_needs_revision_14(self):
        r = self.app.changes.do("t", "software", "on")
        self.assertIn("revision 14", r["message"])
        self.assertNotIn((self.fake.host.FAN, "on"), self.fake.calls)
        self.fake.help = fake.HELP_14
        self.assertTrue(self.app.changes.do("t", "software", "on")["ok"])
        self.assertIn((self.fake.host.FAN, "on"), self.fake.calls)

    def test_the_page_cannot_switch_the_software_on(self):
        self.fake.help = fake.HELP_14
        with self.assertRaises(ui.Refused):
            self.app.post("/api/software", {"state": "on"})
        self.assertNotIn((self.fake.host.FAN, "on"), self.fake.calls)
        self.assertTrue(self.app.post("/api/software", {"state": "off"})["ok"])

    def test_no_answer_is_not_called_unchanged(self):
        self.fake.run = lambda *a: (None, "", "connection lost")
        for verb, arg in (("mode", "Enabled"), ("curve", "45:1200"), ("software", "off")):
            r = self.app.changes.do("t", verb, arg)
            self.assertFalse(r["ok"])
            self.assertTrue(r["unknown"])
            self.assertIn("not known", r["message"])

    def test_the_return_after_heat(self):
        self.slow()
        returns = lambda: self.app.get("/api/curves", "")["returns"]
        self.assertIs(returns(), True)  # what the next start would use
        self.assertFalse(self.app.live.slow["can_return"])
        self.fake.help = fake.HELP_14
        for state in ("off", "on"):
            self.assertTrue(self.app.post("/api/return", {"state": state})["ok"])
            self.assertEqual(self.fake.calls[-1], (self.fake.host.FAN, "return", state))
            self.slow()
            self.assertIs(returns(), state == "on")
        self.assertTrue(self.app.live.slow["can_return"])
        with self.assertRaises(ui.Refused):
            self.app.post("/api/return", {"state": "maybe"})

    def test_what_happened(self):
        h, t = self.fake.host, int(time.time()) // 60 * 60 - 3600
        iso = lambda x: ui.datetime.datetime.fromtimestamp(x, ui.datetime.timezone.utc).isoformat(timespec="seconds")
        self.fake.files[h.RUN + "/everyday-run.json"] = json.dumps({"time": iso(t + 1200), "end": 0, "reason": "stopped", "nonce": "secret", "rests": [
            {"time": iso(t + 306), "reason": "critical 96C", "full_after_s": 6.1, "returned": iso(t + 650), "last": {"temp_c": 96}}]})
        self.fake.files[h.STATE + "/everyday-open.json"] = "{}"
        self.slow()
        self.assertEqual((self.app.live.slow["unfinished"], "secret" in json.dumps(self.app.live.slow["last_run"])), (["everyday-open.json"], False))
        for at, who in ((0, "dell"), (3, "software"), (300, "software"), (303, "bios"), (651, "bios"), (654, "software"), (1197, "software"), (1200, "bios"), (1500, "bios"), (1503, "dell")):
            self.app.live.take(json.dumps(sample(t + at, control=who)))
        self.app.changes.do("Fan mode: Full speed", "mode", "Enabled")
        self.assertEqual([(e["kind"], e["t"] - t) for e in self.app.get("/api/events", "")["events"]][1:], [("dell", 1503), ("end", 1200), ("back", 650), ("hot", 306), ("software", 3)])
        self.assertEqual(self.app.get("/api/events", "")["events"][0]["kind"], "change")


class Commands(unittest.TestCase):
    def test_fixed_list(self):
        c = ui.Ssh.command
        self.assertEqual(c("mode", "Enabled"), "python3 -u - mode Enabled")
        self.assertEqual(c("return", "off"), "/usr/local/sbin/fan return off")
        self.assertEqual(c("curve", "45:1200", "60.5:2000"), "/usr/local/sbin/fan curve 45:1200 60.5:2000")
        for bad in (("mode",), ("mode", "Enabled; reboot"), ("mode", "enabled"), ("software", "restart"), ("return", "maybe"), ("return",), ("session", "1 2"), ("session", "../x"),
                    ("curve", "45:1200"), ("curve", "45:1200", "$(x):1"), ("curve", "45:1200", "60:2000\n"), ("stream", "x"), ("reboot",), ("", "")):
            with self.assertRaises(ValueError, msg=bad):
                c(*bad)

    def test_nothing_starts_a_unit(self):
        for name in ("host.py", "fanui.py", "app.js"):
            with open(os.path.join(HERE, name), encoding="utf-8") as f:
                text = f.read()
            self.assertFalse(re.search(r"systemctl[\"', ]+(re)?start|innerHTML|insertAdjacentHTML|shell=True", text), name)


class Curve(Base):
    def test_numbers_only(self):
        self.assertEqual(ui.parse_curve([[45.0, 1200], [60.25, 2000.0]]), [[45, 1200], [60.2, 2000]])
        for bad in (None, "45:1200 60:2000", [[45, 1200]], [[45, "1200"], [60, 2000]], [[45, 1200], [60]], [[45, True], [60, 2000]],
                    [[45, float("nan")], [60, 2000]], [[45, 1200], [600, 2000]], [[i, 2000] for i in range(13)]):
            with self.assertRaises(ui.Refused, msg=bad):
                ui.parse_curve(bad)

    def test_the_projects_own_limits(self):
        self.slow()
        self.assertIsNone(self.app.judged(GOOD)[2])
        self.assertIn("temperatures must rise", self.app.judged([[60, 1200], [45, 2000]])[2])
        self.assertIn("RPM must not fall", self.app.judged([[45, 2000], [60, 1300]])[2])
        self.assertIn("calibrated levels", self.app.judged([[45, 900], [60, 2000]])[2])
        self.assertIn("calibrated levels", self.app.judged([[45, 1200], [60, 4500]])[2])

    def test_replay_is_the_controllers_calculation(self):
        cfg = ui.config({"config": json.loads(self.fake.files[self.fake.host.CONF])}, GOOD)
        self.assertIsNone(ui.check(cfg))
        flat = ui.replay(cfg, [[t, 52] for t in range(1000, 1100, 5)])
        self.assertEqual({r for _, r in flat}, {round(ui.pf.interp(GOOD, 52))})
        up = ui.replay(cfg, [[t, 50 if t < 1010 else 60] for t in range(1000, 1300, 5)])
        self.assertTrue(up[2][1] < up[5][1] < up[-1][1])  # smoothed, not at once
        self.assertAlmostEqual(up[-1][1], 3600, delta=5)
        hot = ui.replay(cfg, [[t, 60 if t < 1010 else 75] for t in range(1000, 1060, 3)])
        self.assertEqual(hot[-1][1], 4017)  # thermal priority: the top speed at 70 C and over
        self.assertIn([1006, None], ui.replay(cfg, [[1000, 50], [1005, 50], [2000, 50]]))  # a hole is not bridged
        self.assertIs(ui.pf.clock, time.monotonic)

    def test_the_ready_curves_are_allowed(self):
        self.slow()
        ready = self.app.get("/api/curves", "")["builtin"]
        self.assertEqual(sorted(ready), ["Balanced", "Cool", "Quiet"])  # no everyday curve was saved there yet
        for name, curve in ready.items():
            self.assertIsNone(self.app.judged(curve)[2], name)
        at = lambda name, t: ui.pf.interp(ready[name], t)
        for t in range(40, 95, 5):
            self.assertTrue(at("Quiet", t) <= at("Balanced", t) <= at("Cool", t), t)

    def test_presets_are_kept_and_a_draft_is_not(self):
        self.app.post("/api/draft", {"curve": GOOD})  # it belongs to the browser that sent it
        self.app.post("/api/preset", {"name": "Quiet", "curve": GOOD})
        again = ui.App(self.fake, self.data)
        self.assertEqual(again.curves.saved, {"draft": None, "presets": {"Quiet": GOOD}})
        with self.assertRaises(ui.Refused):
            self.app.post("/api/preset", {"name": "Bad", "curve": [[60, 2000], [45, 1200]]})


class Web(Base):
    def setUp(self):
        super().setUp()
        self.server = ui.Server(self.app, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method, path, body=None, **headers):
        own = {"Host": f"127.0.0.1:{self.port}"}
        if method == "POST":
            own.update({"Origin": f"http://127.0.0.1:{self.port}", "X-Token": self.app.token})
        own.update({k.replace("_", "-"): v for k, v in headers.items()})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, None if body is None else json.dumps(body), {k: v for k, v in own.items() if v is not None})
            r = c.getresponse()
            return r.status, r.read(), r.headers
        finally:
            c.close()

    def test_only_this_computer(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_page_and_its_files(self):
        status, page, headers = self.ask("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.app.token.encode(), page)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        for path in ("/app.js", "/style.css", "/api/now?since=0", "/api/events", "/api/journal", "/api/days", "/api/sessions", "/api/curves"):
            self.assertEqual(self.ask("GET", path)[0], 200, path)
        for path in ("/fanui.py", "/../fanui.py", "/api/x", "/csv/../ui.json", "/csv/2020-01-01", "/api/sessions/x"):
            self.assertEqual(self.ask("GET", path)[0], 404, path)

    def test_foreign_requests(self):
        for headers in ({"Host": "evil.example"}, {"Host": f"evil.example:{self.port}"}, {"Host": "127.0.0.1"}):
            self.assertEqual(self.ask("GET", "/", **headers)[0], 403)
            self.assertEqual(self.ask("GET", "/api/now?since=0", **headers)[0], 403)
        self.assertEqual(self.ask("GET", "/api/sessions", Sec_Fetch_Site="cross-site")[0], 403)
        self.assertEqual(self.ask("GET", "/api/sessions", Sec_Fetch_Site="same-site")[0], 403)
        good = ("POST", "/api/mode", {"mode": "full"})
        for headers in ({"Host": "evil.example"}, {"Origin": "http://evil.example"}, {"Origin": None}, {"Origin": "null"},
                        {"Origin": f"http://localhost:{self.port}"}, {"X_Token": None}, {"X_Token": "x"}):
            self.assertEqual(self.ask(*good, **headers)[0], 403, headers)
        self.assertEqual(self.fake.files[self.fake.host.OVR], "Disabled")
        self.assertEqual(self.ask(*good)[0], 200)
        self.assertEqual(self.fake.files[self.fake.host.OVR], "Enabled")

    def test_bad_posts(self):
        self.slow()
        self.assertEqual(self.ask("POST", "/api/mode", {"mode": "Enabled"})[0], 409)
        self.assertEqual(self.ask("POST", "/api/mode", ["full"])[0], 400)
        self.assertEqual(self.ask("POST", "/api/start", {})[0], 404)
        self.assertEqual(self.ask("POST", "/api/mode", {"mode": "x" * 20000})[0], 413)
        before = len(self.fake.calls)
        status, body, _ = self.ask("POST", "/api/curve", {"curve": [[45, 900], [60, 2000]]})
        self.assertEqual((status, len(self.fake.calls)), (409, before))  # refused here: nothing reached the machine
        self.assertIn("calibrated levels", json.loads(body)["message"])
        status, body, _ = self.ask("POST", "/api/curve", {"curve": [[45, 1200], [60, 2000], [85, 4000]]})
        self.assertEqual((status, len(self.fake.calls)), (409, before))
        self.assertIn("must not be slower", json.loads(body)["message"])

    def test_another_address_answers_the_named_devices_only(self):
        # 127.0.0.2 stands for the other address; the requests come from a named device, this computer and a stranger
        for source, ok in (("127.0.0.3", True), ("127.0.0.2", True), ("127.0.0.1", False)):
            server = ui.Server(self.app, 0, "127.0.0.2", ["127.0.0.3"])
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]
            c = http.client.HTTPConnection("127.0.0.2", port, timeout=10, source_address=(source, 0))
            with self.subTest(source):
                if ok:
                    c.request("GET", "/api/now?since=0", headers={"Host": f"127.0.0.2:{port}"})
                    self.assertEqual(c.getresponse().status, 200)
                    c.close()
                    c.request("GET", "/", headers={"Host": f"localhost:{port}"})
                    self.assertEqual(c.getresponse().status, 403)
                else:
                    with self.assertRaises((ConnectionError, http.client.HTTPException)):
                        c.request("GET", "/api/now?since=0", headers={"Host": f"127.0.0.2:{port}"})
                        c.getresponse()
            c.close()
            server.shutdown()
            server.server_close()

    def test_the_other_address_needs_its_devices(self):
        self.assertIsNone(ui.other_address({}))
        self.assertEqual(ui.other_address({"listen": "10.0.0.1", "allow": ["10.0.0.2"]}), ("10.0.0.1", ["10.0.0.2"]))
        for bad in ({"listen": "10.0.0.1"}, {"listen": "10.0.0.1", "allow": []}, {"listen": "0.0.0.0", "allow": ["10.0.0.2"]},
                    {"listen": "10.0.0.1", "allow": "10.0.0.2"}, {"listen": "10.0.0.1", "allow": ["10.0.0.0/24"]}, {"allow": ["10.0.0.2"]}):
            with self.subTest(bad), self.assertRaises(ValueError):
                ui.other_address(bad)

    def test_save_curve(self):
        self.slow()
        status, body, _ = self.ask("POST", "/api/curve", {"curve": GOOD})
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1], (self.fake.host.FAN, "curve", "45:2500", "60:3600", "70:4017"))
        self.assertIn("Used from the next start", json.loads(body)["output"])


if __name__ == "__main__":
    unittest.main()
