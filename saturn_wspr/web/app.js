"use strict";

const $ = (id) => document.getElementById(id);
const CYCLE = 120;
const HEAT_HOURS = 6;
let state = null;
let spots = [];
let bandFilter = "";
let lastCycleSeen = null;
let knownIds = new Set();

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
  renderTiles();
  renderBands();
  renderHeat();
  const lc = state.status.last_cycle?.cycle;
  if (lc !== lastCycleSeen) {
    lastCycleSeen = lc;
    loadSpots();
  }
}

function renderHeader() {
  const c = state.config;
  $("station").textContent = c.callsign ? `${c.callsign} · ${c.locator || "no locator"} · ${c.input.toUpperCase()}` : "not configured";
  $("setup-banner").hidden = state.can_upload;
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
    return `<div class="band${bandFilter === name ? " active" : ""}" data-band="${name}" title="Click to filter the spot list">
      <div class="name">${name}<span class="count${n ? "" : " zero"}">${n ?? "–"}</span></div>
      <div class="meta">${(b.dial_hz / 1e6).toFixed(4)} MHz</div>
      <div class="meta">${h} in the last hour</div>
      <div class="meta">noise ${last?.rms_dbfs != null ? last.rms_dbfs.toFixed(0) : "–"} dBFS</div>
    </div>`;
  }).join("");
  $("bands").innerHTML = html;
  for (const el of $("bands").querySelectorAll(".band")) {
    el.onclick = () => setFilter(bandFilter === el.dataset.band ? "" : el.dataset.band);
  }
  const chips = [""].concat(state.config.bands).map((b) =>
    `<button class="chip${bandFilter === b ? " active" : ""}" data-band="${b}">${b || "All"}</button>`).join("");
  $("band-filter").innerHTML = chips;
  for (const el of $("band-filter").querySelectorAll(".chip")) el.onclick = () => setFilter(el.dataset.band);
}

function setFilter(b) {
  bandFilter = b;
  renderBands();
  renderSpots();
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
  const rows = state.config.bands.map((band) => {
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

async function loadSpots() {
  try {
    spots = await api("/api/spots?limit=500");
  } catch { return; }
  renderSpots();
}

function renderSpots() {
  const rows = spots.filter((s) => !bandFilter || s.band === bandFilter);
  $("spots-empty").hidden = rows.length > 0;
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

// ------------------------------------------------------------------------------------------------ settings

const dlg = $("settings");
const form = $("settings-form");

function openSettings() {
  const c = state.config;
  form.callsign.value = c.callsign;
  form.locator.value = c.locator;
  form.antenna.value = c.antenna;
  for (const r of form.querySelectorAll("input[name=input]")) r.checked = r.value === c.input;
  form.upload_wsprnet.checked = c.upload_wsprnet;
  form.upload_pskreporter.checked = c.upload_pskreporter;
  $("band-toggles").innerHTML = state.bands.map((b) =>
    `<label title="${(b.dial_hz / 1e6).toFixed(4)} MHz"><input type="checkbox" value="${b.name}"${c.bands.includes(b.name) ? " checked" : ""}><span>${b.name}</span></label>`).join("");
  for (const cb of $("band-toggles").querySelectorAll("input")) cb.onchange = updateBandLimit;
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
