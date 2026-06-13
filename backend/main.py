"""
Karioke backend.

Pipeline for an uploaded audio file:
  1. LRCLIB  -> look up human-synced lyrics for the track (no hallucinations,
                accurate line timing). Word timings are interpolated.
  2. Demucs  -> strip vocals, keep the instrumental.
  3. Whisper -> fallback transcription when LRCLIB has no match.
  4. uroman  -> romanize each word into English phonetics (any language).
"""

import os
import re
import sys
import glob
import json
import uuid
import shutil
import threading
import traceback
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).parent
MEDIA = BASE / "media"
MEDIA.mkdir(exist_ok=True)
FRONTEND = BASE.parent / "frontend"

# Whisper is now only a fallback for songs LRCLIB doesn't have, so default to a
# small, fast model. Override with WHISPER_MODEL=medium/large-v3 for accuracy.
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")

app = FastAPI(title="Karioke")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# job_id -> {status, message, progress, language, lines, instrumental}
jobs: dict[str, dict] = {}

# ----------------------------------------------------------------------------
# Lazily-loaded heavy models (so the server starts instantly)
# ----------------------------------------------------------------------------
_whisper = None
_uroman = None
_cutlet = None


def get_whisper():
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _whisper


def get_uroman():
    global _uroman
    if _uroman is None:
        from uroman import Uroman
        _uroman = Uroman()
    return _uroman


def clean(text: str) -> str:
    """Drop unicode replacement chars and collapse whitespace."""
    return re.sub(r"\s+", " ", (text or "").replace("�", "")).strip()


_NON_LATIN = re.compile(r"[^\x00-\x7f]")
_roman_cache: dict[tuple[str | None, str], str] = {}


def romanize(text: str, lang: str | None = None) -> str:
    """Spell `text` out in English phonetics, using the best tool per language.

    Chinese -> pinyin (pypinyin), Japanese -> Hepburn romaji (cutlet),
    everything else -> uroman (universal). uroman is also the fallback.

    Text that's already plain Latin (English & most European languages) is
    returned untouched — uroman would only strip its capitals and punctuation,
    and skipping it makes those songs process much faster. Results are memoised
    since lyrics repeat the same words constantly.
    """
    text = clean(text)
    if not text or not _NON_LATIN.search(text):
        return text

    key = (lang, text)
    cached = _roman_cache.get(key)
    if cached is not None:
        return cached

    try:
        if lang == "zh":
            from pypinyin import lazy_pinyin
            out = " ".join(lazy_pinyin(text)).strip() or text
        elif lang == "ja":
            global _cutlet
            if _cutlet is None:
                import cutlet
                _cutlet = cutlet.Cutlet()
            out = _cutlet.romaji(text).strip() or text
        else:
            out = get_uroman().romanize_string(text).strip() or text
    except Exception:
        traceback.print_exc()
        try:
            out = get_uroman().romanize_string(text).strip() or text
        except Exception:
            out = text

    _roman_cache[key] = out
    return out


# ----------------------------------------------------------------------------
# LRCLIB — human-synced lyrics (https://lrclib.net), Whisper is the fallback
# ----------------------------------------------------------------------------
_CJK = r"぀-ヿ㐀-䶿一-鿿豈-﫿"
_FILLER = re.compile(
    r"\b(official|video|audio|lyric|lyrics|visualizer|hd|hq|4k|mv|m/v"
    r"|remaster(?:ed)?|music|song|songs|full|version|topic)\b", re.I)


def get_audio_duration(path: Path) -> float | None:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            check=True, capture_output=True, text=True,
        )
        return float(res.stdout.strip())
    except Exception:
        return None


def _lrclib(endpoint: str, params: dict) -> list | dict:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    req = urllib.request.Request(
        f"https://lrclib.net/api/{endpoint}?{qs}",
        headers={"User-Agent": "Karioke/0.1 (hobby karaoke app)"},
    )
    last_err = None
    for _ in range(2):  # the search endpoint is occasionally slow — retry once
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.load(resp)
        except Exception as e:
            last_err = e
    raise last_err


def clean_query(name: str | None) -> str:
    """Turn a filename / video title into search words."""
    name = Path(name or "").stem
    name = re.sub(r"[\[\(][^\]\)]*[\]\)]", " ", name)  # bracketed junk
    name = re.sub(r"[-_.|]+", " ", name)
    name = _FILLER.sub(" ", name)
    return clean(name)


def parse_lrc(synced: str) -> list[tuple[float, str]]:
    """LRC text -> sorted [(seconds, line), ...]."""
    entries = []
    for raw in synced.splitlines():
        stamps = re.findall(r"\[(\d+):(\d{1,2}(?:\.\d+)?)\]", raw)
        text = clean(re.sub(r"\[[^\]]*\]", "", raw))
        if stamps and text:
            for m, s in stamps:
                entries.append((int(m) * 60 + float(s), text))
    entries.sort(key=lambda e: e[0])
    return entries


def find_lyrics(title: str | None, artist: str | None,
                duration: float | None) -> list[tuple[float, str]] | None:
    """Search LRCLIB; return parsed synced lyrics or None.

    A candidate only counts when its duration is within 7 s of ours, so a
    radio edit's lyrics never get glued onto an album version.
    """
    queries = []
    if title and artist:
        queries.append({"track_name": clean_query(title), "artist_name": artist})
    q = clean_query(title)
    if q:
        queries.append({"q": q})

    for params in queries:
        try:
            cands = _lrclib("search", params)
        except Exception:
            traceback.print_exc()
            continue
        best, best_diff = None, None
        for c in cands:
            if not c.get("syncedLyrics"):
                continue
            diff = (abs(c["duration"] - duration)
                    if duration and c.get("duration") else 99)
            if duration and diff > 7:
                continue
            if best_diff is None or diff < best_diff:
                best, best_diff = c, diff
        if best:
            entries = parse_lrc(best["syncedLyrics"])
            if entries:
                return entries
    return None


def detect_language(text: str) -> str:
    """Best-effort language from the script of the lyric text. Only zh/ja
    change romanization behaviour; everything else falls through to uroman."""
    if re.search("[぀-ヿ]", text):
        return "ja"
    if re.search("[一-鿿]", text):
        return "zh"
    for pattern, code in [("[가-힯]", "ko"), ("[฀-๿]", "th"),
                          ("[ऀ-ॿ]", "hi"), ("[؀-ۿ]", "ar"),
                          ("[Ѐ-ӿ]", "ru"), ("[Ͱ-Ͽ]", "el")]:
        if re.search(pattern, text):
            return code
    return "en"


def split_words(text: str) -> list[str]:
    """Whitespace words; CJK text (no spaces) becomes one token per character
    so each syllable can light up on its own."""
    if " " in text:
        return text.split()
    if re.search(f"[{_CJK}]", text):
        return re.findall(f"[{_CJK}]|[^{_CJK}]+", text)
    return [text]


def lines_from_lrc(entries: list[tuple[float, str]],
                   total: float | None) -> list[dict]:
    """LRC lines -> the same shape transcribe() returns.

    LRC only gives a start time per line. Singers hold a line right up to the
    next one, so the karaoke wipe should span (almost) the whole gap to the
    next line — finishing it early is what makes the words feel like they're
    running ahead of the music. The only exception is a long instrumental break
    after a line: a generous text-length cap keeps a short line from stretching
    across 15 silent seconds. Word timings are then spread by word length.
    """
    lines = []
    for i, (start, text) in enumerate(entries):
        nxt = entries[i + 1][0] if i + 1 < len(entries) else (total or start + 6)
        gap = max(nxt - start, 0.8)
        dur = max(min(gap - 0.10, 1.2 + 0.10 * len(text)), 0.8)

        tokens = split_words(text)
        weights = [max(len(t), 1) for t in tokens]
        scale = dur / sum(weights)
        words, t = [], start
        for tok, w in zip(tokens, weights):
            words.append({"text": tok, "start": round(t, 3),
                          "end": round(t + w * scale, 3)})
            t += w * scale
        lines.append({"start": start, "end": round(start + dur, 3),
                      "text": text, "words": words})
    return lines


# ----------------------------------------------------------------------------
# Audio pipeline
# ----------------------------------------------------------------------------
def separate_vocals(input_path: Path, out_dir: Path, on_progress=None):
    """Run Demucs, stream its % progress.

    Returns (instrumental_path, vocals_path) — the vocals-removed mix and the
    isolated vocals stem.
    """
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "demucs",
            "--two-stems=vocals", "--mp3",
            "-n", "htdemucs",
            "-o", str(out_dir), str(input_path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    pct = re.compile(r"(\d+)%")
    buf = ""
    while True:
        chunk = proc.stdout.read(80)
        if not chunk:
            break
        buf += chunk
        parts = re.split(r"[\r\n]", buf)
        buf = parts[-1]
        for line in parts[:-1]:
            m = pct.search(line)
            if m and on_progress:
                on_progress(int(m.group(1)))
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Demucs exited with an error")

    inst = glob.glob(str(out_dir / "htdemucs" / "*" / "no_vocals.*"))
    voc = glob.glob(str(out_dir / "htdemucs" / "*" / "vocals.*"))
    return (inst[0] if inst else None), (voc[0] if voc else None)


def transcribe(path: Path, on_progress=None):
    """Return (language, lines) with word-level timestamps."""
    model = get_whisper()
    segments, info = model.transcribe(
        str(path),
        word_timestamps=True,
        # Whisper hallucinates captions ("Thank you.") on silence — skip the
        # silent stretches entirely and don't let one bad segment seed the next
        vad_filter=True,
        condition_on_previous_text=False,
        hallucination_silence_threshold=2.0,
        # sample the language from several spots, not just the (often
        # instrumental) first 30 seconds -> far more reliable detection
        language_detection_segments=4,
        language_detection_threshold=0.5,
    )
    total = info.duration or 0
    lines = []
    for seg in segments:
        words = []
        for w in (seg.words or []):
            token = clean(w.word)
            if token:
                words.append({"text": token, "start": w.start, "end": w.end})
        if words:
            lines.append({
                "start": words[0]["start"],
                "end": words[-1]["end"],
                "text": clean(seg.text),
                "words": words,
            })
        if on_progress and total:
            on_progress(min(seg.end / total, 1.0))
    return info.language, lines


def process_job(job_id: str, audio_path: Path):
    """Demucs -> Whisper -> uroman. Updates jobs[job_id] as it goes."""
    job = jobs[job_id]
    out_dir = MEDIA / job_id
    try:
        duration = get_audio_duration(audio_path)

        # Look up the real lyrics in the background so it overlaps with the slow
        # Demucs separation below instead of adding its own wait on top.
        lrc_box: dict = {}

        def _lookup():
            try:
                lrc_box["entries"] = find_lyrics(
                    job.get("track") or job.get("name"), job.get("artist"), duration)
            except Exception:
                traceback.print_exc()
                lrc_box["entries"] = None

        lrc_thread = threading.Thread(target=_lookup, daemon=True)
        lrc_thread.start()

        job.update(status="separating", message="Removing the vocals…", progress=10)
        instrumental, vocals = None, None
        try:
            instrumental, vocals = separate_vocals(
                audio_path, out_dir,
                on_progress=lambda p: job.update(progress=10 + int(p * 0.35)),
            )
        except Exception:
            traceback.print_exc()  # fall back to the original mix

        if instrumental:
            dest = out_dir / ("instrumental" + Path(instrumental).suffix)
            shutil.move(instrumental, dest)
            job["instrumental"] = f"/media/{job_id}/{dest.name}"
        else:
            job["instrumental"] = f"/media/{job_id}/{audio_path.name}"
            job["vocals_kept"] = True

        # Transcribe the isolated vocals stem when we have it — Whisper catches
        # far more words without instruments masking the singing.
        transcribe_path = audio_path
        if vocals:
            vdest = out_dir / ("vocals" + Path(vocals).suffix)
            shutil.move(vocals, vdest)
            transcribe_path = vdest
        shutil.rmtree(out_dir / "htdemucs", ignore_errors=True)

        lrc_thread.join()
        lrc_entries = lrc_box.get("entries")
        if lrc_entries:
            job.update(status="syncing", message="Syncing the lyrics…", progress=80)
            job["lyrics_source"] = "lrclib"
            language = detect_language(" ".join(t for _, t in lrc_entries))
            lines = lines_from_lrc(lrc_entries, duration)
        else:
            job.update(status="transcribing", message="Recognising every word…", progress=46)
            job["lyrics_source"] = "whisper"
            language, lines = transcribe(
                transcribe_path,
                on_progress=lambda f: job.update(progress=46 + int(f * 38)),
            )

        job.update(status="romanizing", message="Spelling it out in English…", progress=86)
        for line in lines:
            line["roman"] = romanize(line["text"], language)
            for w in line["words"]:
                w["roman"] = romanize(w["text"], language)

        job.update(
            status="done", message="Ready to sing!", progress=100,
            language=language, lines=lines,
        )
    except Exception as e:
        traceback.print_exc()
        job.update(status="error", message=f"Something broke: {e}", progress=0)


# ----------------------------------------------------------------------------
# Upload endpoint
# ----------------------------------------------------------------------------
@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    job_id = uuid.uuid4().hex[:12]
    out_dir = MEDIA / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    suffix = Path(file.filename or "audio.mp3").suffix or ".mp3"
    audio_path = out_dir / f"source{suffix}"
    with open(audio_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    jobs[job_id] = {
        "status": "queued", "message": "Queued…", "progress": 0,
        "name": file.filename,
    }
    # "Artist - Title.mp3" -> separate hints for the lyrics lookup
    stem = Path(file.filename or "").stem
    if " - " in stem:
        artist, track = stem.split(" - ", 1)
        jobs[job_id].update(artist=clean(artist), track=clean(track))
    threading.Thread(target=process_job, args=(job_id, audio_path), daemon=True).start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Unknown job")
    out = {k: v for k, v in job.items() if k != "lines"}
    if job.get("status") == "done":
        out["lines"] = job["lines"]
        out["name"] = job.get("name")
    return out


# ----------------------------------------------------------------------------
# Static files (must be mounted last)
# ----------------------------------------------------------------------------
app.mount("/media", StaticFiles(directory=MEDIA), name="media")
if FRONTEND.exists():
    app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
