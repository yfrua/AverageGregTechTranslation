---
name: dub-subtitle
description: Generate an Amazon Polly TTS audio dub from a subtitle using scripts/tts_dub.py. Use when dubbing an .srt to .m4a or testing TTS timing.
---

Synthesize a standalone audio track (`.m4a`) from a subtitle using Amazon Polly via [scripts/tts_dub.py](../../../scripts/tts_dub.py).

## Prerequisites

- `ffmpeg` and `ffprobe` on `PATH`
- `boto3` installed (`pip install boto3`)
- AWS credentials permitted to call `polly:SynthesizeSpeech` in `ap-southeast-2` (the default `--region ap-southeast-2` is required because the organization's SCP denies Polly in other regions; override only if your account allows others)

## How it works

- **Source selection**: Automatically reads the EN run of a bilingual `.srt` with Polly's British `Brian` voice. Pass `--source zh` for a Chinese dub (`Zhiyu` voice).
- **Timing**: Each cue starts at its subtitle timecode (`--merge` joins cues split mid-sentence). Overrunning lines are re-synthesized faster with SSML prosody, then time-stretched up to `--max-tempo` before trimming.
- **Reference input**: Optional. When given, only the input's duration is read, so either an audio file or a video file works as the timing reference. When omitted, the timeline duration defaults to the end of the last subtitle cue.

## Steps

1. **Quick check (optional).** Run on the first 180 seconds and keep intermediate files if inspecting timing:
   ```bash
   python3 scripts/tts_dub.py [<input.m4a|video>] <srt> -o <out.m4a> --limit 180 --workdir <dir>
   ```
2. **Full dub.** Run:
   ```bash
   python3 scripts/tts_dub.py [<input.m4a|video>] <srt> -o <out.m4a>
   ```
   Add `--merge` if cues are split mid-sentence, or `--source zh` for Chinese.

## Done when

- `<out.m4a>` is written cleanly with no synthesis or `ffmpeg` errors.
