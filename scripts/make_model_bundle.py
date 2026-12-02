"""Pack the model files this project downloads into a bundle you can host yourself.

Every model here is a plain ONNX graph (or a token table) run on the CPU: no compiled kernels, no
per-platform artefacts, no calibration data. The same bytes therefore work on Windows, macOS and
Linux alike — what differs per machine is only the runtime wheel (onnxruntime / sherpa-onnx), which
pip picks. So a bundle is portable, and unpacking it into REA_VIDEO_MODELS skips the download.

What a bundle cannot survive is being altered. Two rules come straight from the code:

* the standalone checkpoints (separation, effects, face, VAD, speaker embeddings) are SHA-256 checked
  on **every** run, even when the file is already there (`stems.ensure_file`);
* the two archives (SenseVoice, pyannote segmentation) are SHA-256 checked as archives, so they
  cannot be repacked — a re-compressed .tar.bz2 fails even when the files inside are identical.

Hence: copy bytes, never re-encode. This script records each file's SHA-256 in MANIFEST.json, and
`--verify` re-checks a directory (or an unpacked download) against it.

Usage:
    python scripts/make_model_bundle.py --out dist/models-bundle        # copy + manifest + INSTALL.md
    python scripts/make_model_bundle.py --out dist/models-bundle --zip  # ... and a .zip next to it
    python scripts/make_model_bundle.py --verify dist/models-bundle     # check after transfer
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rea_video import effects, faces, speech, speakers, stems  # noqa: E402
from rea_video.util import sha256_file  # noqa: E402


def items(include_bn: bool) -> list[dict]:
    """Files the code looks for, with the source they come from and whatever hash the code knows.

    The hash is what the downloader would check: the file's own for a standalone checkpoint, the
    archive's for a file that ships inside one (`None` there — its bytes are recorded but not
    pre-known, because the code never had to know them).
    """
    out = []

    def one(rel: str, url: str, sha: str | None) -> None:
        out.append({"path": rel, "url": url, "expected": sha})

    one(stems.MODEL_NAME, stems.MODEL_URL, stems.MODEL_SHA256)
    one(effects.MODEL_NAME, effects.MODEL_URL, effects.MODEL_SHA256)
    one(faces.MODEL_NAME, faces.MODEL_URL, faces.MODEL_SHA256)
    one(speech.VAD_NAME, f"{speech.BASE_URL}/{speech.VAD_NAME}", speech.VAD_SHA256)
    for name in speech.MODEL_FILES:
        one(f"{speech.MODEL_DIR}/{name}", f"{speech.BASE_URL}/{speech.MODEL_DIR}.tar.bz2", None)
    one(f"{speakers.SEG_DIR}/{speakers.SEG_FILE}", speakers.SEG_URL, None)
    one(speakers.EMB_NAME, speakers.EMB_URL, speakers.EMB_SHA256)
    if include_bn:
        for name in speech.BN_MODEL_FILES:
            one(f"{speech.BN_MODEL_DIR}/{name}", f"{speech.BASE_URL}/{speech.BN_MODEL_DIR}.tar.bz2", None)
    return out


def archive_sha_for(entry: dict) -> str | None:
    """The archive hash the code checks when it downloads `entry` (None for a standalone file)."""
    if entry["path"].startswith(speech.MODEL_DIR + "/"):
        return speech.ARCHIVE_SHA256
    if entry["path"].startswith(speech.BN_MODEL_DIR + "/"):
        return speech.BN_ARCHIVE_SHA256
    if entry["path"].startswith(speakers.SEG_DIR + "/"):
        return speakers.SEG_ARCHIVE_SHA256
    return None


def build(out: Path, src: Path, include_bn: bool, ask_zip: bool) -> int:
    plan = items(include_bn)
    missing = [e["path"] for e in plan if not (src / e["path"]).is_file()]
    if missing:
        print("missing from %s (run the tools once so they download, or drop the files in):" % src)
        for m in missing:
            print("  " + m)
        return 1

    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    files, total = [], 0
    for e in plan:
        rel = Path(e["path"])
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, dst)  # bytes as they are: re-encoding breaks the checks
        got = sha256_file(dst)
        if e["expected"] and got != e["expected"]:
            print("  MISMATCH %s\n    want %s\n    got  %s" % (e["path"], e["expected"], got))
            return 1
        size = dst.stat().st_size
        total += size
        files.append({
            "path": str(rel).replace("\\", "/"),
            "bytes": size,
            "sha256": got,
            "checked_by_code": "every run" if e["expected"] else "as archive",
            "archive_sha256": archive_sha_for(e),
            "source": e["url"],
        })
        print("  %-64s %7.1f MB  %s" % (e["path"], size / 1e6, "ok" if e["expected"] else "copied"))

    manifest = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "note": "Portable model bundle for rea-video. Copy byte for byte: the standalone files are "
                "SHA-256 checked on every run. Unpack into REA_VIDEO_MODELS (default "
                "~/.cache/rea-video/models).",
        "total_bytes": total,
        "files": files,
    }
    (out / "MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "INSTALL.md").write_text(install_doc(manifest), encoding="utf-8")

    print("\nbundle: %s  (%d files, %.0f MB)" % (out, len(files), total / 1e6))
    if ask_zip:
        z = out.with_suffix(".zip")
        print("zipping -> %s (ONNX does not compress much, this mostly saves round trips)" % z)
        with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:  # stored: bytes unchanged, and fast
            for f in sorted(out.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(out))
        print("zip: %s (%.0f MB)" % (z, z.stat().st_size / 1e6))
    return 0


def install_doc(manifest: dict) -> str:
    return f"""# rea-video 模型包

{len(manifest['files'])} 个文件，共 {manifest['total_bytes'] / 1e6:.0f} MB。解压到模型目录即可，
程序发现文件齐全就不联网下载。

## 解压到哪

| 系统 | 目录 |
|---|---|
| Windows | `%USERPROFILE%\\.cache\\rea-video\\models` |
| macOS / Linux | `~/.cache/rea-video/models` |

换过 `REA_VIDEO_MODELS` 的，解压到那个路径。

```powershell
# Windows：把压缩包内容解压到上面那个目录（目录不存在就先建）
Expand-Archive .\\models-bundle.zip -DestinationPath "$env:USERPROFILE\\.cache\\rea-video\\models" -Force
```

```bash
# macOS / Linux
unzip models-bundle.zip -d ~/.cache/rea-video/models
```

## 解压后自查

```bash
python scripts/make_model_bundle.py --verify ~/.cache/rea-video/models
```

## 注意

- **不要重新压缩、转换或改名**。分离 / 音效 / 人脸 / VAD / 音色向量这几个 `.onnx` 每次运行都会校验
  SHA-256；SenseVoice 与 pyannote 的 `.tar.bz2` 是按整包校验的，重打包必然失败。
- 模型本身与机器无关（纯 ONNX、CPU 推理），和系统、CPU 型号都无关；跨平台要换的是
  `onnxruntime` / `sherpa-onnx` 的 pip 轮子，不是这些文件。
- 完整清单与每个文件的 SHA-256 见 `MANIFEST.json`。
"""


def verify(root: Path) -> int:
    manifest_path = root / "MANIFEST.json"
    if not manifest_path.is_file():
        print("no MANIFEST.json in %s" % root)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bad = 0
    for f in manifest["files"]:
        p = root / f["path"]
        if not p.is_file():
            print("  MISSING %s" % f["path"])
            bad += 1
            continue
        got = sha256_file(p)
        if got != f["sha256"]:
            print("  CHANGED %s\n    want %s\n    got  %s" % (f["path"], f["sha256"], got))
            bad += 1
    print("%d/%d files ok" % (len(manifest["files"]) - bad, len(manifest["files"])))
    return 0 if bad == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path("dist/models-bundle"), help="bundle directory to write")
    ap.add_argument("--from", dest="src", type=Path, default=stems.models_dir(), help="where the models already are")
    ap.add_argument("--with-bn", action="store_true", help="also include the Bengali zipformer (~90 MB, only for --asr-lang bn)")
    ap.add_argument("--zip", action="store_true", help="also write <out>.zip (stored, no re-compression)")
    ap.add_argument("--verify", type=Path, metavar="DIR", help="check DIR against its MANIFEST.json instead of building")
    a = ap.parse_args()
    if a.verify:
        return verify(a.verify)
    print("source: %s" % a.src)
    return build(a.out, a.src, a.with_bn, a.zip)


if __name__ == "__main__":
    raise SystemExit(main())
