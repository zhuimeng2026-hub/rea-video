"""Step cache: keep the output of the three expensive steps so a rerun can skip them.

The steps are stems (UVR separation), asr (speech recognition + speaker turns) and ocr (the whole-video OCR
pass). Each one writes a small JSON entry under `<out>/.cache/steps/` keyed by the video fingerprint, the
step's own parameters and a step version (`*_VERSION`, bumped whenever the algorithm changes), plus whatever
the step itself produces (the stems' wav files, the OCR pages).

Rules that keep this a pure optimisation:

* Nothing here may make a run fail. Every read and every write is guarded: a cache that cannot be read or
  written is one warning line and the step runs in full.
* Writes are atomic (`tmp` then `os.replace`), so a killed process leaves the old entry or a `*.part`, never a
  half-written JSON. Parts are swept at the start of a run.
* A hit is only a hit when the files the step produced are still there (the user may delete vocals.wav).
* The directory lives inside the output directory: delete the output directory and the cache goes with it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .util import LOG, _json_default

CACHE_DIR = ".cache"
STEPS_DIR = "steps"
SCHEMA = 1
READ_ME = "rea-video 的中间结果缓存，可以安全删除（下次拆解会重建，只是慢一些）。\n"

# Bump whenever the step's algorithm (or its model) changes: an old entry then misses instead of being
# served to code that reads it differently. Also written into docs/decompose.md.
# stems.stemcache.STEM_VERSION is the stems step's; these two are here because their code lives in modules that
# are not cache-aware.
ASR_VERSION = 1
OCR_VERSION = 1

CHUNK_NAME = "ocr.chunk_{page:04d}.json"
VIDEO_CHUNK_S = 30.0  # one OCR page covers this much video; a cancelled run keeps the pages it finished


class Cache:
    """One breakdown's cache directory, or a disabled one (`enabled=False`) that answers every question with
    'not cached' and writes nothing."""

    def __init__(self, root: str | Path, enabled: bool = True) -> None:
        self.root = Path(root)
        self.enabled = bool(enabled)

    # ------------------------------------------------------------------ paths

    @property
    def steps(self) -> Path:
        return self.root / STEPS_DIR

    def step_path(self, step: str) -> Path:
        return self.steps / f"{step}.json"

    def page_path(self, page: int) -> Path:
        return self.steps / CHUNK_NAME.format(page=page)

    # ------------------------------------------------------------------ json io

    def _read(self, path: Path) -> dict | None:
        if not self.enabled:
            return None
        try:
            if not path.is_file():
                return None
            got = json.loads(path.read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else None
        except (OSError, ValueError) as exc:  # a broken or unreadable entry is a miss, not a failure
            LOG.warning("cache: cannot read %s (%s); treating it as a miss", path, str(exc)[:120])
            return None

    def _write(self, path: Path, data: dict) -> bool:
        if not self.enabled:
            return False
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000) % 100000}.part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, default=_json_default), encoding="utf-8")
            tmp.replace(path)  # atomic: a reader sees the old entry or the complete new one
            return True
        except OSError as exc:  # disk full, read-only directory: the run goes on without the cache
            LOG.warning("cache: cannot write %s (%s); this run is not cached", path, str(exc)[:120])
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # ------------------------------------------------------------------ whole steps

    def read_step(self, step: str, key: str) -> tuple[dict, str]:
        """-> (entry, why). entry is {} on a miss; why says what decided it, for the log line. A miss still
        returns the stale entry, so the caller can name the parameter that changed."""
        if not self.enabled:
            return {}, "cache off"
        entry = self._read(self.step_path(step))
        if not entry:
            return {}, "no entry"
        if entry.get("key") != key:
            return {}, "key changed"
        return entry, "hit"

    def stale_params(self, step: str) -> dict:
        """The parameters of whatever entry is on disk for this step ({} when there is none)."""
        return (self._read(self.step_path(step)) or {}).get("params") or {}

    def write_step(self, step: str, key: str, params: dict, data: dict, cost_s: float | None = None) -> None:
        if not self.enabled:
            return
        self._write(self.step_path(step), {
            "schema": SCHEMA, "step": step, "key": key, "params": params,
            "version": data.get("version"), "cost_s": round(cost_s, 1) if cost_s is not None else None,
            "made": time.strftime("%Y-%m-%dT%H:%M"), "data": data,
        })

    # ------------------------------------------------------------------ ocr pages

    def read_page(self, page: int, key: str) -> dict | None:
        got = self._read(self.page_path(page))
        if not got or got.get("key") != key:
            return None
        return got if isinstance(got.get("items"), list) else None

    def write_page(self, page: int, key: str, items: list[dict], step: float, start: float, end: float) -> None:
        self._write(self.page_path(page), {"schema": SCHEMA, "key": key, "page": page, "start": round(start, 3),
                                           "end": round(end, 3), "step_s": round(step, 4), "items": items})

    def pages(self, key: str) -> dict[int, dict]:
        """Every page entry written for this key, by page number (picked up after a cancelled run)."""
        if not self.enabled or not self.steps.is_dir():
            return {}
        got: dict[int, dict] = {}
        for p in sorted(self.steps.glob("ocr.chunk_*.json")):
            entry = self.read_page(_page_of(p.name), key)
            if entry is not None:
                got[int(entry.get("page", _page_of(p.name)))] = entry
        return got

    # ------------------------------------------------------------------ state

    def update_state(self, **fields) -> None:
        """Merge into state.json (what api._job_progress reads). `detail` is merged one level deep."""
        if not self.enabled:
            return
        state = self._read(self.root / "state.json") or {"schema": SCHEMA, "steps": {}}
        detail = dict(state.get("detail") or {})
        for k, v in (fields.pop("detail", None) or {}).items():
            detail[k] = v
        state.update(fields)
        state["detail"] = detail
        state["updated"] = time.time()
        state.setdefault("schema", SCHEMA)
        self._write(self.root / "state.json", state)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Prepare the directory: READ_ME, then sweep the `*.part` left by a killed run."""
        if not self.enabled:
            return
        try:
            self.steps.mkdir(parents=True, exist_ok=True)
            readme = self.root / "README.txt"
            if not readme.is_file():
                readme.write_text(READ_ME, encoding="utf-8")
        except OSError as exc:
            LOG.warning("cache: cannot prepare %s (%s); running without the cache", self.root, str(exc)[:120])
            self.enabled = False
            return
        self.sweep_parts()

    def sweep_parts(self) -> None:
        for pattern in ("*.part", f"{STEPS_DIR}/*.part"):
            try:
                for p in self.root.glob(pattern):
                    p.unlink(missing_ok=True)
            except OSError:
                continue

    def clear(self) -> int:
        """Delete the cache directory; returns the bytes freed."""
        size = dir_size(self.root)
        shutil.rmtree(self.root, ignore_errors=True)
        return size

    def info(self) -> dict:
        return cache_info(self.root)


def _page_of(name: str) -> int:
    try:
        return int(name.rsplit("_", 1)[1].split(".")[0])
    except (IndexError, ValueError):
        return -1


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def of(out_dir: str | Path, enabled: bool = True) -> Cache:
    return Cache(Path(out_dir) / CACHE_DIR, enabled=enabled)


# ---------------------------------------------------------------------------- fingerprints

def _sha256_head(path: Path, limit: int = 64 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        h.update(f.read(limit))
    return h.hexdigest()


def _stable(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def video_fp(video: str | Path, out_dir: str | Path, info: Any = None, enabled: bool = True) -> dict:
    """`{size, sha256_head, duration, width, height, fps}` for the video, remembered in .cache/video.json.

    The head hash costs one read of up to 64 MB; `size` and `mtime_ns` together say whether it has to be
    read again (a file edited in place within the same nanosecond is the one case that slips through)."""
    video, cache = Path(video), of(out_dir, enabled=enabled)
    st = video.stat()
    fp = cache._read(cache.root / "video.json") or {}  # _read is a no-op when the cache is off
    head = fp.get("sha256_head") if fp.get("size") == st.st_size and fp.get("mtime_ns") == st.st_mtime_ns else None
    reused = head is not None
    if not head:
        head = _sha256_head(video)
    got: dict[str, Any] = {"size": st.st_size, "sha256_head": head}
    if info is not None:
        got.update(duration=round(float(info.duration or 0.0), 3), width=int(info.width or 0), height=int(info.height or 0),
                   fps=round(float(info.fps or 0.0), 3))
    else:
        for k in ("duration", "width", "height", "fps"):  # keep what an earlier run measured
            if k in fp:
                got[k] = fp[k]
    if cache.enabled:
        cache._write(cache.root / "video.json", {**got, "mtime_ns": st.st_mtime_ns})
    got["id"] = _stable({k: got[k] for k in ("size", "sha256_head", "duration", "width", "height", "fps") if k in got})
    LOG.info("cache: video fp=%s (%s)", got["id"], "reused" if reused else "hashed")
    return got


def step_key(step: str, fp: dict, params: dict) -> str:
    """The key of one step: video fingerprint + the step's own parameters. The path is not in it (the same
    file copied elsewhere is the same video), and neither is the report language or the VLM settings."""
    return _stable({"step": step, "video": fp.get("id") or fp.get("sha256_head"), **params})


def diff(old: dict | None, new: dict) -> str:
    """`a->b` for every parameter that changed between an entry and this run (for the log line); empty when the
    parameters are the same, i.e. the video itself is what changed."""
    old = old or {}
    changed = [f"{k} {old[k]}->{new[k]}" for k in new if k in old and old[k] != new[k]]
    return ", ".join(changed) or "the video changed"


def hit(step: str, entry: dict, key: str, params: dict) -> bool:
    return bool(entry.get("key") == key and isinstance(entry.get("data"), dict))


# ---------------------------------------------------------------------------- state helpers

def read_state(out_dir: str | Path) -> dict:
    try:
        p = Path(out_dir) / CACHE_DIR / "state.json"
        if p.is_file():
            got = json.loads(p.read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}
    return {}


def cache_info(out_dir: str | Path) -> dict:
    """What the .cache of one breakdown directory holds: per step, whether it is cached and when it was made."""
    root = Path(out_dir) / CACHE_DIR
    got: dict[str, Any] = {"dir": str(root), "exists": root.is_dir(), "bytes": dir_size(root), "steps": {}}
    if not got["exists"]:
        return got
    c = Cache(root)
    video = c._read(root / "video.json") or {}
    got["video"] = {k: video.get(k) for k in ("size", "sha256_head", "duration", "width", "height", "fps") if k in video}
    for step in ("stems", "asr", "ocr"):
        entry = c._read(c.step_path(step)) or {}
        pages = sorted(c.steps.glob("ocr.chunk_*.json")) if step == "ocr" else []
        got["steps"][step] = {"state": "cached" if entry else "empty",
                              **({"key": entry.get("key"), "made": entry.get("made"), "params": entry.get("params"),
                                  "cost_s": entry.get("cost_s"), "bytes": c.step_path(step).stat().st_size} if entry else {}),
                              **({"pages": len(pages)} if step == "ocr" else {})}
    state = read_state(out_dir)
    if state:
        got["state"] = {k: state.get(k) for k in ("phase", "progress", "steps") if k in state}
    return got
