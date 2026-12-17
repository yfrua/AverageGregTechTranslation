import sys
from pathlib import Path

WHISPER_DIR = Path(__file__).resolve().parents[1] / "whisper"
if str(WHISPER_DIR) not in sys.path:
    sys.path.insert(0, str(WHISPER_DIR))

import transcribe_semantic as ts


def test_extract_vad_silences_basic_and_trailing():
    # 10 frames at 0.1s each: [0.0..1.0], offset=10.0
    probs = [0.9, 0.2, 0.1, 0.8, 0.2, 0.8, 0.9, 0.1, 0.05, 0.2]
    # Run 1: frames 1..3 -> 0.2s (>= 0.15s) -> (10.1, 10.3)
    # Run 2: frame 4 -> 0.1s (< 0.15s) -> ignored
    # Run 3: frames 7..10 -> 0.3s trailing EOF -> (10.7, 11.0)
    silences = ts.extract_vad_silences(
        probs, frame_sec=0.1, offset=10.0, threshold=0.35, min_silence_s=0.15
    )
    assert silences == [(10.1, 10.3), (10.7, 11.0)]


def test_refine_words_glued_bloated_word_and_tail_restore():
    # Mirrors "piece | and | this" around 804.62..805.80
    words = [
        {"word": " piece", "start": 804.40, "end": 804.62},
        {"word": " and", "start": 804.62, "end": 805.44},
        {"word": " this", "start": 805.44, "end": 805.80},
    ]
    silences = [(804.93, 805.64)]
    refined, adj = ts.refine_words_with_vad(words, silences)

    assert adj == 2
    assert words[0]["end"] == 804.62
    assert words[1]["start"] == 804.62

    # piece.end restored to silence start + offset_pad (804.93 - 0.04 = 804.89)
    assert abs(refined[0]["end"] - 804.89) < 0.002
    # and.start snapped to silence end - onset_pad (805.59)
    assert abs(refined[1]["start"] - 805.59) < 0.002
    # Monotonicity preserved across all words
    for k, w in enumerate(refined):
        assert w["start"] < w["end"]
        if k > 0:
            assert w["start"] >= refined[k - 1]["end"]


def test_refine_words_starts_inside_silence():
    # Mirrors "So" / "These" starting inside silence
    words = [
        {"word": " lanterns.", "start": 830.64, "end": 831.24},
        {"word": " These", "start": 831.64, "end": 832.08},
        {"word": " logs", "start": 832.08, "end": 832.46},
    ]
    silences = [(831.36, 831.97)]
    refined, adj = ts.refine_words_with_vad(words, silences)

    assert adj == 2
    assert abs(refined[1]["start"] - 831.92) < 0.002
    assert refined[1]["end"] == 832.08
    # lanterns.end extended into the start of the following silence (831.36 - 0.04)
    assert abs(refined[0]["end"] - 831.32) < 0.002


def test_refine_words_near_prev_same_burst():
    # Mirrors "spins. | I | know" where gap is 0.24s without intervening silence
    words = [
        {"word": " spins.", "start": 840.80, "end": 841.16},
        {"word": " I", "start": 841.40, "end": 841.82},
        {"word": " know", "start": 841.82, "end": 841.98},
    ]
    silences = [(841.51, 841.86)]
    refined, adj = ts.refine_words_with_vad(words, silences)

    assert adj == 2
    assert abs(refined[0]["end"] - 841.47) < 0.002
    assert abs(refined[1]["start"] - 841.81) < 0.002
    assert refined[1]["end"] == 841.82 or refined[1]["end"] > refined[1]["start"]
    assert refined[2]["start"] >= refined[1]["end"]


def test_refine_words_preserves_word_spoken_before_pause():
    # Mirrors "lift, [..800.66] | the [800.92..801.34] | elevator [801.34..801.76]"
    # with silence [801.12..801.38] after "the"
    words = [
        {"word": " lift,", "start": 799.36, "end": 800.66},
        {"word": " the", "start": 800.92, "end": 801.34},
        {"word": " elevator,", "start": 801.34, "end": 801.76},
    ]
    silences = [(801.12, 801.38)]
    refined, adj = ts.refine_words_with_vad(words, silences)

    assert adj == 1
    assert refined[1]["start"] == 800.92
    assert abs(refined[1]["end"] - 801.08) < 0.002
    assert refined[2]["start"] == 801.34


def test_refine_words_monotonicity_multiple_words_in_silence():
    words = [
        {"word": " oh", "start": 1.00, "end": 1.15},
        {"word": " yeah", "start": 1.15, "end": 1.30},
        {"word": " okay", "start": 1.30, "end": 1.90},
    ]
    silences = [(0.95, 1.50)]
    refined, adj = ts.refine_words_with_vad(words, silences)

    assert adj >= 1
    for k, w in enumerate(refined):
        assert w["start"] < w["end"]
        if k > 0:
            assert w["start"] >= refined[k - 1]["end"]


def test_refine_cues_glued_chain_and_after_cutoff():
    cues = [
        {"start": 797.74, "end": 801.76, "text": "Unfortunately, the uh... the lift, the elevator"},
        {"start": 801.92, "end": 804.62, "text": "is not really functional, it's just a decorational piece"},
        {"start": 804.62, "end": 808.02, "text": "And this is why we need to add Create to GTNH"},
        {"start": 808.02, "end": 811.88, "text": "Not as a progression mod, purely as a decoration mod"},
        {"start": 811.88, "end": 813.32, "text": "I'm gonna die on this hill"},
    ]
    silences = [
        (804.93, 805.64),
        (808.36, 808.93),
        (812.10, 812.48),
    ]

    # Full refinement fixes the glued chain
    full_refined, full_changed = ts.refine_cues_with_vad(cues, silences, after_seconds=0.0)
    assert full_changed == 4
    assert abs(full_refined[1]["end"] - 804.89) < 0.002
    assert abs(full_refined[2]["start"] - 805.59) < 0.002
    assert abs(full_refined[2]["end"] - 808.32) < 0.002
    assert abs(full_refined[3]["start"] - 808.88) < 0.002
    assert abs(full_refined[3]["end"] - 812.06) < 0.002
    assert abs(full_refined[4]["start"] - 812.43) < 0.002
    for k, c in enumerate(full_refined):
        assert c["end"] - c["start"] >= 0.25
        if k > 0:
            assert c["start"] >= full_refined[k - 1]["end"]

    # With after_seconds=808.02, cues before 808.02 (including cue[2].end!) are untouched
    cut_refined, cut_changed = ts.refine_cues_with_vad(cues, silences, after_seconds=808.02)
    assert cut_changed == 2
    assert cut_refined[0] == cues[0]
    assert cut_refined[1] == cues[1]
    assert cut_refined[2] == cues[2]
    assert abs(cut_refined[3]["start"] - 808.88) < 0.002
    assert abs(cut_refined[3]["end"] - 812.06) < 0.002
    assert abs(cut_refined[4]["start"] - 812.43) < 0.002


def test_refine_cues_extends_clipped_end_before_gap():
    cues = [
        {"start": 1013.07, "end": 1013.80, "text": "Lignite balls"},
        {"start": 1015.10, "end": 1017.90, "text": "Several duds later, a mica vein"},
        {"start": 1020.00, "end": 1021.00, "text": "Already inside silence"},
        {"start": 1022.00, "end": 1023.00, "text": "Next cue follows immediately"},
        {"start": 1023.03, "end": 1025.00, "text": "Mid-speech continuation"},
    ]
    silences = [
        (1014.40, 1015.12),
        (1020.80, 1021.50),
        (1025.20, 1025.60),
    ]
    refined, changed = ts.refine_cues_with_vad(cues, silences, after_seconds=0.0)
    assert changed == 2
    assert abs(refined[0]["end"] - 1014.36) < 0.002
    assert refined[2]["end"] == 1021.00
    assert refined[3]["end"] == 1023.00
    assert abs(refined[4]["end"] - 1025.16) < 0.002

    # With after_seconds=1015.0, cue 0 before cutoff is untouched (cue 4 after cutoff extends)
    cut_refined, cut_changed = ts.refine_cues_with_vad(
        cues, silences, after_seconds=1015.0
    )
    assert cut_changed == 1
    assert cut_refined[0]["end"] == 1013.80
    assert abs(cut_refined[4]["end"] - 1025.16) < 0.002


def test_parse_time_arg():
    assert ts.parse_time_arg("836") == 836.0
    assert ts.parse_time_arg("13:56") == 836.0
    assert ts.parse_time_arg("00:13:56.5") == 836.5
    assert ts.parse_time_arg("00:13:56,250") == 836.25
