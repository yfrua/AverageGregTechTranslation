# AGENTS.md

Guidance for AI agents working in this repository. Human contributors should
start with [README.md](README.md) / [README_ZH.md](README_ZH.md) and
[guidelines.md](guidelines.md).

Task-specific workflows live in `.agents/skills/`:
- `transcribe-subtitle` — transcribe audio with Whisper, then listen and fix timelines/words
- `translate-subtitle` — translate English `.srt` to Chinese-only `_ZH.srt`
- `dub-subtitle` — generate Amazon Polly TTS audio dubs with `scripts/tts_dub.py`

## Terminology

`scripts/terms_lookup.py` merges two sources (longest-term-first,
case-insensitive, word-boundary aware):

- `terms.json` — curated EN→CN terms **not** covered by Paratranz, plus
  project-specific conventions. **Curated wins on conflict.**
- `terms.paratranz.json` — cached copy of Paratranz project 4964
  (https://paratranz.cn/projects/4964/terms).

Maintenance:
- Refresh the cache periodically: `python3 scripts/terms_lookup.py --refresh <path-to.srt>`
- Prune `terms.json` entries now covered by Paratranz: `python3 scripts/terms_lookup.py --prune-curated`
- To keep a deliberate override (e.g., spoken English shortcodes like voltage
  tiers `EV`/`IV`/`ZPM`, `SFM`, `overclock`, `right click`), add it to
  `meta._keep` in `terms.json` so `--prune-curated` preserves it.
- Add new project-specific terms to `terms.json`.

## Tests

```bash
python3 -m pytest tests/ -q
```

Unit tests mock the network; none require internet access.
