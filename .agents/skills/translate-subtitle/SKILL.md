---
name: translate-subtitle
description: Translate an English .srt subtitle into a Chinese-only _ZH.srt sibling. Use when translating subtitles, looking up EN-to-ZH terminology for a subtitle, or linting a translated _ZH.srt.
---

Translate a pinned English `.srt` file into a Chinese-only `_ZH.srt` sibling while keeping timecodes aligned.

## Steps

1. **Look up terminology first.** Run:
   ```bash
   python3 scripts/terms_lookup.py <en.srt>
   ```
   Pass `--offline` if there is no network. Use the returned EN→ZH pairs consistently; `terms.json` takes priority over `terms.paratranz.json`.

   For any game/mod term missing from `terms_lookup.py`, grep prior translated `.srt` files first:
   ```bash
   git grep -i "<term>" -- '*.srt'
   ```
   Reuse the established Chinese translation when found (inspect the matching ZH lines in the same file). If both `terms_lookup.py` and prior episodes have no match, search online (e.g., MC百科 or the mod's Chinese localization) before translating it from scratch.

2. **Copy `<name>.srt` to `<name>_ZH.srt`.** Keep all cue numbers and timecodes identical.

3. **Polish the English `.srt` minimally (only if needed).** Fix only obvious transcription errors; leave the speaker's phrasing intact and keep words in `()` (uncertain transcription markers).

4. **Translate `<name>_ZH.srt` into Chinese only.** Replace the English text in `<name>_ZH.srt` with Chinese translation following [guidelines.md](../../../guidelines.md) and the terminology from step 1. (The final published subtitle is bilingual, but `_ZH.srt` itself holds Chinese only.)

5. **Lint and auto-fix.** Run:
   ```bash
   python3 scripts/subtitle_lint.py --fix <name_ZH.srt>
   ```
   Fix any remaining lint errors manually until `subtitle_lint.py` exits with code 0 (CI runs the same check).

## Done when

- `<name>_ZH.srt` contains Chinese only, with cue count and timecodes matching `<name>.srt`.
- Every term from `terms_lookup.py`—and every missing game/mod term resolved via prior `.srt` files or online lookup—is translated consistently.
- `python3 scripts/subtitle_lint.py <name_ZH.srt>` exits 0.
