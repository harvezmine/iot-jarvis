// Jarvis web simulator: behaves like the ESP32 (16 kHz s16le PCM up, 24 kHz PCM streamed down).
"use strict";

const $ = (id) => document.getElementById(id);
const IN_RATE = 16000;
const OUT_RATE = 24000;

let adminKey = localStorage.getItem("jarvis.adminKey") || "";
$("adminKey").value = adminKey;

function headers(extra = {}) {
  const h = { ...extra };
  if (adminKey) h["Authorization"] = `Bearer ${adminKey}`;
  return h;
}

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: headers(opts.headers || {}) });
  if (!res.ok) throw new Error(`${res.status} ${(await res.text()).slice(0, 200)}`);
  return res.headers.get("content-type")?.includes("json") ? res.json() : res;
}

// ------------------------------------------------------------------ audio out

let ctx = null;
function audioCtx() {
  if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
  if (ctx.state === "suspended") ctx.resume();
  return ctx;
}

class PcmPlayer {
  constructor(rate) {
    this.rate = rate;
    this.next = 0;
    this.sources = [];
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
    src.connect(c.destination);
    // small jitter buffer on the first chunk, then play back-to-back
    const t = Math.max(c.currentTime + (this.started ? 0.02 : 0.12), this.next);
    src.start(t);
    this.started = true;
    this.next = t + buf.duration;
    this.sources.push(src);
  }
  stop() {
    for (const s of this.sources) { try { s.stop(); } catch (_) {} }
    this.sources = [];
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

let micStream = null, micNode = null, recChunks = [], recording = false, recRate = 48000;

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
  micNode = new AudioWorkletNode(c, "rec");
  recRate = c.sampleRate;
  micNode.port.onmessage = (e) => {
    const f = e.data;
    let sum = 0;
    for (let i = 0; i < f.length; i++) sum += f[i] * f[i];
    $("level").style.width = `${Math.min(100, Math.sqrt(sum / f.length) * 400)}%`;
    if (recording) recChunks.push(f);
  };
  source.connect(micNode);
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

// ------------------------------------------------------------------ talking

const ptt = $("ptt");
let current = null; // {controller, player}

function setState(state, hint) {
  ptt.className = `ptt ${state || ""}`;
  if (hint) $("hint").textContent = hint;
}

function stopCurrent() {
  if (!current) return;
  current.controller.abort();
  current.player.stop();
  current = null;
}

async function startTalk() {
  if (recording) return;
  stopCurrent(); // barge-in
  try { await ensureMic(); } catch (e) { setState("", `Mikrofon tidak bisa dipakai: ${e.message}`); return; }
  recChunks = [];
  recording = true;
  setState("recording", "Mendengarkan… lepas untuk kirim.");
}

async function endTalk() {
  if (!recording) return;
  recording = false;
  $("level").style.width = "0";
  const pcm = toPcm16k(recChunks, recRate);
  recChunks = [];
  if (pcm.length < IN_RATE * 2 * 0.25) { setState("", "Terlalu singkat. Tahan tombolnya sambil bicara."); return; }
  await converse(pcm, "audio/L16; rate=16000; channels=1");
}

async function converse(body, contentType) {
  const controller = new AbortController();
  const player = new PcmPlayer(OUT_RATE);
  current = { controller, player };
  const t0 = performance.now();
  setState("thinking", "Jarvis sedang berpikir…");
  $("botText").textContent = "…";
  $("timings").innerHTML = "";
  let res;
  try {
    res = await fetch("v1/converse", {
      method: "POST", body, signal: controller.signal,
      headers: headers({ "Content-Type": contentType, "X-Device-Id": "web" }),
    });
    if (!res.ok) throw new Error(`${res.status} ${(await res.text()).slice(0, 200)}`);
  } catch (e) {
    if (e.name !== "AbortError") setState("", `Gagal: ${e.message}`);
    return;
  }
  const headersMs = performance.now() - t0;
  const transcript = decodeURIComponent(res.headers.get("X-Transcript") || "");
  const turnId = res.headers.get("X-Turn-Id");
  $("youText").textContent = transcript || "(tidak ada ucapan terdengar)";
  $("youText").classList.toggle("muted", !transcript);
  let stats;
  try {
    stats = await playStream(res, player, t0, () => setState("speaking", "Jarvis bicara… tekan untuk memotong."));
  } catch (e) {
    if (e.name !== "AbortError") setState("", `Stream putus: ${e.message}`);
    return;
  }
  setTimeout(() => { if (current && current.player === player) { current = null; setState("", "Tahan tombol (atau Spasi) sambil bicara, lalu lepas."); } },
    player.endsIn * 1000 + 50);
  if (turnId) showTurn(turnId, { headersMs, firstByteMs: stats.firstByteMs });
  loadLog();
}

function chip(label, value, key) {
  if (value === undefined || value === null) return "";
  return `<span class="chip ${key ? "key" : ""}">${label} <b>${value}</b></span>`;
}

async function showTurn(id, client) {
  let t;
  try { t = await api(`v1/turns/${id}`); } catch (_) { return; }
  $("botText").textContent = t.reply || "—";
  $("botText").classList.toggle("muted", !t.reply);
  const m = t.timings || {};
  const ms = (v) => (v === undefined ? undefined : `${(v / 1000).toFixed(2)} dtk`);
  $("timings").innerHTML = [
    chip("STT", ms(m.stt_ms)),
    chip("Claude token pertama", ms(m.llm_ttft_ms)),
    chip("Suara pertama (server)", ms(m.first_audio_ms), true),
    chip("Suara pertama (di sini)", ms(Math.round(client.firstByteMs)), true),
    chip("Durasi jawaban", ms(m.audio_ms)),
    chip("TTS", t.tts_provider),
    t.error ? `<span class="chip status-bad">${escapeHtml(t.error.slice(0, 120))}</span>` : "",
  ].join("");
}

ptt.addEventListener("pointerdown", (e) => { e.preventDefault(); ptt.setPointerCapture(e.pointerId); startTalk(); });
ptt.addEventListener("pointerup", () => endTalk());
ptt.addEventListener("pointercancel", () => endTalk());
document.addEventListener("keydown", (e) => {
  if (e.code === "Space" && !e.repeat && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) { e.preventDefault(); startTalk(); }
});
document.addEventListener("keyup", (e) => {
  if (e.code === "Space" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) { e.preventDefault(); endTalk(); }
});

$("textForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("textInput").value.trim();
  if (!text) return;
  audioCtx();
  stopCurrent();
  $("textInput").value = "";
  await converse(text, "text/plain; charset=utf-8");
});

$("resetConv").addEventListener("click", async () => {
  try { await api("v1/reset", { method: "POST", headers: { "X-Device-Id": "web" } }); $("hint").textContent = "Percakapan direset."; }
  catch (e) { $("hint").textContent = `Gagal reset: ${e.message}`; }
});

$("saveKey").addEventListener("click", () => {
  adminKey = $("adminKey").value.trim();
  localStorage.setItem("jarvis.adminKey", adminKey);
  init();
});

// ------------------------------------------------------------------ settings

function fillSelect(sel, values, current) {
  sel.innerHTML = "";
  for (const v of values) {
    const o = document.createElement("option");
    if (typeof v === "string") { o.value = v; o.textContent = v; }
    else { o.value = v.id; o.textContent = `${v.name}${v.indonesian ? " · ID" : ""}`; }
    sel.appendChild(o);
  }
  if (current && ![...sel.options].some((o) => o.value === current)) {
    const o = document.createElement("option"); o.value = current; o.textContent = current; sel.appendChild(o);
  }
  if (current) sel.value = current;
}

function currentSettings() {
  return {
    tts_providers: $("ttsChain").value,
    tts_openai_voice: $("openaiVoice").value,
    tts_edge_voice: $("edgeVoice").value,
    tts_eleven_voice: $("elevenVoice").value,
    speech_rate: $("speechRate").value,
    llm_model: $("llmModel").value,
    persona: $("persona").value,
  };
}

async function loadSettings() {
  const [st, voices] = await Promise.all([api("v1/settings"), api("v1/voices")]);
  const e = st.effective;
  const chain = e.tts_providers.join(",");
  if (![...$("ttsChain").options].some((o) => o.value === chain)) {
    const o = document.createElement("option"); o.value = chain; o.textContent = chain; $("ttsChain").appendChild(o);
  }
  $("ttsChain").value = chain;
  fillSelect($("openaiVoice"), voices.openai_audio, e.tts_openai_voice);
  fillSelect($("edgeVoice"), voices.edge, e.tts_edge_voice);
  fillSelect($("elevenVoice"), Array.isArray(voices.elevenlabs) ? voices.elevenlabs : [], e.tts_eleven_voice);
  $("speechRate").value = e.speech_rate;
  $("rateVal").textContent = Number(e.speech_rate).toFixed(2);
  if (![...$("llmModel").options].some((o) => o.value === e.llm_model)) {
    const o = document.createElement("option"); o.value = e.llm_model; o.textContent = e.llm_model; $("llmModel").appendChild(o);
  }
  $("llmModel").value = e.llm_model;
  $("persona").value = e.persona || "";
  const status = Object.entries(st.tts_status).map(([n, s]) =>
    `${n}: ${!s.available ? "tidak tersedia" : s.benched_for_s ? `diistirahatkan ${s.benched_for_s} dtk (error akun/billing)` : "siap"}`);
  $("ttsStatus").textContent = `Status TTS — ${status.join(" · ")}${st.open_mode ? " · server tanpa kunci (mode lokal)" : ""}`;
}

$("speechRate").addEventListener("input", () => { $("rateVal").textContent = Number($("speechRate").value).toFixed(2); });

$("saveSettings").addEventListener("click", async () => {
  try {
    await api("v1/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(currentSettings()) });
    $("settingsMsg").textContent = "Tersimpan.";
    loadSettings();
  } catch (e) { $("settingsMsg").textContent = `Gagal: ${e.message}`; }
  setTimeout(() => ($("settingsMsg").textContent = ""), 3000);
});

document.querySelectorAll("[data-preview]").forEach((btn) => btn.addEventListener("click", async () => {
  stopCurrent();
  const provider = btn.dataset.preview;
  const controller = new AbortController();
  const player = new PcmPlayer(OUT_RATE);
  current = { controller, player };
  const t0 = performance.now();
  $("settingsMsg").textContent = `Memutar contoh ${provider}…`;
  try {
    const res = await fetch("v1/tts/preview", {
      method: "POST", signal: controller.signal, headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ provider, settings: currentSettings(), text: "Halo, aku Jarvis. Hari ini kayaknya cerah, cocok buat jalan sore. Ada yang bisa aku bantu?" }),
    });
    const stats = await playStream(res, player, t0);
    $("settingsMsg").textContent = stats.bytes ? `${provider}: suara pertama ${(stats.firstByteMs / 1000).toFixed(2)} dtk` : `${provider}: gagal (cek status TTS)`;
  } catch (e) { if (e.name !== "AbortError") $("settingsMsg").textContent = `Gagal: ${e.message}`; }
}));

// ------------------------------------------------------------------ log

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function loadLog() {
  let rows;
  try { rows = await api("v1/turns?limit=40"); } catch (_) { return; }
  const sec = (v) => (v === undefined || v === null ? "—" : `${(v / 1000).toFixed(2)}s`);
  $("logBody").innerHTML = rows.map((r) => {
    const d = new Date(r.created_at * 1000);
    const ok = ["ok", "no_speech"].includes(r.status);
    return `<tr>
      <td class="num">${d.toLocaleTimeString("id-ID")}</td>
      <td>${escapeHtml(r.device_id)}</td>
      <td class="text">${escapeHtml(r.transcript) || '<span class="muted">—</span>'}</td>
      <td class="text">${escapeHtml(r.reply) || '<span class="muted">—</span>'}</td>
      <td class="num">${sec(r.timings.stt_ms)}</td>
      <td class="num">${sec(r.timings.first_audio_ms)}</td>
      <td>${escapeHtml(r.tts_provider || "—")}</td>
      <td class="${ok ? "status-ok" : "status-bad"}" title="${escapeHtml(r.error || "")}">${escapeHtml(r.status)}</td>
    </tr>`;
  }).join("");
}
$("refreshLog").addEventListener("click", loadLog);

// ------------------------------------------------------------------ boot

async function init() {
  try {
    await loadSettings();
    $("statusDot").className = "dot ok";
    loadLog();
  } catch (e) {
    $("statusDot").className = "dot bad";
    $("hint").textContent = e.message.startsWith("401") ? "Masukkan admin key di kanan atas." : `Server error: ${e.message}`;
  }
}
init();
