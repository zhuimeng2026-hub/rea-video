# Using capsule-cinema

`remake-run`, `assemble` and `remake` run capsule-cinema's `scripts/remake_reference.py`, and `capsule-draft` runs this package's `rea_video/integrations/to_capsule.py`. Both run in **capsule-cinema's own Python environment**, so they can import its code and read its `.env`. The interpreter is chosen in this order: `--python` (on `remake-run` and `capsule-draft`) > `$CAPSULE_CINEMA_PYTHON` > `<capsule-root>/.venv/bin/python` > the current interpreter. rea-video's own required dependencies are numpy, OpenCV, Pillow, PyYAML, videomd and onnxruntime.

```bash
CC=~/code/github/capsule-cinema          # capsule-cinema repo

# 1) Decompose (VLM recommended; reuses capsule-cinema's Gemini config; add --lang en for an English report)
rea-video --env-file $CC/.env decompose ref.mp4 -o out/ref --vlm

# 2a) Generate a capsule draft (no changes to capsule-cinema's code; injects the breakdown through tool_factory)
rea-video capsule-draft out/ref/breakdown.json \
    --capsule-root $CC --capsule-name my_ref_remake            # add --write-capsule to save it under capsules/

# 2b) Remake: plan from intent and model → generation jobs → capsule-cinema generates → assemble on the original timeline with a comparison video
rea-video plan out/ref --model seedance-2.5               # reads out/ref/remake/intent.yaml; final prompts go in remake/prompts.json
rea-video remake-plan out/ref/breakdown.json --capsule-root $CC
rea-video remake-run out/ref/remake/jobs.json --dry-run   # inspect the jobs first
rea-video remake-run out/ref/remake/jobs.json             # real calls (billed)
rea-video assemble out/ref/breakdown.json out/ref/remake/results.json
```

- Generated shots: each call of a generation unit is one job. The input type follows the plan (source reference video / one source key frame per shot / first and last frames / text only), and the prompt is the final version in `remake/prompts.json`. No jobs are written if the plan checks report errors.
- Still pan-and-zoom shots and held frames: no model call. `assemble` rebuilds them locally from the measured zoom and pan.
- Code-rendered and screen-recorded shots: the source is kept by default (`keep_original`). To rebuild them, implement the report's text tracks and layout in Remotion.
- To run part of a plan: `remake-run ... --only G2` (a generation unit), or `--only 2,5` / `--only shot_002` (the units containing those shots). If any shot produces no video, the command exits non-zero and the details are in results.json.
- If capsule-cinema isn't at the default path (`~/code/github/capsule-cinema`), set it once with `rea-video prefs capsule_root <path>`, or pass `--capsule-root` every time. `remake-run` must use the same root as `remake-plan`.

## Structured storyboard handoff (storyboard_export)

Orchestrators such as Octop can hand the shot-level facts straight to the studio, without letting an LLM re-plan the storyboard:

```bash
# MCP tool name storyboard_export, payload only { out_dir }; CLI equivalent:
rea-video api storyboard_export --out_dir out/ref --capsule_root $CC
# for manual verification:
rea-video storyboard-export out/ref/breakdown.json -o $CC/output/ref/storyboard.json
```

The returned `path` / `output_path` is absolute, under `$CC/output/rea_storyboard_<name>_<hash>/storyboard.json`,
which satisfies the studio's "read only under its own output/" rule and Octop's `output/` prefix guard. Pass that
path as `produce_video(storyboard_path=...)` and the studio takes the locked-storyboard route: it reads our shots,
skips the Agno planner, and does not let the LLM re-time or re-order them. The document uses the structure the studio's
`flow.py::_load_locked_storyboard()` validates (`storyboard[]` / `planning_results` / `reference_design`); per-shot
facts are reused from `export_capsule_analysis()`, so there is no second JSON contract.

## Paid tasks and resume

`rea-video remake-run` now matches the studio's `lib/src/remake_runner.py` on resume: both use the same
`task_fingerprint()` (sha256 of engine + params, ignoring `output_dir`), and `results.json` records `task_id` and
`task_fingerprint` the moment the task is created (when the engine tool offers an `on_task_id` callback). On a rerun
with a matching fingerprint, the `task_id` is passed back as `resume_task_id`, so **no paid task is submitted twice**.

Both releases keep their own `HANDOFF_SCHEMA` string (`rea_video.remake_handoff.v1`); the two repos are independent
distributions and do not share a Python package. Version bumps follow one order: **the studio accepts the old version
first, rea-video publishes the new one second**. The handoff file carries both `schema` and `schema_compat` (the set of
supported versions) so the consumer can introspect instead of failing with an opaque AssemblyError on version drift.

> If remake-run goes through the studio's `scripts/remake_reference.py run` channel, prefer the studio runner
> (`lib/src/remake_runner.py`) for paid tasks; it has the same capabilities and runs in the studio's own environment.

