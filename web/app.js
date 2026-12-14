"use strict";

const el = id => document.getElementById(id);
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const modelLabels = {
  blue: "Blue cutoff", fp32: "CNN · FP32", dynamic: "CNN · INT8 dynamic", static: "CNN · INT8 static",
};
const fields = document.querySelectorAll("#readings strong");
let catalog;
let mode = "replay";
let recording = [];
let history = [];
let socket;
let generation = 0;
let position = 0;
let sampleId = 1;
let playing = false;
let frozen = false;
let stale = false;
let loading = true;
let freshCount = 0;
let nextFrame = 0;
let lastPacket = 0;
let freezeTime = 0;
let connected = false;
let streamPort;

const isExternal = () => mode === "live" && catalog?.external;
const currentRun = () => catalog.runs.find(run => run.id === el("run").value);
const atEnd = () => !isExternal() && position === currentRun().length - 1;
const clock = value => Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
const percent = value => value == null ? "–" : value.toFixed(2) + "%";
const beerPercent = score => score == null ? null : Math.max(0, Math.min(100, score));
const delay = () => 1000 / Number(el("speed").value);
const rgb = values => `rgb(${values[0]}, ${values[1]}, ${values[2]})`;
const SCALE_LOW = 97;
const SCALE_HIGH = 100;
let events = [];
let lastState = null;

function setConnection(online, message) {
  connected = online;
  el("engine").textContent = message;
  el("engine").parentElement.classList.toggle("online", online);
}

function showError(message) {
  generation++;
  socket?.close();
  playing = frozen = loading = false;
  setConnection(false, "Disconnected");
  el("error").hidden = false;
  el("error").querySelector("span").textContent = message;
  render();
}

async function getJSON(url) {
  const response = await fetch(url, {signal: AbortSignal.timeout(10000)});
  if (!response.ok) throw new Error("Could not load " + url);
  return response.json();
}

function updateRuns() {
  const runs = catalog.runs.filter(run => run.style === el("style").value);
  el("run").replaceChildren(...runs.map(run => new Option(run.id, run.id)));
}

async function initialize() {
  try {
    catalog = await getJSON("/api/catalog");
    el("cutoff-label").textContent = "Switch " + catalog.cutoff.toFixed(2) + "%";
    document.querySelector(".mark-cutoff").style.left =
      (catalog.cutoff - SCALE_LOW) / (SCALE_HIGH - SCALE_LOW) * 100 + "%";
    updateRuns();
    renderResults();
    await openRun(false);
  } catch {
    showError("The dashboard could not load the run data. Check the Linewatch server.");
  }
}

async function openRun(autoplay) {
  const request = ++generation;
  socket?.close();
  socket = null;
  streamPort = null;
  history = [];
  recording = [];
  playing = frozen = stale = false;
  position = freshCount = 0;
  sampleId = 1;
  loading = true;
  el("error").hidden = true;
  resetLog();
  setConnection(false, "Connecting");
  render();
  const runId = currentRun().id;
  if (mode === "live") {
    connectModbus(runId, request, autoplay);
    return;
  }
  try {
    const frames = await getJSON("/api/replay/" + runId);
    if (request !== generation) return;
    recording = frames;
    loading = false;
    setConnection(true, "System online");
    addEvent(`Changeover ${runId} loaded. The line is full of rinse water.`);
    seekTo(0);
    if (autoplay) setPlaying(true);
  } catch {
    if (request === generation) showError("Could not load this changeover. Try reconnecting.");
  }
}

function connectModbus(runId, request, autoplay) {
  const url = new URL("/api/live/" + runId, location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(url);
  lastPacket = performance.now();
  socket.onclose = () => {
    if (generation === request) showError("Live feed disconnected. Reconnect or choose Replay.");
  };
  socket.onmessage = event => {
    if (request !== generation) return;
    const packet = JSON.parse(event.data);
    if (packet.error) return showError(packet.error);
    lastPacket = performance.now();
    const first = loading;
    loading = false;
    const changed = packet.frame || first || packet.stale !== stale ||
      packet.playing !== playing || packet.frozen !== frozen;
    if (!changed) return;
    setConnection(true, "System online");
    playing = packet.playing;
    frozen = packet.frozen;
    if (packet.port) {
      if (first) addEvent(`Connected to the Modbus simulator on TCP port ${packet.port}.`);
      streamPort = packet.port;
      sampleId = packet.sample;
      position = packet.position;
      freshCount = packet.freshCount;
      stale = packet.stale;
      if (packet.newRun) history = [];
      if (packet.frame) {
        history.push(packet.frame);
        if (history.length > 300) history.shift();
      }
    }
    render();
    if (first && autoplay) setPlaying(true);
  };
}

function seekTo(second, byUser = false) {
  position = second;
  sampleId = second + 1;
  history = recording.slice(0, second + 1);
  freshCount = Math.min(history.length, catalog.window);
  nextFrame = performance.now() + delay();
  stale = frozen = false;
  if (atEnd()) playing = false;
  if (byUser) {
    resetLog();
    addEvent("Jumped to " + clock(second) + ".");
  }
  render();
}

function setPlaying(active) {
  if (!connected || loading) return;
  if (active && atEnd()) return openRun(true);
  if (mode === "live") {
    socket.send(active ? "start" : "pause");
    return;
  }
  playing = active;
  nextFrame = performance.now() + delay();
  if (!active) frozen = false;
  render();
}

function toggleFreeze() {
  if (mode === "live") {
    socket.send("freeze");
    return;
  }
  frozen = !frozen;
  freezeTime = performance.now();
  if (!frozen) nextFrame = performance.now();
  render();
}

function tick() {
  const now = performance.now();
  if (mode === "live") {
    if (playing && !stale && now - lastPacket >= catalog.stale * 1000) {
      stale = true;
      render();
    }
    if ((loading || playing) && now - lastPacket > 4000) {
      showError("The live feed stopped responding. Valve recommendation reset to drain.");
    }
    return;
  }
  if (!playing) return;
  if (frozen) {
    if (!stale && now - freezeTime >= catalog.stale * 1000) {
      stale = true;
      freshCount = 0;
      render();
    }
    return;
  }
  if (now < nextFrame || atEnd()) return;
  nextFrame = now + delay();
  position++;
  sampleId++;
  stale = false;
  freshCount = Math.min(freshCount + 1, catalog.window);
  // A stale window needs ten new samples before its precomputed score is valid.
  const frame = recording[position];
  history.push(freshCount < catalog.window ? {...frame, scores: null} : frame);
  if (atEnd()) playing = false;
  render();
}

function renderDecision(frame) {
  const model = el("model").value;
  const score = stale || !connected ? null : frame?.scores?.[model];
  el("prediction").textContent = percent(beerPercent(score));
  el("raw-score").hidden = score == null || beerPercent(score) === score;
  el("raw-score").textContent = "Raw score " + percent(score);
  el("actual").textContent = isExternal() ? "Unavailable" : percent(frame?.actual);
  let streak = 0;
  for (const recent of history.slice(-3).reverse()) {
    if (!recent.scores || recent.scores[model] < catalog.cutoff) break;
    streak++;
  }
  const product = score != null && streak === 3;
  document.querySelectorAll(".confirm span").forEach((pip, index) => pip.classList.toggle("on", score != null && index < streak));
  placePointer("pointer-predicted", beerPercent(score));
  placePointer("pointer-actual", isExternal() ? null : frame?.actual);
  el("route").textContent = product ? "To product" : "Drain";
  el("route").classList.toggle("product", product);
  let reason;
  if (loading) reason = "Waiting for readings";
  else if (!connected) reason = "Connection lost";
  else if (stale) reason = "Stale sensor data";
  else if (score == null) reason = "Warming up · " + freshCount + " / " + catalog.window + " readings";
  else if (product) reason = "3 consecutive scores met cutoff";
  else if (streak) reason = "Confirming · " + streak + " / 3 readings";
  else reason = "Below " + catalog.cutoff.toFixed(4) + "% cutoff";
  if (el("reason").textContent !== reason) el("reason").textContent = reason;
}

function render() {
  const run = catalog && currentRun();
  const frame = history.at(-1);
  const disabled = loading || !connected;
  const finished = run && atEnd();
  const external = isExternal();
  for (const id of ["replay", "live"]) {
    el(id).setAttribute("aria-pressed", String(mode === id));
    el(id).disabled = !catalog;
  }
  el("style").disabled = el("run").disabled = !run || external;
  el("style").parentElement.hidden = el("run").parentElement.hidden = Boolean(external);
  document.querySelector(".key-actual").hidden = Boolean(external);
  el("toggle").disabled = el("restart").disabled = disabled;
  const action = playing ? "Pause" : finished ? "Replay" : "Play";
  el("toggle").querySelector("use").setAttribute("href", playing ? "#pause" : "#play");
  el("toggle").querySelector("span").textContent = action;
  el("toggle").setAttribute("aria-label", action + " simulation");
  el("restart").title = external ? "Reconnect to simulator" : "Restart changeover";
  el("restart").setAttribute("aria-label", el("restart").title);
  el("freeze").disabled = disabled || !playing || external;
  el("freeze").hidden = Boolean(external);
  el("freeze").querySelector("span").textContent = frozen ? "Resume sensor" : "Freeze sensor";
  el("freeze").setAttribute("aria-pressed", String(frozen));
  el("speed").parentElement.hidden = mode === "live";
  el("speed").disabled = disabled || mode === "live";
  el("seek").disabled = disabled || mode === "live" || frozen;
  el("seek").max = external ? Math.max(position, 1) : (run?.length || 2) - 1;
  el("seek").value = position;
  el("elapsed").textContent = clock(position);
  el("duration").textContent = external ? "Live" : clock(Number(el("seek").max));
  el("sample").textContent = frame ? "Sample " + sampleId : "No samples";
  let status = "Ready";
  if (loading) status = "Connecting";
  else if (!connected) status = "Disconnected";
  else if (stale) status = "Stale data";
  else if (frozen) status = "Sensor frozen";
  else if (finished) status = "Run complete";
  else if (playing) status = mode === "live" ? "Live readings" : "Replaying";
  else if (position) status = "Paused";
  if (el("feed-state").textContent !== status) el("feed-state").textContent = status;
  el("feed-state").classList.toggle("caution", frozen || stale || !connected);
  el("source-detail").textContent = mode === "replay"
    ? "Dataset replay · 1 sample/s"
    : (external ? "Read-only simulator" : "Local simulator") + " · TCP " + (streamPort || "…") + " · 1 Hz";
  fields.forEach((field, index) => {
    const decimals = [0, 0, 0, 1, 2, 0][index];
    field.textContent = frame ? frame.values[index].toFixed(decimals) : "–";
  });
  renderDecision(frame);
  if (catalog) {
    const state = derive();
    noteEvents(state);
    renderWindow(state);
    renderEvents();
  }
  drawChart();
  drawLiquid();
}

// ---- Clarity additions: the model's window, the event log, and the zoomed scale.

function derive() {
  const frame = history.at(-1);
  const model = el("model").value;
  const score = stale || !connected || loading ? null : frame?.scores?.[model] ?? null;
  let streak = 0;
  if (score != null) {
    for (const recent of history.slice(-3).reverse()) {
      if (!recent.scores || recent.scores[model] < catalog.cutoff) break;
      streak++;
    }
  }
  return {
    frame, score,
    product: score != null && streak === 3,
    above: score != null && score >= catalog.cutoff,
    full: freshCount >= catalog.window && !stale,
    ready: frame?.actual != null && frame.actual >= catalog.threshold,
    done: Boolean(history.length && atEnd()),
    stale, frozen, connected, loading,
  };
}

function resetLog() {
  events = [];
  lastState = null;
}

function addEvent(text, kind = "", key = text) {
  if (events[0]?.key === key) events.shift();  // keep only the newest of a repeated event
  events.unshift({time: clock(position), text, kind, key});
  if (events.length > 40) events.pop();
}

function noteEvents(s) {
  const p = lastState;
  lastState = s;
  if (!p || s.loading) return;
  if (!s.connected && p.connected) addEvent("Lost the connection to the sensor. Valve held on drain.", "fault");
  if (s.frozen && !p.frozen) addEvent("Sensor frozen. Its registers stop changing.", "alarm");
  if (s.stale && !p.stale) {
    addEvent(`No fresh reading for ${catalog.stale} s. Input is stale: window cleared, valve held on drain.`, "alarm");
  }
  if (!s.stale && p.stale) addEvent("Fresh readings again. Refilling the window.");
  if (s.full && !p.full) addEvent("Window full. The model starts predicting.");
  if (s.ready && !p.ready) addEvent(`Ground truth reaches ${catalog.threshold}% beer.`, "truth");
  if (s.above && !p.above && !s.product) {
    addEvent(`Prediction ${percent(s.score)} crosses the ${catalog.cutoff.toFixed(2)}% switch point. Confirming.`, "", "cross");
  }
  if (s.product && !p.product) addEvent("Three readings in a row above the switch point. Valve to product.", "product");
  if (!s.product && p.product && !s.stale && s.connected) addEvent("Prediction drops below the switch point. Valve back to drain.");
  if (s.done && !p.done) addEvent("Changeover finished.");
}

function renderEvents() {
  const list = el("events");
  if (!events.length) {
    const item = document.createElement("li");
    item.className = "empty";
    item.textContent = "Press Play to run the changeover.";
    list.replaceChildren(item);
    return;
  }
  list.replaceChildren(...events.slice(0, 14).map(event => {
    const item = document.createElement("li");
    item.className = event.kind;
    const time = document.createElement("time");
    time.textContent = event.time;
    const text = document.createElement("span");
    text.textContent = event.text;
    item.append(time, text);
    return item;
  }));
}

function renderWindow(s) {
  const list = el("window");
  if (list.children.length !== catalog.window) {
    list.replaceChildren(...Array.from({length: catalog.window}, () => document.createElement("li")));
  }
  const filled = freshCount > 0 ? history.slice(-freshCount) : [];
  [...list.children].forEach((cell, index) => {
    const frame = filled[filled.length - (catalog.window - index)];
    cell.classList.toggle("filled", Boolean(frame));
    cell.style.setProperty("--cell", frame ? rgb(frame.values) : "transparent");
  });
  list.classList.toggle("caution", s.stale);
  const count = el("window-count");
  count.textContent = s.stale ? "Cleared" : `${freshCount} of ${catalog.window}`;
  count.className = s.stale ? "caution" : s.full ? "full" : "";
  el("window-caption").textContent = s.stale
    ? "The input went stale, so the window was emptied. It refills with fresh readings."
    : s.full
      ? "Each cell is one reading, coloured by the light the sensor measured. Temperature, pH and conductivity go in too."
      : "The model needs 10 fresh readings in a row before it predicts.";
}

function placePointer(id, value) {
  const pointer = el(id);
  pointer.hidden = value == null;
  if (value == null) return;
  const share = (Math.min(Math.max(value, SCALE_LOW), SCALE_HIGH) - SCALE_LOW) / (SCALE_HIGH - SCALE_LOW);
  pointer.style.left = share * 100 + "%";
}

function renderResults() {
  el("run-count").textContent = catalog.runs.length;
  el("model-size").textContent = catalog.results.fp32.kb.toFixed(1);
  el("results-summary").textContent = "Across " + catalog.runs.length +
    " simulated changeovers, the FP32 model detected " + catalog.results.fp32.detected +
    " of " + catalog.ready + " ready readings. The blue cutoff detected " +
    catalog.results.blue.detected + ".";
  const tbody = el("scores");
  tbody.replaceChildren();
  for (const [id, result] of Object.entries(catalog.results)) {
    const row = tbody.insertRow();
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = modelLabels[id];
    row.append(name);
    const detection = 100 * result.detected / catalog.ready;
    const falseRate = 100 * result.false / (catalog.total - catalog.ready);
    const bar = document.createElement("span");
    bar.className = "bar";
    const fill = document.createElement("span");
    fill.style.width = detection + "%";
    bar.append(fill);
    const value = document.createElement("span");
    value.className = "rate";
    value.textContent = percent(detection);
    row.insertCell().append(value, bar);
    const count = document.createElement("small");
    count.textContent = " (" + result.false + "/" + (catalog.total - catalog.ready) + ")";
    row.insertCell().append(percent(falseRate), count);
    row.insertCell().textContent = result.kb ? result.kb.toFixed(1) + " KB" : "N/A";
  }
}

function contextFor(canvas) {
  const scale = Math.min(devicePixelRatio, 2);
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  ctx.clearRect(0, 0, width, height);
  return {ctx, width, height};
}

function drawChart() {
  const {ctx, width, height} = contextFor(el("chart"));
  const model = el("model").value;
  const length = isExternal() ? Math.max(history.length - 1, 60) : (catalog && currentRun()?.length - 1) || 90;
  const x = time => 44 + time / length * (width - 65);
  const y = fraction => height - 44 - fraction / 100 * (height - 66);
  const step = (width - 65) / length;
  // Shade the seconds where the ground truth was ready (99.5% beer or more).
  if (catalog) {
    ctx.fillStyle = "#dde6da";
    history.forEach((frame, index) => {
      if (frame.actual != null && frame.actual >= catalog.threshold) {
        ctx.fillRect(x(index) - step / 2, y(100), step + .5, y(0) - y(100));
      }
    });
  }
  ctx.font = "11px monospace";
  ctx.fillStyle = "#49554d";
  ctx.textAlign = "right";
  ctx.lineWidth = 1;
  ctx.setLineDash([]);
  for (const tick of [0, 25, 50, 75, 100]) {
    ctx.fillText(tick + "%", 35, y(tick) + 4);
    ctx.strokeStyle = "#d1d7d0";
    ctx.beginPath();
    ctx.moveTo(x(0), y(tick));
    ctx.lineTo(x(length), y(tick));
    ctx.stroke();
  }
  ctx.textAlign = "center";
  const spacing = Math.max(10, Math.ceil(length / (width / 80) / 10) * 10);
  for (let tick = 0; tick <= length; tick += spacing) {
    ctx.fillText((tick + Math.max(0, position + 1 - history.length)) + "s", x(tick), height - 6);
  }
  function line(values, color, dashed) {
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.lineWidth = dashed ? 1.8 : 2.6;
    ctx.setLineDash(dashed ? [5, 4] : []);
    let started = false;
    ctx.beginPath();
    values.forEach((value, index) => {
      if (value == null) started = false;
      else {
        if (started) ctx.lineTo(x(index), y(value));
        else ctx.moveTo(x(index), y(value));
        started = true;
      }
    });
    ctx.stroke();
    if (started) {
      ctx.beginPath();
      ctx.arc(x(values.length - 1), y(values.at(-1)), 3.5, 0, 2 * Math.PI);
      ctx.fill();
    }
  }
  line(history.map(frame => beerPercent(frame.scores?.[model])), "#108446", false);
  line(history.map(frame => frame.actual), "#444a47", true);
  // Valve strip under the plot: green while the valve would send beer to product.
  if (catalog) {
    history.forEach((frame, index) => {
      const recent = history.slice(Math.max(0, index - 2), index + 1);
      const product = recent.length === 3 && recent.every(item => item.scores && item.scores[model] >= catalog.cutoff);
      ctx.fillStyle = product ? "#108446" : "#d6dbd4";
      ctx.fillRect(x(index) - step / 2, height - 36, step + .5, 7);
    });
  }
}

// Advect bubbles through the sight glass. Liquid color follows the simulated mixture.
const bubbles = Array.from({length: 115}, () => ({
  x: Math.random(), y: Math.random(), size: 0.4 + Math.random() ** 3 * 2,
  speed: 0.07 + Math.random() * 0.13,
}));
let animation;
let phase = 0;
let previousTime = 0;
let visible = true;
function drawLiquid(now = performance.now()) {
  cancelAnimationFrame(animation);
  const {ctx, width, height} = contextFor(el("bubbles"));
  const frame = history.at(-1);
  if (!frame || !width || !height) return;
  const moving = playing && !frozen && !stale && visible && !reducedMotion.matches;
  if (moving) phase += Math.min(0.08, (now - previousTime) / 1000);
  previousTime = now;
  const beer = frame.actual ?? frame.scores?.[el("model").value] ?? 0;
  const color = {pale: "#ffbf32", amber: "#f78306", dark: "#983810"};
  const fraction = beerPercent(beer) / 100;
  const gradient = ctx.createLinearGradient(0, 0, 0, height);
  gradient.addColorStop(0, "#000");
  gradient.addColorStop(0.24, color[isExternal() ? "amber" : el("style").value]);
  gradient.addColorStop(0.65, "#743000");
  gradient.addColorStop(0.94, color[isExternal() ? "amber" : el("style").value]);
  gradient.addColorStop(1, "#000");
  ctx.fillStyle = gradient;
  ctx.globalAlpha = fraction * 0.94;
  ctx.fillRect(0, 0, width, height);
  // A soft leading edge crosses the tube as beer displaces the rinse water.
  if (fraction > 0 && fraction < 1) {
    const center = width * (fraction * 1.5 - 0.25);
    const front = ctx.createLinearGradient(center - width * .25, 0, center + width * .25, 0);
    front.addColorStop(0, "rgba(0,0,0,1)");
    front.addColorStop(1, "rgba(0,0,0,0)");
    ctx.globalCompositeOperation = "destination-in";
    ctx.globalAlpha = 1;
    ctx.fillStyle = front;
    ctx.fillRect(0, 0, width, height);
    ctx.globalCompositeOperation = "source-over";
  }
  ctx.globalAlpha = 1;
  ctx.strokeStyle = "rgba(255,245,202,.62)";
  ctx.lineWidth = .75;
  for (const bubble of bubbles) {
    const x = (bubble.x + phase * bubble.speed) % 1;
    const y = bubble.y + 0.05 * Math.sin(phase * 2 + bubble.x * 25) - 0.16 * x;
    ctx.beginPath();
    ctx.arc(x * width, (y + 1) % 1 * height, bubble.size, 0, Math.PI * 2);
    ctx.stroke();
  }
  if (moving) animation = requestAnimationFrame(drawLiquid);
}

el("launch").onclick = event => {
  event.preventDefault();
  if (!playing) setPlaying(true);
  const offset = document.querySelector(".mast").offsetHeight;
  const panel = document.querySelector(".console");
  const top = el("simulator").getBoundingClientRect().top;
  const bottom = panel.getBoundingClientRect().bottom;
  const overflow = Math.max(0, bottom - top + offset + 16 - window.innerHeight);
  const panelOffset = panel.getBoundingClientRect().top - top;
  const controlsOffset = document.querySelector(".toolbar").getBoundingClientRect().top - top;
  const shift = overflow > controlsOffset ? panelOffset - 8 : overflow;
  window.history.pushState(null, "", "#simulator");
  window.scrollBy({top: top - offset + shift});
};
el("toggle").onclick = () => setPlaying(!playing);
el("restart").onclick = () => openRun(playing || atEnd());
el("retry").onclick = () => catalog ? openRun(false) : initialize();
el("freeze").onclick = toggleFreeze;
el("seek").oninput = () => seekTo(Number(el("seek").value), true);
el("speed").onchange = () => { nextFrame = performance.now() + delay(); };
el("style").onchange = () => {
  updateRuns();
  openRun(playing);
};
el("run").onchange = () => openRun(playing);
el("model").onchange = () => {
  lastState = null;
  render();
};
for (const id of ["replay", "live"]) {
  el(id).onclick = () => {
    if (mode === id) return;
    mode = id;
    openRun(playing);
  };
}
el("explain").onclick = () => el("guide").showModal();
el("close-guide").onclick = () => el("guide").close();
el("guide").onclick = event => {
  if (event.target === el("guide")) {
    const bounds = el("guide").getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom) el("guide").close();
  }
};
function toggleNav(open) {
  el("menu-toggle").setAttribute("aria-expanded", String(open));
  el("menu-toggle").querySelector("use").setAttribute("href", open ? "#close" : "#menu");
  el("nav").classList.toggle("open", open);
}
el("menu-toggle").onclick = () => toggleNav(!el("nav").classList.contains("open"));
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && el("nav").classList.contains("open")) {
    toggleNav(false);
    el("menu-toggle").focus();
  }
});
document.addEventListener("click", event => {
  if (!el("menu-toggle").contains(event.target)) toggleNav(false);
});
const navLinks = [...document.querySelectorAll("nav a")];
function highlightSection() {
  const atBottom = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2;
  const current = atBottom ? navLinks.at(-1) :
    navLinks.filter(link => document.querySelector(link.hash).getBoundingClientRect().top < 155).at(-1);
  for (const link of navLinks) {
    if (link === current) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
}
window.addEventListener("scroll", highlightSection, {passive: true});
window.addEventListener("resize", () => { drawChart(); drawLiquid(); });
new IntersectionObserver(([entry]) => {
  visible = entry.isIntersecting;
  drawLiquid();
}).observe(el("liquid"));
reducedMotion.addEventListener("change", () => drawLiquid());
setInterval(tick, 50);
initialize();
