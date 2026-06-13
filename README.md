# KARIOKE

Drop a song → get the words → sing along in any language.

**Upload an audio file** (MP3 / WAV / M4A) and Karioke removes the vocals, finds
the real lyrics and syncs them to the music, and spells any non-English words
out phonetically in English (e.g. 你好 → `ni hao`). The instrumental then plays
with karaoke-style word highlighting, and you can flip between the **Romanized**
and **Original** lyrics at any time. Processed songs are saved to a local
library so you can replay them instantly.

## How it works

Each upload runs through a four-step pipeline:

1. **LRCLIB** — looks up human-synced lyrics for the track on
   [lrclib.net](https://lrclib.net). These are real, hand-timed lyrics, so the
   words line up with the music and nothing is made up. Name your file
   `Artist - Title.mp3` for the most reliable match.
2. **Demucs** — separates the song into vocals and instrumental, and keeps the
   instrumental for playback. This is the slowest step.
3. **Whisper** — fallback only. If LRCLIB doesn't have the song, Whisper listens
   to the isolated vocals and transcribes the words with timestamps.
4. **Romanization** — non-Latin lyrics are spelled out in English phonetics:
   Chinese → pinyin (`pypinyin`), Japanese → Hepburn romaji (`cutlet`), and
   everything else → `uroman`. Text that's already plain Latin (English and most
   European languages) is left untouched.

## Setup

> ⚠️ The AI libraries (`faster-whisper`, `demucs`/PyTorch) don't have wheels for
> **Python 3.14** yet. Use **Python 3.11 or 3.12** for the virtualenv.

```bash
cd backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# ffmpeg is required by Whisper/Demucs:
brew install ffmpeg

python main.py
```

Then open the local URL printed in the terminal (the server's host and port are
set at the bottom of `backend/main.py`).

The first run downloads the Demucs model (and the Whisper model the first time
a song falls back to it) — a few hundred MB, so it can take several minutes.
Later runs are fast.

## Notes

- Everything runs locally on CPU. A full song takes ~1–3 min, almost all of it
  in the Demucs vocal-separation step.
- Whisper is only the fallback for songs LRCLIB doesn't have, so it defaults to
  the small, fast model. Bump it for better fallback accuracy on obscure tracks:
  `WHISPER_MODEL=large-v3 python main.py` (`tiny`/`base`/`small`/`medium`/`large-v3`).
