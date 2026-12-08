"""Phrase-aware clip boundaries, duration ranges and overlap suppression."""
import json

import pytest

import clip_boundaries as cb
import score_clips


def words_from(script, t=0.0, step=0.4, length=0.3):
    """[(text, gap_after)] -> timed words; each word 0.3 s, 0.1 s apart."""
    words = []
    for text, gap in script:
        for token in text.split():
            words.append({"word": token, "start": round(t, 3), "end": round(t + length, 3)})
            t += step
        t += gap
    return words


def cfg(**kw):
    kw.setdefault("duration_range", (1.0, 60.0))
    kw.setdefault("use_type_ranges", False)
    return cb.load_config(kw)


SCRIPT = [("Intro words here.", 0.8),
          ("The key idea is simple and it works.", 0.6),
          ("We tested it on many teams.", 0.7),
          ("Everyone saw results.", 0.9)]


def test_start_mid_sentence_moves_back_to_sentence_start():
    words = words_from(SCRIPT)
    sentence_start = words[3]["start"]          # "The"
    mid = words[6]["start"]                     # "simple"
    kept, _ = cb.refine_candidates([{"start": mid, "end": words[-1]["end"], "overall": 8.5}],
                                   words, cfg())
    assert len(kept) == 1
    clip = kept[0]
    assert clip["start"] == pytest.approx(sentence_start - 0.2, abs=0.01)
    assert any("inicio movido" in note and "atrás" in note for note in clip["adjustments"])


def test_end_cut_mid_sentence_moves_to_sentence_close_with_tail_pad():
    words = words_from(SCRIPT)
    cut = words[12]["end"]                      # "tested" inside sentence 3
    sentence_end = words[16]["end"]             # "teams."
    kept, _ = cb.refine_candidates([{"start": words[3]["start"], "end": cut, "overall": 8.5}],
                                   words, cfg())
    clip = kept[0]
    assert clip["end"] == pytest.approx(sentence_end + 0.4, abs=0.01)
    assert any("final movido" in note for note in clip["adjustments"])
    assert clip["text"].endswith("teams.")


def test_lowercase_after_period_is_not_a_sentence_boundary():
    words = words_from([("We went to the.", 0.1), ("store and bought bread.", 1.0)])
    index = cb.WordIndex(words, cfg())
    assert index.end_kind(3) is None            # "the." then lowercase "store"
    assert index.start_kind(4) is None


def test_continuation_opener_is_a_weak_start():
    words = words_from([("It failed twice.", 0.2), ("But we fixed it fast.", 1.0)])
    index = cb.WordIndex(words, cfg())
    assert index.start_kind(3) is None          # "But" 0.2 s after a period
    long_pause = words_from([("It failed twice.", 1.5), ("But we fixed it fast.", 1.0)])
    assert cb.WordIndex(long_pause, cfg()).start_kind(3) == "sentence"


def test_no_clear_pauses_leaves_endpoints_and_says_why():
    words = [{"word": f"w{i}", "start": i * 0.4, "end": i * 0.4 + 0.35} for i in range(200)]
    kept, _ = cb.refine_candidates([{"start": 20.0, "end": 50.0, "overall": 8.5}], words,
                                   cfg(snap_tolerance=4.0))
    clip = kept[0]
    assert clip["start"] == pytest.approx(20.0, abs=0.06)
    notes = " ".join(clip["adjustments"])
    assert "sin comienzo de frase" in notes and "sin cierre de frase" in notes


def test_tolerance_limits_how_far_an_endpoint_moves():
    words = words_from([("one two three four five six seven eight nine ten eleven "
                         "twelve thirteen fourteen fifteen sixteen.", 1.0)])
    kept, _ = cb.refine_candidates([{"start": 0.0, "end": words[3]["end"], "overall": 9}],
                                   words, cfg(snap_tolerance=1.0))
    assert kept[0]["end"] == pytest.approx(words[3]["end"], abs=0.06)


def test_pads_stay_inside_file_edges():
    words = words_from([("Start right away.", 0.0)], t=0.05)
    kept, _ = cb.refine_candidates([{"start": 0.05, "end": words[-1]["end"], "overall": 9}],
                                   words, cfg(), source_duration=words[-1]["end"] + 0.1)
    clip = kept[0]
    assert clip["start"] >= 0.0
    assert clip["end"] <= words[-1]["end"] + 0.1 + 1e-9
    assert "limitado" in clip["adjustments"][-1]


def test_pad_never_reaches_into_neighbour_word():
    words = words_from([("Alpha beta.", 0.15), ("Gamma delta.", 0.15), ("Eps.", 1.0)])
    kept, _ = cb.refine_candidates([{"start": words[2]["start"], "end": words[3]["end"],
                                     "overall": 9}], words, cfg())
    clip = kept[0]
    assert clip["start"] > words[1]["end"]
    assert clip["end"] < words[4]["start"]


def test_too_short_is_extended_to_next_sentence_close():
    words = words_from(SCRIPT)
    kept, _ = cb.refine_candidates(
        [{"start": words[3]["start"], "end": words[10]["end"], "overall": 9}],
        words, cfg(duration_range=(6.0, 60.0)))
    assert kept[0]["duration"] >= 6.0
    assert any("extendido" in note for note in kept[0]["adjustments"])


def test_too_long_is_trimmed_or_dropped():
    words = words_from(SCRIPT * 6)
    end = words[-1]["end"]
    kept, _ = cb.refine_candidates([{"start": 0.0, "end": end, "overall": 9}], words,
                                   cfg(duration_range=(5.0, 12.0)))
    assert 5.0 <= kept[0]["duration"] <= 12.0
    assert any("recortado" in note for note in kept[0]["adjustments"])
    kept, stats = cb.refine_candidates([{"start": 0.0, "end": end, "overall": 9}], words,
                                       cfg(duration_range=(5.0, 12.0), fix_duration=False))
    assert kept == [] and stats["dropped_duration"] == 1


def test_type_ranges_follow_video_type():
    config = cb.load_config()
    assert config.range_for("gaming") == (15.0, 60.0)
    assert config.range_for("podcast") == (45.0, 180.0)
    assert config.range_for(None) is None
    assert cb.load_config({"duration_range": [20, 90]}).range_for(None) == (20.0, 90.0)
    assert config.range_for("gaming", preferred_len=100) == (15.0, 125.0)


def test_overlaps_keep_the_highest_score():
    words = words_from(SCRIPT * 4)
    a = {"start": 0.0, "end": 20.0, "overall": 8.2}
    b = {"start": 2.0, "end": 21.0, "overall": 9.1}
    c = {"start": 30.0, "end": 45.0, "overall": 8.0}
    kept, stats = cb.refine_candidates([a, b, c], words, cfg(overlap_threshold=0.5))
    assert [k["overall"] for k in kept] == [9.1, 8.0]
    assert stats["dropped_overlap"] == 1
    assert any("casi duplicado" in n for n in kept[0]["adjustments"])


def test_disabled_is_a_passthrough(monkeypatch):
    monkeypatch.setenv(cb.ENV_SWITCH, "off")
    items = [{"start": 1.234, "end": 9.0, "overall": 8.0}]
    kept, stats = cb.refine_candidates(items, words_from(SCRIPT))
    assert kept == items and stats == {"enabled": False}


def test_media_candidates_without_words_are_untouched():
    item = {"start": 3.0, "end": 20.0, "overall": 8.0, "seed_kind": "event"}
    kept, _ = cb.refine_candidates([item], [], cfg())
    assert kept == [item]


def test_config_file_overrides(monkeypatch, tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"snap_tolerance": 2.5, "overlap_threshold": 0.3}))
    monkeypatch.setenv(cb.ENV_CONFIG, str(path))
    config = cb.load_config()
    assert config.snap_tolerance == 2.5 and config.overlap_threshold == 0.3
    assert config.fingerprint() != cb.BoundaryConfig().fingerprint()


def _workdir(tmp_path, words, candidates, video_type="unknown", bounds=(15, 300)):
    (tmp_path / "transcript.json").write_text(json.dumps(
        {"words": words, "duration": words[-1]["end"] + 1}), encoding="utf-8")
    score_clips.save_candidates(tmp_path, candidates, {
        "source_duration": words[-1]["end"] + 1, "video_type": video_type,
        "min_len": bounds[0], "max_len": bounds[1]})
    return tmp_path


def test_select_writes_adjustments_and_keeps_score_scale(tmp_path, monkeypatch):
    monkeypatch.delenv(cb.ENV_SWITCH, raising=False)
    words = words_from(SCRIPT * 20)
    mid = words[6]["start"]
    cand = {"start": mid, "end": mid + 40.0, "overall": 8.6, "raw_score": 8.6,
            "seed_kind": "sentence", "hook": "x"}
    workdir = _workdir(tmp_path, words, [cand])
    segments, _ = score_clips.select(workdir, min_score=8.0)
    assert len(segments) == 1
    assert segments[0]["overall"] == 8.6
    assert segments[0]["adjustments"]
    selection = json.loads((workdir / "selection.json").read_text())
    assert selection["boundaries"]["enabled"] is True
    assert selection["min_score"] == 8.0


def test_select_disabled_matches_previous_behaviour(tmp_path):
    words = words_from(SCRIPT * 20)
    cand = {"start": words[6]["start"], "end": words[6]["start"] + 40.0,
            "overall": 8.6, "seed_kind": "sentence", "hook": "x"}
    workdir = _workdir(tmp_path, words, [cand])
    segments, _ = score_clips.select(workdir, min_score=8.0, boundaries=False)
    assert segments[0]["start"] == cand["start"] and "adjustments" not in segments[0]
    assert "boundaries" not in json.loads((workdir / "selection.json").read_text())


def test_default_min_score_unchanged():
    import inspect
    assert inspect.signature(score_clips.select).parameters["min_score"].default == 8.0


def test_evaluation_set_runs_and_after_is_not_worse():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import eval_clips
    report = eval_clips.evaluate()
    assert len(report) >= 8
    for item in report:
        before = eval_clips.summarize(item["before"])
        after = eval_clips.summarize(item["after"])
        assert after["duplicates"] == 0, item["case"]
        assert after["range_ok"] == after["clips"], item["case"]
        assert after["start_ok"] >= before["start_ok"] * after["clips"] // max(1, before["clips"])
        if item["case"] != "no_pauses":
            assert after["start_ok"] == after["end_ok"] == after["clips"], item["case"]
        assert after["expected"] == before["expected"] or item["after"]["expected_matched"] >= \
            item["before"]["expected_matched"], item["case"]


def test_discovery_lengths_win_over_type_table():
    config = cb.load_config()
    assert config.range_for("gaming", length_bounds=(4, 20)) == (4.0, 20.0)
    assert config.range_for("gaming", length_bounds=(None, None)) == (15.0, 60.0)
