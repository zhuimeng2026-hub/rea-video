"""E1–E4: runner resume parity with the studio; no duplicate paid submission."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rea_video.integrations.run_remake import task_fingerprint  # noqa: E402


def test_fingerprint_is_sha256_over_engine_and_params_without_output_dir():
    params = {"prompt": "hello", "duration": 5, "generation_type": "text_to_video", "output_dir": "/a"}
    fp = task_fingerprint("kling-3.0", params)
    assert len(fp) == 64
    assert fp == task_fingerprint("kling-3.0", dict(params, output_dir="/b"))
    assert fp != task_fingerprint("veo3", params)
    assert fp != task_fingerprint("kling-3.0", dict(params, prompt="bye"))


def test_fingerprint_matches_capsule_runner_when_available():
    lib = os.environ.get("CAPSULE_CINEMA_LIB")
    if not lib:
        return
    sys.path.insert(0, lib)
    from remake_runner import task_fingerprint as studio_fp  # noqa: E402
    params = {"prompt": "hello", "duration": 5, "generation_type": "text_to_video", "output_dir": "/a"}
    assert task_fingerprint("kling-3.0", params) == studio_fp("kling-3.0", params)


def test_results_key_name_and_task_persist_on_creation(tmp_path):
    """Simulate the studio's engine tool: task_id fires via on_task_id and must land in results.json immediately."""
    import subprocess
    import textwrap

    root = tmp_path / "cc"
    lib, scripts, outdir = root / "lib", root / "scripts", root / "output" / "run1"
    for d in (lib, scripts, outdir):
        d.mkdir(parents=True)
    (lib / "env_loader.py").write_text("def load_video_agent_env(root): pass\n")
    pkg = lib / "custom_tools" / "video_generation"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    log = tmp_path / "calls.log"
    tool = pkg / "video_generation_tool.py"
    tool.write_text(textwrap.dedent(f'''
        import os
        LOG = {str(log)!r}
        MODE = "hard"
        def normalize_video_engine(e): return e
        def _tool_for_engine(e): return _EngineTool()
        class _EngineTool:
            def _run(self, *, prompt, duration, generation_type, output_dir, on_task_id=None, resume_task_id=None, **kw):
                with open(LOG, "a") as f:
                    f.write("resume:" + resume_task_id + "\\n" if resume_task_id else "submit\\n")
                if on_task_id: on_task_id("task-xyz")
                if MODE == "hard": os._exit(99)
                out = os.path.join(output_dir, "out.mp4")
                open(out, "wb").write(b"v")
                return {{"output_path": out}}
        class UniversalVideoGenerationTool:
            def __init__(self): pass
            def _run(self, **p): return {{}}
            normalize_video_engine = staticmethod(normalize_video_engine)
            _tool_for_engine = staticmethod(_tool_for_engine)
    '''))
    job = {"id": "G1", "unit": "G1", "part": 1, "parts": 1, "shot": 1, "shots": [1],
           "executor": "capsule_cinema", "label": "x",
           "params": {"prompt": "cat", "duration": 5, "generation_type": "text_to_video",
                      "engine": "kling-3.0", "output_dir": str(outdir)}, "trim_to": 5.0}
    jobs = outdir / "jobs.json"
    jobs.write_text(json.dumps({"capsule_root": str(root), "run_dir": str(outdir),
                                "engine": "kling-3.0", "jobs": [job]}))
    runner = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "rea_video", "integrations", "run_remake.py")

    subprocess.run([sys.executable, "-B", runner, "--jobs", str(jobs), "--capsule-root", str(root)],
                   capture_output=True)
    results = json.loads((outdir / "results.json").read_text())
    assert set(results["results"]) == {"G1"}  # key: unit id, same as the studio
    assert results["results"]["G1"]["task_id"] == "task-xyz"  # persisted despite the hard crash
    assert results["results"]["G1"]["task_fingerprint"]

    tool.write_text(tool.read_text().replace('MODE = "hard"', 'MODE = "none"'))
    for pycache in root.rglob("__pycache__"):
        import shutil
        shutil.rmtree(pycache)
    r = subprocess.run([sys.executable, "-B", runner, "--jobs", str(jobs), "--capsule-root", str(root)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "resuming the saved task" in r.stdout
    assert "resume:task-xyz" in log.read_text()
    results2 = json.loads((outdir / "results.json").read_text())
    assert results2["results"]["G1"]["video"]
