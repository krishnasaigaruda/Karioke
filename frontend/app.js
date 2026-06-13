// ============================================================
// Karioke — frontend
// ============================================================
const $ = (sel) => document.querySelector(sel);

const screens = {
  home: $("#screen-home"),
  loading: $("#screen-loading"),
  player: $("#screen-player"),
};
function show(name) {
  Object.values(screens).forEach((s) => s.classList.remove("is-active"));
  screens[name].classList.add("is-active");
}

const state = { lines: [], raf: null };

function homeError(msg) { $("#home-error").textContent = msg; }

// ------------------------------------------------------------
// Home: file upload
// ------------------------------------------------------------
const dropzone = $("#dropzone");
const fileInput = $("#file-input");

fileInput.addEventListener("change", () => {
  if (fileInput.files[0]) startUpload(fileInput.files[0]);
});
["dragenter", "dragover"].forEach((e) =>
  dropzone.addEventListener(e, (ev) => { ev.preventDefault(); dropzone.classList.add("drag"); })
);
["dragleave", "drop"].forEach((e) =>
  dropzone.addEventListener(e, (ev) => { ev.preventDefault(); dropzone.classList.remove("drag"); })
);
dropzone.addEventListener("drop", (ev) => {
  const file = ev.dataTransfer.files[0];
  if (file) startUpload(file);
});

async function startUpload(file) {
  homeError("");
  show("loading");
  setLoad("Uploading your song…", 3);

  const form = new FormData();
  form.append("file", file);
  let res;
  try {
    res = await fetch("/api/upload", { method: "POST", body: form });
  } catch {
    return failLoad("Couldn't reach the server. Is the backend running?");
  }
  if (!res.ok) return failLoad("Upload failed.");
  const { job_id } = await res.json();
  pollJob(job_id, file.name);
}

// ------------------------------------------------------------
// Poll a processing job until it's done
// ------------------------------------------------------------
async function pollJob(jobId, fallbackName) {
  try {
    const res = await fetch(`/api/status/${jobId}`);
    const job = await res.json();
    setLoad(job.message || "Working…", job.progress || 0);

    const hints = {
      queued: "Getting started…",
      separating: "Splitting vocals from the music — the slowest step, hang tight.",
      syncing: "Lining the real lyrics up with the music…",
      transcribing: "Listening for every word in the song…",
      romanizing: "Spelling the lyrics out in English…",
    };
    $("#load-hint").textContent = hints[job.status] || "Hang tight…";

    if (job.status === "error") return failLoad(job.message);
    if (job.status === "done") {
      job.job_id = jobId;
      const name = job.name || fallbackName;
      addToLibrary(job, name);
      return launchSong(job, name);
    }
  } catch {
    return failLoad("Lost contact with the server.");
  }
  setTimeout(() => pollJob(jobId, fallbackName), 1200);
}

// ------------------------------------------------------------
// Loading screen helpers
// ------------------------------------------------------------
function setLoad(msg, pct) {
  $("#load-message").textContent = msg;
  $("#load-fill").style.width = `${pct}%`;
}
function failLoad(msg) {
  show("home");
  homeError(msg || "Something went wrong.");
}

// ------------------------------------------------------------
// Launch the karaoke player
// ------------------------------------------------------------
const audio = $("#audio");

function launchSong(job, name) {
  state.lines = job.lines || [];
  audio.src = job.instrumental;

  $("#song-name").textContent = name || "Your song";
  $("#lang-badge").textContent = (job.language || "??").toUpperCase();
  $("#player-note").textContent = job.vocals_kept
    ? "Vocal removal failed — playing the original mix."
    : "Vocals removed — pure instrumental.";

  buildLyrics(state.lines);
  show("player");
  audio.currentTime = 0;
  startLoop();
}

// ------------------------------------------------------------
// Build the lyric DOM
// ------------------------------------------------------------
function buildLyrics(lines) {
  const box = $("#lyrics");
  box.innerHTML = "";
  if (!lines.length) {
    box.innerHTML = '<div class="line active">No lyrics were recognised in this track.</div>';
    return;
  }
  lines.forEach((line) => {
    const el = document.createElement("div");
    el.className = "line";

    // wordless vocal section — show notes, no text
    if (line.vocal || !line.words.length) {
      el.classList.add("vocal");
      el.innerHTML = '<span class="vocal-mark"><i>♪</i><i>♪</i><i>♪</i></span>';
      line._el = el;
      box.appendChild(el);
      return;
    }

    line.words.forEach((w) => {
      const word = document.createElement("span");
      word.className = "word";
      const roman = document.createElement("span");
      roman.className = "roman-main";
      roman.textContent = w.roman || w.text;
      const native = document.createElement("span");
      native.className = "native-main";
      native.textContent = w.text;
      word.append(roman, native);
      w._el = word;
      el.appendChild(word);
      el.appendChild(document.createTextNode(" "));
    });
    line._el = el;
    box.appendChild(el);
  });
}

// ------------------------------------------------------------
// The karaoke loop
// ------------------------------------------------------------
function startLoop() {
  cancelAnimationFrame(state.raf);
  const tick = () => {
    render();
    state.raf = requestAnimationFrame(tick);
  };
  tick();
}

function render() {
  const t = audio.currentTime || 0;
  const dur = audio.duration || 0;
  const lines = state.lines;

  $("#time-now").textContent = fmt(t);
  $("#time-end").textContent = fmt(dur);
  $("#scrub-fill").style.width = dur ? `${(t / dur) * 100}%` : "0%";
  $("#play-btn").textContent = audio.paused ? "▶" : "❚❚";

  // A line is "active" only while it is actually being sung. During an
  // instrumental gap (no words), nothing is highlighted.
  let idx = -1;
  for (let i = 0; i < lines.length; i++) {
    if (t >= lines[i].start - 0.06 && t <= lines[i].end + 0.5) idx = i;
  }

  lines.forEach((line, i) => {
    const el = line._el;
    el.classList.toggle("active", i === idx);
    el.classList.toggle("past", i !== idx && t > line.end);
  });

  if (idx >= 0) {
    const line = lines[idx];
    line.words.forEach((w) => {
      const el = w._el;
      if (t >= w.end) {
        el.classList.add("done");
        el.classList.remove("now");
        el.style.removeProperty("--p");
      } else if (t >= w.start) {
        el.classList.add("now");
        el.classList.remove("done");
        const span = Math.max(w.end - w.start, 0.001);
        const p = Math.min(Math.max((t - w.start) / span, 0), 1);
        el.style.setProperty("--p", `${(p * 100).toFixed(1)}%`);
      } else {
        el.classList.remove("done", "now");
        el.style.removeProperty("--p");
      }
    });
    scrollTo(line._el);
  } else if (lines.length) {
    // in a gap — drift toward the next upcoming line, highlight nothing
    const next = lines.find((l) => l.start > t);
    scrollTo((next || lines[lines.length - 1])._el);
  }
}

function scrollTo(el) {
  const offset = el.offsetTop + el.offsetHeight / 2;
  $("#lyrics").style.transform = `translateY(${-offset}px)`;
}

function fmt(sec) {
  if (!isFinite(sec) || sec < 0) sec = 0;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

// ------------------------------------------------------------
// Transport controls
// ------------------------------------------------------------
$("#play-btn").addEventListener("click", () => {
  audio.paused ? audio.play() : audio.pause();
});

$("#scrub").addEventListener("click", (e) => {
  const rect = e.currentTarget.getBoundingClientRect();
  const frac = Math.min(Math.max((e.clientX - rect.left) / rect.width, 0), 1);
  if (audio.duration) audio.currentTime = frac * audio.duration;
});

$("#mode-toggle").addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  document.body.dataset.mode = btn.dataset.set;
  $("#mode-toggle").querySelectorAll("button")
    .forEach((b) => b.classList.toggle("is-active", b === btn));
});

$("#back-btn").addEventListener("click", () => {
  cancelAnimationFrame(state.raf);
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  fileInput.value = "";
  renderLibrary();
  show("home");
});

// ------------------------------------------------------------
// Library (localStorage) — replay processed songs instantly
// ------------------------------------------------------------
const LIB_KEY = "karioke_library";

function readLibrary() {
  try { return JSON.parse(localStorage.getItem(LIB_KEY)) || []; }
  catch { return []; }
}
function writeLibrary(list) {
  try { localStorage.setItem(LIB_KEY, JSON.stringify(list)); }
  catch {
    // out of quota — drop the oldest and retry
    if (list.length > 1) writeLibrary(list.slice(0, -1));
  }
}

function addToLibrary(job, name) {
  const entry = {
    job_id: job.job_id,
    name: name,
    language: job.language,
    instrumental: job.instrumental,
    vocals_kept: !!job.vocals_kept,
    lines: job.lines,
    savedAt: Date.now(),
  };
  const list = readLibrary().filter((s) => s.job_id !== entry.job_id);
  list.unshift(entry);
  writeLibrary(list.slice(0, 20));
}

function deleteFromLibrary(jobId) {
  writeLibrary(readLibrary().filter((s) => s.job_id !== jobId));
  renderLibrary();
}

function renderLibrary() {
  const list = readLibrary();
  const section = $("#library");
  const box = $("#library-list");
  section.hidden = list.length === 0;
  box.innerHTML = "";

  list.forEach((song) => {
    const card = document.createElement("div");
    card.className = "lib-card";
    card.innerHTML = `
      <span class="lib-play">▶</span>
      <span class="lib-name"></span>
      <span class="badge">${(song.language || "??").toUpperCase()}</span>
      <button class="lib-del" title="remove">×</button>`;
    card.querySelector(".lib-name").textContent = song.name || "Untitled";

    card.addEventListener("click", () => launchSong(song, song.name));
    card.querySelector(".lib-del").addEventListener("click", (e) => {
      e.stopPropagation();
      deleteFromLibrary(song.job_id);
    });
    box.appendChild(card);
  });
}

$("#library-clear").addEventListener("click", () => {
  localStorage.removeItem(LIB_KEY);
  renderLibrary();
});

renderLibrary();
