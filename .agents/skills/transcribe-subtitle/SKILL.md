---
name: transcribe-subtitle
description: Transcribe audio to an English .srt using whisper/transcribe_semantic.py, then listen to the audio to fix timelines and mis-transcribed words. Use when transcribing audio/video or polishing an English .srt transcription.
---

Produce an accurate, lint-clean English `.srt` from an audio or video file in two stages: automated `faster-whisper` transcription with semantic cue splitting, followed by direct audio listening and manual correction.

## Step 1: Generate raw `.srt` with `transcribe_semantic.py`

Run [whisper/transcribe_semantic.py](../../../whisper/transcribe_semantic.py) on the media file:

```bash
python3 whisper/transcribe_semantic.py <media> --model-dir whisper/models/faster-whisper-large-v3
```

- Pass `--out-prefix <path-prefix>` to write outputs elsewhere (defaults to the input stem).
- Pass `--reuse-words` if `<stem>.words.json` already exists and you only want to rebuild cues.
- If a raw `.srt` is already provided, skip to Step 2.

## Step 2: Listen to the audio and fix timelines & words

1. **Check domain terminology** to spot phonetic Whisper errors on GregTech/Minecraft terms:
   ```bash
   python3 scripts/terms_lookup.py --offline <en.srt>
   ```
2. **Listen directly to the audio** (read the audio file—or `ffmpeg`-sliced segments around suspect cues—with `read_file`) and compare against `<en.srt>`:
   - **Fix timelines**: align cue start/end times to actual speech, split overly long cues, and remove silent/hallucinated cues.
   - **Fix mis-transcribed words**: correct speech-to-text errors (especially mod/item names), while keeping the speaker's natural grammar and contractions (`I'm`, `don't`, `He don't know`).
   - **Mark uncertainty**: wrap unclear words in `()` so downstream translators know what was ambiguous in the audio.
   - **Follow EN style** in [guidelines.md](../../../guidelines.md) (Section 三): lowercase on split continuation cues, no trailing `.` or `,`, keep `?`, `!`, `...`, `—`.
3. **Lint and auto-fix**:
   ```bash
   python3 scripts/subtitle_lint.py --fix <en.srt>
   ```
   Resolve any remaining reported issues until `subtitle_lint.py` exits with code 0.

## Done when

- Cue timelines match the spoken audio and mis-transcribed words are corrected.
- Spoken grammar and `()` uncertainty markers are preserved.
- `python3 scripts/subtitle_lint.py <en.srt>` exits 0.
