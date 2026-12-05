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

import argparse
import json
import math
from pathlib import Path

from faster_whisper import WhisperModel

TARGET_CHARS = 70
HARD_CHARS = 105
SILENCE_SPLIT_SECONDS = 0.8
MAX_CUE_SECONDS = 8.0
PAUSE_THRESHOLDS = (0.6, 0.4, 0.25)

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
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms == 1000:
        s += 1
        ms = 0
    sep = "," if comma else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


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
    args = ap.parse_args()

    media = Path(args.media).resolve()
    stem = Path(args.out_prefix) if args.out_prefix else media.with_suffix("")

    if args.reuse_words:
        json_path = stem.with_suffix(".words.json")
        print(f"Reusing words from {json_path} ...")
        with open(json_path, encoding="utf-8") as f:
            words = json.load(f)
        info_duration = words[-1]["end"] if words else 0.0
    else:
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
