"""A1–A6: storyboard export must match the studio's locked-storyboard contract."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _sample import SAMPLE  # noqa: E402

from rea_video import api  # noqa: E402
from rea_video.integrations.storyboard import (  # noqa: E402
    REQUIRED_PLANNING_RESULTS, build_locked_storyboard, export_storyboard, locked_storyboard_path,
)


def test_durations_match_shot_by_shot():
    doc = build_locked_storyboard(SAMPLE)
    assert [s["duration"] for s in doc["storyboard"]] == [s["duration"] for s in SAMPLE["shots"]]


def test_locked_contract_fields():
    doc = build_locked_storyboard(SAMPLE)
    assert doc["storyboard"]
    for scene in doc["storyboard"]:
        assert scene["image_prompt"]
        assert isinstance(scene["duration"], (int, float)) and scene["duration"] > 0
    assert set(REQUIRED_PLANNING_RESULTS) <= set(doc["planning_results"])
    for key in REQUIRED_PLANNING_RESULTS:
        assert isinstance(doc["planning_results"][key], dict)
    assert doc["reference_design"]
    assert doc["video_title"].strip()


def test_export_returns_absolute_output_path(tmp_path):
    out = export_storyboard(SAMPLE, tmp_path / "output" / "rea_storyboard_demo")
    assert os.path.isabs(str(out))
    assert str(out).endswith("storyboard.json")
    assert "output" in out.parts
    got = json.loads(out.read_text(encoding="utf-8"))
    assert [s["duration"] for s in got["storyboard"]] == [s["duration"] for s in SAMPLE["shots"]]


def test_storyboard_export_op(tmp_path):
    bdir = tmp_path / "out" / "demo"
    bdir.mkdir(parents=True)
    (bdir / "breakdown.json").write_text(json.dumps(SAMPLE), encoding="utf-8")
    cc = tmp_path / "capsule-cinema"
    cc.mkdir()
    res = api.call("storyboard_export", {"out_dir": str(bdir), "capsule_root": str(cc)})
    assert res["ok"], res
    for key in ("path", "output_path"):
        p = res["data"][key]
        assert os.path.isabs(p) and p.endswith("storyboard.json") and "output" in Path(p).parts
        assert os.path.isfile(p)


def test_exported_scene_survives_capsule_normalization(tmp_path):
    """Feed the exact document into the studio's contract normalizer (best-effort: only when available)."""
    doc = build_locked_storyboard(SAMPLE)
    try:
        sys.path.insert(0, os.environ["CAPSULE_CINEMA_LIB"])
        from contracts.storyboard_contract import normalize_storyboard_document, get_scene_prompt
    except (KeyError, ImportError):
        return  # the studio repo is not checked out in this environment; CI can set CAPSULE_CINEMA_LIB
    normalized = normalize_storyboard_document(doc).model_dump(mode="json")
    scenes = normalized.get("storyboard") or []
    assert len(scenes) == len(doc["storyboard"])
    for scene in scenes:
        assert get_scene_prompt(scene, "image")


from pathlib import Path  # noqa: E402
