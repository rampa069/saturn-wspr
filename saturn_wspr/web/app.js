"use strict";

const $ = (id) => document.getElementById(id);
const CYCLE = 120;
const HEAT_HOURS = 6;
let state = null;
let spots = [];
let bandFilter = localStorage.getItem("band") || "";
let range = +(localStorage.getItem("range") || 86400);
let cwBand = "";
let lastCycleSeen = null;
let knownIds = new Set();
let cwSpots = [];
let knownCw = new Set();

// ------------------------------------------------------------------------------------------------ theme

function applyTheme(t) {
  if (t === "light") document.documentElement.dataset.theme = "light";
  else delete document.documentElement.dataset.theme;
}
applyTheme(localStorage.getItem("theme"));
$("theme-btn").onclick = () => {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  localStorage.setItem("theme", next);
  applyTheme(next);
  renderHeat();
  renderMap();
  renderNcHistory();
  renderCwMap();
};

// ------------------------------------------------------------------------------------------------ helpers

const pad = (n) => String(n).padStart(2, "0");
const utcHM = (t) => { const d = new Date(t * 1000); return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`; };
const fmtInt = (n) => n == null ? "–" : Math.round(n).toLocaleString("en-US");
const ago = (t) => {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 90) return `${Math.round(s)} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
};
const dbmToW = (dbm) => {
  const w = 10 ** ((dbm - 30) / 10);
  return w >= 1 ? `${+w.toFixed(1)} W` : `${+(w * 1000).toPrecision(2)} mW`;
};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const r = await fetch(path, opts);
  const body = await r.json();
  if (!r.ok) throw Object.assign(new Error("request failed"), { body });
  return body;
}

// ------------------------------------------------------------------------------------------------ clock

function tick() {
  const now = Date.now() / 1000;
  const d = new Date();
  $("utc").textContent = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  const frac = (now % CYCLE) / CYCLE;
  $("cycle-ring").style.strokeDashoffset = String(94.25 * (1 - frac));
}
setInterval(tick, 1000);
tick();

// ------------------------------------------------------------------------------------------------ state

async function refresh() {
  try {
    state = await api("/api/state");
  } catch (e) {
    $("capture-text").textContent = "service unreachable";
    $("capture-pill").className = "pill bad";
    return;
  }
  renderHeader();
  renderTabs();
  renderTiles();
  renderBands();
  renderFilters();
  renderHeat();
  const lc = state.status.last_cycle?.cycle;
  if (lc !== lastCycleSeen) {
    lastCycleSeen = lc;
    loadSpots();
    loadStations();
  }
  loadCw();
  renderNcdxf();
  if (currentView() === "beacons") showBeacons();
}

// ------------------------------------------------------------------------------------------------ tabs

const VIEWS = ["wspr", "cw", "beacons", "station"];

function viewEnabled(v) {
  if (!state) return true;
  if (v === "cw") return state.config.cw;
  if (v === "beacons") return state.config.ncdxf && state.ncdxf.bands.some((b) => state.config.bands.includes(b.name));
  return true;
}

function currentView() {
  const v = location.hash.slice(1);
  return VIEWS.includes(v) && viewEnabled(v) ? v : "wspr";
}

function renderTabs() {
  const v = currentView();
  for (const a of $("tabs").querySelectorAll("a")) {
    a.hidden = !viewEnabled(a.dataset.view);
    a.classList.toggle("active", a.dataset.view === v);
  }
  for (const el of document.querySelectorAll(".view")) el.hidden = el.dataset.view !== v;
  if (v === "wspr" && map) map.invalidateSize();
  if (v === "beacons") showBeacons();
}
window.addEventListener("hashchange", () => {
  renderTabs();
  tip.hidden = true;
  if (state && currentView() === "cw") loadCw(true);
});

function renderHeader() {
  const c = state.config;
  $("station").textContent = c.callsign ? `${c.callsign} · ${c.locator || "no locator"} · ${c.input.toUpperCase()}` : "not configured";
  $("setup-banner").hidden = state.can_upload || !state.admin;
  $("settings-btn").hidden = !state.admin;
  const st = state.status;
  const pill = $("capture-pill");
  let text = st.capture, cls = "pill";
  if (st.capture === "running") {
    cls += st.decoding ? " warn" : " ok";
    text = st.decoding ? `decoding ${st.decoding.slice(-4, -2)}:${st.decoding.slice(-2)}` : `receiving ${c.bands.length} bands`;
  } else cls += " bad";
  pill.className = cls;
  $("capture-text").textContent = text;
  const err = $("error-banner");
  err.hidden = !st.capture_error;
  err.textContent = st.capture_error ? ` Capture: ${st.capture_error}` : "";

  const up = [];
  for (const [name, label] of [["wsprnet", "wsprnet"], ["pskreporter", "PSK Reporter"]]) {
    const on = c[`upload_${name}`] && state.can_upload;
    const r = state.uploads[name];
    up.push(on ? `${label}: ${r ? `${esc(r.message)} (${ago(r.time)})` : "waiting"}` : `${label}: off`);
  }
  $("uploads").innerHTML = up.join(" &nbsp;·&nbsp; ");
}

function sumBands(obj, key) {
  return Object.values(obj || {}).reduce((a, b) => a + (b[key] || 0), 0);
}

function renderTiles() {
  const s = state.stats;
  $("t-hour").textContent = fmtInt(sumBands(s.hour, "spots"));
  const busiest = Object.entries(s.hour || {}).sort((a, b) => b[1].spots - a[1].spots)[0];
  $("t-hour-note").textContent = busiest ? `busiest: ${busiest[0]} (${busiest[1].spots})` : "";
  $("t-calls").textContent = fmtInt(sumBands(s.day, "calls"));
  $("t-calls-note").textContent = `${fmtInt(sumBands(s.day, "spots"))} spots · ${fmtInt(s.total)} stored`;
  if (s.best_dx) {
    $("t-dx").textContent = `${fmtInt(s.best_dx.distance_km)} km`;
    $("t-dx-note").textContent = `${s.best_dx.callsign} ${s.best_dx.locator} · ${s.best_dx.band} · ${s.best_dx.snr} dB`;
  } else {
    $("t-dx").textContent = "–";
    $("t-dx-note").textContent = state.config.locator ? "" : "needs your locator";
  }
  const lc = state.status.last_cycle;
  if (lc) {
    $("t-cycle").textContent = `${lc.spots} spot${lc.spots === 1 ? "" : "s"}`;
    $("t-cycle-note").textContent = `${utcHM(lc.start)} UTC · decoded in ${lc.decode_seconds} s` +
      (lc.overflows ? ` · ${lc.overflows} overflow` : "");
  } else {
    $("t-cycle").textContent = "–";
    $("t-cycle-note").textContent = "first cycle in progress";
  }
}

function renderBands() {
  const lc = state.status.last_cycle;
  const hour = state.stats.hour || {};
  const html = state.config.bands.map((name) => {
    const b = state.bands.find((x) => x.name === name);
    const last = lc?.bands?.[name];
    const n = last ? last.spots : null;
    const h = hour[name]?.spots || 0;
    const cwOn = state.config.cw && state.config.cw_bands.includes(name);
    const cwHour = state.cw_stats.hour?.[name]?.spots || 0;
    return `<div class="band${b.dial_hz ? "" : " off"}" data-band="${name}"${b.dial_hz ? ' title="Show this band\'s WSPR spots"' : ""}>
      <div class="name">${b.label}${b.dial_hz ? `<span class="count${n ? "" : " zero"}">${n ?? "–"}</span>` : ""}</div>
      ${b.dial_hz ? `<div class="meta">${(b.dial_hz / 1e6).toFixed(4)} MHz</div>
      <div class="meta">${h} in the last hour</div>
      <div class="meta">noise ${last?.rms_dbfs != null ? last.rms_dbfs.toFixed(0) : "–"} dBFS</div>`
        : `<div class="meta">${(b.cw_centre_hz / 1e6 - 0.04).toFixed(3)}–${(b.cw_centre_hz / 1e6 + 0.04).toFixed(3)} MHz</div>
      <div class="meta">no WSPR: CW beacons and NCDXF</div>`}
      ${cwOn ? `<div class="meta">CW: ${cwHour} spot${cwHour === 1 ? "" : "s"}/h · ${last?.cw_stations ?? "–"} heard</div>` : ""}
    </div>`;
  }).join("");
  $("bands").innerHTML = html;
  for (const el of $("bands").querySelectorAll(".band")) {
    el.onclick = () => {
      if (!state.bands.find((x) => x.name === el.dataset.band)?.dial_hz) return;
      setFilter(el.dataset.band);
      location.hash = "#wspr";
    };
  }
}

function chips(el, values, active, onPick) {
  el.innerHTML = [""].concat(values).map((b) =>
    `<button class="chip${active === b ? " active" : ""}" data-band="${b}">${b || "All"}</button>`).join("");
  for (const c of el.querySelectorAll(".chip")) c.onclick = () => onPick(c.dataset.band);
}

function renderFilters() {
  const wspr = state.config.bands.filter((b) => state.bands.find((x) => x.name === b)?.dial_hz);
  if (bandFilter && !wspr.includes(bandFilter)) bandFilter = "";
  chips($("band-filter"), wspr, bandFilter, setFilter);
  for (const r of document.querySelectorAll("input[name=range]")) r.checked = +r.value === range;
  if (state.config.cw) {
    if (cwBand && !state.config.cw_bands.includes(cwBand)) cwBand = "";
    chips($("cw-band-filter"), state.config.cw_bands, cwBand, (b) => { cwBand = b; renderFilters(); loadCw(true); });
  }
}

function setFilter(b) {
  bandFilter = b;
  localStorage.setItem("band", b);
  renderFilters();
  renderBands();
  loadSpots();
  loadStations();
}

for (const r of document.querySelectorAll("input[name=range]")) {
  r.onchange = () => {
    range = +r.value;
    localStorage.setItem("range", String(range));
    loadSpots();
    loadStations();
  };
}

// ------------------------------------------------------------------------------------------------ heatmap

function seqColor(v, max) {
  if (!v) return null;
  const steps = 6;
  const i = Math.min(steps, Math.max(1, Math.ceil((v / Math.max(max, 1)) * steps)));
  return `var(--seq-${i})`;
}

function renderHeat() {
  if (!state) return;
  const now = state.now;
  const end = Math.floor(now / CYCLE) * CYCLE;           // start of the current cycle (not decoded yet)
  const n = (HEAT_HOURS * 3600) / CYCLE;
  const first = end - n * CYCLE;
  const byKey = new Map();
  let max = 0;
  for (const c of state.stats.cycles) {
    byKey.set(`${c.band}|${c.cycle}`, c);
    max = Math.max(max, c.spots || 0);
  }
  const wspr = new Set(state.bands.filter((b) => b.dial_hz).map((b) => b.name));
  const rows = state.config.bands.filter((b) => wspr.has(b)).map((band) => {
    let cells = "";
    for (let i = 0; i < n; i++) {
      const t = first + i * CYCLE;
      const c = byKey.get(`${band}|${t}`);
      const col = c ? seqColor(c.spots, max) : null;
      const style = col ? `background:${col}` : (c ? "" : "opacity:.35");
      cells += `<div class="cell" style="${style}" data-band="${band}" data-t="${t}" data-n="${c ? c.spots : ""}" data-rms="${c?.rms_dbfs ?? ""}"></div>`;
    }
    return `<div class="row"><div class="rlabel">${band}</div><div class="cells" style="grid-template-columns:repeat(${n},1fr)">${cells}</div></div>`;
  });
  let ticks = "";
  for (let h = 0; h <= HEAT_HOURS; h++) {
    const t = first + h * 3600;
    const left = (h / HEAT_HOURS) * 100;
    ticks += `<span style="left:${left}%">${utcHM(t)}</span>`;
  }
  rows.push(`<div class="axis"><div></div><div class="ticks">${ticks}</div></div>`);
  $("heat").innerHTML = rows.join("");
  $("heat-legend").innerHTML = `spots per cycle&nbsp; 0 <span class="sw" style="background:var(--surface-2)"></span>` +
    [1, 2, 3, 4, 5, 6].map((i) => `<span class="sw" style="background:var(--seq-${i})"></span>`).join("") + ` ${max || ""}`;
}

const tip = $("tooltip");
$("heat").addEventListener("mousemove", (e) => {
  const cell = e.target.closest(".cell");
  if (!cell) { tip.hidden = true; return; }
  const n = cell.dataset.n, rms = cell.dataset.rms;
  tip.innerHTML = `<b>${cell.dataset.band}</b> · ${utcHM(+cell.dataset.t)} UTC<br>` +
    (n === "" ? "not received" : `<b>${n}</b> spot${n === "1" ? "" : "s"}${rms ? ` · noise ${(+rms).toFixed(0)} dBFS` : ""}`);
  tip.hidden = false;
  const x = Math.min(e.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
  tip.style.left = `${x}px`;
  tip.style.top = `${e.clientY + 14}px`;
});
$("heat").addEventListener("mouseleave", () => { tip.hidden = true; });

// ------------------------------------------------------------------------------------------------ spots

const SPOT_ROWS = 500;

function query() {
  const since = Math.floor(Date.now() / 1000 - range);
  return `since=${since}${bandFilter ? `&band=${encodeURIComponent(bandFilter)}` : ""}`;
}

async function loadSpots() {
  try {
    spots = await api(`/api/spots?limit=${SPOT_ROWS}&${query()}`);
  } catch { return; }
  renderSpots();
}

function renderSpots() {
  const rows = spots;
  $("spots-empty").hidden = rows.length > 0;
  $("spots-note").textContent = rows.length >= SPOT_ROWS ? `latest ${SPOT_ROWS}` : `${rows.length} spot${rows.length === 1 ? "" : "s"}`;
  const first = knownIds.size === 0;
  $("spots").innerHTML = rows.map((s) => {
    const isNew = !first && !knownIds.has(s.id);
    const snrPct = Math.max(4, Math.min(100, ((s.snr + 30) / 40) * 100));
    return `<tr class="${isNew ? "new" : ""}">
      <td>${utcHM(s.cycle)}</td>
      <td><span class="badge">${esc(s.band)}</span></td>
      <td class="call"><a href="https://www.qrz.com/db/${encodeURIComponent(s.callsign)}" target="_blank" rel="noopener">${esc(s.callsign)}</a></td>
      <td>${esc(s.locator || "")}</td>
      <td class="num">${s.distance_km != null ? fmtInt(s.distance_km) : ""}</td>
      <td class="num">${s.bearing != null ? Math.round(s.bearing) + "°" : ""}</td>
      <td class="num"><span class="snr">${s.snr} dB<span class="bar"><i style="width:${snrPct}%"></i></span></span></td>
      <td class="num">${s.dbm != null ? dbmToW(s.dbm) : ""}</td>
      <td class="num">${s.drift}</td>
      <td class="num">${(s.freq_hz / 1e6).toFixed(6)}</td>
    </tr>`;
  }).join("");
  knownIds = new Set(spots.map((s) => s.id));
}

// ------------------------------------------------------------------------------------------------ map

// best SNR of a station -> sequential step (one hue, light = weak ... dark = strong on the light theme)
const SNR_STEPS = [-25, -20, -15, -10, -5];          // upper bounds of steps 1..5; step 6 is -5 dB and above
const snrStep = (snr) => 1 + SNR_STEPS.filter((t) => snr >= t).length;
const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const rad = (d) => (d * Math.PI) / 180, deg = (r) => (r * 180) / Math.PI;

let map = null, stationLayer = null, pathLayer = null, nightLayer = null;
let stations = [];

function makeMap(id) {
  const m = L.map(id, { worldCopyJump: true, minZoom: 1, zoomSnap: 0.5, scrollWheelZoom: false })
    .setView(state?.home || [30, 0], 2);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 12, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(m);
  return m;
}

function drawNight(layer, t) {
  layer.clearLayers();
  L.polygon(nightPolygon(t), { stroke: false, fillColor: "#000", fillOpacity: 0.22, interactive: false }).addTo(layer);
}

function homeMarkerOn(layer) {
  if (!state.home) return;
  L.circleMarker(state.home, {
    radius: 7, color: cssVar("--surface-1"), weight: 2, fillColor: cssVar("--warning"), fillOpacity: 1,
  }).bindTooltip(`${esc(state.config.callsign || "this station")} · ${esc(state.config.locator)}`).addTo(layer);
}

function initMap() {
  if (map || typeof L === "undefined") return;
  map = makeMap("map");
  nightLayer = L.layerGroup().addTo(map);
  pathLayer = L.layerGroup().addTo(map);
  stationLayer = L.layerGroup().addTo(map);
  map.on("click", () => pathLayer.clearLayers());
}

async function loadStations() {
  try {
    stations = await api(`/api/stations?${query()}`);
  } catch { return; }
  renderMap();
}

// points along the great circle a -> b ([lat, lon] degrees), longitudes kept continuous across the antimeridian
function greatCircle(a, b, n = 64) {
  const [p1, l1, p2, l2] = [rad(a[0]), rad(a[1]), rad(b[0]), rad(b[1])];
  const d = 2 * Math.asin(Math.sqrt(Math.sin((p2 - p1) / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin((l2 - l1) / 2) ** 2));
  if (d === 0) return [a, b];
  const pts = [];
  let prev = null;
  for (let i = 0; i <= n; i++) {
    const f = i / n, A = Math.sin((1 - f) * d) / Math.sin(d), B = Math.sin(f * d) / Math.sin(d);
    const x = A * Math.cos(p1) * Math.cos(l1) + B * Math.cos(p2) * Math.cos(l2);
    const y = A * Math.cos(p1) * Math.sin(l1) + B * Math.cos(p2) * Math.sin(l2);
    const z = A * Math.sin(p1) + B * Math.sin(p2);
    let lon = deg(Math.atan2(y, x));
    if (prev != null) while (lon - prev > 180) lon -= 360;
    if (prev != null) while (prev - lon > 180) lon += 360;
    prev = lon;
    pts.push([deg(Math.atan2(z, Math.hypot(x, y))), lon]);
  }
  return pts;
}

// night side of the earth at time t (Unix seconds): polygon bounded by the terminator and the dark pole
function nightPolygon(t) {
  const d = t / 86400 + 2440587.5 - 2451545.0;                          // days since J2000
  const g = rad((357.529 + 0.98560028 * d) % 360);
  const q = (280.459 + 0.98564736 * d) % 360;
  const lambda = rad(q + 1.915 * Math.sin(g) + 0.020 * Math.sin(2 * g));
  const eps = rad(23.439 - 0.00000036 * d);
  const decl = Math.asin(Math.sin(eps) * Math.sin(lambda));
  const ra = deg(Math.atan2(Math.cos(eps) * Math.sin(lambda), Math.cos(lambda)));
  const gmst = (280.46061837 + 360.98564736629 * d) % 360;
  const sunLon = ((ra - gmst + 540) % 360) - 180;                         // sub-solar longitude
  const pts = [];
  for (let lon = -180; lon <= 180; lon += 2) {
    const lat = deg(Math.atan(-Math.cos(rad(lon - sunLon)) / Math.tan(decl)));
    pts.push([lat, lon]);
  }
  const pole = decl > 0 ? -90 : 90;
  const ring = [[pole, -180], ...pts, [pole, 180]];
  return [-360, 0, 360].map((o) => ring.map(([la, lo]) => [la, lo + o]));  // copies for the wrapped world
}

function renderMap() {
  if (!state) return;
  initMap();
  if (!map) { $("map-note").textContent = "map library not loaded"; return; }
  drawNight(nightLayer, Date.now() / 1000);
  stationLayer.clearLayers();
  const ring = cssVar("--surface-1");
  const home = state.home;

  // weakest first so the strongest are drawn on top
  const sorted = [...stations].sort((a, b) => a.best_snr - b.best_snr);
  for (const st of sorted) {
    const m = L.circleMarker([st.lat, st.lon], {
      radius: 5, color: ring, weight: 1.5, fillColor: cssVar(`--seq-${snrStep(st.best_snr)}`), fillOpacity: 1,
    });
    m.bindTooltip(`<b>${esc(st.callsign)}</b> ${esc(st.locator)}<br>` +
      `${st.bands.map(esc).join(", ")} · ${st.spots} spot${st.spots === 1 ? "" : "s"}<br>` +
      `best ${st.best_snr} dB` + (st.distance_km != null ? ` · ${fmtInt(st.distance_km)} km` : "") +
      `<br>last heard ${utcHM(st.last)} UTC`, { direction: "top", offset: [0, -4] });
    m.on("click", (e) => {
      L.DomEvent.stopPropagation(e);
      pathLayer.clearLayers();
      if (home) L.polyline(greatCircle(home, [st.lat, st.lon]), { color: cssVar("--accent"), weight: 2 }).addTo(pathLayer);
    });
    m.addTo(stationLayer);
  }
  homeMarkerOn(stationLayer);
  $("map-legend").innerHTML = `best SNR&nbsp; &lt; −25 ` +
    [1, 2, 3, 4, 5, 6].map((i) => `<span class="sw" style="background:var(--seq-${i})"></span>`).join("") +
    ` ≥ −5 dB &nbsp; <span class="sw home"></span> this station`;
  const n = stations.length;
  $("map-note").textContent = `${n} station${n === 1 ? "" : "s"} with a locator` +
    `${bandFilter ? ` on ${bandFilter}` : ""} · shaded: night now · click a station for the great-circle path`;
}
setInterval(() => { if (map && currentView() === "wspr") renderMap(); }, 60000);   // the terminator moves

// ------------------------------------------------------------------------------------------------ CW

let cwRange = +(localStorage.getItem("cw-range") || 86400);
let cwMapData = null, cwMapLoaded = 0, cwMapKey = "";
let cwMap = null, cwLayer = null, cwNight = null;
const CW_SNR_STEPS = [8, 12, 16, 20, 25];          // dB in 500 Hz, upper bounds of steps 1..5
const cwStep = (snr) => 1 + CW_SNR_STEPS.filter((t) => snr >= t).length;

function cwQuery() {
  return `since=${Math.floor(Date.now() / 1000 - cwRange)}${cwBand ? `&band=${encodeURIComponent(cwBand)}` : ""}`;
}

for (const r of document.querySelectorAll("input[name=cw-range]")) {
  r.onchange = () => {
    cwRange = +r.value;
    localStorage.setItem("cw-range", String(cwRange));
    loadCw(true);
  };
}

async function loadCw(force = false) {
  if (!state.config.cw) return;
  for (const r of document.querySelectorAll("input[name=cw-range]")) r.checked = +r.value === cwRange;
  try {
    cwSpots = await api(`/api/cw_spots?limit=${SPOT_ROWS}&${cwQuery()}`);
  } catch { return; }
  renderCw();
  // the map once a minute, or at once when the filters change, and only while the tab is shown
  const key = `${cwBand}|${cwRange}`;
  if (currentView() !== "cw" || (!force && key === cwMapKey && Date.now() - cwMapLoaded < 60000)) return;
  try {
    cwMapData = await api(`/api/cw_map?${cwQuery()}`);
  } catch { return; }
  cwMapKey = key;
  cwMapLoaded = Date.now();
  renderCwMap();
}

function renderCw() {
  if (!state) return;
  const c = state.config, st = state.status.cw;
  if (!c.cw) return;
  const hour = state.cw_stats.hour || {};
  const hourSpots = Object.values(hour).reduce((a, b) => a + b.spots, 0);
  $("cw-t-hour").textContent = fmtInt(hourSpots);
  const busiest = Object.entries(hour).sort((a, b) => b[1].spots - a[1].spots)[0];
  $("cw-t-hour-note").textContent = busiest ? `busiest: ${busiest[0]} (${busiest[1].spots})` : "";
  const r = state.rbn;
  if (c.rbn === "off" || !r) {
    $("cw-t-rbn").textContent = "off";
    $("cw-t-rbn-note").textContent = "";
  } else {
    $("cw-t-rbn").textContent = c.rbn === "test" ? "test" : fmtInt(r.sent);
    const n = [c.rbn === "test" ? "nothing sent" : `spots sent · ${r.state}`];
    if (r.dropped) n.push(`${fmtInt(r.dropped)} over the limit`);
    if (r.failed) n.push(`${fmtInt(r.failed)} failed`);
    if (r.message) n.push(r.message);
    $("cw-t-rbn-note").textContent = n.join(" · ");
  }

  const parts = [`${c.cw_bands.length} band${c.cw_bands.length === 1 ? "" : "s"}`];
  if (!state.cw_dict) parts.push("no MASTER.SCP yet");
  if (c.cw_telnet_port) parts.push(`telnet :${c.cw_telnet_port}${st ? ` (${st.telnet_clients} connected)` : ""}`);
  if (st?.dropped_blocks) parts.push(`${fmtInt(st.dropped_blocks)} blocks dropped (CPU)`);
  parts.push(cwSpots.length >= SPOT_ROWS ? `latest ${SPOT_ROWS}` : `${cwSpots.length} spot${cwSpots.length === 1 ? "" : "s"}`);
  $("cw-status").textContent = parts.join(" · ");
  $("cw-empty").hidden = cwSpots.length > 0;
  const first = knownCw.size === 0;
  $("cw-spots").innerHTML = cwSpots.map((s) => {
    const isNew = !first && !knownCw.has(s.id);
    return `<tr class="${isNew ? "new" : ""}">
      <td>${utcHM(s.time)}</td>
      <td><span class="badge">${esc(s.band)}</span></td>
      <td class="call"><a href="https://www.qrz.com/db/${encodeURIComponent(s.callsign)}" target="_blank" rel="noopener">${esc(s.callsign)}</a></td>
      <td>${esc(s.country || "")}</td>
      <td class="num">${(s.freq_hz / 1e3).toFixed(1)}</td>
      <td class="num">${s.snr} dB</td>
      <td class="num">${s.wpm}</td>
    </tr>`;
  }).join("");
  knownCw = new Set(cwSpots.map((s) => s.id));
}

function renderCwMap() {
  const d = cwMapData;
  if (!d || !state) return;
  const ents = d.entities;
  const stations = ents.reduce((a, e) => a + e.stations, 0);
  const span = { 3600: "last hour", 21600: "6 hours", 86400: "24 hours", 604800: "7 days" }[cwRange];
  $("cw-t-stations").textContent = fmtInt(stations);
  $("cw-t-stations-note").textContent = `${span}${cwBand ? ` · ${cwBand}` : ""}`;
  $("cw-t-countries").textContent = fmtInt(ents.length);
  const conts = {};
  for (const e of ents) conts[e.cont] = (conts[e.cont] || 0) + 1;
  $("cw-t-countries-note").textContent = Object.entries(conts).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k} ${v}`).join(" · ");

  $("cw-new").innerHTML = d.new.length ? d.new.map((n) =>
    `<span class="chip static" title="${esc(n.name)}: first ${esc(n.call)} at ${utcHM(n.time)} UTC">${esc(n.name)}<small>${esc(n.call)} ${utcHM(n.time)}</small></span>`).join("")
    : `<span class="muted">none</span>`;
  $("cw-new-note").textContent = !d.cty ? "waiting for cty.dat" :
    `heard in the last 24 hours and not in the ${Math.min(7, Math.max(0, Math.round(d.history_days)))} days before`;

  if (typeof L === "undefined") return;
  if (!cwMap) {
    cwMap = makeMap("cw-map");
    cwNight = L.layerGroup().addTo(cwMap);
    cwLayer = L.layerGroup().addTo(cwMap);
  }
  cwMap.invalidateSize();
  drawNight(cwNight, Date.now() / 1000);
  cwLayer.clearLayers();
  const ring = cssVar("--surface-1");
  const maxSt = Math.max(1, ...ents.map((e) => e.stations));
  for (const e of [...ents].sort((a, b) => b.stations - a.stations)) {     // big circles under small ones
    const radius = 4 + 12 * Math.sqrt(e.stations / maxSt);
    L.circleMarker([e.lat, e.lon], {
      radius, color: ring, weight: 1.5, fillColor: cssVar(`--seq-${cwStep(e.best_snr)}`), fillOpacity: 0.9,
    }).bindTooltip(`<b>${esc(e.name)}</b> (${esc(e.prefix)}, ${e.cont})<br>` +
      `${e.stations} station${e.stations === 1 ? "" : "s"} · ${e.spots} spot${e.spots === 1 ? "" : "s"} · best ${e.best_snr} dB<br>` +
      `${e.bands.map(esc).join(", ")} · last ${utcHM(e.last)} UTC<br>` +
      `<span class="muted">${e.calls.map(esc).join(" ")}${e.stations > e.calls.length ? " …" : ""}</span>`,
      { direction: "top", offset: [0, -radius] })
      .on("click", () => cwMap.setView([e.lat, e.lon], Math.max(cwMap.getZoom(), 4)))
      .addTo(cwLayer);
  }
  homeMarkerOn(cwLayer);
  $("cw-map-legend").innerHTML = `best SNR&nbsp; &lt; 8 ` + [1, 2, 3, 4, 5, 6].map((i) => `<span class="sw" style="background:var(--seq-${i})"></span>`).join("") +
    ` ≥ 25 dB &nbsp;· size: stations`;
  $("cw-map-note").textContent = !d.cty ? "cty.dat not downloaded yet: countries appear after the first download" :
    `${ents.length} countries, ${fmtInt(stations)} stations, placed at the country's centre (cty.dat)` +
    (d.unplaced ? ` · ${d.unplaced} without a country (/MM, unknown prefix)` : "") + " · shaded: night now";
}

// ------------------------------------------------------------------------------------------------ NCDXF beacons

const NCDXF_SLOT = 10, NCDXF_CYCLE = 180;
const LEVELS = ["100 W", "10 W", "1 W", "0.1 W"];

function renderNcdxf() {
  const nc = state.ncdxf, c = state.config;
  const bandsOn = nc.bands.filter((b) => c.bands.includes(b.name));
  if (!c.ncdxf || bandsOn.length === 0) return;
  const heard = new Map(nc.heard.map((h) => [`${h.beacon}|${h.band}`, h]));
  const now = state.now;
  // on the air now: every 10 s each beacon moves one frequency up
  const slot = Math.floor((now % NCDXF_CYCLE) / NCDXF_SLOT);
  const onAir = new Set(nc.bands.map((b, i) => `${nc.beacons[(slot - i + 36) % 18].call}|${b.name}`));
  const head = `<tr><th>Beacon</th><th class="num">km</th>${bandsOn.map((b) =>
    `<th class="num" title="${(b.freq_hz / 1e6).toFixed(3)} MHz">${b.label.replace(" beacons", "")}</th>`).join("")}</tr>`;
  const rows = nc.beacons.map((bc) => {
    const cells = bandsOn.map((b) => {
      const h = heard.get(`${bc.call}|${b.name}`);
      const live = onAir.has(`${bc.call}|${b.name}`) ? " live" : "";
      if (!h) return `<td class="nc${live}"><span class="muted">·</span></td>`;
      const age = Math.max(0, Math.round((now - h.time) / 60));
      const fresh = age <= 15;
      const dots = LEVELS.map((_, i) => (i < h.levels ? "●" : "○")).join("");
      return `<td class="nc${live}${fresh ? "" : " stale"}"
        title="${bc.call} on ${(b.freq_hz / 1e6).toFixed(3)} MHz, ${age} min ago: ${h.snr} dB, heard down to ${LEVELS[h.levels - 1]}">
        <span class="sw" style="background:var(--seq-${Math.min(6, 2 + h.levels)})"></span><span class="snr">${h.snr}</span><span class="dots">${dots}</span></td>`;
    }).join("");
    return `<tr><td class="call" title="${esc(bc.place)} (${bc.locator})">${bc.call}<span class="muted"> ${esc(bc.place.split(",")[0])}</span></td>
      <td class="num">${bc.distance_km != null ? fmtInt(bc.distance_km) : ""}</td>${cells}</tr>`;
  }).join("");
  $("ncdxf").innerHTML = `<thead>${head}</thead><tbody>${rows}</tbody>`;
}

// ------------------------------------------------------------------------------------------------ beacons: 24 h

const NC_BIN = 900, NC_BINS = 96;                    // 15-minute steps over 24 hours
const NC_STEPS = [-15, -10, -5, 0, 5];               // SNR (dB in 2500 Hz) upper bounds of steps 1..5
const ncStep = (snr) => 1 + NC_STEPS.filter((t) => snr >= t).length;
let ncBand = localStorage.getItem("nc-band") || "";
let ncRows = [], ncLoaded = 0, ncEnd = 0;
let ncIndex = null;                                  // selected step; null = the latest, following live
let ncMap = null, ncNight = null, ncLayer = null, ncTimer = null;

function ncBands() {
  return state.ncdxf.bands.filter((b) => state.config.bands.includes(b.name));
}

async function showBeacons() {
  const bandsOn = ncBands();
  if (!bandsOn.length) return;
  if (!bandsOn.some((b) => b.name === ncBand)) ncBand = bandsOn.some((b) => b.name === "20m") ? "20m" : bandsOn[0].name;
  chips($("nc-band-filter"), bandsOn.map((b) => b.name), ncBand, (b) => {
    ncBand = b;
    localStorage.setItem("nc-band", b);
    showBeacons();
  });
  $("nc-band-filter").firstChild.remove();           // one band at a time: no "All"
  if (!ncMap && typeof L !== "undefined") {
    ncMap = makeMap("nc-map");
    ncNight = L.layerGroup().addTo(ncMap);
    ncLayer = L.layerGroup().addTo(ncMap);
  }
  ncMap?.invalidateSize();
  if (Date.now() - ncLoaded > 60000) {
    try {
      ncRows = await api(`/api/ncdxf?since=${Math.floor(Date.now() / 1000 - NC_BINS * NC_BIN - NC_BIN)}`);
      ncLoaded = Date.now();
    } catch { return; }
  }
  renderNcHistory();
}

// best hearing of each beacon in each 15-minute step on the selected band
function ncGrid() {
  ncEnd = Math.floor(Date.now() / 1000 / NC_BIN) * NC_BIN + NC_BIN;       // end of the current step
  const start = ncEnd - NC_BINS * NC_BIN;
  const grid = new Map(state.ncdxf.beacons.map((b) => [b.call, new Array(NC_BINS).fill(null)]));
  for (const [t, band, call, snr, levels] of ncRows) {
    if (band !== ncBand || t < start) continue;
    const i = Math.floor((t - start) / NC_BIN), row = grid.get(call);
    if (!row || i >= NC_BINS) continue;
    const c = row[i];
    if (!c) row[i] = { snr, levels, n: 1 };
    else { c.n++; if (snr > c.snr) c.snr = snr; if (levels > c.levels) c.levels = levels; }
  }
  return { grid, start };
}

function renderNcHistory() {
  if (!state || currentView() !== "beacons" || !ncBands().length) return;
  const { grid, start } = ncGrid();
  const sel = ncIndex ?? NC_BINS - 1;
  const t0 = start + sel * NC_BIN;
  $("nc-time").value = String(sel);
  $("nc-time-label").textContent = `${utcHM(t0)}–${utcHM(t0 + NC_BIN)} UTC${ncIndex == null ? " (now)" : ""}`;

  // heatmap: beacons x 15-minute steps
  const rows = state.ncdxf.beacons.map((b) => {
    const cells = grid.get(b.call).map((c, i) =>
      `<div class="cell${i === sel ? " sel" : ""}" ${c ? `style="background:var(--seq-${ncStep(c.snr)})"` : ""} data-i="${i}" data-call="${b.call}"></div>`).join("");
    return `<div class="row"><div class="rlabel">${b.call}</div><div class="cells" style="grid-template-columns:repeat(${NC_BINS},1fr)">${cells}</div></div>`;
  });
  let ticks = "";
  for (let h = 0; h <= 24; h += 3) ticks += `<span style="left:${(h / 24) * 100}%">${utcHM(start + h * 3600)}</span>`;
  rows.push(`<div class="axis"><div></div><div class="ticks">${ticks}</div></div>`);
  $("nc-heat").innerHTML = rows.join("");
  const legend = `best SNR&nbsp; &lt; −15 ` + [1, 2, 3, 4, 5, 6].map((i) => `<span class="sw" style="background:var(--seq-${i})"></span>`).join("") + ` ≥ +5 dB`;
  $("nc-heat-legend").innerHTML = `${legend} &nbsp;<span class="sw" style="background:var(--surface-2)"></span> not heard`;

  // map: paths to the beacons heard in the selected step
  if (!ncMap) return;
  drawNight(ncNight, t0 + NC_BIN / 2);
  ncLayer.clearLayers();
  const ring = cssVar("--surface-1");
  let heard = 0;
  const beacons = state.ncdxf.beacons.map((b) => ({ b, c: grid.get(b.call)[sel] }))
    .sort((x, y) => (x.c?.snr ?? -99) - (y.c?.snr ?? -99));                   // strongest drawn last, on top
  for (const { b, c } of beacons) {
    const pos = [b.lat, b.lon];
    if (c && state.home) {
      L.polyline(greatCircle(state.home, pos), { color: cssVar(`--seq-${ncStep(c.snr)}`), weight: 3, opacity: 0.9, interactive: false }).addTo(ncLayer);
    }
    if (c) heard++;
    L.circleMarker(pos, c
      ? { radius: 6, color: ring, weight: 1.5, fillColor: cssVar(`--seq-${ncStep(c.snr)}`), fillOpacity: 1 }
      : { radius: 5, color: cssVar("--text-secondary"), weight: 1.5, dashArray: "2 2", fillOpacity: 0 })
      .bindTooltip(`<b>${b.call}</b> ${esc(b.place)}` + (b.distance_km != null ? ` · ${fmtInt(b.distance_km)} km` : "") +
        `<br>${c ? `${c.snr} dB · heard down to ${LEVELS[c.levels - 1]} · ${c.n} time${c.n === 1 ? "" : "s"}` : "not heard"}`,
        { direction: "top", offset: [0, -4] })
      .addTo(ncLayer);
  }
  homeMarkerOn(ncLayer);
  $("nc-map-legend").innerHTML = `${legend} &nbsp;<span class="sw off"></span> not heard`;
  $("nc-map-note").textContent = `${ncBand} · ${heard} of ${state.ncdxf.beacons.length} beacons heard ` +
    `${utcHM(t0)}–${utcHM(t0 + NC_BIN)} UTC · best SNR in that step, at 100 W · shaded: night at that time`;
}

function ncSelect(i) {
  ncIndex = i >= NC_BINS - 1 ? null : i;
  renderNcHistory();
}

$("nc-time").oninput = (e) => { ncStop(); ncSelect(+e.target.value); };
$("nc-heat").addEventListener("click", (e) => {
  const cell = e.target.closest(".cell");
  if (cell) { ncStop(); ncSelect(+cell.dataset.i); }
});
$("nc-heat").addEventListener("mousemove", (e) => {
  const cell = e.target.closest(".cell");
  if (!cell) { tip.hidden = true; return; }
  const { grid, start } = ncGrid();
  const i = +cell.dataset.i, c = grid.get(cell.dataset.call)[i], t = start + i * NC_BIN;
  tip.innerHTML = `<b>${cell.dataset.call}</b> · ${ncBand} · ${utcHM(t)}–${utcHM(t + NC_BIN)} UTC<br>` +
    (c ? `best <b>${c.snr} dB</b> · down to ${LEVELS[c.levels - 1]} · heard ${c.n} time${c.n === 1 ? "" : "s"}` : "not heard");
  tip.hidden = false;
  tip.style.left = `${Math.min(e.clientX + 14, window.innerWidth - tip.offsetWidth - 8)}px`;
  tip.style.top = `${e.clientY + 14}px`;
});
$("nc-heat").addEventListener("mouseleave", () => { tip.hidden = true; });

function ncStop() {
  if (ncTimer) clearInterval(ncTimer);
  ncTimer = null;
  $("nc-play").textContent = "▶";
}
$("nc-play").onclick = () => {
  if (ncTimer) return ncStop();
  let i = ncIndex == null ? 0 : ncIndex + 1;
  if (i >= NC_BINS - 1) i = 0;
  $("nc-play").textContent = "❚❚";
  ncSelect(i);
  ncTimer = setInterval(() => {
    i++;
    ncSelect(i);
    if (i >= NC_BINS - 1) ncStop();
  }, 350);
};

// ------------------------------------------------------------------------------------------------ settings

const dlg = $("settings");
const form = $("settings-form");

function openSettings() {
  if (!state.admin) return;
  const c = state.config;
  form.callsign.value = c.callsign;
  form.locator.value = c.locator;
  form.antenna.value = c.antenna;
  for (const r of form.querySelectorAll("input[name=input]")) r.checked = r.value === c.input;
  form.upload_wsprnet.checked = c.upload_wsprnet;
  form.upload_pskreporter.checked = c.upload_pskreporter;
  $("band-toggles").innerHTML = state.bands.map((b) =>
    `<label title="${b.dial_hz ? `${(b.dial_hz / 1e6).toFixed(4)} MHz` : "no WSPR: 10 m CW beacons and NCDXF 28.200 MHz"}"><input type="checkbox" value="${b.name}"${c.bands.includes(b.name) ? " checked" : ""}><span>${b.label}</span></label>`).join("");
  for (const cb of $("band-toggles").querySelectorAll("input")) cb.onchange = updateBandLimit;
  form.cw.checked = c.cw;
  form.cw_telnet_port.value = c.cw_telnet_port || 0;
  form.cw_update_dict.checked = c.cw_update_dict;
  form.ncdxf.checked = c.ncdxf;
  for (const r of form.querySelectorAll("input[name=rbn]")) r.checked = r.value === c.rbn;
  form.rbn_name.value = c.rbn_name;
  form.rbn_qth.value = c.rbn_qth;
  form.rbn_validation.value = c.rbn_validation;
  $("cw-band-toggles").innerHTML = state.bands.filter((b) => b.cw_centre_hz).map((b) =>
    `<label title="CW ${(b.cw_centre_hz / 1e6 - 0.04).toFixed(3)}-${(b.cw_centre_hz / 1e6 + 0.04).toFixed(3)} MHz"><input type="checkbox" value="${b.name}"${c.cw_bands.includes(b.name) ? " checked" : ""}><span>${b.label}</span></label>`).join("");
  for (const cb of $("cw-band-toggles").querySelectorAll("input")) cb.onchange = updateBandLimit;
  form.cw.onchange = updateBandLimit;
  updateBandLimit();
  $("form-errors").textContent = "";
  dlg.showModal();
  form.callsign.focus();
}

function updateBandLimit() {
  const boxes = [...$("band-toggles").querySelectorAll("input")];
  const n = boxes.filter((b) => b.checked).length;
  for (const b of boxes) b.disabled = !b.checked && n >= state.max_bands;
  $("band-count").textContent = `(${n} of ${state.max_bands}: one receiver each)`;
  // CW only on received bands, at most max_cw_bands
  const rx = new Set(boxes.filter((b) => b.checked).map((b) => b.value));
  const cw = [...$("cw-band-toggles").querySelectorAll("input")];
  for (const b of cw) if (!rx.has(b.value)) b.checked = false;
  const m = cw.filter((b) => b.checked).length;
  for (const b of cw) b.disabled = !form.cw.checked || (!b.checked && (m >= state.max_cw_bands || !rx.has(b.value)));
  $("cw-band-count").textContent = `(${m} of ${state.max_cw_bands})`;
}

$("settings-btn").onclick = openSettings;
$("banner-settings").onclick = openSettings;
$("settings-cancel").onclick = () => dlg.close();

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = {
    callsign: form.callsign.value.trim().toUpperCase(),
    locator: form.locator.value.trim(),
    antenna: form.antenna.value.trim(),
    input: form.querySelector("input[name=input]:checked")?.value || "adc1",
    bands: [...$("band-toggles").querySelectorAll("input:checked")].map((b) => b.value),
    upload_wsprnet: form.upload_wsprnet.checked,
    upload_pskreporter: form.upload_pskreporter.checked,
    cw: form.cw.checked,
    cw_bands: [...$("cw-band-toggles").querySelectorAll("input:checked")].map((b) => b.value),
    cw_telnet_port: parseInt(form.cw_telnet_port.value || "0", 10) || 0,
    cw_update_dict: form.cw_update_dict.checked,
    ncdxf: form.ncdxf.checked,
    rbn: form.querySelector("input[name=rbn]:checked")?.value || "off",
    rbn_name: form.rbn_name.value.trim(),
    rbn_qth: form.rbn_qth.value.trim(),
    rbn_validation: form.rbn_validation.value,
  };
  try {
    await api("/api/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    dlg.close();
    refresh();
  } catch (err) {
    $("form-errors").textContent = (err.body?.errors || ["Could not save"]).join(" · ");
  }
});

refresh();
setInterval(refresh, 10000);
