#!/usr/bin/env python3
"""faster-whisper transcription with Silero VAD and semantic cue splitting.

Cue-building policy (see whisper/README.md):
  * one line per cue, no wrapping
  * split on silence gaps >= 0.8s before sentence grouping
  * break priority: sentence end > clause boundary > speech pause
  * pack to <= 70 chars (translation headroom for <32 CJK chars);
    105 is the hard cap and 8.0s is the max cue duration; a single
    clause with no boundary inside may exceed 105 chars rather than
    being force-split mid-thought
  * timing = raw word timestamps (no min/max duration, no gap chaining)
  * guidelines-compliant punctuation: trailing "." and "," stripped,
    "?"/"!"/"..."/"—" kept; casing comes from ASR plus the manual review pass
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import re
from pathlib import Path
from typing import Sequence

TARGET_CHARS = 70
HARD_CHARS = 105
SILENCE_SPLIT_SECONDS = 0.8
MAX_CUE_SECONDS = 8.0
PAUSE_THRESHOLDS = (0.6, 0.4, 0.25)

VAD_SAMPLE_RATE = 16000
VAD_WINDOW_SAMPLES = 512
VAD_FRAME_SECONDS = VAD_WINDOW_SAMPLES / VAD_SAMPLE_RATE
VAD_SILENCE_THRESHOLD = 0.35
VAD_MIN_SILENCE_SECONDS = 0.128
VAD_ONSET_PAD = 0.05
# Compensates for Silero VAD's ~1-2 frame (32-64 ms) offset hangover so
# ds + VAD_OFFSET_PAD lands on the acoustic speech offset rather than late.
VAD_OFFSET_PAD = -0.04

SENTENCE_ENDINGS = (".", "?", "!", "。", "？", "！")
CLAUSE_ENDINGS = (",", ";", ":", "—", "–")
DANGLING_END_WORDS = {
    "i", "a", "an", "the", "and", "or", "but", "so",
    "to", "of", "in", "on", "for", "with", "that",
    "which", "because", "if", "when",
}
DEFAULT_INITIAL_PROMPT = (
    "Welcome back to GTNH, GregTech: New Horizons. "
    "Today we're working on AE2, P2P tunnels, EBF, LSC, Vacuum Freezer, "
    "LV, MV, HV, EV, IV, LuV, ZPM, tungsten steel, plat line, sunnarium, "
    "HSS-G, TPV, Matter Manipulator, and personal dimension."
)


def joined_text(words: list[dict]) -> str:
    return "".join(w["word"] for w in words).strip()


def group_sentences(words: list[dict]) -> list[list[dict]]:
    sentences = []
    current = []
    for w in words:
        token = w["word"].strip()
        if not token:
            continue
        current.append(w)
        if token.endswith(SENTENCE_ENDINGS):
            sentences.append(current)
            current = []
    if current:
        sentences.append(current)
    return [s for s in sentences if s]


def split_clauses(words: list[dict]) -> list[list[dict]]:
    clauses = []
    current = []
    for w in words:
        current.append(w)
        if w["word"].strip().endswith(CLAUSE_ENDINGS):
            clauses.append(current)
            current = []
    if current:
        clauses.append(current)
    return [c for c in clauses if c]


def split_pauses(words: list[dict], threshold: float) -> list[list[dict]]:
    segments = []
    current = []
    for w in words:
        if current and w["start"] - current[-1]["end"] >= threshold:
            segments.append(current)
            current = []
        current.append(w)
    if current:
        segments.append(current)
    return segments


def force_split_breaths(words: list[dict], n_parts: int) -> list[list[dict]]:
    """Last resort for pathological runs with no punctuation and no real
    pauses: cut into n_parts of roughly equal length, preferring inter-word
    gaps (breath points) near each target cut position."""
    if n_parts <= 1 or len(words) < n_parts:
        return [words]
    total = len(joined_text(words))
    target = total / n_parts
    prefix = [0]
    for w in words:
        prefix.append(prefix[-1] + len(w["word"]))
    cuts = []
    part_start = 0
    for k in range(1, n_parts):
        goal = round(target * k)
        best_i, best_cost = None, float("inf")
        for i in range(part_start, len(words) - 1):
            acc = prefix[i + 1]
            if acc > goal + target:
                break
            gap = words[i + 1]["start"] - words[i]["end"]
            end_penalty = 25.0 if normalize_word(words[i]["word"]) in DANGLING_END_WORDS else 0.0
            cost = abs(acc - goal) - min(gap, 0.25) * 80.0 + end_penalty
            if cost < best_cost:
                best_cost, best_i = cost, i
        if best_i is None:
            break
        cuts.append(best_i)
        part_start = best_i + 1
    parts = []
    prev = 0
    for ci in cuts:
        parts.append(words[prev : ci + 1])
        prev = ci + 1
    parts.append(words[prev:])
    return [p for p in parts if p]


def split_oversize(chunk: list[dict]) -> list[list[dict]]:
    """Reduce an over-HARD or over-MAX_CUE_SECONDS chunk: split at the coarsest
    pause threshold that yields >1 part, pack, then recurse into parts still
    over the limits. A run with no pause inside is kept when <= 2x hard cap
    and <= MAX_CUE_SECONDS, and force-split at breath points beyond that."""
    total = len(joined_text(chunk))
    dur = chunk[-1]["end"] - chunk[0]["start"]
    if total <= HARD_CHARS and dur <= MAX_CUE_SECONDS:
        return [chunk]
    for threshold in PAUSE_THRESHOLDS:
        parts = split_pauses(chunk, threshold)
        if len(parts) > 1:
            packed = pack(parts, TARGET_CHARS, MAX_CUE_SECONDS)
            if len(packed) <= 1:
                continue
            out = []
            for p in packed:
                p_dur = p[-1]["end"] - p[0]["start"]
                if len(joined_text(p)) <= HARD_CHARS and p_dur <= MAX_CUE_SECONDS:
                    out.append(p)
                else:
                    out.extend(split_oversize(p))
            return out
    if total <= 2 * HARD_CHARS and dur <= MAX_CUE_SECONDS:
        return [chunk]
    n_parts = max(math.ceil(total / TARGET_CHARS), math.ceil(dur / MAX_CUE_SECONDS))
    return force_split_breaths(chunk, n_parts)


def pack(
    items: list[list[dict]], limit: int, max_seconds: float = None
) -> list[list[dict]]:
    packed = []
    current: list[dict] = []
    for item in items:
        candidate = current + item
        over_chars = len(joined_text(candidate)) > limit
        over_dur = (
            max_seconds is not None
            and (candidate[-1]["end"] - candidate[0]["start"]) > max_seconds
        )
        if current and (over_chars or over_dur):
            packed.append(current)
            current = list(item)
        else:
            current = candidate
    if current:
        packed.append(current)
    return packed


def make_cue(words: list[dict]) -> dict:
    text = joined_text(words).strip()
    stripped = text.rstrip()
    if stripped.endswith("..."):
        pass
    elif stripped.endswith("."):
        text = stripped[:-1].rstrip()
    elif stripped.endswith(","):
        text = stripped[:-1].rstrip()
    return {"start": words[0]["start"], "end": words[-1]["end"], "text": text.strip()}


def normalize_word(token: str) -> str:
    return token.strip().strip(".,!?…—:;\"'()").lower()


def dedup_echoes(cues: list[dict]) -> list[dict]:
    """Drop a cue-initial word that just repeats the previous cue's last
    word (ASR echo artifact, e.g. '...the dam' / 'dam instead of ...')."""
    out = []
    for cue in cues:
        words_cur = cue["text"].split()
        if out and words_cur:
            words_prev = out[-1]["text"].split()
            if words_prev and normalize_word(words_prev[-1]) == normalize_word(
                words_cur[0]
            ):
                words_cur = words_cur[1:]
                cue = dict(cue, text=" ".join(words_cur))
        if cue["text"].strip():
            out.append(cue)
    return out


def merge_fragments(cues: list[dict]) -> list[dict]:
    """Merge <=3-word lowercase-starting cues backward into the previous cue
    (they are continuation tails, e.g. ASR splitting 'compared / to / a /
    vanilla / furnace'); forward if they don't fit backward."""
    out: list[dict] = []
    for cue in cues:
        words_cur = cue["text"].split()
        if (
            out
            and len(words_cur) <= 3
            and words_cur
            and words_cur[0][:1].islower()
            and cue["start"] - out[-1]["end"] < SILENCE_SPLIT_SECONDS
            and cue["end"] - out[-1]["start"] <= MAX_CUE_SECONDS
            and len(out[-1]["text"]) + 1 + len(cue["text"]) <= HARD_CHARS
        ):
            prev = out[-1]
            out[-1] = dict(
                prev, text=prev["text"] + " " + cue["text"], end=cue["end"]
            )
            continue
        out.append(cue)
    # forward pass: tiny lowercase cue attaches to the NEXT cue when the
    # previous merge was impossible
    merged: list[dict] = []
    skip_next_merge = False
    for i, cue in enumerate(out):
        if skip_next_merge:
            # already consumed by the previous forward merge
            skip_next_merge = False
            continue
        words_cur = cue["text"].split()
        if (
            len(words_cur) <= 3
            and words_cur
            and words_cur[0][:1].islower()
            and i + 1 < len(out)
        ):
            nxt = out[i + 1]
            if (
                nxt["start"] - cue["end"] < SILENCE_SPLIT_SECONDS
                and nxt["end"] - cue["start"] <= MAX_CUE_SECONDS
                and len(cue["text"]) + 1 + len(nxt["text"]) <= TARGET_CHARS
            ):
                merged.append(
                    dict(
                        cue,
                        text=cue["text"] + " " + nxt["text"],
                        end=nxt["end"],
                    )
                )
                skip_next_merge = True
                continue
        merged.append(cue)
    return merged


def build_cues(words: list[dict]) -> list[dict]:
    cues = []

    def emit(chunk: list[dict]) -> None:
        if chunk:
            cues.append(make_cue(chunk))

    for utterance in split_pauses(words, SILENCE_SPLIT_SECONDS):
        for sentence in group_sentences(utterance):
            dur = sentence[-1]["end"] - sentence[0]["start"]
            if len(joined_text(sentence)) <= TARGET_CHARS and dur <= MAX_CUE_SECONDS:
                emit(sentence)
                continue
            clauses = split_clauses(sentence)
            if len(clauses) == 1:
                for chunk in split_oversize(sentence):
                    emit(chunk)
                continue
            for chunk in pack(clauses, TARGET_CHARS, MAX_CUE_SECONDS):
                for piece in split_oversize(chunk):
                    emit(piece)
    return merge_fragments(dedup_echoes(cues))


def format_ts(seconds: float, comma: bool = True) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    h = total_ms // 3600000
    total_ms %= 3600000
    m = total_ms // 60000
    total_ms %= 60000
    s = total_ms // 1000
    ms = total_ms % 1000
    sep = "," if comma else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def parse_ts(ts: str) -> float:
    h, m, s_ms = ts.strip().split(":")
    s, ms = s_ms.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_time_arg(value: str) -> float:
    raw = value.strip()
    if ":" not in raw:
        return float(raw)
    parts = raw.replace(",", ".").split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    raise ValueError(f"Unsupported time format: {value!r}")


def parse_srt(path: Path) -> list[dict]:
    content = path.read_text(encoding="utf-8-sig").strip()
    if not content:
        return []
    blocks = re.split(r"\r?\n\r?\n+", content)
    cues = []
    for block in blocks:
        lines = [ln.rstrip("\r") for ln in block.splitlines() if ln.strip() != ""]
        if len(lines) < 3:
            continue
        m = re.match(r"(.+?)\s*-->\s*(.+)", lines[1].strip())
        if not m:
            raise ValueError(f"Bad timecode line: {lines[1]!r}")
        cues.append(
            {
                "start": round(parse_ts(m.group(1)), 3),
                "end": round(parse_ts(m.group(2)), 3),
                "text": "\n".join(lines[2:]),
            }
        )
    return cues


def compute_vad_probs(media: Path) -> tuple[list[float], float]:
    import numpy as np
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import get_vad_model

    audio = decode_audio(str(media), sampling_rate=VAD_SAMPLE_RATE)
    rem = len(audio) % VAD_WINDOW_SAMPLES
    if rem:
        audio = np.pad(audio, (0, VAD_WINDOW_SAMPLES - rem))
    probs = get_vad_model()(audio)
    return probs.tolist(), VAD_FRAME_SECONDS


def extract_vad_silences(
    probs: Sequence[float],
    frame_sec: float = VAD_FRAME_SECONDS,
    offset: float = 0.0,
    threshold: float = VAD_SILENCE_THRESHOLD,
    min_silence_s: float = VAD_MIN_SILENCE_SECONDS,
) -> list[tuple[float, float]]:
    dips: list[tuple[float, float]] = []
    in_dip = False
    start_i = 0
    for i, p in enumerate(probs):
        if p < threshold:
            if not in_dip:
                in_dip = True
                start_i = i
        elif in_dip:
            if (i - start_i) * frame_sec >= min_silence_s:
                dips.append(
                    (
                        round(offset + start_i * frame_sec, 4),
                        round(offset + i * frame_sec, 4),
                    )
                )
            in_dip = False
    if in_dip and (len(probs) - start_i) * frame_sec >= min_silence_s:
        dips.append(
            (
                round(offset + start_i * frame_sec, 4),
                round(offset + len(probs) * frame_sec, 4),
            )
        )
    return dips


def has_silence_between(
    silences: list[tuple[float, float]],
    sil_starts: list[float],
    t0: float,
    t1: float,
    min_overlap: float = 0.06,
) -> bool:
    if t1 <= t0 or not silences:
        return False
    idx = bisect.bisect_left(sil_starts, t0)
    for j in range(max(0, idx - 1), len(silences)):
        ds, de = silences[j]
        if ds >= t1:
            break
        if min(de, t1) - max(ds, t0) >= min_overlap:
            return True
    return False


def _extend_trailing_ends(
    items: list[dict],
    silences: list[tuple[float, float]],
    sil_starts: list[float],
    *,
    after_seconds: float = 0.0,
    offset_pad: float = VAD_OFFSET_PAD,
    min_gap: float = 0.0,
    min_extend: float = 0.04,
    max_extend: float = 0.75,
) -> set[int]:
    """Extend clipped word/cue ends that fall in active speech before a silence."""
    extended: set[int] = set()
    for k, item in enumerate(items):
        if item["start"] < after_seconds:
            continue
        e = item["end"]
        next_start = items[k + 1]["start"] if k + 1 < len(items) else float("inf")
        if next_start - e < min_gap:
            continue
        idx = bisect.bisect_right(sil_starts, e)
        if idx > 0 and silences[idx - 1][0] <= e < silences[idx - 1][1]:
            continue
        if idx < len(silences):
            ds = silences[idx][0]
            if e < ds <= next_start and (ds - e) <= max_extend:
                new_end = round(min(next_start, ds + offset_pad), 3)
                if new_end > e + min_extend:
                    item["end"] = new_end
                    extended.add(k)
    return extended


def refine_words_with_vad(
    words: list[dict],
    silences: list[tuple[float, float]],
    onset_pad: float = VAD_ONSET_PAD,
    offset_pad: float = VAD_OFFSET_PAD,
    glue_gap: float = 0.08,
    max_lead_tail: float = 0.35,
) -> tuple[list[dict], int]:
    """Fix Whisper DTW word boundaries that swallow silence pauses."""
    if not words or not silences:
        return [dict(w) for w in words], 0

    ws = [dict(w) for w in words]
    sil_starts = [s[0] for s in silences]
    adjusted_indices: set[int] = set()
    w_ptr = 0

    for ds, de in silences:
        while w_ptr > 0 and ws[w_ptr - 1]["end"] > ds + 0.02:
            w_ptr -= 1
        while w_ptr < len(ws) and ws[w_ptr]["end"] <= ds + 0.02:
            w_ptr += 1
        if w_ptr >= len(ws) or ws[w_ptr]["start"] >= de - 0.02:
            continue

        i = w_ptr
        w = ws[i]
        prev = ws[i - 1] if i > 0 else None
        lead = ds - w["start"]
        sil_dur = de - ds
        gap_prev = (w["start"] - prev["end"]) if prev is not None else float("inf")
        glued = prev is not None and gap_prev <= glue_gap
        near_prev = (
            prev is not None
            and gap_prev <= 0.30
            and lead <= 0.15
            and (ds - prev["end"]) <= 0.40
            and not has_silence_between(silences, sil_starts, prev["end"], ds)
        )

        if (
            lead <= 0.06
            or (glued and lead <= max_lead_tail and sil_dur >= 0.16)
            or (near_prev and sil_dur >= 0.16)
        ):
            new_start = round(max(w["start"], de - onset_pad), 3)
            if new_start <= w["start"] + 0.02:
                continue
            if (
                prev is not None
                and (glued or near_prev)
                and not has_silence_between(silences, sil_starts, prev["end"], ds)
            ):
                new_prev_end = round(min(new_start, ds + offset_pad), 3)
                if prev["end"] < new_prev_end and (new_prev_end - prev["end"]) <= 0.45:
                    prev["end"] = new_prev_end
                    adjusted_indices.add(i - 1)
            w["start"] = new_start
            if w["end"] < w["start"] + 0.06:
                target_end = round(w["start"] + 0.08, 3)
                if i + 1 < len(ws):
                    if ws[i + 1]["end"] >= w["start"] + 0.06:
                        w["end"] = round(min(target_end, ws[i + 1]["end"] - 0.02), 3)
                    else:
                        w["end"] = round(w["start"] + 0.02, 3)
                    k = i + 1
                    while k < len(ws) and ws[k]["start"] < ws[k - 1]["end"]:
                        ws[k]["start"] = ws[k - 1]["end"]
                        if ws[k]["end"] < ws[k]["start"] + 0.02:
                            ws[k]["end"] = round(ws[k]["start"] + 0.02, 3)
                        k += 1
                else:
                    w["end"] = target_end
            adjusted_indices.add(i)
        elif lead > 0.06 and w["end"] <= de + 0.05 and sil_dur >= 0.16:
            new_end = round(min(de, ds + offset_pad), 3)
            if w["start"] + 0.04 < new_end < w["end"] - 0.02:
                w["end"] = new_end
                if i + 1 < len(ws) and ws[i + 1]["start"] < de - onset_pad:
                    nxt = ws[i + 1]
                    new_nxt_start = round(max(new_end, de - onset_pad), 3)
                    if new_nxt_start < nxt["end"] - 0.04:
                        nxt["start"] = new_nxt_start
                adjusted_indices.add(i)

    adjusted_indices |= _extend_trailing_ends(
        ws,
        silences,
        sil_starts,
        after_seconds=0.0,
        offset_pad=offset_pad,
        min_gap=0.08,
        min_extend=0.04,
        max_extend=0.75,
    )
    return ws, len(adjusted_indices)


def refine_cues_with_vad(
    cues: list[dict],
    silences: list[tuple[float, float]],
    after_seconds: float = 0.0,
    onset_pad: float = VAD_ONSET_PAD,
    offset_pad: float = VAD_OFFSET_PAD,
    glue_gap: float = 0.08,
    max_lead_tail: float = 0.35,
) -> tuple[list[dict], int]:
    """Re-align existing SRT cues against Silero VAD silences."""
    if not cues or not silences:
        return [dict(c) for c in cues], 0

    out = [dict(c) for c in cues]
    sil_starts = [s[0] for s in silences]
    changed_indices: set[int] = set()

    for k, c in enumerate(out):
        if c["start"] < after_seconds:
            continue
        prev = out[k - 1] if k > 0 else None
        prev_editable = prev is not None and prev["start"] >= after_seconds
        s, e = c["start"], c["end"]
        scan_end = min(e - 0.15, s + max_lead_tail + 0.05)
        idx = bisect.bisect_left(sil_starts, s - 0.02)
        for j in range(max(0, idx - 1), len(silences)):
            ds, de = silences[j]
            if ds >= scan_end:
                break
            if de <= s + 0.04:
                continue
            lead = ds - s
            sil_dur = de - ds
            gap_prev = (s - prev["end"]) if prev is not None else float("inf")
            glued = prev is not None and gap_prev <= glue_gap
            near_prev = (
                prev is not None
                and gap_prev <= 0.30
                and lead <= 0.15
                and (ds - prev["end"]) <= 0.40
                and not has_silence_between(silences, sil_starts, prev["end"], ds)
            )
            if not (
                lead <= 0.06
                or (glued and lead <= max_lead_tail and sil_dur >= 0.16)
                or (near_prev and sil_dur >= 0.16)
            ):
                continue
            new_start = round(min(e - 0.25, max(s, de - onset_pad)), 3)
            if new_start <= s + 0.03:
                break
            if (
                prev_editable
                and (glued or near_prev)
                and not has_silence_between(silences, sil_starts, prev["end"], ds)
            ):
                new_prev_end = round(min(new_start, ds + offset_pad), 3)
                if prev["end"] < new_prev_end and (new_prev_end - prev["end"]) <= 0.45:
                    prev["end"] = new_prev_end
                    changed_indices.add(k - 1)
            c["start"] = new_start
            changed_indices.add(k)
            break

    changed_indices |= _extend_trailing_ends(
        out,
        silences,
        sil_starts,
        after_seconds=after_seconds,
        offset_pad=offset_pad,
        min_gap=0.0,
        min_extend=0.04,
        max_extend=0.75,
    )
    return out, len(changed_indices)


def write_srt(cues: list[dict], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for i, c in enumerate(cues, 1):
            f.write(f"{i}\n{format_ts(c['start'])} --> {format_ts(c['end'])}\n")
            f.write(c["text"] + "\n\n")


def write_txt(cues: list[dict], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(" ".join(c["text"] for c in cues))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("media", help="Input audio/video file")
    ap.add_argument("--model-dir", default="./models/faster-whisper-large-v3")
    ap.add_argument("--out-prefix", default=None, help="Output prefix (default: input stem)")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute-type", default="float16")
    ap.add_argument("--language", default="en")
    ap.add_argument("--beam-size", type=int, default=5)
    ap.add_argument(
        "--initial-prompt",
        default=DEFAULT_INITIAL_PROMPT,
        help="Prompt to anchor punctuation, casing, and domain terms (pass '' to disable)",
    )
    ap.add_argument(
        "--reuse-words",
        action="store_true",
        help="skip ASR; rebuild cues from the existing .words.json",
    )
    ap.add_argument(
        "--no-vad-refine",
        action="store_true",
        help="skip Silero VAD word-boundary refinement after ASR",
    )
    ap.add_argument(
        "--vad-refine",
        action="store_true",
        help="run Silero VAD word-boundary refinement when using --reuse-words",
    )
    ap.add_argument(
        "--refine-srt",
        default=None,
        help="re-align an existing .srt against media using Silero VAD (skips ASR)",
    )
    ap.add_argument(
        "--after",
        default="0",
        help="with --refine-srt, only refine cues starting at or after this time (seconds or MM:SS)",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="output path for --refine-srt (defaults to overwriting --refine-srt in place)",
    )
    args = ap.parse_args()

    media = Path(args.media).resolve()

    if args.refine_srt:
        srt_in = Path(args.refine_srt)
        srt_out = Path(args.out) if args.out else srt_in
        after_s = parse_time_arg(args.after)
        cues = parse_srt(srt_in)
        print(f"Running Silero VAD on {media.name} ...")
        probs, frame_sec = compute_vad_probs(media)
        silences = extract_vad_silences(probs, frame_sec=frame_sec)
        refined, n_changed = refine_cues_with_vad(
            cues, silences, after_seconds=after_s
        )
        write_srt(refined, srt_out)
        print(
            f"VAD refined {n_changed}/{len(cues)} cues "
            f"(after {after_s:.2f}s) -> {srt_out}"
        )
        return

    stem = Path(args.out_prefix) if args.out_prefix else media.with_suffix("")

    if args.reuse_words:
        json_path = stem.with_suffix(".words.json")
        print(f"Reusing words from {json_path} ...")
        with open(json_path, encoding="utf-8") as f:
            words = json.load(f)
        if args.vad_refine:
            print(f"Running Silero VAD on {media.name} ...")
            probs, frame_sec = compute_vad_probs(media)
            silences = extract_vad_silences(probs, frame_sec=frame_sec)
            words, n_adj = refine_words_with_vad(words, silences)
            print(f"VAD refined {n_adj} word boundaries")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(words, f)
        info_duration = words[-1]["end"] if words else 0.0
    else:
        from faster_whisper import WhisperModel

        print(f"Loading model from {args.model_dir} ...")
        model = WhisperModel(
            args.model_dir, device=args.device, compute_type=args.compute_type
        )

        print(f"Transcribing {media.name} ...")
        segments, info = model.transcribe(
            str(media),
            language=args.language,
            beam_size=args.beam_size,
            temperature=0.0,
            condition_on_previous_text=False,
            initial_prompt=args.initial_prompt or None,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
        )

        words = []
        n_segments = 0
        speech_seconds = 0.0
        for seg in segments:
            n_segments += 1
            speech_seconds += seg.end - seg.start
            for w in seg.words or []:
                words.append({"word": w.word, "start": w.start, "end": w.end})
            print(
                f"\r  seg {n_segments} [{seg.end:.0f}s/{info.duration:.0f}s]",
                end="",
                flush=True,
            )
        print()
        info_duration = info.duration

        if not args.no_vad_refine:
            print("Refining word boundaries with Silero VAD ...")
            probs, frame_sec = compute_vad_probs(media)
            silences = extract_vad_silences(probs, frame_sec=frame_sec)
            words, n_adj = refine_words_with_vad(words, silences)
            print(f"VAD refined {n_adj} word boundaries")

    json_path = stem.with_suffix(".words.json")
    if not args.reuse_words:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(words, f)

    cues = build_cues(words)
    srt_path = stem.with_suffix(".raw.srt")
    txt_path = stem.with_suffix(".raw.txt")
    write_srt(cues, srt_path)
    write_txt(cues, txt_path)

    lengths = [len(c["text"]) for c in cues]
    print(f"Duration: {info_duration:.1f}s")
    print(
        f"Cues: {len(cues)} | Words: {len(words)} | "
        f"chars min/median/max: {min(lengths)}/{sorted(lengths)[len(lengths)//2]}/{max(lengths)} | "
        f"over {HARD_CHARS}: {sum(1 for L in lengths if L > HARD_CHARS)}"
    )
    print(f"Wrote {srt_path}")
    print(f"Wrote {txt_path}")
    print(f"Wrote {json_path}")


if __name__ == "__main__":
    main()
