---
name: transcribe-subtitle
description: Transcribe audio to an English .srt using whisper/transcribe_semantic.py, then listen to the audio to fix timelines and mis-transcribed words. Use when transcribing audio/video or polishing an English .srt transcription.
---

Produce an accurate, lint-clean English `.srt` from an audio or video file in three stages: automated `faster-whisper` transcription with semantic cue splitting, focused 1–2 minute audio listening with word-timestamp-aligned cue rewriting, and strict linting.

## Step 1: Generate raw `.srt` and `.words.json`

Check `nvidia-smi` first and prioritize an idle GPU (no active compute processes, lowest used VRAM/utilization). Run [whisper/transcribe_semantic.py](../../../whisper/transcribe_semantic.py) on the media file pinned to that GPU via `CUDA_VISIBLE_DEVICES=<id>` (use the `whisper` conda environment Python if system `python3` lacks `faster_whisper`):

```bash
CUDA_VISIBLE_DEVICES=<id> python3 whisper/transcribe_semantic.py <media> --model-dir whisper/models/faster-whisper-large-v3
```

- Pass `--out-prefix <path-prefix>` to write outputs elsewhere (defaults to the input stem).
- Pass `--initial-prompt` to override the default GTNH prompt when transcribing non-GTNH series (such as RDR or TFG), or `--initial-prompt ''` to disable it.
- Pass `--reuse-words` if `<prefix>.words.json` already exists and you only want to rebuild cues (add `--vad-refine` to also re-align word boundaries).
- By default, `transcribe_semantic.py` runs a Silero VAD pass to fix Whisper's silence-swallowing word boundaries (pass `--no-vad-refine` to skip, or `--refine-srt <en.srt>` to re-align an existing `.srt` against media without re-running Whisper).
- Keep `<prefix>.words.json` on disk through Step 2 for exact word-level timestamps. If a raw `.srt` is already provided, skip to Step 2.

## Step 2: Listen in 1–2 minute windows and review every cue

1. **Check domain terminology** to spot phonetic Whisper errors on GregTech/Minecraft terms:
   ```bash
   python3 scripts/terms_lookup.py --offline <raw.srt>
   ```
2. **Partition audio and cues into 90–120s windows**:
   - Slice the media into 90–120s audio chunks in a scratch directory using `ffmpeg -y -v error -ss <pad_start> -to <pad_end> -i <media> -c copy <out>`, adding ~3s of audio padding before the window's first cue and after its last cue.
   - Partition `<raw.srt>` cues strictly by start time so each cue belongs to exactly one window, and attach the overlapping slice of `<prefix>.words.json` plus 1-cue `prev`/`next` read-only text context.
   - For episodes longer than ~10 minutes, process windows in parallel with `run_workflow` (batched in groups of 5–6 to respect rate limits) using `model="pro"` so each worker gives focused attention to its 1–2 minute clip.
3. **Review and rewrite every cue in every window**:
   - **Full-window review**: Listen to the entire window audio via `read_file` and verify every cue (only transcribe cues assigned to the window; leave padded context cues untouched).
   - **Exact timestamps from `.words.json`**: Derive `start` and `end` times from spoken word boundaries in `<prefix>.words.json` whenever splitting, merging, or adjusting cues (never interpolate timestamps proportionally by character count). **Guardrail:** do **not** blindly copy `word.start` from `.words.json` when a cue boundary has zero gap from the previous cue (`cue.start == prev.end`) and the leading word has an abnormally long duration (e.g. `>= 0.45s` for a short function word like `and`, `not`, `but`, `I`, `the`, `a`), or whenever listening reveals a silence pause before the cue starts — anchor `start` to actual heard speech onset (and restore the previous cue's trailing speech end) instead.
   - **Pacing & phrasing**: Keep each cue to 1–2 natural clauses (~2–4s, target 30–75 chars, under 105 chars and <= 8s), split multi-sentence or >8s cues at spoken pauses, and keep words like `and`, `so`, `which`, `I`, `the` attached to the clause they begin.
   - **Accuracy & style**: Fix mis-transcribed words and mod/item names; preserve natural spoken grammar and contractions (`I'm`, `don't`, `He don't know`); wrap genuinely unclear words in `()`. Follow [guidelines.md](../../../guidelines.md) (Section 三): capitalize `I`/`I'm` and sentence starts, keep split continuation cues lowercase, omit leading/trailing spaces and trailing `.` or `,`, and keep `?`, `!`, `...`, `—`.
4. **Stitch windows**: Concatenate window cues in chronological order, clamp any tiny boundary overlap if adjacent windows meet, renumber `1..N`, and write `<en.srt>`.

## Step 3: Lint, resolve warnings, and clean up

1. Run auto-fix and lint:
   ```bash
   python3 scripts/subtitle_lint.py --fix <en.srt>
   python3 scripts/subtitle_lint.py <en.srt>
   ```
2. Resolve every hard violation and every `style/en-case`, `timing/duration`, `style/length`, and `timing/flash-frame` warning (only leave a `style/length` warning if a single indivisible fast clause genuinely exceeds 110 chars).
3. Remove intermediate `<prefix>.raw.srt`, `<prefix>.raw.txt`, and `<prefix>.words.json` from the repo directory once `<en.srt>` is finalized.

## Done when

- Every 1–2 minute audio window was listened to and every cue reviewed.
- All split/merged cue timestamps come from `.words.json` / actual speech timing.
- `python3 scripts/subtitle_lint.py <en.srt>` exits 0 with 0 hard violations and 0 `style/en-case`, `timing/duration`, or `timing/flash-frame` warnings.
