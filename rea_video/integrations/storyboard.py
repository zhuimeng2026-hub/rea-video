"""Export a locked storyboard that Capsule Cinema's produce_video(storyboard_path=...) will accept.

Capsule Cinema's locked route (lib/video_workflows/general_video/flow.py::_load_locked_storyboard) validates a
specific document: a non-empty ``storyboard[]`` of scenes each with a prompt and a positive ``duration``, a
``planning_results`` object with eight named selections, a non-empty ``reference_design``, and a title. It then
copies that document into its own workspace and skips the Agno planner, so the shots are ours, not an LLM rewrite.

We reuse the per-shot facts already computed by capsule_analysis_data() (durations, shot size, camera, cut points,
on-screen copy, audio) instead of writing a second breakdown reader. The analyzer structure is embedded under
``rea_video`` so downstream consumers still see the capsule recipe, while the top level is the locked contract.

This module imports nothing from Capsule Cinema: the two are independent releases. Their contract is data-only.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from ..classify import LABEL_ZH
from ..i18n import U
from ..readings import shot_description
from ..util import write_json
from .capsule_cinema import CAMERA_ZH, capsule_analysis_data

STORYBOARD_FILENAME = "storyboard.json"

# The eight keys flow.py::_load_locked_storyboard requires, verbatim (REQUIRED_PLANNING_RESULTS).
REQUIRED_PLANNING_RESULTS = (
    "plan_result",
    "story_result",
    "voice_result",
    "music_result",
    "sound_effects_result",
    "engine_result",
    "reference_result",
    "art_style_result",
)

# Shot-size / angle words we can carry over from rea-video's framing aspect into a generation prompt.
_SIZE_ZH = {"ecu": "大特写", "cu": "特写", "mcu": "近景", "ms": "中景", "fs": "全景", "ls": "远景"}
_SIZE_EN = {"ecu": "extreme close-up", "cu": "close-up", "mcu": "medium close-up", "ms": "medium shot",
            "fs": "full shot", "ls": "wide shot"}


def _aspect(b: dict) -> str:
    ar = (b.get("source") or {}).get("aspect_ratio", "unknown")
    return ar if ar in ("9:16", "16:9", "1:1") else "9:16"


def _on_screen_copy(sh: dict) -> list[str]:
    """Subtitles / titles measured by OCR or seen by the VLM on this shot."""
    texts: list[str] = []
    for tr in (sh.get("text") or {}).get("tracks", []):
        if tr.get("kind") in ("subtitle", "title"):
            texts += tr.get("texts") or []
    vlm = sh.get("vlm") or {}
    texts += vlm.get("overlay_text") or []
    seen: set[str] = set()
    out = []
    for t in texts:
        t = str(t).strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:8]


def _audio_hint(sh: dict, b: dict) -> str:
    """What the shot's audio track carries, from breakdown evidence rather than a guess."""
    words = []
    copy = _on_screen_copy(sh)
    if copy:
        words.append("画面字幕/on-screen copy: " + " / ".join(copy[:3]))
    whole = b.get("whole_video_vlm") or {}
    narr = whole.get("narration") or {}
    if narr.get("type"):
        words.append("旁白/narration: " + str(narr["type"]))
    a = b.get("audio") or {}
    if a.get("speech_likely") and not narr.get("type"):
        words.append("有人声/speech present")
    if (whole.get("music") or {}).get("style"):
        words.append("背景音乐/music: " + str(whole["music"]["style"]))
    return "；".join(words)


def _framing_hint(sh: dict, lang: str) -> str:
    asp = ((sh.get("aspects") or {}).get("framing") or {}).get("result") or {}
    bits = []
    size = _SIZE_ZH if lang == "zh" else _SIZE_EN
    if asp.get("shot_size") in size:
        bits.append(size[asp["shot_size"]])
    if asp.get("camera_angle"):
        bits.append(str(asp["camera_angle"]))
    f = sh.get("features") or {}
    cam = CAMERA_ZH.get(f.get("camera", "unknown"), "")
    if cam and cam != "未知":
        bits.append(cam)
    return "、".join(bits)


def _scene_prompt(sh: dict, lang: str, keep_source_text: bool) -> str:
    """An image prompt for one shot, grounded in the measured facts (never an LLM rewrite)."""
    f = sh.get("features") or {}
    base = sh.get("base") or {}
    label = base.get("label") or "unknown"
    desc = shot_description(sh) if keep_source_text else ""
    framing = _framing_hint(sh, lang)
    still = label == "still_motion"
    zh = [f"镜头 {sh['index']}，时长 {sh['duration']:.1f}s",
          f"制作方式：{LABEL_ZH.get(label, base.get('label_zh') or label)}"]
    en = [f"shot {sh['index']}, {sh['duration']:.1f}s", f"production: {label}"]
    if framing:
        zh.append(f"景别与机位：{framing}")
        en.append(f"framing and camera: {framing}")
    zh.append(f"画面：{desc}" if desc else "按原片的景别和机位重新设计画面")
    en.append(f"picture: {desc}" if desc else "redesign the frame at the measured size and camera angle")
    if still:
        zh.append(f"静态图：缩放 {f.get('zoom_per_s', 0) * 100:+.1f}%/s，平移 {f.get('pan_px_per_s', 0):.0f}px/s")
        en.append(f"still image: zoom {f.get('zoom_per_s', 0) * 100:+.1f}%/s, pan {f.get('pan_px_per_s', 0):.0f}px/s")
    return ("；".join(zh) if lang == "zh" else "; ".join(en))


def build_locked_storyboard(b: dict, lang: str = "zh", keep_source_text: bool = False) -> dict:
    """Build the locked-storyboard document from a breakdown (reuses the capsule analysis facts)."""
    analysis = capsule_analysis_data(b, keep_source_text=keep_source_text)
    summary = b.get("summary") or {}
    source = b.get("source") or {}
    title = str(source.get("filename") or summary.get("verdict") or "rea-video storyboard").strip()
    title = re.sub(r"\.(mp4|mov|webm|avi|mkv)$", "", title, flags=re.I) or "rea-video storyboard"

    scenes = []
    for sh in b.get("shots") or []:
        prompt = _scene_prompt(sh, lang, keep_source_text)
        scenes.append({
            "index": sh["index"],
            "scene_id": sh["index"],
            "duration": float(sh["duration"]),
            "start": float(sh["start"]),
            "end": float(sh["end"]),
            "description": prompt,
            "chapter_id": "chapter_01",
            "style_anchor": "main_style",
            "image_prompt": prompt,
            "video_prompt": "",
            "video_generation_type": "image_to_video",
            "continuity_notes": _audio_hint(sh, b),
            "shot_size": ((sh.get("aspects") or {}).get("framing") or {}).get("result", {}).get("shot_size") or "",
            "camera": (sh.get("features") or {}).get("camera", "unknown"),
            "label": (sh.get("base") or {}).get("label", "unknown"),
            "cut_in": sh["index"] == 1,
            "cut_out": sh["index"] == len(b.get("shots") or []),
            "on_screen_copy": _on_screen_copy(sh),
        })

    style = analysis.get("capsule_recipe", {}).get("visual_rules") or []
    reference_design = {
        "style_reference": {
            "style_anchor_id": "main_style",
            "style_name": summary.get("verdict", "")[:80],
            "style_description": ("；" if lang == "zh" else "; ").join(style[:6]),
            "fixed_style_traits": style[:12],
            "allowed_style_variations": [],
        },
        "aspect_ratio": _aspect(b),
        "characters": [],
    }
    whole = b.get("whole_video_vlm") or {}
    a = b.get("audio") or {}
    music = whole.get("music") or {}
    narr = whole.get("narration") or {}
    planning_results = {
        "plan_result": {
            "video_title": title,
            "aspect_ratio": _aspect(b),
            "needs_audio": bool(a.get("speech_likely") or a.get("music_likely") or narr.get("type") or music.get("style")),
            "needs_subtitles": bool(summary.get("overlay_kinds")),
            "needs_bgm": bool(a.get("music_likely") or music.get("style")),
            "video_elements": {
                "needs_audio": bool(a.get("speech_likely") or narr.get("type")),
                "needs_subtitles": bool(summary.get("overlay_kinds")),
                "needs_bgm": bool(a.get("music_likely") or music.get("style")),
            },
            "source_shot_count": summary.get("shots", len(scenes)),
            "source_duration": summary.get("duration"),
        },
        "story_result": {"title": title, "summary": summary.get("verdict", "")[:800],
                         "beats": [{"index": s["index"], "start": s["start"], "end": s["end"], "description": s["description"]} for s in scenes]},
        "voice_result": {"narration_type": narr.get("type", ""), "voice": narr.get("voice", ""),
                         "speech_likely": bool(a.get("speech_likely"))},
        "music_result": {"style": music.get("style", ""), "tempo_bpm": (a.get("music") or {}).get("tempo_bpm"),
                         "music_likely": bool(a.get("music_likely"))},
        "sound_effects_result": {"beat_synced_edit": bool(a.get("beat_synced_edit")),
                                 "sfx": (b.get("audio_plan") or {}).get("sfx_merged") or []},
        "engine_result": {"engine": (b.get("production_plan") or {}).get("model") or "",
                          "source": "rea-video"},
        "reference_result": reference_design,
        "art_style_result": {"visual_style": {"style": "; ".join(style[:6]), "aspect_ratio": _aspect(b)}},
    }

    return {
        "video_title": title,
        "storyboard": scenes,
        "planning_results": planning_results,
        "reference_design": reference_design,
        "consistency_contract": {
            "long_chain_ready": True,
            "style_anchor_id": "main_style",
            "fixed_style_traits": reference_design["style_reference"]["fixed_style_traits"],
            "characters": [],
            "continuity_groups": [],
            "chapters": ["chapter_01"],
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
        # The capsule analyzer contract we reused, retained so downstream consumers see the same recipe.
        "rea_video": {
            "schema": "rea_video.locked_storyboard.v1",
            "analysis": analysis,
            "storyboard_sha256": hashlib.sha256(
                json.dumps(scenes, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest(),
        },
    }


def locked_storyboard_path(out_dir: str | Path, filename: str = STORYBOARD_FILENAME) -> Path:
    """Absolute, resolved path of the storyboard file the studio reader will open.

    The API caller places ``out_dir`` under the studio's ``output/`` (Octop's path guard); the CLI lets a human
    write it anywhere for verification. Either way we return an absolute path with the fixed filename.
    """
    if filename != STORYBOARD_FILENAME:
        raise ValueError(U("分镜文件名必须是 storyboard.json", "storyboard filename must be storyboard.json"))
    return Path(out_dir).expanduser().resolve() / filename


def export_storyboard(b: dict, out_dir: str | Path, lang: str = "zh", keep_source_text: bool = False) -> Path:
    """Write the locked storyboard under <out_dir>/storyboard.json and return its absolute path."""
    out = locked_storyboard_path(out_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, build_locked_storyboard(b, lang, keep_source_text))
    return out
