// Jarvis console: behaves like the ESP32 (16 kHz s16le PCM up, 24 kHz PCM streamed down),
// plus settings and the live conversation log.
"use strict";

const $ = (id) => document.getElementById(id);
const IN_RATE = 16000;
const OUT_RATE = 24000;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

const nf2 = new Intl.NumberFormat("id-ID", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const secs = (ms) => (ms === undefined || ms === null || Number.isNaN(ms) ? "–" : nf2.format(ms / 1000));
const escapeHtml = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const PROVIDER_NAMES = { openai_audio: "gpt-audio-mini", edge: "Edge", elevenlabs: "ElevenLabs" };
const providerName = (p) => PROVIDER_NAMES[p] || p;

// ------------------------------------------------------------------ server

let adminKey = localStorage.getItem("jarvis.adminKey") || "";
$("adminKey").value = adminKey;

function headers(extra = {}) {
  const h = { ...extra };
  if (adminKey) h["Authorization"] = `Bearer ${adminKey}`;
  return h;
}

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: headers(opts.headers || {}) });
  if (!res.ok) {
    const err = new Error(`${res.status} ${(await res.text()).slice(0, 200)}`);
    err.status = res.status;
    throw err;
  }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res;
}

function setConn(tone, text) {
  $("conn").dataset.tone = tone;
  $("connText").textContent = text;
}

// ------------------------------------------------------------------ audio out

let ctx = null, outBus = null, outAnalyser = null;
function audioCtx() {
  if (!ctx) {
    ctx = new (window.AudioContext || window.webkitAudioContext)();
    outAnalyser = ctx.createAnalyser();
    outAnalyser.fftSize = 512;
    outAnalyser.smoothingTimeConstant = 0.55;
    outBus = ctx.createGain();
    outBus.connect(outAnalyser);
    outAnalyser.connect(ctx.destination);
  }
  if (ctx.state === "suspended") ctx.resume();
  return ctx;
}

class PcmPlayer {
  constructor(rate) {
    this.rate = rate;
    this.next = 0;
    this.sources = new Set();
    this.carry = null;
    this.started = false;
  }
  push(bytes) {
    if (this.carry) {
      const joined = new Uint8Array(this.carry.length + bytes.length);
      joined.set(this.carry);
      joined.set(bytes, this.carry.length);
      bytes = joined;
      this.carry = null;
    }
    if (bytes.length % 2) {
      this.carry = bytes.slice(-1);
      bytes = bytes.slice(0, -1);
    }
    if (!bytes.length) return;
    const c = audioCtx();
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const n = bytes.length / 2;
    const buf = c.createBuffer(1, n, this.rate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < n; i++) ch[i] = view.getInt16(i * 2, true) / 32768;
    const src = c.createBufferSource();
    src.buffer = buf;
    src.connect(outBus);
    // small jitter buffer on the first chunk, then play back-to-back
    const t = Math.max(c.currentTime + (this.started ? 0.02 : 0.12), this.next);
    src.start(t);
    src.onended = () => this.sources.delete(src);
    this.started = true;
    this.next = t + buf.duration;
    this.sources.add(src);
  }
  stop() {
    for (const s of this.sources) { try { s.stop(); } catch (_) { /* already stopped */ } }
    this.sources.clear();
  }
  get endsIn() { return ctx ? Math.max(0, this.next - ctx.currentTime) : 0; }
}

// Stream a PCM response into a player. Returns {firstByteMs, bytes}.
async function playStream(res, player, t0, onFirst) {
  const reader = res.body.getReader();
  let first = null, total = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    if (value && value.length) {
      if (first === null) { first = performance.now() - t0; onFirst && onFirst(first); }
      total += value.length;
      player.push(value);
    }
  }
  return { firstByteMs: first, bytes: total };
}

// ------------------------------------------------------------------ audio in

let micStream = null, micAnalyser = null, recChunks = [], recording = false, recRate = 48000;

async function ensureMic() {
  if (micStream) return;
  const c = audioCtx();
  micStream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const worklet = `class Rec extends AudioWorkletProcessor {
    process(inputs) { const ch = inputs[0][0]; if (ch) this.port.postMessage(ch.slice(0)); return true; }
  } registerProcessor("rec", Rec);`;
  await c.audioWorklet.addModule(URL.createObjectURL(new Blob([worklet], { type: "application/javascript" })));
  const source = c.createMediaStreamSource(micStream);
  const recNode = new AudioWorkletNode(c, "rec");
  recRate = c.sampleRate;
  recNode.port.onmessage = (e) => { if (recording) recChunks.push(e.data); };
  source.connect(recNode);
  // Analyser for the scope; routed into a muted gain so the browser keeps pulling it.
  micAnalyser = c.createAnalyser();
  micAnalyser.fftSize = 512;
  micAnalyser.smoothingTimeConstant = 0.5;
  const mute = c.createGain();
  mute.gain.value = 0;
  source.connect(micAnalyser);
  micAnalyser.connect(mute);
  mute.connect(c.destination);
}

function toPcm16k(chunks, rate) {
  const len = chunks.reduce((a, c) => a + c.length, 0);
  const all = new Float32Array(len);
  let o = 0;
  for (const c of chunks) { all.set(c, o); o += c.length; }
  const ratio = rate / IN_RATE;
  const n = Math.floor(len / ratio);
  const out = new Int16Array(n);
  for (let i = 0; i < n; i++) {
    const start = Math.floor(i * ratio), end = Math.min(len, Math.floor((i + 1) * ratio));
    let s = 0;
    for (let j = start; j < end; j++) s += all[j];
    const v = s / Math.max(1, end - start);
    out[i] = Math.max(-32768, Math.min(32767, Math.round(v * 32767)));
  }
  return new Uint8Array(out.buffer);
}

// ------------------------------------------------------------------ scope
// A ring of ticks around the talk button. It only ever shows real signal:
// the mic spectrum while recording, Jarvis's voice while speaking, a sweep while waiting.

const scope = (() => {
  const canvas = $("scope");
  const g = canvas.getContext("2d");
  const N = 108;
  const levels = new Float32Array(N);
  const bins = new Uint8Array(256);
  let mode = "idle", raf = 0, last = 0, sweep = 0, colors = {}, cssSize = 300;

  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const v = (n) => cs.getPropertyValue(n).trim();
    colors = { idle: v("--scope-idle"), rec: v("--rec"), accent: v("--accent") };
    // Older canvases ignore oklch(): fall back to sRGB equivalents.
    g.strokeStyle = "#010203";
    g.strokeStyle = colors.accent;
    if (g.strokeStyle === "#010203") colors = { idle: "#484440", rec: "#fb6252", accent: "#f3ae51" };
  }

  function resize() {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    cssSize = canvas.clientWidth || 300;
    canvas.width = Math.round(cssSize * dpr);
    canvas.height = Math.round(cssSize * dpr);
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw();
  }

  function sample(analyser) {
    analyser.getByteFrequencyData(bins);
    const half = N / 2;
    for (let i = 0; i < half; i++) {
      // speech band, more resolution at the low end
      const b = 2 + Math.floor(Math.pow(i / half, 1.35) * 86);
      const v = Math.max(0, (bins[b] / 255 - 0.22) / 0.78);
      const target = Math.min(1, v * 1.25);
      for (const k of [i, N - 1 - i]) levels[k] = target > levels[k] ? target : levels[k] * 0.86;
    }
  }

  function draw() {
    const c = cssSize / 2;
    const r0 = cssSize * 0.325;
    const maxLen = cssSize * 0.155;
    g.clearRect(0, 0, cssSize, cssSize);
    g.lineCap = "round";
    g.lineWidth = 2;
    const live = mode === "recording" || mode === "speaking";
    for (let i = 0; i < N; i++) {
      const a = -Math.PI / 2 + (i / N) * Math.PI * 2;
      let v = 0, color = colors.idle, alpha = 1;
      if (live) {
        v = levels[i];
        color = mode === "recording" ? colors.rec : colors.accent;
        alpha = 0.32 + 0.68 * Math.min(1, v * 1.6);
      } else if (mode === "thinking") {
        let d = Math.abs(((a - sweep) % (Math.PI * 2) + Math.PI * 3) % (Math.PI * 2) - Math.PI);
        const h = reducedMotion.matches ? 0.35 : Math.max(0, 1 - d / 1.2);
        v = h * 0.22;
        color = colors.accent;
        alpha = 0.18 + 0.82 * h;
      } else {
        v = levels[i]; // decaying tail after speaking/recording
        color = v > 0.02 ? colors.accent : colors.idle;
        alpha = v > 0.02 ? 0.3 + 0.7 * v : 1;
      }
      const len = 3 + v * maxLen;
      const cos = Math.cos(a), sin = Math.sin(a);
      g.globalAlpha = alpha;
      g.strokeStyle = color;
      g.beginPath();
      g.moveTo(c + cos * r0, c + sin * r0);
      g.lineTo(c + cos * (r0 + len), c + sin * (r0 + len));
      g.stroke();
    }
    g.globalAlpha = 1;
  }

  function frame(t) {
    const dt = last ? Math.min(0.05, (t - last) / 1000) : 0;
    last = t;
    if (mode === "recording" && micAnalyser) sample(micAnalyser);
    else if (mode === "speaking" && outAnalyser) sample(outAnalyser);
    else for (let i = 0; i < N; i++) levels[i] *= 0.86;
    if (mode === "thinking") sweep = (sweep + dt * (Math.PI * 2) / 1.6) % (Math.PI * 2);
    draw();
    const settled = mode === "idle" && levels.every((v) => v < 0.01);
    if (settled || (mode === "thinking" && reducedMotion.matches)) { raf = 0; last = 0; levels.fill(0); draw(); return; }
    raf = requestAnimationFrame(frame);
  }

  function setMode(m) {
    mode = m;
    if (!raf) raf = requestAnimationFrame(frame);
  }

  readColors();
  resize();
  new ResizeObserver(resize).observe(canvas);
  return { setMode };
})();

// ------------------------------------------------------------------ talk state

const ptt = $("ptt");
const IDLE_HINT = 'Tahan tombol atau <kbd>Spasi</kbd> sambil bicara, lalu lepas.';
const STATES = {
  idle: { name: "Siap", hint: IDLE_HINT, html: true },
  recording: { name: "Mendengarkan", hint: "Lepas untuk mengirim." },
  thinking: { name: "Berpikir", hint: "Mendengar dan menyusun jawaban…" },
  speaking: { name: "Bicara", hint: "Tekan tombol untuk memotong." },
  error: { name: "Gagal", hint: "" },
};
let recTimer = 0;

function setState(state, hint) {
  const s = STATES[state];
  document.body.dataset.state = state;
  $("stateName").textContent = s.name;
  if (hint !== undefined) $("hint").textContent = hint;
  else if (s.html) $("hint").innerHTML = s.hint;
  else $("hint").textContent = s.hint;
  ptt.setAttribute("aria-label", state === "speaking" ? "Potong jawaban dan bicara lagi" : "Tahan untuk bicara");
  scope.setMode(state === "error" ? "idle" : state);
  clearInterval(recTimer);
  $("stateTime").textContent = "";
  if (state === "recording") {
    const t0 = performance.now();
    const tick = () => {
      const s = Math.floor((performance.now() - t0) / 1000);
      $("stateTime").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
    };
    tick();
    recTimer = setInterval(tick, 250);
  }
}

let current = null; // {controller, player}

function stopCurrent() {
  if (!current) return;
  current.controller.abort();
  current.player.stop();
  current = null;
  setPreviewButton(null);
}

async function startTalk() {
  if (recording) return;
  stopCurrent(); // barge-in
  try { await ensureMic(); }
  catch (e) { setState("error", `Mikrofon tidak bisa dipakai: ${e.message}`); return; }
  recChunks = [];
  recording = true;
  setState("recording");
}

async function endTalk() {
  if (!recording) return;
  recording = false;
  const pcm = toPcm16k(recChunks, recRate);
  recChunks = [];
  if (pcm.length < IN_RATE * 2 * 0.25) { setState("idle", "Terlalu singkat. Tahan tombolnya selama kamu bicara."); return; }
  await converse(pcm, "audio/L16; rate=16000; channels=1");
}

function setSaid(id, text, cls) {
  const el = $(id);
  el.textContent = text;
  el.className = `said ${cls || ""}`.trim();
}

async function converse(body, contentType) {
  const controller = new AbortController();
  const player = new PcmPlayer(OUT_RATE);
  current = { controller, player };
  const t0 = performance.now();
  setState("thinking");
  setSaid("botText", "", "pending");
  let res;
  try {
    res = await fetch("v1/converse", {
      method: "POST", body, signal: controller.signal,
      headers: headers({ "Content-Type": contentType, "X-Device-Id": "web" }),
    });
    if (!res.ok) {
      const status = res.status;
      throw new Error(status === 401 ? "Admin key belum diisi atau salah." : `Server menjawab ${status}.`);
    }
  } catch (e) {
    if (e.name !== "AbortError") { setState("error", `Gagal: ${e.message}`); setSaid("botText", "Tidak ada jawaban.", "empty"); }
    return;
  }
  const transcript = decodeURIComponent(res.headers.get("X-Transcript") || "");
  const turnId = res.headers.get("X-Turn-Id");
  if (transcript) setSaid("youText", transcript);
  else setSaid("youText", "Tidak ada ucapan yang terdengar.", "empty");
  let stats;
  try {
    stats = await playStream(res, player, t0, () => setState("speaking"));
  } catch (e) {
    if (e.name !== "AbortError") setState("error", `Stream terputus: ${e.message}`);
    return;
  }
  setTimeout(() => {
    if (current && current.player === player) { current = null; setState("idle"); }
  }, player.endsIn * 1000 + 80);
  if (turnId) showTurn(turnId, stats.firstByteMs);
  loadLog();
}

// Where the seconds went, from the moment the recording reached the server.
function phases(m, clientMs) {
  const listen = m.input_ready_ms !== undefined && m.upload_ms !== undefined ? Math.max(0, m.input_ready_ms - m.upload_ms) : (m.stt_ms || 0);
  const think = m.first_chunk_ms || 0;
  const speak = m.first_audio_ms !== undefined ? Math.max(0, m.first_audio_ms - think) : 0;
  const server = listen + think + speak;
  const net = clientMs !== undefined && clientMs !== null ? Math.max(0, clientMs - server) : undefined;
  return { listen, think, speak, server, net };
}

async function showTurn(id, clientMs) {
  let t;
  try { t = await api(`v1/turns/${id}`); } catch (_) { return; }
  if (t.reply) setSaid("botText", t.reply);
  else setSaid("botText", "Tidak ada jawaban.", "empty");
  const m = t.timings || {};
  const p = phases(m, clientMs);
  const segs = [
    { label: "Dengar", ms: p.listen, color: "var(--seg-1)", show: m.input !== "text" },
    { label: "Pikir", ms: p.think, color: "var(--seg-2)", show: p.think > 0 },
    { label: "Bicara", ms: p.speak, color: "var(--seg-3)", show: true },
    { label: "Jaringan", ms: p.net, color: "var(--seg-4)", show: p.net !== undefined },
  ].filter((s) => s.show);
  $("firstAudio").textContent = secs(clientMs ?? p.server);
  $("pipeBar").innerHTML = segs.map((s) => `<span style="--g:${Math.max(1, s.ms || 0)};--seg:${s.color}" title="${s.label} ${secs(s.ms)} dtk"></span>`).join("");
  const extra = [
    t.tts_provider ? `<li>suara <b>${escapeHtml(t.tts_provider.split(",").map(providerName).join(" → "))}</b></li>` : "",
    m.audio_ms ? `<li>jawaban <b>${secs(m.audio_ms)}</b> dtk</li>` : "",
    t.error ? `<li class="err">${escapeHtml(t.error.slice(0, 140))}</li>` : "",
  ];
  $("pipeLegend").innerHTML = segs.map((s) => `<li><i style="--seg:${s.color}"></i>${s.label} <b>${secs(s.ms)}</b></li>`).join("") + extra.join("");
  $("pipeline").hidden = false;
}

ptt.addEventListener("pointerdown", (e) => {
  if (e.button !== 0) return;
  e.preventDefault();
  ptt.setPointerCapture(e.pointerId);
  startTalk();
});
ptt.addEventListener("pointerup", () => endTalk());
ptt.addEventListener("pointercancel", () => endTalk());
ptt.addEventListener("contextmenu", (e) => e.preventDefault());

// Space talks, unless the focus is somewhere Space already means something.
function spaceIsFree(e) {
  if (e.code !== "Space" || e.altKey || e.ctrlKey || e.metaKey) return false;
  const el = document.activeElement;
  if (!el || el === document.body || el === ptt) return true;
  return !el.closest("input, textarea, select, button, [role='listbox'], [contenteditable='true'], tr.row");
}
document.addEventListener("keydown", (e) => {
  if (!spaceIsFree(e)) return;
  e.preventDefault();
  if (!e.repeat) startTalk();
});
document.addEventListener("keyup", (e) => {
  if (!spaceIsFree(e)) return;
  e.preventDefault();
  endTalk();
});

$("textForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("textInput").value.trim();
  if (!text) return;
  audioCtx();
  stopCurrent();
  $("textInput").value = "";
  setSaid("youText", text);
  await converse(text, "text/plain; charset=utf-8");
});

$("resetConv").addEventListener("click", async () => {
  try {
    await api("v1/reset", { method: "POST", headers: { "X-Device-Id": "web" } });
    setSaid("youText", "Percakapan baru. Jarvis tidak mengingat yang tadi.", "empty");
    setSaid("botText", "Jawaban Jarvis muncul di sini, lengkap dengan rincian waktunya.", "empty");
    $("pipeline").hidden = true;
    setState("idle");
  } catch (e) { setState("error", e.status === 401 ? "Masukkan admin key dulu." : `Gagal reset: ${e.message}`); }
});

$("keyForm").addEventListener("submit", (e) => {
  e.preventDefault();
  adminKey = $("adminKey").value.trim();
  localStorage.setItem("jarvis.adminKey", adminKey);
  $("adminKey").blur();
  init();
});

// ------------------------------------------------------------------ picker
// A listbox that looks like the rest of the console and keeps select-like keyboard use.

let pickerSeq = 0;
class Picker {
  constructor(root, { onChange, emptyText = "Tidak ada pilihan" } = {}) {
    this.root = root;
    this.onChange = onChange;
    this.emptyText = emptyText;
    this.options = [];
    this.value = "";
    this.activeIndex = -1;
    this.typed = "";
    this.typedAt = 0;
    const id = root.id || `picker${++pickerSeq}`;
    this.id = id;
    root.classList.add("picker");
    root.innerHTML = `
      <button type="button" class="picker-btn" id="${id}-btn" aria-haspopup="listbox" aria-expanded="false" aria-labelledby="${id}-label ${id}-btn">
        <span class="picker-value"></span>
        <svg class="chev" aria-hidden="true"><use href="#i-chev"/></svg>
      </button>
      <ul class="picker-list" role="listbox" id="${id}-list" tabindex="-1" aria-labelledby="${id}-label" hidden></ul>`;
    this.btn = root.querySelector(".picker-btn");
    this.list = root.querySelector(".picker-list");
    this.btn.addEventListener("click", () => (this.isOpen ? this.close(true) : this.open()));
    this.btn.addEventListener("keydown", (e) => {
      if (["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key)) { e.preventDefault(); this.open(); }
    });
    this.list.addEventListener("keydown", (e) => this.onKey(e));
    this.list.addEventListener("click", (e) => {
      const li = e.target.closest("[role='option']");
      if (li) this.choose(Number(li.dataset.i));
    });
    this.list.addEventListener("pointermove", (e) => {
      const li = e.target.closest("[role='option']");
      if (li) this.setActive(Number(li.dataset.i), false);
    });
    document.addEventListener("pointerdown", (e) => { if (this.isOpen && !root.contains(e.target)) this.close(false); });
    this.list.addEventListener("focusout", (e) => { if (this.isOpen && !root.contains(e.relatedTarget)) this.close(false); });
  }

  get isOpen() { return !this.list.hidden; }

  setOptions(options, value) {
    this.options = options.slice();
    if (value && !this.options.some((o) => o.value === value)) this.options.push({ value, label: value });
    this.list.innerHTML = this.options.map((o, i) => `
      <li role="option" id="${this.id}-opt-${i}" data-i="${i}" aria-selected="false">
        <span class="opt-main"><span class="opt-label">${escapeHtml(o.label)}</span>${o.meta ? `<span class="opt-meta">${escapeHtml(o.meta)}</span>` : ""}</span>
        <svg class="check" aria-hidden="true"><use href="#i-check"/></svg>
        ${o.desc ? `<span class="opt-desc">${escapeHtml(o.desc)}</span>` : ""}
      </li>`).join("");
    this.btn.disabled = !this.options.length;
    this.set(value ?? this.options[0]?.value ?? "", false);
  }

  set(value, notify = true) {
    this.value = value;
    const i = this.options.findIndex((o) => o.value === value);
    this.list.querySelectorAll("[role='option']").forEach((li, k) => li.setAttribute("aria-selected", String(k === i)));
    const o = this.options[i];
    this.btn.querySelector(".picker-value").innerHTML = o
      ? `<span class="opt-label">${escapeHtml(o.label)}</span>${o.meta ? `<span class="opt-meta">${escapeHtml(o.meta)}</span>` : ""}`
      : `<span class="opt-label" style="color:var(--text-3)">${escapeHtml(this.emptyText)}</span>`;
    if (notify && this.onChange) this.onChange(value);
  }

  open() {
    if (this.btn.disabled) return;
    this.list.hidden = false;
    this.btn.setAttribute("aria-expanded", "true");
    const r = this.root.getBoundingClientRect();
    const h = Math.min(296, this.list.scrollHeight + 2);
    this.root.classList.toggle("up", r.bottom + h + 12 > window.innerHeight && r.top - h - 12 > 0);
    this.setActive(Math.max(0, this.options.findIndex((o) => o.value === this.value)));
    this.list.focus({ preventScroll: true });
  }

  close(focusButton) {
    this.list.hidden = true;
    this.btn.setAttribute("aria-expanded", "false");
    this.list.removeAttribute("aria-activedescendant");
    if (focusButton) this.btn.focus();
  }

  setActive(i, scroll = true) {
    if (!this.options.length) return;
    this.activeIndex = Math.max(0, Math.min(this.options.length - 1, i));
    this.list.querySelectorAll("[role='option']").forEach((li, k) => li.classList.toggle("active", k === this.activeIndex));
    const li = this.list.children[this.activeIndex];
    this.list.setAttribute("aria-activedescendant", li.id);
    if (scroll) li.scrollIntoView({ block: "nearest" });
  }

  choose(i) {
    const o = this.options[i];
    if (!o) return;
    this.close(true);
    if (o.value !== this.value) this.set(o.value);
  }

  onKey(e) {
    const k = e.key;
    if (k === "ArrowDown") { e.preventDefault(); this.setActive(this.activeIndex + 1); }
    else if (k === "ArrowUp") { e.preventDefault(); this.setActive(this.activeIndex - 1); }
    else if (k === "Home") { e.preventDefault(); this.setActive(0); }
    else if (k === "End") { e.preventDefault(); this.setActive(this.options.length - 1); }
    else if (k === "Enter" || k === " ") { e.preventDefault(); this.choose(this.activeIndex); }
    else if (k === "Escape") { e.preventDefault(); this.close(true); }
    else if (k === "Tab") { this.close(false); }
    else if (k.length === 1 && /\S/.test(k)) {
      const now = performance.now();
      this.typed = (now - this.typedAt < 700 ? this.typed : "") + k.toLowerCase();
      this.typedAt = now;
      const i = this.options.findIndex((o) => o.label.toLowerCase().startsWith(this.typed));
      if (i >= 0) this.setActive(i);
    }
  }

  setDisabled(disabled) { this.btn.disabled = disabled || !this.options.length; }
}

// ------------------------------------------------------------------ settings

const CHAINS = [
  { value: "openai_audio,edge", label: "gpt-audio-mini → Edge", desc: "Paling natural, Edge sebagai cadangan" },
  { value: "edge", label: "Edge saja", desc: "Paling cepat, suara standar" },
  { value: "elevenlabs,openai_audio,edge", label: "ElevenLabs → gpt-audio-mini → Edge", desc: "Kualitas terbaik, butuh akun ElevenLabs aktif" },
  { value: "openai_audio", label: "gpt-audio-mini saja", desc: "Tanpa cadangan" },
];
const MODELS = [
  { value: "anthropic/claude-haiku-5.5", label: "Claude Haiku 5.5", desc: "Tercepat. Cocok untuk ngobrol" },
  { value: "anthropic/claude-sonnet-5.5", label: "Claude Sonnet 5.5", desc: "Lebih pintar, sedikit lebih lambat" },
  { value: "anthropic/claude-opus-5.5", label: "Claude Opus 5.5", desc: "Paling pintar, paling lambat" },
];

function edgeVoice(v) {
  const m = /^([a-z]{2})-([A-Z]{2})-(.+?)(Multilingual)?Neural$/.exec(v);
  if (!m) return { value: v, label: v };
  return { value: v, label: m[3], meta: m[1] === "id" ? "Indonesia" : m[4] ? "multibahasa" : `${m[1]}-${m[2]}` };
}

const pickers = {
  ttsChain: new Picker($("ttsChain"), { onChange: () => { markDirty(); renderProviders(); } }),
  openaiVoice: new Picker($("openaiVoice"), { onChange: markDirty }),
  edgeVoice: new Picker($("edgeVoice"), { onChange: markDirty }),
  elevenVoice: new Picker($("elevenVoice"), { onChange: markDirty, emptyText: "Tidak tersedia" }),
  llmModel: new Picker($("llmModel"), { onChange: markDirty }),
};

let saved = null; // last settings as loaded from the server
let ttsStatus = {};
let elevenFallback = ""; // keep the configured ElevenLabs voice even while its account is unreachable

function currentSettings() {
  return {
    tts_providers: pickers.ttsChain.value,
    tts_openai_voice: pickers.openaiVoice.value,
    tts_edge_voice: pickers.edgeVoice.value,
    tts_eleven_voice: pickers.elevenVoice.value || elevenFallback,
    speech_rate: $("speechRate").value,
    llm_model: pickers.llmModel.value,
    persona: $("persona").value,
  };
}

function setSaveMsg(text, cls = "") {
  const el = $("settingsMsg");
  el.textContent = text;
  el.className = `save-msg ${cls}`.trim();
}

function markDirty() {
  if (!saved) return;
  const now = currentSettings();
  const dirty = Object.keys(now).some((k) => String(now[k] ?? "") !== String(saved[k] ?? ""));
  $("saveSettings").disabled = !dirty;
  setSaveMsg(dirty ? "Ada perubahan yang belum disimpan." : "", dirty ? "dirty" : "");
}

function renderRate() {
  const el = $("speechRate");
  const pct = ((el.value - el.min) / (el.max - el.min)) * 100;
  el.style.setProperty("--pct", `${pct}%`);
  $("rateVal").textContent = `${nf2.format(Number(el.value))}×`;
}

function renderProviders() {
  const chain = (pickers.ttsChain.value || "").split(",").filter(Boolean);
  $("ttsStatus").innerHTML = Object.entries(ttsStatus).map(([name, s]) => {
    const pos = chain.indexOf(name);
    let tone = "ok", what = "siap";
    if (!s.available) { tone = "off"; what = "tanpa API key"; }
    else if (s.benched_for_s) { tone = "warn"; what = `istirahat ${s.benched_for_s} dtk`; }
    else if (pos < 0) { tone = "off"; what = "tidak dipakai"; }
    return `<li data-tone="${tone}"><span class="lamp" aria-hidden="true"></span>
      <span class="name">${pos >= 0 ? `<span class="order">${pos + 1}</span>` : ""}${providerName(name)}</span>
      <span class="what">${what}</span></li>`;
  }).join("");
  // Voice rows for providers that are not in the chain are still previewable, just quieter.
  document.querySelectorAll(".field.voice").forEach((f) => f.classList.toggle("unused", !chain.includes(f.dataset.provider)));
}

async function loadSettings() {
  const [st, voices] = await Promise.all([api("v1/settings"), api("v1/voices")]);
  const e = st.effective;
  ttsStatus = st.tts_status || {};
  pickers.ttsChain.setOptions(CHAINS, e.tts_providers.join(","));
  pickers.openaiVoice.setOptions(voices.openai_audio.map((v) => ({ value: v, label: v[0].toUpperCase() + v.slice(1) })), e.tts_openai_voice);
  pickers.edgeVoice.setOptions(voices.edge.map(edgeVoice), e.tts_edge_voice);
  const eleven = Array.isArray(voices.elevenlabs) ? voices.elevenlabs : [];
  elevenFallback = e.tts_eleven_voice || "";
  pickers.elevenVoice.setOptions(eleven.map((v) => ({ value: v.id, label: v.name, meta: v.indonesian ? "Indonesia" : "" })), eleven.length ? e.tts_eleven_voice : "");
  const elevenNote = document.querySelector('[data-note="elevenlabs"]');
  elevenNote.textContent = eleven.length ? "" : (voices.elevenlabs?.error ? "Akun ElevenLabs menolak akses. Cek tagihan atau API key." : "Isi ELEVENLABS_APIKEY di server untuk memakai suara ini.");
  document.querySelector('[data-preview="elevenlabs"]').disabled = !eleven.length;
  pickers.llmModel.setOptions(MODELS, e.llm_model);
  $("speechRate").value = e.speech_rate;
  renderRate();
  $("persona").value = e.persona || "";
  renderProviders();
  saved = currentSettings();
  markDirty();
  return st;
}

$("speechRate").addEventListener("input", () => { renderRate(); markDirty(); });
$("persona").addEventListener("input", markDirty);

$("saveSettings").addEventListener("click", async () => {
  $("saveSettings").disabled = true;
  setSaveMsg("Menyimpan…");
  try {
    await api("v1/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(currentSettings()) });
    await loadSettings();
    setSaveMsg("Tersimpan. Berlaku untuk percakapan berikutnya.");
    setTimeout(() => { if ($("settingsMsg").textContent.startsWith("Tersimpan")) setSaveMsg(""); }, 3500);
  } catch (e) {
    setSaveMsg(`Gagal menyimpan: ${e.message}`, "bad");
    $("saveSettings").disabled = false;
  }
});

function setPreviewButton(btn) {
  document.querySelectorAll("[data-preview]").forEach((b) => {
    const on = b === btn;
    b.setAttribute("aria-pressed", String(on));
    b.querySelector("use").setAttribute("href", on ? "#i-stop" : "#i-play");
  });
}

document.querySelectorAll("[data-preview]").forEach((btn) => btn.addEventListener("click", async () => {
  const wasPlaying = btn.getAttribute("aria-pressed") === "true";
  stopCurrent();
  if (wasPlaying) { setState("idle"); return; }
  const provider = btn.dataset.preview;
  const note = document.querySelector(`[data-note="${provider}"]`);
  const controller = new AbortController();
  const player = new PcmPlayer(OUT_RATE);
  current = { controller, player };
  setPreviewButton(btn);
  note.textContent = "Menyiapkan contoh…";
  const t0 = performance.now();
  try {
    const res = await fetch("v1/tts/preview", {
      method: "POST", signal: controller.signal, headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ provider, settings: currentSettings(), text: "Halo, aku Jarvis. Hari ini kayaknya cerah, cocok buat jalan sore. Ada yang bisa aku bantu?" }),
    });
    if (!res.ok) throw new Error(res.status === 401 ? "butuh admin key" : `server ${res.status}`);
    const stats = await playStream(res, player, t0, () => setState("speaking", `Contoh suara ${providerName(provider)}.`));
    note.textContent = stats.bytes ? `Suara pertama ${secs(stats.firstByteMs)} dtk.` : "Gagal membuat suara. Lihat status penyedia di atas.";
    setTimeout(() => {
      if (current && current.player === player) { current = null; setPreviewButton(null); setState("idle"); }
    }, player.endsIn * 1000 + 80);
  } catch (e) {
    if (e.name !== "AbortError") { note.textContent = `Gagal: ${e.message}.`; setPreviewButton(null); current = null; }
  }
}));

// ------------------------------------------------------------------ log

const STATUS = {
  ok: ["ok", "ok"],
  no_speech: ["hening", "neutral"],
  aborted: ["dipotong", "warn"],
  refusal: ["ditolak", "warn"],
  empty: ["kosong", "warn"],
  stt_error: ["error STT", "bad"],
  error: ["error", "bad"],
};
const SCALE_MS = 6000;
const expanded = new Set();
let seen = null;
let logRows = [];
let logSignature = "";

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const time = d.toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const today = new Date().toDateString() === d.toDateString();
  return today ? time : `${time}<small>${d.toLocaleDateString("id-ID", { day: "numeric", month: "short" })}</small>`;
}

function detailHtml(r) {
  const m = r.timings || {};
  const p = phases(m);
  const items = [
    ["Dengar (STT)", m.input === "text" ? "teks diketik" : `${secs(p.listen)} dtk`],
    ["Pikir (Claude)", p.think ? `${secs(p.think)} dtk · token pertama ${secs(m.llm_ttft_ms)} dtk` : null],
    ["Bicara (TTS)", m.first_audio_ms !== undefined ? `${secs(p.speak)} dtk` : null],
    ["Durasi jawaban", m.audio_ms ? `${secs(m.audio_ms)} dtk` : null],
    ["Rekaman", m.input_ms ? `${secs(m.input_ms)} dtk · ucapan ${secs(m.speech_ms)} dtk` : null],
    ["Level puncak", m.peak_dbfs !== undefined ? `${m.peak_dbfs} dBFS` : null],
    ["Model STT", r.stt_model],
    ["Model otak", r.llm_model],
    ["Token", m.llm_tokens ? `${m.llm_tokens[0]} masuk · ${m.llm_tokens[1]} keluar` : null],
    ["ID", r.id],
  ].filter(([, v]) => v);
  return `<dl class="detail-grid">${items.map(([k, v]) => `<div><dt>${k}</dt><dd>${escapeHtml(v)}</dd></div>`).join("")}</dl>
    ${r.error ? `<p class="detail-error">${escapeHtml(r.error)}</p>` : ""}`;
}

function rowHtml(r, fresh) {
  const m = r.timings || {};
  const p = phases(m);
  const [label, tone] = STATUS[r.status] || [r.status, "neutral"];
  const bar = [[p.listen, "var(--seg-1)"], [p.think, "var(--seg-2)"], [p.speak, "var(--seg-3)"]]
    .map(([ms, c]) => `<span style="width:${Math.min(100, (ms / SCALE_MS) * 100)}%;--seg:${c}"></span>`).join("");
  const open = expanded.has(r.id);
  const q = r.transcript ? `<p class="q">${escapeHtml(r.transcript)}</p>` : `<p class="q none">tidak ada ucapan</p>`;
  const a = r.reply ? `<p class="a">${escapeHtml(r.reply)}</p>` : "";
  const tts = r.tts_provider ? r.tts_provider.split(",").map(providerName).join(" → ") : "";
  return `<tr class="row${fresh ? " fresh" : ""}" data-id="${escapeHtml(r.id)}" tabindex="0" aria-expanded="${open}">
      <td class="t-time">${fmtTime(r.created_at)}<span class="dev">${escapeHtml(r.device_id)}</span></td>
      <td class="t-conv">${q}${a}</td>
      <td class="t-resp"><div class="resp"><div class="mini" aria-hidden="true">${bar}</div><b>${p.server ? secs(p.server) : "–"}</b></div>${tts ? `<span class="tts">${escapeHtml(tts)}</span>` : ""}</td>
      <td><span class="status" data-tone="${tone}"><span class="lamp" aria-hidden="true"></span>${escapeHtml(label)}</span></td>
    </tr>
    <tr class="detail" ${open ? "" : "hidden"}><td colspan="4">${open ? detailHtml(r) : ""}</td></tr>`;
}

function emptyLog(html) {
  logSignature = "";
  $("logBody").innerHTML = `<tr class="empty-row"><td colspan="4"><p>${html}</p></td></tr>`;
}

async function loadLog() {
  let rows;
  try { rows = await api("v1/turns?limit=50"); }
  catch (e) {
    if (e.status === 401) emptyLog("<b>Log terkunci.</b> Masukkan admin key di kanan atas untuk melihat percakapan dari semua perangkat.");
    $("logCount").textContent = "";
    return;
  }
  const signature = rows.map((r) => `${r.id}:${r.status}`).join("|");
  if (signature === logSignature && seen !== null) return; // nothing new: keep focus and expanded rows as they are
  logSignature = signature;
  logRows = rows;
  $("logCount").textContent = rows.length ? `${rows.length} terakhir` : "";
  if (!rows.length) {
    emptyLog("<b>Belum ada percakapan.</b> Tahan tombol di atas, atau minta teman kamu bicara lewat perangkat. Semua percakapan muncul di sini, lengkap dengan rincian waktunya.");
    seen = new Set();
    return;
  }
  const first = seen === null;
  const ids = new Set(rows.map((r) => r.id));
  $("logBody").innerHTML = rows.map((r) => rowHtml(r, !first && !seen.has(r.id))).join("");
  seen = ids;
}

function toggleRow(tr) {
  const id = tr.dataset.id;
  const detail = tr.nextElementSibling;
  const open = tr.getAttribute("aria-expanded") !== "true";
  tr.setAttribute("aria-expanded", String(open));
  if (open) {
    expanded.add(id);
    const r = logRows.find((x) => x.id === id);
    detail.firstElementChild.innerHTML = r ? detailHtml(r) : "";
  } else expanded.delete(id);
  detail.hidden = !open;
}

$("logBody").addEventListener("click", (e) => {
  const tr = e.target.closest("tr.row");
  if (tr && !window.getSelection()?.toString()) toggleRow(tr);
});
$("logBody").addEventListener("keydown", (e) => {
  const tr = e.target.closest("tr.row");
  if (tr && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); toggleRow(tr); }
});
$("refreshLog").addEventListener("click", loadLog);

let live = true, liveTimer = 0;
function scheduleLive() {
  clearInterval(liveTimer);
  if (live) liveTimer = setInterval(() => { if (document.visibilityState === "visible" && saved) loadLog(); }, 5000);
}
$("liveToggle").addEventListener("click", () => {
  live = !live;
  $("liveToggle").setAttribute("aria-pressed", String(live));
  scheduleLive();
});
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && live && saved) loadLog(); });

// ------------------------------------------------------------------ boot

function skeleton() {
  $("logBody").innerHTML = Array.from({ length: 3 }, () =>
    `<tr class="skeleton"><td><span style="width:56px"></span></td><td><span style="width:70%"></span></td><td class="t-resp"><span style="width:110px"></span></td><td><span style="width:40px"></span></td></tr>`).join("");
}

async function init() {
  setConn("idle", "Menghubungkan…");
  skeleton();
  try {
    const st = await loadSettings();
    $("panel").classList.remove("locked");
    $("lockedNote").hidden = true;
    setConn("ok", st.open_mode ? "Terhubung · mode lokal tanpa kunci" : "Terhubung");
    await loadLog();
    scheduleLive();
  } catch (e) {
    saved = null;
    $("panel").classList.add("locked");
    $("lockedNote").hidden = false;
    Object.values(pickers).forEach((p) => p.setDisabled(true));
    if (e.status === 401) {
      setConn("warn", adminKey ? "Admin key salah" : "Butuh admin key");
      emptyLog("<b>Log terkunci.</b> Masukkan admin key di kanan atas untuk melihat percakapan dari semua perangkat.");
      if (!adminKey) $("adminKey").focus();
    } else {
      setConn("bad", "Server tidak terjangkau");
      emptyLog(`<b>Server tidak terjangkau.</b> ${escapeHtml(e.message)}`);
    }
  }
}

setState("idle");
init();
