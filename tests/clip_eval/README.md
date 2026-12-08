# Clip-boundary evaluation set

Small, reproducible cases for clip selection. No network, no Ollama, no media.

```bash
python tools/eval_clips.py            # full report, before vs after
python tools/eval_clips.py --quiet    # summary lines only
python tools/eval_clips.py --json out.json --config my_boundaries.json
```

Each case runs twice through `score_clips.select_candidates`: **before** (boundary
refinement off, current behaviour) and **after** (`clip_boundaries` on). Per clip it
reports start, end, duration and four checks: starts at a phrase start (`S`), ends
at a phrase close (`E`), duration inside the range for the video type (`R`), and no
near-duplicate (>50 % overlap of the shorter clip) among the selected clips (`D`).
Lowercase means the check failed.

## Adding a case (synthetic or real)

Drop a JSON file in `cases/`. Fields:

| field | meaning |
|---|---|
| `name` | unique id (file name without `.json`) |
| `description` | what the case exercises |
| `source` | `"synthetic"` or `"real"` |
| `video_type` | one of `video_types.VIDEO_TYPES`; picks the duration range |
| `preferred_len` | seconds or `null` |
| `min_score` | threshold for the selection (default 8.0) |
| `words` | **real cases:** the `words` list copied from the project's `transcript.json` (`{"word","start","end"}`) |
| `script`, `repeat`, `word_step`, `word_offset` | **synthetic cases:** `[{"text", "gap_after"}]` expanded into evenly timed words |
| `candidates` | list of `{"start","end","overall"}` (e.g. copied from `candidates.json`), or `"discover"` to run the real `discover_candidates` (`min_len`/`max_len` apply) |
| `expected` | clips a human would cut: `{"label","start","end","tolerance"}`; reported as matched/total. This is the recall measure for problem 3 (a weaker fragment chosen over a better one) |
| `needs_context` | reserved for problem 6: `{"start","end","context_start"}` where the clip only makes sense if it begins at `context_start`. Not scored yet |

For a real case, trim `words` to a few minutes around the moments you care about,
keep `candidates` from that range, and write `expected` by watching the video.
