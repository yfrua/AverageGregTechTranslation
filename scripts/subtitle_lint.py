#!/usr/bin/env python3
"""Lint subtitle files (.srt) against guidelines.md style rules.

Structure checks:
  * cue index lines are valid sequential integers (allowing a fresh reset)
  * timecode lines match HH:MM:SS,mmm --> HH:MM:SS,mmm
  * the EN run and the CN run (parallel translations sharing timecodes) pair up
    (warning only; comment cues wrapped in （） are excluded from pairing)

Style checks (per text line, from guidelines.md):
  English:
    * no leading or trailing whitespace
    * no trailing "." or "," (but "...", "?", "!", "—" are kept)
  Chinese:
    * no leading or trailing whitespace
    * no trailing "。"
    * no mid-sentence "，" (use spaces instead)
    * full-width "？" "！" "……" "（）" (no half-width "?" "!" "..." "(" ")")
    * a space separates Chinese from non-Chinese characters

Length, casing, and timing checks (soft warnings, do not affect exit code):
  * style/length: English < 110 chars (spaces counted); Chinese < 32 CJK chars
  * style/en-case: standalone lowercase pronoun "i" / "i'm" / "i've" / "i'll" / "i'd"
  * timing/duration: cue lasts > 10s
  * timing/flash-frame: gap between two consecutive cues is 2-4 frames at 30 fps

With --fix, auto-fixable style violations (EN/leading-space, EN/punct,
ZH/leading-space, ZH/punct, ZH/comma, ZH/halfwidth, ZH/space) and flash
frame gaps (2-3 frames snapped to 0, 4 frames expanded to 5) are rewritten
in place. Structure issues and soft warnings are never auto-fixed.

Exit code is non-zero if any hard violation is found. Soft warnings
and EN/CN pairing warnings (count or timecode) do not fail.
"""

import argparse
import re
import sys
from collections import defaultdict

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[\u0041-\u024f]")
NOT_SPACED_CJK = re.compile(
    r"(?<=[\u4e00-\u9fff])[\u0041-\u024f0-9]|[\u0041-\u024f0-9](?=[\u4e00-\u9fff])"
)
LOWERCASE_I_RE = re.compile(
    r"(?<![A-Za-z0-9_'/.\(-])i(?:'(?:m|ve|ll|d))?(?![A-Za-z0-9_'/.\)-])"
)

TIMECODE_RE = re.compile(
    r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}$"
)
INDEX_RE = re.compile(r"^\d+$")

EN_CHAR_LIMIT = 110
ZH_CJK_LIMIT = 32
MAX_CUE_DURATION_MS = 10000

FPS = 30
FLASH_FRAME_MIN_FRAMES = 2
FLASH_FRAME_MAX_FRAMES = 4
FLASH_FRAME_EXPAND_FRAMES = 5


class Cue:
    __slots__ = ("idx_lineno", "index", "tc_lineno", "tc", "text")

    def __init__(self, idx_lineno, index, tc_lineno, tc, text):
        self.idx_lineno = idx_lineno
        self.index = index
        self.tc_lineno = tc_lineno
        self.tc = tc
        self.text = text  # list of (lineno, raw_line)

    @property
    def start_time(self):
        if not self.tc:
            return None
        return self.tc.split("-->")[0].strip()


def fix_english(line):
    stripped = line.strip()
    if not stripped:
        return line.rstrip()
    if stripped.endswith(","):
        stripped = stripped[:-1]
    elif stripped.endswith(".") and not stripped.endswith("..."):
        stripped = stripped[:-1]
    return stripped


def fix_chinese(line):
    stripped = line.strip()
    if not stripped:
        return line.rstrip()
    if stripped.endswith("。"):
        stripped = stripped[:-1]
    stripped = stripped.replace("，", " ")
    stripped = stripped.replace("...", "……").replace("?", "？").replace("!", "！")
    stripped = stripped.replace("(", "（").replace(")", "）")
    stripped = space_cjk_latin(stripped)
    return stripped


def space_cjk_latin(text):
    text = re.sub(r"([\u4e00-\u9fff])(?=[\u0041-\u024f0-9])", r"\1 ", text)
    text = re.sub(r"([\u0041-\u024f0-9])(?=[\u4e00-\u9fff])", r"\1 ", text)
    return text


def ms_to_timestamp(ms, sep=","):
    h = ms // 3600000
    ms %= 3600000
    mi = ms // 60000
    ms %= 60000
    s = ms // 1000
    ms %= 1000
    return f"{h:02d}:{mi:02d}:{s:02d}{sep}{ms:03d}"


def format_timecode(start_ms, end_ms, sep=","):
    return f"{ms_to_timestamp(start_ms, sep)} --> {ms_to_timestamp(end_ms, sep)}"


def read_lines(filepath):
    with open(filepath, "r", encoding="utf-8-sig") as fh:
        return fh.read().split("\n")


def fix_flash_frames_in_cues(cues, lines):
    """Adjust cue end times to eliminate 2-3 frame gaps (snap to 0) and expand
    4-frame gaps to 5 frames at FPS."""
    real = [cue for cue in cues if not is_comment_cue(cue)]
    split = next(
        (i for i, cue in enumerate(real) if any(is_chinese(t) for (_, t) in cue.text)),
        None,
    )
    runs = [real[:split], real[split:]] if (split is not None and split > 0) else [real]
    fixed_count = 0

    for run in runs:
        for i in range(len(run) - 1):
            cue_prev = run[i]
            cue_next = run[i + 1]
            if cue_prev.tc is None or cue_next.tc is None:
                continue
            ms_prev = tc_to_ms(cue_prev.tc)
            ms_next = tc_to_ms(cue_next.tc)
            if ms_prev is None or ms_next is None:
                continue
            start_prev, end_prev = ms_prev
            start_next, end_next = ms_next

            if start_next > end_prev:
                gap_ms = start_next - end_prev
                frames = round(gap_ms * FPS / 1000)
                if frames in (2, 3):
                    new_end_prev = start_next
                elif frames == 4:
                    new_end_prev = start_next - round(FLASH_FRAME_EXPAND_FRAMES * 1000 / FPS)
                else:
                    continue

                if new_end_prev > start_prev and new_end_prev != end_prev:
                    sep = "." if "." in cue_prev.tc else ","
                    new_tc = format_timecode(start_prev, new_end_prev, sep)
                    if new_tc != cue_prev.tc:
                        cue_prev.tc = new_tc
                        lines[cue_prev.tc_lineno - 1] = new_tc
                        fixed_count += 1

    return fixed_count


def fix_one(filepath):
    lines = read_lines(filepath)
    fixed = 0
    for idx in range(1, len(lines) + 1):
        orig = lines[idx - 1]
        if not orig.strip():
            continue
        if is_chinese(orig):
            new = fix_chinese(orig)
        elif LATIN_RE.search(orig):
            new = fix_english(orig)
        else:
            continue
        if new != orig:
            lines[idx - 1] = new
            fixed += 1

    errors = []
    cues = build_cues(lines, filepath, errors)
    fixed += fix_flash_frames_in_cues(cues, lines)

    if fixed:
        with open(filepath, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    return fixed


def is_chinese(text):
    return bool(CJK_RE.search(text))


def is_comment_cue(cue):
    if not cue.text:
        return False
    first = cue.text[0][1].strip()
    last = cue.text[-1][1].strip()
    if not first or not last:
        return False
    return (first.startswith("(") or first.startswith("\uff08")) and (
        last.endswith(")") or last.endswith("\uff09")
    )


def style_english(line, lineno, filepath, errors, start_time=None):
    stripped = line.strip()
    if not stripped:
        return
    if line != line.lstrip():
        errors.append(
            (filepath, lineno, "EN/leading-space", "remove leading whitespace", start_time)
        )
    if stripped.endswith(","):
        errors.append(
            (filepath, lineno, "EN/punct", "remove trailing comma", start_time)
        )
    elif stripped.endswith(".") and not stripped.endswith("..."):
        errors.append(
            (filepath, lineno, "EN/punct", "remove trailing period", start_time)
        )


def style_chinese(line, lineno, filepath, errors, start_time=None):
    stripped = line.strip()
    if not stripped:
        return
    if line != line.lstrip():
        errors.append(
            (filepath, lineno, "ZH/leading-space", "remove leading whitespace", start_time)
        )
    if stripped.endswith("。"):
        errors.append(
            (filepath, lineno, "ZH/punct", "remove trailing 。", start_time)
        )
    if "，" in stripped:
        errors.append(
            (filepath, lineno, "ZH/comma", "replace ， with a space", start_time)
        )
    if (
        "?" in stripped
        or "!" in stripped
        or "..." in stripped
        or "(" in stripped
        or ")" in stripped
    ):
        errors.append(
            (
                filepath,
                lineno,
                "ZH/halfwidth",
                "use full-width ？！……（） instead of half-width ? ! ... ( )",
                start_time,
            )
        )
    if NOT_SPACED_CJK.search(stripped):
        errors.append(
            (
                filepath,
                lineno,
                "ZH/space",
                "add a space between Chinese and non-Chinese characters",
                start_time,
            )
        )


def count_cjk(text):
    return len([c for c in text if CJK_RE.match(c)])


def tc_to_ms(tc):
    m = re.match(
        r"^(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})$",
        tc,
    )
    if not m:
        return None

    def to_ms(h, mi, s, ms):
        return int(h) * 3600000 + int(mi) * 60000 + int(s) * 1000 + int(ms)

    return (
        to_ms(m.group(1), m.group(2), m.group(3), m.group(4)),
        to_ms(m.group(5), m.group(6), m.group(7), m.group(8)),
    )


def build_cues(lines, filepath, errors):
    """Parse raw lines into Cue objects, tolerating whisper's blank lines that
    separate a timecode from its text (a text-only block attaches to the prior
    cue)."""
    blocks = []
    current = []
    for lineno, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r")
        if raw.rstrip("\r\n") == "" or raw == "":
            if current:
                blocks.append(current)
                current = []
        else:
            current.append((lineno, line))
    if current:
        blocks.append(current)

    cues = []
    for block in blocks:
        idx_lineno, idx_line = block[0]
        first = idx_line.strip()
        if INDEX_RE.match(first):
            idx = int(first)
            if len(block) >= 2 and TIMECODE_RE.match(block[1][1].strip()):
                tc_lineno, tc_line = block[1]
                tc = tc_line.strip()
                text = block[2:]
                cues.append(Cue(idx_lineno, idx, tc_lineno, tc, text))
            else:
                errors.append(
                    (
                        filepath,
                        idx_lineno,
                        "struct",
                        "cue index %d not followed by a timecode line" % idx,
                        None,
                    )
                )
                text = block[1:]
                cues.append(Cue(idx_lineno, idx, None, None, text))
        else:
            if cues:
                cues[-1].text.extend(block)
            else:
                errors.append(
                    (filepath, idx_lineno, "struct", "text before any cue", None)
                )
    return cues


def lint_one(filepath):
    with open(filepath, "r", encoding="utf-8-sig") as fh:
        content = fh.read()
    lines = content.split("\n")
    errors = []
    warnings = []

    cues = build_cues(lines, filepath, errors)

    # --- structural: index sequence + timecode format ---
    prev_index = None
    for cue in cues:
        if cue.index is not None:
            if (
                prev_index is not None
                and cue.index != prev_index + 1
                and cue.index != 1
            ):
                errors.append(
                    (
                        filepath,
                        cue.idx_lineno,
                        "struct",
                        "cue index not sequential (expected %d)" % (prev_index + 1),
                        cue.start_time,
                    )
                )
            prev_index = cue.index
        if cue.tc is not None and not TIMECODE_RE.match(cue.tc):
            errors.append(
                (
                    filepath,
                    cue.tc_lineno,
                    "struct",
                    "invalid timecode line: %r" % cue.tc,
                    cue.start_time,
                )
            )

    # --- style checks on each text line ---
    for cue in cues:
        for lineno, text_line in cue.text:
            if not text_line.strip():
                continue
            if is_chinese(text_line):
                style_chinese(
                    text_line, lineno, filepath, errors, cue.start_time
                )
            elif LATIN_RE.search(text_line):
                style_english(
                    text_line, lineno, filepath, errors, cue.start_time
                )
                if LOWERCASE_I_RE.search(text_line):
                    warnings.append(
                        (
                            filepath,
                            lineno,
                            "style/en-case",
                            "capitalize standalone pronoun 'I'",
                            cue.start_time,
                        )
                    )

    # --- length warnings (soft) per cue ---
    for cue in cues:
        texts = [ln for (_, ln) in cue.text if ln.strip()]
        if not texts:
            continue
        full = " ".join(t.strip() for t in texts)
        if is_chinese(full):
            cjk = count_cjk(full)
            if cjk >= ZH_CJK_LIMIT:
                warnings.append(
                    (
                        filepath,
                        cue.idx_lineno,
                        "style/length",
                        "Chinese line has %d CJK chars (limit < %d)"
                        % (cjk, ZH_CJK_LIMIT),
                        cue.start_time,
                    )
                )
        elif LATIN_RE.search(full):
            chars = len(full)
            if chars >= EN_CHAR_LIMIT:
                warnings.append(
                    (
                        filepath,
                        cue.idx_lineno,
                        "style/length",
                        "English line has %d chars (limit < %d)"
                        % (chars, EN_CHAR_LIMIT),
                        cue.start_time,
                    )
                )

    # --- EN/CN split (shared by flash-frame and pairing checks) ---
    real = [cue for cue in cues if not is_comment_cue(cue)]
    split = next(
        (i for i, cue in enumerate(real) if any(is_chinese(t) for (_, t) in cue.text)),
        None,
    )

    # --- flash frame warnings (soft): 2-4 frame gap between consecutive cues ---
    timeline = real[:split] if (split is not None and split > 0) else real
    prev_end = None
    for cue in timeline:
        if cue.tc is None:
            continue
        ms = tc_to_ms(cue.tc)
        if ms is None:
            continue
        start_ms, end_ms = ms
        dur_ms = end_ms - start_ms
        if dur_ms > MAX_CUE_DURATION_MS:
            warnings.append(
                (
                    filepath,
                    cue.idx_lineno,
                    "timing/duration",
                    "cue lasts %.1fs (limit <= %.0fs)"
                    % (dur_ms / 1000.0, MAX_CUE_DURATION_MS / 1000.0),
                    cue.start_time,
                )
            )
        if prev_end is not None and start_ms > prev_end:
            gap_ms = start_ms - prev_end
            if (
                FLASH_FRAME_MIN_FRAMES * 1000
                <= gap_ms * FPS
                <= FLASH_FRAME_MAX_FRAMES * 1000
            ):
                warnings.append(
                    (
                        filepath,
                        cue.idx_lineno,
                        "timing/flash-frame",
                        "gap of %d ms (~%.1f frames) from previous cue may flash "
                        "(%d-%d frames at %d fps)"
                        % (
                            gap_ms,
                            gap_ms * FPS / 1000,
                            FLASH_FRAME_MIN_FRAMES,
                            FLASH_FRAME_MAX_FRAMES,
                            FPS,
                        ),
                        cue.start_time,
                    )
                )
        prev_end = end_ms

    # --- EN/CN pairing (warning only; comment cues are excluded) ---
    if split is not None and split > 0:
        en_run = real[:split]
        cn_run = real[split:]
        if len(en_run) != len(cn_run):
            warnings.append(
                (
                    filepath,
                    cn_run[0].idx_lineno,
                    "struct/pairing",
                    "EN run has %d cues but CN run has %d (timecodes must pair up)"
                    % (len(en_run), len(cn_run)),
                    cn_run[0].start_time,
                )
            )
        else:
            for i, (en, cn) in enumerate(zip(en_run, cn_run), start=1):
                if en.tc and cn.tc:
                    en_t = tc_to_ms(en.tc)
                    cn_t = tc_to_ms(cn.tc)
                    if en_t is not None and cn_t is not None and en_t != cn_t:
                        warnings.append(
                            (
                                filepath,
                                cn.idx_lineno,
                                "struct/pairing",
                                "pair %d timecode mismatch: EN [%s] vs CN [%s]"
                                % (i, en.tc, cn.tc),
                                cn.start_time,
                            )
                        )

    return errors, warnings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="subtitle files to check")
    parser.add_argument(
        "--fix",
        action="store_true",
        help="auto-fix auto-fixable style violations and flash frame gaps in place before reporting",
    )
    args = parser.parse_args(argv)

    files = args.files
    if not files:
        parser.error("no files given")

    if args.fix:
        total_fixed = 0
        for f in files:
            total_fixed += fix_one(f)
        print("Auto-fixed %d line(s)." % total_fixed)

    all_errors = []
    all_warnings = []
    for f in files:
        e, w = lint_one(f)
        all_errors.extend(e)
        all_warnings.extend(w)

    def print_grouped(items, label):
        by_file = defaultdict(list)
        for item in items:
            filepath, lineno, code, msg = item[0], item[1], item[2], item[3]
            start_time = item[4] if len(item) > 4 else None
            by_file[filepath].append((lineno, code, msg, start_time))
        for filepath in sorted(by_file):
            print("%s:" % filepath)
            for lineno, code, msg, start_time in sorted(
                by_file[filepath],
                key=lambda x: (x[0], x[1], x[2], x[3] or ""),
            ):
                if start_time:
                    print(
                        "  [%s] line %d (%s): %s"
                        % (code, lineno, start_time, msg)
                    )
                else:
                    print("  [%s] line %d: %s" % (code, lineno, msg))
        print("\n%d %s in %d file(s)" % (len(items), label, len(by_file)))
        print()

    if all_errors:
        print_grouped(all_errors, "violation(s)")
    if all_warnings:
        print_grouped(all_warnings, "warning(s)")

    if all_errors:
        return 1
    if all_warnings:
        print("OK with %d warning(s); no hard violations." % len(all_warnings))
        return 0
    print("OK: no style/structure/length violations in %d file(s)" % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())

