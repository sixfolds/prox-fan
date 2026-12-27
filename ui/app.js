"use strict";
// Text from the machine only ever becomes text nodes (el), never markup.
const $ = id => document.getElementById(id);
const TOKEN = document.querySelector("meta[name=token]").content;
const CONTROL = {bios: "Full speed (BIOS)", dell: "Dell automatic", software: "Fan curve", unknown: "Not clear"};
const HUE = {bios: "--bios", dell: "--dell", software: "--prox", unknown: "--soft"};
const GAP = 20, POLL_MS = 3000, DAY = 86400;

const el = (tag, props, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) k in e ? e[k] = v : e.setAttribute(k, v);
  e.append(...kids.map(k => k ?? "-"));
  return e;
};
const svg = (tag, props, ...kids) => {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(props)) e.setAttribute(k, v);
  e.append(...kids);
  return e;
};
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const num = (v, unit = "", d = 0) => v == null ? "cannot be read" : v.toLocaleString("en-AU", {maximumFractionDigits: d}) + unit;
const sydney = opts => { const f = new Intl.DateTimeFormat("en-AU", {timeZone: "Australia/Sydney", hourCycle: "h23", ...opts}); return t => f.format(t * 1000); };
const hms = sydney({hour: "2-digit", minute: "2-digit", second: "2-digit"});
const hm = sydney({hour: "2-digit", minute: "2-digit"});
const full = sydney({day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit"});
const zone = sydney({timeZoneName: "longOffset", hour: "2-digit"});
const offset = t => { const m = /GMT\+(\d+)(?::(\d+))?/.exec(zone(t)); return m ? m[1] * 3600 + (m[2] || 0) * 60 : 0; };
const ago = s => s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 2 * DAY ? `${Math.round(s / 3600)} hours` : `${Math.round(s / DAY)} days`;

const put = (id, text) => { if ($(id).textContent !== text) $(id).textContent = text; };  // the same text again would be read out again
const at = r => r.wall ?? Date.parse(r.time) / 1000;
const why = reason => (reason || "no reason recorded").replace(": at or above thermal_high_c for 30 s in the top state", ", still hot after 30 s at the curve's top speed")
  .replace(/^critical (\d+)C/, "$1 \u00b0C, the critical limit").replace(/\b(\d+)C\b/g, "$1 \u00b0C");

async function api(path, body, seconds = 10) {  // without an end, a request that hangs would leave the page looking live
  const signal = AbortSignal.timeout(seconds * 1000);
  const r = await fetch(path, body === undefined ? {signal} : {signal, method: "POST", headers: {"X-Token": TOKEN, "Content-Type": "application/json"}, body: JSON.stringify(body)});
  return r.json();
}

// ---------- a time chart: panels under each other on one time axis

class TimeChart {
  constructor(box, label) {
    this.box = box;
    this.canvas = el("canvas", {tabIndex: 0, role: "img", "aria-label": label + " Use the left and right arrow keys to read values."});
    this.cross = el("div", {className: "cross", hidden: true});
    this.tip = el("div", {className: "tip", hidden: true});
    box.append(this.canvas, this.cross, this.tip);
    this.canvas.onpointermove = e => this.show(this.t0 + (e.offsetX - this.left) / (this.width - this.left - 10) * (this.t1 - this.t0));
    this.canvas.onpointerdown = this.canvas.onpointermove;
    this.canvas.onpointerleave = this.canvas.onblur = () => this.hide();
    this.canvas.onkeydown = e => {
      const step = {ArrowLeft: -1, ArrowRight: 1}[e.key];
      if (!step || !this.times?.length) return;
      e.preventDefault();
      const n = this.times.length, i = this.at == null ? n - 1 : Math.min(n - 1, Math.max(0, this.at + step * (e.shiftKey ? 20 : 1)));
      this.show(this.times[i]);
      put("said", [...this.tip.children].map(k => k.textContent).join(", "));
    };
  }

  // panels: {title, height, min, max, step, marks, lines: [{name, hue, dash, points: [[t, value]]}]}; bands: [[t0, t1, controller]]
  draw({t0, t1, panels, bands = []}) {
    const ratio = devicePixelRatio || 1, w = this.box.clientWidth, top = bands.length ? 30 : 4;
    if (!w) return;
    const h = top + panels.reduce((s, p) => s + p.height + 38, 0) + 20;
    Object.assign(this, {t0, t1, panels, bands, width: w, left: 52});
    this.times = [...new Set(panels.flatMap(p => p.lines.slice(0, 1).flatMap(l => l.points.map(q => q[0]))))].filter(t => t >= t0);
    this.canvas.width = w * ratio; this.canvas.height = h * ratio; this.canvas.style.height = this.cross.style.height = h + "px";
    const c = this.canvas.getContext("2d"), ink = css("--ink"), soft = css("--soft"), grid = css("--grid");
    const right = w - 10, X = t => this.left + (t - t0) / (t1 - t0) * (right - this.left);
    c.scale(ratio, ratio);
    c.font = "14px system-ui, 'Segoe UI', sans-serif";
    c.textBaseline = "middle";
    const text = (s, x, y, color = soft, align = "left") => { c.fillStyle = color; c.textAlign = align; c.fillText(s, x, y); };
    const line = (x0, y0, x1, y1, color, dash = []) => {
      c.strokeStyle = color; c.lineWidth = dash.length ? 1.5 : 1; c.setLineDash(dash);
      c.beginPath(); c.moveTo(x0, y0); c.lineTo(x1, y1); c.stroke(); c.setLineDash([]);
    };
    const step = [60, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, DAY].find(s => (right - this.left) / ((t1 - t0) / s) > 72) || DAY * 2;
    const ticks = [], off = offset(t1);
    for (let t = Math.ceil((t0 + off) / step) * step - off; t <= t1; t += step) ticks.push(t);

    let y = top;
    for (const p of panels) {
      const y0 = y + 26, y1 = y0 + p.height, Y = v => y1 - (Math.min(p.max, Math.max(p.min, v)) - p.min) / (p.max - p.min) * p.height;
      text(p.title, 0, y + 10, ink);
      for (let v = p.min; v <= p.max; v += p.step) { line(this.left, Y(v), right, Y(v), grid); text(v.toLocaleString("en-AU"), this.left - 8, Y(v), soft, "right"); }
      for (const t of ticks) line(X(t), y0, X(t), y1, grid);
      for (const m of p.marks || []) { line(this.left, Y(m), right, Y(m), soft, [6, 4]); text(`${m} \u00b0C`, right - 2, Y(m) - 10, ink, "right"); }
      for (const l of p.lines) {
        c.strokeStyle = css(l.hue); c.lineWidth = l.thin ? 1 : 2; c.globalAlpha = l.thin ? .6 : 1; c.lineJoin = "round"; c.setLineDash(l.dash || []); c.beginPath();
        let col = null, lo, hi, last, pen = false, before = null;
        const flush = () => {  // one column of pixels: its lowest and highest value, so no peak is lost
          if (col == null) return;
          pen ? c.lineTo(col, Y(lo)) : c.moveTo(col, Y(lo));
          c.lineTo(col, Y(hi)); c.lineTo(col, Y(last)); pen = true;
        };
        for (const [t, v] of l.points) {
          if (t < t0) continue;
          if (v == null || (before != null && t - before > (p.gap || GAP))) { flush(); col = null; pen = false; }
          if (v == null) { before = null; continue; }
          const x = Math.round(X(t));
          if (x !== col) { flush(); col = x; lo = hi = v; }
          lo = Math.min(lo, v); hi = Math.max(hi, v); last = v; before = t;
        }
        flush(); c.stroke(); c.setLineDash([]); c.globalAlpha = 1;
      }
      y = y1 + 12;
    }
    for (const [a, b, who] of bands) {
      const x0 = Math.max(this.left, X(a)), x1 = X(b);
      c.globalAlpha = .28; c.fillStyle = css(HUE[who]); c.fillRect(x0, 0, Math.max(2, x1 - x0), 22); c.globalAlpha = 1;
      if (x1 - x0 > c.measureText(CONTROL[who]).width + 12) text(CONTROL[who], x0 + 6, 11, ink);
      if (a > t0) line(x0, 0, x0, y, soft);
    }
    for (const t of ticks) text(hm(t), Math.min(right - 18, Math.max(this.left, X(t))), y + 6, soft, "center");
    this.X = X;
    if (!this.tip.hidden) this.show(this.seen);
  }

  show(t) {
    if (!this.times?.length) return;
    const near = list => list.reduce((a, b, i) => Math.abs(b - t) < Math.abs(list[a] - t) ? i : a, 0);
    this.at = near(this.times);
    t = this.seen = this.times[this.at];
    const who = this.bands.find(b => t >= b[0] && t <= b[1]), x = this.X(t);
    const rows = this.panels.flatMap(p => p.lines.map(l => {
      const q = l.points.find(q => Math.abs(q[0] - t) < 2);
      return q && q[1] != null ? el("div", {}, el("span", {className: `key k-${l.key}` + (l.dash ? " dash" : "")}), el("b", {}, num(q[1], " " + p.unit, 1)), " " + l.name) : null;
    })).filter(Boolean);
    this.tip.replaceChildren(el("div", {}, full(t)), ...rows, ...(who ? [el("div", {}, CONTROL[who[2]])] : []));
    this.tip.hidden = this.cross.hidden = false;
    this.cross.style.left = x + "px";
    this.tip.style.left = Math.max(0, x > this.width / 2 ? x - this.tip.offsetWidth - 10 : x + 10) + "px";
  }

  hide() { this.tip.hidden = this.cross.hidden = true; this.at = null; }
}

const legend = (box, items) => box.replaceChildren(...items.map(([key, name, kind]) => el("span", {}, el("span", {className: `key k-${key} ${kind || ""}`}), name)));

// ---------- state

let rows = [], now = null, heardAt = 0, lost = false, drawnAt = 0, wasLive = null;
let draft = null, good = false, curves = null, configSeen = null, replay = null, replayAt = 0, replayNote = "", busy = false, unread = true;  // unread: the machine's settings have not arrived yet
const chart = new TimeChart($("live-chart"), "Temperature and fan speed over time.");
const range = () => +document.querySelector("input[name=range]:checked").value;
const age = () => now?.age == null ? null : now.age + (performance.now() - heardAt) / 1000;
const isLive = () => !lost && age() != null && age() <= now.stale_s;

async function poll() {
  try {
    const last = rows.length ? rows[rows.length - 1][0] : 0, next = await api(`/api/now?since=${last}`);
    now = next; heardAt = performance.now(); lost = false;
    if (next.rows.length) rows = rows.concat(next.rows).filter(r => r[0] >= next.now - DAY);
    const config = JSON.stringify(now.slow?.config ?? null);
    if (!curves || config !== configSeen) { configSeen = config; await loadCurves(); }
    render(next.rows.length > 0);
  } catch (e) {
    if (!(e instanceof TypeError) || !/fetch|network/i.test(e.message)) console.error(e);
    lost = true;
    render(false);
  }
  setTimeout(poll, POLL_MS);
}

function render(fresh) {
  const live = isLive(), s = now?.sample;
  document.body.classList.toggle("stale", !live);
  put("live", live ? "Live" : "Not live");
  $("live").classList.toggle("good", live);
  $("clock").textContent = `${full(Date.now() / 1000)} Sydney`;
  $("banner").hidden = live;
  if (!live) {
    const why = lost ? "The page lost its server on this computer." : now?.error ? `Connection: ${now.error}.` : "";
    put("banner", (age() == null ? "No reading yet. " : `NOT LIVE. The last reading was at ${full(rows[rows.length - 1]?.[0] ?? 0)}. `) + why);
  } else if (now.error) { $("banner").hidden = false; put("banner", now.error); }
  const v = verdict(live, s, now?.slow);
  put("s-text", v.text); put("s-why", v.why || ""); put("s-next", v.next || "");
  $("state").classList.toggle("bad", !!v.bad);
  if (s) {
    $("v-temp").textContent = num(s.cpu_c, " \u00b0C"); $("v-rpm").textContent = num(s.fan_rpm, " RPM");
    $("v-power").textContent = num(s.power_w, " W"); $("v-busy").textContent = num(s.cpu_busy_pct, " %");
    $("n-rpm").textContent = s.status?.demand_rpm != null ? `asked for: ${num(s.status.demand_rpm, " RPM")}` : "";
    const from = now.now - range(), temps = rows.filter(r => r[0] >= from && r[1] != null).map(r => Math.max(r[1], r[7] ?? 0));
    const word = document.querySelector("input[name=range]:checked + span").textContent;
    $("n-temp").textContent = temps.length ? `highest in ${word}: ${num(temps.reduce((a, b) => Math.max(a, b)), " \u00b0C")}` : "";
  }
  const slow = now?.slow, limits = slow?.limits;
  $("n-power").textContent = limits ? `limit ${num(limits[0], " W")}, short ${num(limits[1], " W")}` : "";
  renderControls(live, slow);
  renderSoftware(live, s, slow);
  // a wide range moves by less than a pixel per reading, so it is drawn less often
  if ((fresh && Date.now() / 1000 - drawnAt >= range() / 1000) || live !== wasLive) { wasLive = live; drawLive(); }
  if (fresh && curves && Date.now() / 1000 - replayAt > Math.max(60, range() / 60)) { check(); drawCurve(); }
  if (fresh && tab === "readings") showReadings();
}

// The one line at the top: who has the fan, why, and what happens next. Full speed only when the fan itself says so.
function verdict(live, s, slow) {
  if (!live || !s) return {text: "Not known: there is no live reading", bad: true};
  const c = s.status, g = s.guard, run = slow?.last_run, ends = c?.mode === "ending" || c?.mode === "stopped";
  if (g?.emergency) return {text: "The guard had to step in", why: why(g.emergency), next: "Look at the fan speed and the temperature.", bad: true};
  if (!c && slow?.running?.includes("prox-fan.service")) return {text: "The curve runs, but it does not report", bad: true};
  if (ends) return {text: "The curve is ending: the fan goes to full speed", why: why(c.reason)};
  if (s.control === "bios") {
    const hot = ["recovering", "boost"].includes(c?.mode), ok = s.fan_rpm != null && s.fan_rpm >= now.full_rpm;
    let since = rows.length;
    while (since && rows[since - 1][5] === "bios") since--;
    const early = !ok && s.fan_rpm != null && rows.length > since && rows[rows.length - 1][0] - rows[since][0] < 20;
    const v = ok ? {text: hot ? "Full speed: resting after heat" : "Full speed"} : early ? {text: "Speeding up to full speed"}
      : {text: s.fan_rpm == null ? "Full speed is set, but the fan speed cannot be read" : "Full speed is set, but the fan is NOT there", bad: true};
    if (hot) {
      v.why = `The CPU got too hot: ${why(c.reason)}.`;
      v.next = v.bad ? "Look at the fan now." : c.mode !== "boost" ? "" : c.waits ? `Waiting: ${c.waits}. Not before ${hm(now.now + c.not_before - c.mono)}.`
        : c.not_before > c.mono ? `The curve comes back in ${ago(c.not_before - c.mono)} at the earliest, once the CPU is cool.` : "The curve comes back as soon as the CPU is cool enough.";
    } else {
      v.why = run?.end != null ? `The curve ended on ${full(at(run))}: ${why(run.reason)}.` : "It is set in the BIOS. No fan curve runs.";
      v.next = "It stays like this until somebody changes it.";
    }
    return v;
  }
  if (s.control === "software") {
    if (c.mode !== "curve") return {text: "The curve is starting"};
    if (c.valid !== true) return {text: "The curve is on, but its last readings were NOT valid", bad: true};
    return c.thermal_high ? {text: "The curve is at its top speed", why: "The CPU is hot."} : {text: "The curve sets the fan speed", why: "It follows the temperature."};
  }
  if (s.control === "dell") return {text: "Dell automatic", why: "No fan curve runs. This mode is slow under load: watch the temperature.", next: "It stays like this until somebody changes it."};
  return {text: "Not clear who controls the fan", why: "Manual control is held, or the setting cannot be read.", bad: true};
}

function bands(from) {
  const out = [];
  for (const r of rows) {
    if (r[0] < from) continue;
    const b = out[out.length - 1];
    if (b && b[2] === r[5] && r[0] - b[1] <= GAP) b[1] = r[0];
    else { if (b && r[0] - b[1] <= GAP) b[1] = r[0]; out.push([r[0], r[0], r[5]]); }
  }
  return out;
}

const ceil = (v, step) => Math.ceil(v / step) * step;
const topOf = (list, i, least, step) => ceil(list.reduce((m, r) => Math.max(m, r[i] ?? 0), least), step);

function drawLive() {
  drawnAt = Date.now() / 1000;
  const t1 = isLive() ? rows[rows.length - 1][0] : now?.now ?? drawnAt, t0 = t1 - range(), seen = rows.filter(r => r[0] >= t0);
  const pick = i => seen.map(r => [r[0], r[i]]);
  const fan = [{name: "fan speed", key: "fan", hue: "--fan", points: pick(2)}];
  const names = [["temp", "CPU temperature"], ["fan", "Fan speed"]];
  if (seen.some(r => r[6] != null)) { fan.push({name: "asked for", key: "prox", hue: "--prox", dash: [2, 3], points: pick(6)}); names.push(["prox", "Speed the curve asks for", "dash"]); }
  if ($("show-replay").checked && replay) { fan.push({name: "draft curve asks", key: "ink", hue: "--ink", dash: [5, 4], points: replay}); names.push(["ink", "Draft curve would ask for", "dash"]); }
  const heat = [{name: "CPU", key: "temp", hue: "--temp", points: pick(1)}];
  if (seen.some(r => r[7] != null)) heat.push({name: "highest since the reading before", key: "temp", hue: "--temp", thin: true, points: pick(7)});
  const panels = [
    {title: "CPU temperature, \u00b0C", unit: "\u00b0C", height: 190, min: 30, max: Math.max(topOf(seen, 1, 90, 10), topOf(seen, 7, 90, 10)), step: 10, marks: [80, 90], lines: heat},
    {title: "Fan speed, RPM", unit: "RPM", height: 170, min: 0, max: topOf(seen, 2, 5000, 1000), step: 1000, lines: fan}];
  if ($("show-power").checked) {
    const max = topOf(seen, 3, 60, 20);
    panels.push({title: "CPU power, W", unit: "W", height: 110, min: 0, max, step: max > 120 ? 40 : 20, lines: [{name: "power", key: "power", hue: "--power", points: pick(3)}]});
    names.push(["power", "CPU power"]);
  }
  chart.draw({t0, t1, panels, bands: bands(t0)});
  legend($("live-legend"), names);
  replayText(t0);
}

function replayText(t0) {
  const box = $("replay-text");
  box.textContent = "";
  if (!$("show-replay").checked) return;
  if (!replay) { box.textContent = replayNote; return; }
  const asked = new Map(replay), both = rows.filter(r => r[0] >= t0 && r[2] != null && asked.get(r[0]) != null);
  if (!both.length) return;
  const mean = f => num(both.reduce((s, r) => s + f(r), 0) / both.length), hot = both.reduce((a, b) => b[1] > a[1] ? b : a);
  box.textContent = `Average in this range: the fan ran at ${mean(r => r[2])} RPM, the draft curve asks for ${mean(r => asked.get(r[0]))} RPM. `
    + `At the hottest reading (${num(hot[1])} \u00b0C, ${hms(hot[0])}) the fan ran at ${num(hot[2])} RPM, the draft asks for ${num(asked.get(hot[0]))} RPM.`;
}

// ---------- controls

function renderControls(live, slow) {
  const running = slow?.running, s = now?.sample;
  const why = !live ? "Off while the page is not live." : !slow ? "Waiting for the state of the machine." : running == null ? "Off: systemd on the machine does not answer."
    : running.length ? `Off while the fan software runs (${running.join(", ")}).` : "";
  for (const [id, who] of [["b-full", "bios"], ["b-dell", "dell"]]) {
    $(id).disabled = busy || !!why;
    $(id).setAttribute("aria-pressed", live && s?.control === who);
  }
  $("mode-why").textContent = why || "This is a setting in the BIOS. It stays after a restart.";
  $("b-back").disabled = $("b-stay").disabled = busy || !!why || !slow.can_return || curves?.returns == null;
  $("b-back").setAttribute("aria-pressed", curves?.returns === true); $("b-stay").setAttribute("aria-pressed", curves?.returns === false);
  put("back-why", why || (!slow.can_return ? "Not available: the fan command on the machine does not have this choice." : "Used the next time the curve starts. It comes back after at least 5 minutes at full speed, once the CPU is cool."));
  const has = live && slow?.software_switch;
  $("b-on").disabled = true;  // the server refuses it too
  $("b-off").disabled = busy || !has;
  $("soft-why").textContent = !live ? "Off while the page is not live." : !slow ? "" : has ? "Starting is locked here until the curve is approved to run without anybody watching."
    : slow.fan_command ? "Not available: the fan command on the machine has no on or off. They come with revision 14." : "Not available: the machine has no working fan command.";
  $("b-save").disabled = busy || !!why || !good;
  put("save-why", why && why.replace("Off", "Saving is off"));
}

function ask(title, text, yes) {
  const d = $("ask");
  $("ask-title").textContent = title; $("ask-text").textContent = text; $("ask-yes").textContent = yes;
  d.showModal();
  return new Promise(done => {
    $("ask-yes").onclick = () => d.close("yes"); $("ask-no").onclick = () => d.close("");
    d.onclose = () => { done(d.returnValue === "yes"); d.returnValue = ""; };
  });
}

async function change(box, path, body) {
  busy = true; render(false);
  box.replaceChildren(el("p", {}, "Working. Wait for the answer of the machine."));
  let r;
  try { r = await api(path, body, 210); } catch { r = {ok: false, unknown: true, message: "The page lost its server. It is not known whether this changed anything."}; }
  busy = false;
  box.replaceChildren(el("p", {className: r.ok ? "ok" : "no"}, (r.ok ? "Done. " : r.unknown ? "NOT KNOWN. " : "Not done. ") + r.message), ...(r.output ? [el("pre", {}, r.output)] : []));
  render(false);
  if (tab === "events") showTab("events");
}

$("b-full").onclick = async () => await ask("Full speed?", "The BIOS runs the fan at full speed (about 5,600 RPM). It is loud and gives the most cooling.", "Set full speed")
  && change($("result"), "/api/mode", {mode: "full"});
$("b-dell").onclick = async () => await ask("Dell automatic?", "Dell's own control sets the fan speed. On this machine it runs the fan slowly under load, and the CPU gets hot. Watch the temperature.", "Set Dell automatic")
  && change($("result"), "/api/mode", {mode: "dell"});
$("b-on").onclick = async () => await ask("Start the curve?", "This runs `fan on` on the machine. The curve that is saved there takes control, with its guard.", "Start curve")
  && change($("result"), "/api/software", {state: "on"});
$("b-off").onclick = async () => await ask("Stop the curve?", "This runs `fan off` on the machine. The fan goes to full speed (about 5,600 RPM) and stays there. It is loud.", "Stop curve")
  && change($("result"), "/api/software", {state: "off"});
$("b-back").onclick = async () => await ask("Come back by itself?", "After too much heat the fan rests at full speed for at least 5 minutes. Then the curve takes over again by itself, once the CPU is cool.", "Come back by itself")
  && change($("result"), "/api/return", {state: "on"});
$("b-stay").onclick = async () => await ask("Stay at full speed?", "After too much heat the fan stays at full speed until somebody starts the curve again. It is loud.", "Stay at full speed")
  && change($("result"), "/api/return", {state: "off"});
$("b-save").onclick = async () => await ask("Save this curve?", `This runs fan curve ${draft.map(p => p.join(":")).join(" ")} on the machine. The fan does not change now.`, "Save curve")
  && change($("save-result"), "/api/curve", {curve: draft});

// ---------- the software

function renderSoftware(live, s, slow) {
  const c = s?.status, g = s?.guard, running = slow?.running, old = slow?.last_status, list = [];
  if (slow) list.push(["Running", running == null ? "Not known: systemd does not answer" : running.join(", ") || "Nothing"]);
  if (live && c?.mode === "boost") list.push(["Average of the last minute", num(c.mean_c, " \u00b0C", 1)]);
  else if (live && c) list.push(["Target of the curve", num(c.target_rpm, " RPM")], ["Asked for", num(c.demand_rpm, " RPM")], ["Measured", num(c.rpm, " RPM")], ["Smoothed temperature", num(c.ema_c, " \u00b0C", 1)],
    ["Heat priority (top speed)", c.thermal_high ? "Yes" : "No"], ["Speed state", c.state], ["State changes", num(c.transitions)]);
  else if (live && old) list.push(["Last record (old)", full(at(old))]);
  if (live) list.push(["Guard", g ? (g.emergency ? `Emergency: ${g.emergency}` : `${g.ready ? "ready" : "not ready"}, ${g.healthy ? "healthy" : "NOT healthy"}`) : "off or not reporting"]);
  if (slow) {
    list.push(["Power limit, long", num(slow.limits[0], " W")], ["Power limit, short", num(slow.limits[1], " W")],
      ["To review before a start", [...slow.inhibit, ...(slow.unfinished?.length ? ["the last run or review was not finished"] : [])].join("; ") || "Nothing"],
      ["Start", slow.software_switch ? "Locked until it is approved" : "Not available on the machine"],
      ["Permanent log", slow.logged_s == null ? "NOT THERE" : slow.logged_s > 30 ? `STOPPED ${ago(slow.logged_s)} ago` : "Writing"]);
    for (const u of slow.units || []) list.push([u.Id, `${u.ActiveState}${u.Result && u.Result !== "success" ? ", last end: " + u.Result : ""}`]);
    const seen = now.slow_age + (performance.now() - heardAt) / 1000;
    if (seen > 60) list.push(["These are old", ago(seen)]);
  }
  $("soft-list").replaceChildren(...list.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, String(v ?? "-"))]));
}

// ---------- the curve

const LO = 30, HI = 105, RPM = 6000, H = 380;
let W = 600;
const cx = t => 50 + (t - LO) / (HI - LO) * (W - 62), cy = r => H - 28 - r / RPM * (H - 44);
const path = pts => pts.map(([t, r], i) => `${i ? "L" : "M"}${cx(t).toFixed(1)} ${cy(r).toFixed(1)}`).join("");
const whole = c => c?.length ? path([[Math.min(LO, c[0][0]), c[0][1]], ...c, [Math.max(HI, c[c.length - 1][0]), c[c.length - 1][1]]]) : "";
let line, handles = [], dell = [];

function measured() {  // what the fan did, without the minute after a change of control, when it was still getting there
  const seen = {bios: new Set(), dell: new Set(), software: new Set()};
  let who = null, since = 0;
  dell = [];
  for (const r of rows) {
    if (r[5] !== who) { since = who == null ? 0 : r[0]; who = r[5]; }
    if (r[1] == null || r[2] == null || !seen[who] || r[0] - since < 60) continue;
    seen[who].add(`M${cx(r[1]).toFixed(1)} ${cy(Math.round(r[2] / 25) * 25).toFixed(1)}${who === "bios" ? "v7" : "h.01"}`);
    if (who === "dell") dell.push(r);
  }
  return seen;
}

function middle(t) {
  const v = dell.filter(r => Math.abs(r[1] - t) <= 1).map(r => r[2]).sort((a, b) => a - b);
  return v.length ? num(v[v.length >> 1]) : "none";
}

function drawCurve() {
  if (!draft || dragging) return;
  const box = $("curve-chart"), focus = handles.indexOf(document.activeElement);
  W = box.clientWidth;
  const s = svg("svg", {viewBox: `0 0 ${W} ${H}`, height: H, role: "group", "aria-label": "Fan curve: temperature against fan speed"});
  for (let r = 0; r <= RPM; r += 1000) s.append(svg("path", {d: `M50 ${cy(r)}H${W - 12}`, stroke: "var(--grid)"}), svg("text", {x: 44, y: cy(r) + 5, "text-anchor": "end"}, r.toLocaleString("en-AU")));
  for (let t = LO; t <= 100; t += 10) s.append(svg("path", {d: `M${cx(t)} ${cy(RPM)}V${cy(0)}`, stroke: "var(--grid)"}), svg("text", {x: cx(t), y: H - 8, "text-anchor": "middle"}, `${t}${W < 500 ? "\u00b0" : " \u00b0C"}`));
  const levels = now?.slow?.config?.levels;
  for (const [i, l] of (levels || []).entries()) s.append(svg("path", {d: `M50 ${cy(l[1])}H${W - 12}`, stroke: "var(--soft)", "stroke-width": 1.5, "stroke-dasharray": "6 4"}),
    svg("text", {x: 56, y: cy(l[1]) + (i ? -7 : 18)}, `${i ? "fastest" : "slowest"} for a curve: ${num(l[1])} RPM`));
  for (const [who, dots] of Object.entries(measured())) if (dots.size) s.append(svg("path", {d: [...dots].join(""), stroke: `var(${HUE[who]})`, "stroke-width": who === "bios" ? 2 : 5, "stroke-linecap": {bios: "butt", dell: "square", software: "round"}[who], opacity: .65}));
  const saved = curves?.builtin["On the machine now"];
  if (saved) s.append(svg("path", {d: whole(saved), fill: "none", stroke: "var(--soft)", "stroke-width": 2, "stroke-dasharray": "2 4"}));
  line = svg("path", {d: whole(draft), fill: "none", stroke: "var(--ink)", "stroke-width": 2.5});
  s.append(line);
  handles = draft.map((p, i) => {
    const g = svg("g", {tabindex: 0, role: "slider", "aria-orientation": "vertical"}, svg("circle", {r: 18, fill: "transparent"}), svg("circle", {r: 8, class: "handle"}));
    g.style.touchAction = "none";
    g.onpointerdown = e => { g.setPointerCapture(e.pointerId); g.focus(); dragging = true; e.preventDefault(); };
    g.onpointermove = e => {
      if (!dragging || !g.hasPointerCapture(e.pointerId)) return;
      const b = s.getBoundingClientRect(), x = (e.clientX - b.left) * W / b.width, y = (e.clientY - b.top) * H / b.height;
      move(i, Math.round(LO + (x - 50) / (W - 62) * (HI - LO)), Math.round((H - 28 - y) / (H - 44) * RPM / 10) * 10);
    };
    g.onpointerup = g.onpointercancel = () => { if (dragging) { dragging = false; changed(); } };
    g.onkeydown = e => {
      const [dt, dr] = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, 50], ArrowDown: [0, -50]}[e.key] || [];
      if (dt == null) return;
      e.preventDefault(); move(i, draft[i][0] + dt, draft[i][1] + dr); later();
    };
    s.append(g);
    return g;
  });
  box.replaceChildren(s);
  draft.forEach((_, i) => place(i));
  if (focus >= 0) handles[focus]?.focus();
  legend($("curve-legend"), [["ink", "Draft curve"], ["soft", "Curve on the machine", "dash"], ["dell", "Dell automatic, measured", "square"], ["bios", "Full speed, measured", "tick"], ["prox", "Fan curve, measured", "dot"]]);
  for (const [i, r] of [...$("points").tBodies[0].rows].entries()) if (draft[i]) r.cells[2].textContent = middle(draft[i][0]);
}
let dragging = false;

function place(i) {
  const [t, r] = draft[i];
  handles[i].setAttribute("transform", `translate(${cx(t)} ${cy(r)})`);
  const lv = now?.slow?.config?.levels;
  handles[i].setAttribute("aria-valuemin", draft[i - 1]?.[1] ?? lv?.[0][1] ?? 0);
  handles[i].setAttribute("aria-valuemax", draft[i + 1]?.[1] ?? lv?.[1][1] ?? RPM);
  handles[i].setAttribute("aria-valuenow", r);
  handles[i].setAttribute("aria-label", `Point ${i + 1}`);
  handles[i].setAttribute("aria-valuetext", `${t} degrees, ${r} RPM`);
}

function move(i, t, r) {  // a dragged point stays between its neighbours
  const a = draft[i - 1], b = draft[i + 1], lv = now?.slow?.config?.levels, rpm = (lv || [[0, 0], [0, RPM]]).map(l => l[1]);
  draft[i] = [Math.min(b ? b[0] - 1 : HI, Math.max(a ? a[0] + 1 : LO, t)), Math.min(b ? b[1] : rpm[1], Math.max(a ? a[1] : rpm[0], r))];
  line.setAttribute("d", whole(draft));
  place(i);
  const inputs = $("points").tBodies[0].rows[i].querySelectorAll("input");
  inputs[0].value = draft[i][0]; inputs[1].value = draft[i][1];
}

function table() {
  $("points").tBodies[0].replaceChildren(...draft.map((p, i) => {
    const field = (k, label, step, max) => el("input", {type: "number", value: p[k], min: 0, max, step, "aria-label": `Point ${i + 1}, ${label}`,
      onchange: e => { const v = e.target.valueAsNumber; if (Number.isFinite(v)) { draft[i][k] = v; drawCurve(); later(); } else e.target.value = draft[i][k]; }});
    return el("tr", {}, el("td", {}, field(0, "temperature", "any", 110)), el("td", {}, field(1, "fan speed", "any", 10000)), el("td", {}, middle(p[0])),
      el("td", {}, el("button", {disabled: draft.length <= 2, "aria-label": `Remove point ${i + 1}`, onclick: () => { draft.splice(i, 1); changed(); const b = [...$("points").querySelectorAll("button:not(:disabled)")]; (b[Math.min(i, b.length - 1)] || $("b-add")).focus(); }}, "Remove")));
  }));
  $("b-add").disabled = draft.length >= 12;
}

function styled() {  // which of the ready curves the draft is, if any
  const same = c => JSON.stringify(c) === JSON.stringify(draft);
  for (const b of document.querySelectorAll("input[name=style]")) {
    b.checked = b.value ? same(curves?.builtin[b.value]) : !["Quiet", "Balanced", "Cool"].some(n => same(curves?.builtin[n]));
    b.disabled = !!b.value && !curves?.builtin[b.value];
  }
}
$("styles").onchange = e => { const c = curves?.builtin[e.target.value]; if (c) { draft = structuredClone(c); changed(); } };

function changed() { table(); drawCurve(); later(); }
let timer;
const DRAFT = "prox-fan-draft";  // in this browser only: two open pages do not overwrite each other's
const keep = () => { try { localStorage.setItem(DRAFT, JSON.stringify(draft)); } catch {} };
const kept = () => { try { return JSON.parse(localStorage.getItem(DRAFT)); } catch { return null; } };
function later() { good = false; $("b-save").disabled = true; keep(); styled(); clearTimeout(timer); timer = setTimeout(check, 500); }

async function check() {
  if (!draft) return;
  replayAt = Date.now() / 1000;
  const sent = JSON.stringify(draft);
  let r;
  try { r = await api("/api/draft", {curve: draft, seconds: $("show-replay").checked ? range() : null}); } catch { return; }
  if (sent !== JSON.stringify(draft)) return;  // changed meanwhile: a newer check follows
  good = r.ok; replay = r.replay || null; replayNote = r.replay_note || "";
  $("check").className = r.ok ? "ok" : "no";
  $("check").textContent = r.ok ? "Good: prox-fan accepts this curve." : `Not accepted: ${r.reason || r.message}`;
  render(false); drawLive();
}

async function loadCurves() {
  const first = unread;
  unread = now.slow?.config == null;
  curves = await api("/api/curves");
  if (first) draft = structuredClone(kept() || curves.draft || curves.builtin["Balanced"] || curves.builtin["On the machine now"] || curves.builtin["Project default"]);
  const least = curves.builtin["Quiet"], picked = $("presets").value;
  $("fixed").textContent = least ? `The curve may be faster than ${least.map(p => `${p[0]} \u00b0C: ${num(p[1])} RPM`).join(", ")}, never slower.` : "";
  $("presets").replaceChildren(...Object.keys(curves.presets).map(n => el("option", {value: "p" + n}, n)), ...Object.keys(curves.builtin).filter(n => !["Quiet", "Balanced", "Cool"].includes(n)).map(n => el("option", {value: "b" + n}, n)));
  if (picked) $("presets").value = picked;
  $("b-del").disabled = !$("presets").value.startsWith("p");
  $("b-load").disabled = $("presets").disabled = !$("presets").value;
  styled();
  if (unread) drawCurve(); else if (first) changed(); else { drawCurve(); later(); }
}

$("presets").onchange = () => { $("b-del").disabled = !$("presets").value.startsWith("p"); };
$("b-load").onclick = () => { const v = $("presets").value, c = (v[0] === "p" ? curves.presets : curves.builtin)[v.slice(1)]; if (c) { draft = structuredClone(c); changed(); } };
$("b-del").onclick = async () => { const n = $("presets").value.slice(1); if (await ask("Delete preset?", `The preset "${n}" is removed from this computer.`, "Delete")) preset(n, null); };
$("b-preset").onclick = () => preset($("name").value, draft);
$("b-add").onclick = () => {  // in the middle of the widest step
  let i = 1;
  draft.forEach((p, k) => { if (k && p[0] - draft[k - 1][0] > draft[i][0] - draft[i - 1][0]) i = k; });
  const [a, b] = [draft[i - 1], draft[i]];
  draft.splice(i, 0, [Math.round((a[0] + b[0]) / 2), Math.round((a[1] + b[1]) / 20) * 10]);
  changed();
};
async function preset(name, curve) {
  const r = await api("/api/preset", {name, curve});
  $("save-result").replaceChildren(el("p", {className: r.ok ? "ok" : "no"}, r.ok ? (curve ? "Preset saved." : "Preset deleted.") : r.message));
  await loadCurves();
}

// ---------- logs

let tab = "events";
const HAPPENED = {hot: e => `The CPU got too hot: ${why(e.reason)}. Full speed${e.after == null ? "" : ` after ${num(e.after, " s")}`}.`, back: () => "The curve came back by itself.", end: e => `The curve ended: ${why(e.reason)}.`,
  bios: e => e.was === "software" ? "The curve went to full speed." : "Full speed was set in the BIOS.", dell: () => "Dell automatic took over.", software: () => "The curve took over.", unknown: () => "It is not clear who controls the fan.",
  change: e => `From this page: ${e.what}. ${e.message}`};
const grid = (heads, lines) => el("table", {}, el("thead", {}, el("tr", {}, ...heads.map(h => el("th", {}, h)))), el("tbody", {}, ...lines.map(l => el("tr", {}, ...l.map(c => el("td", {}, c))))));
const show = (...kids) => $("log").replaceChildren(...kids);

let days = [];
function showReadings() {
  show(el("p", {}, "Download a day (UTC): ", ...days.flatMap(d => [el("a", {href: `/csv/${d}`}, d), "  "])),
    grid(["Time, Sydney", "CPU", "Fan", "Power", "Busy", "Control"], rows.slice(-100).reverse().map(r => [full(r[0]), num(r[1], " \u00b0C"), num(r[2], " RPM"), num(r[3], " W", 1), num(r[4], " %", 1), CONTROL[r[5]]])));
}

async function showTab(name) {
  tab = name;
  $("old").hidden = true;
  for (const b of $("tabs").children) b.setAttribute("aria-selected", b.dataset.tab === name);
  try {
    if (name === "events") {
      const {events} = await api("/api/events");
      show(events.length ? grid(["Time, Sydney", "What happened"], events.map(e => [full(e.t), el("div", {}, HAPPENED[e.kind](e), ...(e.output ? [el("pre", {}, e.output)] : []))]))
        : el("p", {}, "Nothing yet."));
    } else if (name === "readings") {
      ({days} = await api("/api/days"));
      showReadings();
    } else if (name === "journal") {
      const {rows: list} = await api("/api/journal");
      show(list?.length ? grid(["Time, Sydney", "Unit", "Message"], list.slice().reverse().map(j => [full(j[0]), j[1], j[2]])) : el("p", {}, list ? "No lines." : "The log of the machine cannot be read."));
    } else {
      show(el("p", {}, "Reading the machine."));
      const r = await api("/api/sessions");
      if (tab !== name) return;
      show(r.error ? el("p", {className: "no"}, r.error) : el("p", {}, "Records of earlier tests of the fan software. They are history, not live."),
        grid(["From, Sydney", "To, Sydney", "Records", "File", ""], (r.sessions || []).map((s, i) => [full(s.start), full(s.end), num(s.records), s.path + (s.copies > 1 ? ` (${s.copies} copies)` : ""),
          el("button", {onclick: () => showSession(i)}, "Show")])));
    }
  } catch { show(el("p", {className: "no"}, "The page lost its server.")); }
}

let oldChart, oldData;
async function showSession(i) {
  const s = await api(`/api/sessions/${i}`);
  $("old").hidden = false;
  if (s.error) { $("old-title").textContent = s.error; return; }
  oldData = s;
  $("old-title").textContent = `History, not live: ${full(s.start)} to ${full(s.end)} Sydney. ${num(s.records)} records in ${s.runs} runs, highest ${num(s.max_c, " \u00b0C")}, heat priority in ${num(s.priority)} records.`
    + (s.step > 1 ? ` 1 of every ${s.step} records is drawn.` : "");
  drawSession();
  $("old").scrollIntoView({block: "nearest"});
}
function drawSession() {
  oldChart ??= new TimeChart($("old-chart"), "An earlier test: temperature and fan speed.");
  const s = oldData, pick = k => s.points.map(p => [p[0], p[k]]), gap = GAP * s.step;
  oldChart.draw({t0: s.start, t1: Math.max(s.end, s.start + 60), panels: [
    {title: "CPU temperature, \u00b0C", unit: "\u00b0C", height: 150, min: 30, max: topOf(s.points, 1, 90, 10), step: 10, gap, marks: [80, 90], lines: [{name: "CPU", key: "temp", hue: "--temp", points: pick(1)}]},
    {title: "Fan speed, RPM", unit: "RPM", height: 150, min: 0, max: topOf(s.points, 2, 5000, 1000), step: 1000, gap, lines: [{name: "fan speed", key: "fan", hue: "--fan", points: pick(2)}, {name: "target of the curve", key: "prox", hue: "--prox", dash: [2, 3], points: pick(3)}]}]});
  legend($("old-legend"), [["temp", "CPU temperature"], ["fan", "Fan speed"], ["prox", "Target of the curve", "dash"]]);
}

$("tabs").onclick = e => e.target.dataset.tab && showTab(e.target.dataset.tab);
$("tabs").onkeydown = e => {
  const step = {ArrowLeft: -1, ArrowRight: 1}[e.key], list = [...$("tabs").children];
  if (step) { const b = list[(list.indexOf(document.activeElement) + step + list.length) % list.length]; b.focus(); showTab(b.dataset.tab); }
};
setInterval(() => { if (["journal", "events"].includes(tab) && $("log").scrollTop === 0) showTab(tab); }, 30000);
setInterval(() => { if (isLive() !== wasLive) render(false); }, 1000);

// ---------- start

const again = () => { drawLive(); drawCurve(); if (!$("old").hidden && oldData) drawSession(); };
$("ranges").onchange = () => { replay = null; render(false); drawLive(); check(); };
$("show-power").onchange = drawLive;
$("show-replay").onchange = () => { drawLive(); check(); };
matchMedia("(prefers-color-scheme: dark)").onchange = again;
let resized;
addEventListener("resize", () => { clearTimeout(resized); resized = setTimeout(again, 200); });
showTab("events");
poll();
