"use strict";
const $ = (id) => document.getElementById(id);
let S = null;              // latest state from the app
let page = "home";
let lastCaptures = 0, lastSolved = false;
let audio = null;

// ---------- helpers ----------
async function act(name, args = {}) {
  try {
    const r = await fetch("/api/" + name, { method: "POST", body: JSON.stringify(args) });
    const j = await r.json();
    if (!j.ok) toast(j.error || "Something went wrong");
  } catch (e) { toast("MRC+ isn't responding"); }
}
function toast(text) {
  const t = $("toast"); t.textContent = text; t.classList.add("show");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 3500);
}
function setText(id, text) { const e = $(id); if (e.textContent !== text) e.textContent = text; }
function dot(id, cls) { $(id).className = cls; }

function tone(freq, start, dur, vol = 0.25) {
  if (!audio) return;
  const o = audio.createOscillator(), g = audio.createGain();
  o.type = "sine"; o.frequency.value = freq;
  g.gain.setValueAtTime(0, audio.currentTime + start);
  g.gain.linearRampToValueAtTime(vol, audio.currentTime + start + 0.01);
  g.gain.exponentialRampToValueAtTime(0.001, audio.currentTime + start + dur);
  o.connect(g).connect(audio.destination);
  o.start(audio.currentTime + start); o.stop(audio.currentTime + start + dur + 0.05);
}
const beep = () => { tone(880, 0, 0.12); tone(1320, 0.08, 0.16); };
const chime = () => { [523, 659, 784, 1047].forEach((f, i) => tone(f, i * 0.11, 0.35, 0.2)); };
function unlockAudio() { if (!audio) audio = new (window.AudioContext || window.webkitAudioContext)(); if (audio.state === "suspended") audio.resume(); }

// ---------- navigation ----------
function show(p) {
  page = p;
  document.querySelectorAll(".nav").forEach((b) => b.classList.toggle("active", b.dataset.page === p));
  document.querySelectorAll(".page").forEach((s) => s.classList.toggle("active", s.id === "page-" + p));
  // only stream the video that's on screen
  $("preview").src = p === "home" ? "/stream/output?" + Date.now() : "";
  $("calib-cam").src = p === "calib" ? "/stream/camera?" + Date.now() : "";
}
document.querySelectorAll(".nav").forEach((b) => b.onclick = () => show(b.dataset.page));

// ---------- home ----------
let phoneMode = "usb";
document.querySelectorAll("#phone-mode button").forEach((b) => b.onclick = () => { phoneMode = b.dataset.v; renderMode(); if (phoneMode === "webcam") act("list_cameras"); });
function renderMode() {
  document.querySelectorAll("#phone-mode button").forEach((b) => b.classList.toggle("on", b.dataset.v === phoneMode));
  $("phone-ip").style.display = phoneMode === "wifi" ? "" : "none";
  $("webcam-pick").style.display = phoneMode === "webcam" ? "" : "none";
}
$("quest-btn").onclick = () => act(S && S.quest.on ? "quest_disconnect" : "quest_connect");
$("phone-btn").onclick = () => act(S && S.phone.on ? "phone_disconnect" : "phone_connect", { mode: phoneMode, ip: phoneMode === "webcam" ? $("webcam-pick").value : $("phone-ip").value });
$("reset-cam").onclick = () => act("reset_camera");
$("game-audio").onchange = (e) => act("set", { key: "game_audio", value: e.target.checked });
$("audio-device").onchange = (e) => act("set", { key: "audio_device", value: e.target.value });
{ let t = null; $("audio-volume").oninput = (e) => { setText("v-audio_volume", Math.round(e.target.value * 100) + "%");
  clearTimeout(t); t = setTimeout(() => act("set", { key: "audio_volume", value: e.target.value }), 80); }; }
$("game-flip").onchange = (e) => act("set", { key: "game_flip", value: e.target.checked });
$("cam-mirror").onchange = (e) => act("set", { key: "cam_mirror", value: e.target.checked });
$("out-size").onchange = (e) => act("set", { key: "out_size", value: e.target.value });

const fmt = { cam_bitrate: (v) => `${v} Mbps`, delay_ms: (v) => `${v > 0 ? "+" : ""}${v} ms`, cam_zoom: (v) => `${(+v).toFixed(2)}×`,
              cam_x: (v) => `${(+v * 100).toFixed(1)}%`, cam_y: (v) => `${(+v * 100).toFixed(1)}%` };
document.querySelectorAll("input[type=range][data-key]").forEach((r) => {
  let timer = null;
  r.oninput = () => {
    setText("v-" + r.dataset.key, fmt[r.dataset.key](r.value));
    clearTimeout(timer); timer = setTimeout(() => act("set", { key: r.dataset.key, value: r.value }), 60);
  };
});

function rxState(rx) { return rx.ok ? "on" : rx.on ? "mid" : "off"; }
function renderHome() {
  const q = S.quest, p = S.phone, st = S.settings;
  setText("quest-ip", st.quest_ip || "unknown (run Headset setup)");
  for (const [k, rx] of [["quest", q], ["phone", p]]) {
    const cls = rxState(rx);
    $(k + "-badge").className = "badge " + cls;
    setText(k + "-badge", rx.ok ? "Live" : rx.on ? "Connecting" : "Off");
    const s = $(k + "-status"); s.className = "status " + (rx.ok ? "ok" : rx.on ? (rx.status.startsWith("Not") ? "bad" : "mid") : "");
    setText(k + "-status", rx.status);
    setText(k + "-btn", rx.on ? "Disconnect" : "Connect");
  }
  setText("render-fps", S.render.error ? "Error: " + S.render.error : `${S.render.fps} fps`);
  document.querySelectorAll("input[type=range][data-key]").forEach((r) => {
    if (document.activeElement === r || !(r.dataset.key in st)) return;
    const v = st[r.dataset.key];
    if (String(r.value) !== String(v)) r.value = v;
    setText("v-" + r.dataset.key, fmt[r.dataset.key](r.value));
  });
  if (document.activeElement !== $("cam-mirror")) $("cam-mirror").checked = st.cam_mirror;
  if (document.activeElement !== $("game-flip")) $("game-flip").checked = st.game_flip;
  const wp = $("webcam-pick");
  const wopts = Object.entries(st.cameras || {}).map(([k, v]) => `<option value="${k}">${v}</option>`).join("") || `<option value="0">Looking for cameras... (Camera 1)</option>`;
  if (wp.dataset.opts !== wopts) { wp.innerHTML = wopts; wp.dataset.opts = wopts; wp.value = st.webcam_index; }
  const au = S.audio;
  if (document.activeElement !== $("game-audio")) $("game-audio").checked = au.on;
  setText("audio-status", au.status);
  const ad = $("audio-device");
  const aopts = `<option value="">Windows default</option>` + Object.entries(au.devices).map(([k, v]) => `<option value="${k}">${v}</option>`).join("");
  if (ad.dataset.opts !== aopts) { ad.innerHTML = aopts; ad.dataset.opts = aopts; }
  if (document.activeElement !== ad) ad.value = au.device;
  if (document.activeElement !== $("audio-volume")) { $("audio-volume").value = au.volume; setText("v-audio_volume", Math.round(au.volume * 100) + "%"); }
  if (document.activeElement !== $("out-size")) $("out-size").value = st.out_size;
}

// ---------- camera stream + background removal ----------
document.querySelectorAll(".seg[data-key]").forEach((seg) => seg.querySelectorAll("button").forEach((b) =>
  b.onclick = () => act("set", { key: seg.dataset.key, value: b.dataset.v })));
document.querySelectorAll("select[data-key]").forEach((sel) => sel.onchange = () => act("set", { key: sel.dataset.key, value: sel.value }));
$("cam-flip").onchange = (e) => act("set", { key: "cam_flip", value: e.target.checked });
$("cam-visible").onchange = (e) => act("set", { key: "cam_visible", value: e.target.checked });

function renderCamera() {
  const c = S.camera;
  document.querySelectorAll(".seg[data-key]").forEach((seg) => seg.querySelectorAll("button").forEach((b) =>
    b.classList.toggle("on", String(c[seg.dataset.key]) === b.dataset.v)));
  const dev = $("pc-device");
  const opts = Object.entries(c.devices).map(([k, v]) => `<option value="${k}">${v}</option>`).join("");
  if (dev.dataset.opts !== opts) { dev.innerHTML = opts; dev.dataset.opts = opts; }
  document.querySelectorAll("select[data-key]").forEach((sel) => { if (document.activeElement !== sel) sel.value = c[sel.dataset.key]; });
  const br = document.querySelector("input[data-key=cam_bitrate]");
  if (document.activeElement !== br) { br.value = c.cam_bitrate; setText("v-cam_bitrate", fmt.cam_bitrate(c.cam_bitrate)); }
  if (document.activeElement !== $("cam-flip")) $("cam-flip").checked = c.cam_flip;
  if (document.activeElement !== $("cam-visible")) $("cam-visible").checked = c.cam_visible;
  $("bg-phone").hidden = c.bg_mode !== "phone";
  $("bg-pc").hidden = c.bg_mode !== "pc";
  $("bg-calib").hidden = !c.calibrating;
  const badge = $("bg-badge");
  badge.className = "badge " + (c.calibrating ? "mid" : c.bg_mode === "off" ? "" : "on");
  setText("bg-badge", c.calibrating ? "Paused" : { phone: "Phone", pc: "PC", off: "Off" }[c.bg_mode]);
  setText("pc-status", c.pc_status);
  $("pc-status").className = "status " + (c.pc_status.startsWith("Running") ? "ok"
    : (c.pc_status.startsWith("Can") || c.pc_status.startsWith("Error")) ? "bad" : "mid");
  const st = c.stream || {};
  setText("stream-info", st.width ? `phone sending ${st.packed ? st.width / 2 : st.width}x${st.height} @ ${st.fps}` : "");
}

// ---------- setup ----------
const STEPS = ["dev", "plug", "pick", "auth", "prep"];
$("recheck").onclick = () => act("headset_recheck");
$("mbf-open").onclick = () => { act("headset_pause_for_mbf"); $("mbf-done").hidden = false; };
$("mbf-done").onclick = () => { act("headset_resume"); $("mbf-done").hidden = true; };

function renderSetup() {
  const h = S.headset;
  const usb = h.devices.filter((d) => !d.wifi);
  let cur;
  if (h.phase === "starting" || h.phase === "no_adb") cur = "plug";
  else if (h.phase === "authorize") cur = "auth";
  else if (h.phase === "preparing" || h.phase === "paused" || (h.phase === "ready" && h.checks.length)) cur = "prep";
  else if (h.phase === "ready") cur = "prep";
  else if (usb.length > 1 && !h.selected) cur = "pick";
  else if (usb.length) cur = "pick";
  else cur = "plug";
  const ci = STEPS.indexOf(cur);
  document.querySelectorAll("#stepper > li").forEach((li) => {
    const i = STEPS.indexOf(li.dataset.step);
    li.classList.toggle("current", i === ci || (li.dataset.step === "dev" && ci <= 1));
    li.classList.toggle("done", i < ci && !(li.dataset.step === "dev" && ci <= 1));
  });
  setText("plug-wait", h.phase === "no_adb" ? "Downloading Android tools…" : "Looking for headsets…");
  if (!$("plug-wait").querySelector(".spinner")) $("plug-wait").insertAdjacentHTML("afterbegin", '<span class="spinner"></span>');

  // devices
  const html = usb.map((d) => `<div class="device ${d.serial === h.selected ? "sel" : ""}" data-s="${d.serial}">
      <span class="dot ${d.state === "device" ? "on" : "mid"}" style="background:${d.state === "device" ? "var(--ok)" : "var(--warn)"}"></span>
      <div><div class="name">${d.model}</div><div class="sub">${d.serial}</div></div>
      <div class="state">${d.state === "device" ? "ready" : d.state === "unauthorized" ? "needs permission" : d.state}</div></div>`).join("")
    || '<p class="muted">No headset plugged in.</p>';
  if ($("devices").innerHTML !== html) {
    $("devices").innerHTML = html;
    $("devices").querySelectorAll(".device").forEach((e) => e.onclick = () => act("headset_select", { serial: e.dataset.s }));
  }

  // checks
  const icons = h.checks.map((c) => `<li><span class="ci ${c.status}"></span><div><div class="cl">${c.label}</div>
      <div class="cd">${c.detail || ""}</div></div></li>`).join("");
  if ($("checks").innerHTML !== icons) $("checks").innerHTML = icons || '<li><span class="ci run"></span><div class="cl">Starting…</div></li>';
  const patchFail = h.checks.some((c) => c.key === "patch" && c.status === "fail");
  $("mbf").hidden = !(patchFail || h.phase === "paused");
  if (h.phase === "paused") $("mbf-done").hidden = false;
  setText("setup-msg", h.message || "");
  dot("dot-headset", h.wireless || h.phase === "ready" ? "on" : h.devices.length ? "mid" : "off");
}

// ---------- calibrate ----------
$("calib-start").onclick = () => { unlockAudio(); lastCaptures = 0; lastSolved = false; act("calib_start"); };
$("calib-undo").onclick = () => act("calib_undo");
$("calib-restart").onclick = () => act("calib_restart");
$("calib-again").onclick = () => act("calib_restart");
$("calib-cancel").onclick = () => act("calib_stop");
$("calib-save").onclick = () => act("calib_save");
$("calib-launch").onclick = () => act("launch_beat_saber");

function renderCalib() {
  const c = S.calib;
  const hsOk = S.headset.connected, phOk = S.phone.ok;
  $("req-headset").className = "ci " + (hsOk ? "ok" : "off");
  $("req-phone").className = "ci " + (phOk ? "ok" : "off");
  setText("req-headset-d", hsOk ? (S.headset.ip ? `Connected (${S.headset.ip})` : "Connected") : "Plug it in and finish Headset setup.");
  setText("req-phone-d", phOk ? "Receiving video" : "Connect it on the Home page.");
  $("calib-start").disabled = !(hsOk && phOk);
  setText("calib-locked", hsOk && phOk ? "" : `Connect the ${!hsOk ? "headset" : ""}${!hsOk && !phOk ? " and " : ""}${!phOk ? "camera" : ""} to start.`);
  $("calib-intro").hidden = c.active;
  $("calib-run").hidden = !c.active || c.solved;
  $("calib-done").hidden = !c.active || !c.solved;
  if (!c.active) { lastCaptures = c.captures; return; }

  if (c.captures > lastCaptures) {
    beep();
    const f = $("flash"); f.classList.add("go"); setTimeout(() => f.classList.remove("go"), 60);
  }
  lastCaptures = c.captures;
  const complete = !!(c.saved && c.saved.ok === true);
  if (complete && !lastSolved) chime();
  lastSolved = complete;

  const conn = c.connected
    ? `<i class="${c.right_tracked ? "on" : "mid"}"></i>Calibration app connected · right controller ${c.right_tracked ? "tracked" : "NOT tracked"}`
    : `<span class="spinner"></span>${c.client_status || "Opening the calibration app on the headset…"}`;
  if ($("calib-conn").innerHTML !== conn) $("calib-conn").innerHTML = conn;
  setText("calib-title", `Target ${Math.min(c.idx + 1, c.total)} of ${c.total}`);
  setText("calib-distance", c.distance);
  setText("calib-howto", `Hold your right ${c.controller} upright, facing the phone, so it fills the outline on screen (the cross marks the middle). Then pull the trigger.`);
  setText("calib-msg", c.message || "");
  const dots = Array.from({ length: c.total }, (_, i) => `<span class="${i < c.idx ? "done" : i === c.idx ? "cur" : ""}"></span>`).join("");
  if ($("calib-dots").innerHTML !== dots) $("calib-dots").innerHTML = dots;

  if (c.solved) {
    const q = $("calib-quality"); q.className = "result-badge " + c.quality; setText("calib-quality", c.quality.toUpperCase());
    setText("calib-result", `Accuracy ${c.err} px · lens ${c.hfov}° wide · camera at ${c.camera.join(", ")} m`);
    const sv = $("calib-saved"), done = c.saved && c.saved.ok === true, failed = c.saved && c.saved.ok === false;
    setText("calib-done-title", done ? "Calibration complete" : failed ? "Couldn't save it" : "Saving into Beat Saber…");
    sv.className = "status " + (done ? "ok" : failed ? "bad" : "mid");
    setText("calib-saved", c.saved ? c.saved.message : "");
    $("calib-launch").hidden = !done;
    $("calib-save").hidden = !failed;
  }
}

// ---------- main loop ----------
async function poll() {
  try {
    const r = await fetch("/api/state");
    S = await r.json();
    { const up = S.update || {}; $("update-bar").hidden = up.phase !== "available"; if (up.phase === "available") setText("update-text", `MRC+ ${up.latest} is available (you have ${up.version}).`); renderUpdates(up); }
    renderHome(); renderCamera(); renderSetup(); renderCalib();
    dot("dot-quest", rxState(S.quest)); dot("dot-phone", rxState(S.phone));
  } catch (e) { /* app closed */ }
  setTimeout(poll, 250);
}
(async () => {
  const r = await fetch("/api/state"); S = await r.json();
  phoneMode = S.settings.phone_mode || "usb"; $("phone-ip").value = S.settings.phone_ip || "";
  renderMode();
  // first run: start on headset setup until a headset has been set up
  const want = location.hash.slice(1);
  show(["home", "setup", "calib", "updates"].includes(want) ? want : (S.headset.ip ? "home" : "setup"));
  poll();
})();

$("update-btn").onclick = () => show("updates");
$("upd-check").onclick = () => act("update_check");
$("upd-install").onclick = () => act("update_install");
function renderUpdates(u) {
  setText("upd-version", u.version);
  const busy = u.phase === "downloading" || u.phase === "installing";
  setText("upd-message", u.message || "");
  $("upd-message").className = "status " + (u.phase === "latest" ? "ok" : u.phase === "error" ? "bad" : u.phase === "idle" ? "" : "mid");
  const b = $("upd-badge"); b.className = "badge " + (u.phase === "available" ? "mid" : u.phase === "latest" ? "on" : "");
  setText("upd-badge", u.phase === "available" ? "Update available" : u.phase === "latest" ? "Up to date" : busy ? "Updating" : "");
  $("upd-bar-wrap").hidden = !busy;
  $("upd-bar").style.width = (u.phase === "installing" ? 100 : u.progress * 100) + "%";
  $("upd-install").hidden = u.phase !== "available";
  $("upd-install").disabled = !u.can_install;
  $("upd-check").disabled = busy || u.phase === "checking";
  setText("upd-notes", u.phase === "available" && u.notes ? "What's new:\n" + u.notes : "");
}
