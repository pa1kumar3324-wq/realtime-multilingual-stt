const $ = (id) => document.getElementById(id);
const live = $("live"), recBtn = $("recBtn"), statusEl = $("status"), engineSel = $("engine");

let recording = false;
let ws = null, audioCtx = null, stream = null, node = null;
let recognition = null, committed = "";
let editingId = null, deletingId = null;
let cfg = { websocket_supported: true, ws_url: null, reason: null };

// Ask the server where (and whether) the Gemini Live WebSocket is reachable.
// On Vercel it is not (no WebSocket support), so default to the browser engine.
(async function loadConfig() {
  try {
    cfg = await api("/api/config");
    if (!cfg.websocket_supported) {
      engineSel.value = "browser";
      $("langWrap").hidden = false;
      const opt = engineSel.querySelector('option[value="gemini"]');
      if (opt) { opt.disabled = true; opt.textContent = "Gemini Live (needs a WebSocket host)"; }
    }
  } catch { /* keep defaults */ }
})();

function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2500);
}
function setStatus(s) { statusEl.textContent = s; }

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

/* ---------------- Recorder ---------------- */
engineSel.addEventListener("change", () => { $("langWrap").hidden = engineSel.value !== "browser"; });

recBtn.addEventListener("click", () => (recording ? stopRecording() : startRecording()));

function setRecording(on) {
  recording = on;
  recBtn.textContent = on ? "Stop recording" : "Start recording";
  recBtn.classList.toggle("recording", on);
  engineSel.disabled = on;
}

async function startRecording() {
  try {
    if (engineSel.value === "gemini") await startGemini();
    else startBrowser();
  } catch (e) {
    setStatus("Error"); toast(e.message || "Could not start recording"); cleanupAudio(); setRecording(false);
  }
}

async function stopRecording() {
  if (engineSel.value === "gemini") await stopGemini();
  else if (recognition) recognition.stop();
  setRecording(false);
  setStatus("Idle");
}

function appendText(chunk) {
  const needsSpace = live.value && !/\s$/.test(live.value) && !/^\s/.test(chunk);
  live.value += (needsSpace ? " " : "") + chunk;
  live.scrollTop = live.scrollHeight;
}

/* --- Gemini Live via WebSocket --- */
async function startGemini() {
  if (!cfg.websocket_supported) throw new Error(cfg.reason || "Gemini Live is unavailable on this host.");
  setStatus("Connecting…");
  stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(cfg.ws_url || `${proto}://${location.host}/ws/transcribe`);
  ws.binaryType = "arraybuffer";

  await new Promise((resolve, reject) => {
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.type === "ready") resolve();
      else if (m.type === "error") reject(new Error(m.message));
    };
    ws.onerror = () => reject(new Error("WebSocket connection failed"));
    ws.onclose = () => reject(new Error("Connection closed"));
  });

  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.type === "transcript") appendText(m.text);
    else if (m.type === "turn_complete") { if (live.value && !/\n$/.test(live.value)) live.value += " "; }
    else if (m.type === "error") {
      toast(m.message + " — try the browser fallback.");
      setStatus("Error"); cleanupAudio(); setRecording(false);
    }
  };
  ws.onclose = () => { if (recording) { cleanupAudio(); setRecording(false); setStatus("Disconnected"); } };

  audioCtx = new AudioContext();
  await audioCtx.audioWorklet.addModule("/static/pcm-worklet.js");
  const src = audioCtx.createMediaStreamSource(stream);
  node = new AudioWorkletNode(audioCtx, "pcm-processor");
  node.port.onmessage = (e) => { if (ws && ws.readyState === WebSocket.OPEN) ws.send(e.data); };
  src.connect(node);
  setRecording(true);
  setStatus("Listening (Gemini)…");
}

async function stopGemini() {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send("stop");
    await new Promise((r) => setTimeout(r, 2200)); // let trailing transcript arrive
  }
  cleanupAudio();
}

function cleanupAudio() {
  if (node) { node.disconnect(); node = null; }
  if (stream) { stream.getTracks().forEach((t) => t.stop()); stream = null; }
  if (audioCtx) { audioCtx.close(); audioCtx = null; }
  if (ws) { try { ws.close(); } catch {} ws = null; }
}

/* --- Browser Web Speech fallback --- */
function startBrowser() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) throw new Error("Web Speech API is not supported in this browser (use Chrome or Edge).");
  recognition = new SR();
  recognition.continuous = true;
  recognition.interimResults = true;
  recognition.lang = $("lang").value;
  committed = live.value;
  recognition.onresult = (ev) => {
    let interim = "";
    for (let i = ev.resultIndex; i < ev.results.length; i++) {
      const r = ev.results[i];
      if (r.isFinal) committed += (committed && !/\s$/.test(committed) ? " " : "") + r[0].transcript.trim();
      else interim += r[0].transcript;
    }
    live.value = committed + (interim ? (committed ? " " : "") + interim : "");
    live.scrollTop = live.scrollHeight;
  };
  recognition.onerror = (e) => { if (e.error !== "no-speech") { toast("Speech error: " + e.error); } };
  recognition.onend = () => { if (recording) { try { recognition.start(); } catch {} } };
  recognition.start();
  setRecording(true);
  setStatus("Listening (browser)…");
}

/* ---------------- Save / Clear ---------------- */
$("clearBtn").addEventListener("click", () => { live.value = ""; committed = ""; $("saveTitle").value = ""; });

$("saveBtn").addEventListener("click", async () => {
  const content = live.value.trim();
  if (!content) return toast("Nothing to save yet");
  try {
    await api("/api/transcriptions", {
      method: "POST",
      body: JSON.stringify({ title: $("saveTitle").value, content }),
    });
    toast("Saved"); $("saveTitle").value = ""; live.value = ""; committed = "";
    loadList();
  } catch (e) { toast(e.message); }
});

/* ---------------- Dashboard ---------------- */
let searchTimer;
$("search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadList, 250); });

async function loadList() {
  try {
    const items = await api("/api/transcriptions?q=" + encodeURIComponent($("search").value));
    const ul = $("list"); ul.innerHTML = "";
    $("empty").hidden = items.length > 0;
    for (const it of items) ul.appendChild(renderItem(it));
  } catch (e) { toast(e.message); }
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function renderItem(it) {
  const li = el("li");
  const top = el("div", "li-top");
  top.append(el("span", "li-title", it.title), el("span", "badge", it.language_detected));
  const snip = el("div", "li-snip", it.content);
  const date = el("div", "muted", new Date(it.created_at).toLocaleString());
  const actions = el("div", "li-actions");
  const edit = el("button", "", "Edit"), del = el("button", "", "Delete");
  edit.onclick = (e) => { e.stopPropagation(); openModal(it); };
  del.onclick = (e) => { e.stopPropagation(); deletingId = it.id; $("confirm").showModal(); };
  actions.append(edit, del);
  li.append(top, snip, date, actions);
  li.onclick = () => openModal(it);
  return li;
}

function openModal(it) {
  editingId = it.id;
  $("mTitle").value = it.title;
  $("mContent").value = it.content;
  $("mMeta").textContent = `${it.language_detected} · created ${new Date(it.created_at).toLocaleString()} · updated ${new Date(it.updated_at).toLocaleString()}`;
  $("modal").showModal();
}

$("mCancel").onclick = () => $("modal").close();
$("mSave").onclick = async () => {
  try {
    await api(`/api/transcriptions/${editingId}`, {
      method: "PUT",
      body: JSON.stringify({ title: $("mTitle").value, content: $("mContent").value }),
    });
    $("modal").close(); toast("Updated"); loadList();
  } catch (e) { toast(e.message); }
};

$("cNo").onclick = () => $("confirm").close();
$("cYes").onclick = async () => {
  try {
    await api(`/api/transcriptions/${deletingId}`, { method: "DELETE" });
    $("confirm").close(); toast("Deleted"); loadList();
  } catch (e) { toast(e.message); }
};

loadList();
