"""MCP server 重启后任务状态的推导回归（C1-C4 / B1-B4）。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from rea_video import api


FINAL_JSON = json.dumps({
    "out": "/tmp/fake-out", "verdict": "live_action", "shots": 24,
    "confidence": 0.9, "vlm": False, "report": "/tmp/fake-out/report.html",
})


@pytest.fixture
def jobs_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "jobs_dir", lambda: tmp_path / ".mcp_jobs")
    return tmp_path


def make_job(jobs_tmp, job_id="job1", *, with_json=False, with_artifacts=False,
             pid=None, status="running"):
    d = jobs_tmp / ".mcp_jobs"
    d.mkdir(parents=True, exist_ok=True)
    out = jobs_tmp / "out"
    out.mkdir(exist_ok=True)
    log = d / f"{job_id}.log"
    log.write_text(("working...\n" + FINAL_JSON + "\n") if with_json else "working...\n", encoding="utf-8")
    if with_artifacts:
        for name in ("breakdown.json", "report.html", "report.md"):
            (out / name).write_text("{}" if name.endswith(".json") else "x", encoding="utf-8")
    job = {
        "id": job_id, "status": status, "op": "start_breakdown", "video": "/tmp/v.mp4",
        "out": str(out), "args": [], "pid": pid, "log": str(log), "started": 1000.0,
        "finished": None, "exit_code": None, "summary": None,
    }
    api.write_job(job)
    return job


def alive_pid():
    return os.getpid()


def dead_pid():
    # 一个几乎不可能存在的 PID
    return 999999


def test_c1_restart_after_complete_json_and_dead_pid(jobs_tmp):
    make_job(jobs_tmp, with_json=True, pid=dead_pid())
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["exit_code"] == 0
    assert res["summary"]["shots"] == 24
    assert api.read_job("job1")["status"] == "completed"  # 回写落盘


def test_c2_restart_while_running_no_json_alive_pid(jobs_tmp):
    make_job(jobs_tmp, with_json=False, pid=alive_pid())
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "running"
    assert api.read_job("job1")["status"] == "running"  # 不该被误写


def test_c3_pid_alive_but_log_has_final_json(jobs_tmp):
    """核心缺陷：MCP server 重启后 PID 仍活着，但任务其实已完成。"""
    make_job(jobs_tmp, with_json=True, pid=alive_pid())
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["exit_code"] == 0


def test_b1_artifacts_only_without_json(jobs_tmp):
    """日志被截断，但产物齐全，仍判完成。"""
    make_job(jobs_tmp, with_json=False, with_artifacts=True, pid=alive_pid())
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["exit_code"] == 0
    assert res["summary"] is None


def test_c4_list_jobs_matches_get_job(jobs_tmp):
    make_job(jobs_tmp, "done", with_json=True, pid=dead_pid())
    make_job(jobs_tmp, "running", with_json=False, pid=alive_pid())
    make_job(jobs_tmp, "failed", with_json=False, pid=dead_pid())
    g = {j: api.op_get_job({"job_id": j})["status"] for j in ("done", "running", "failed")}
    jobs = api.op_list_jobs({})["jobs"]
    assert {j["job_id"]: j["status"] for j in jobs} == g


def test_b2_idempotent_get_job(jobs_tmp):
    make_job(jobs_tmp, with_json=True, pid=alive_pid())
    one = api.op_get_job({"job_id": "job1"})
    two = api.op_get_job({"job_id": "job1"})
    assert one["status"] == two["status"] == "completed"
    f1 = jobs_tmp / ".mcp_jobs" / "job1.json"
    before = f1.stat().st_mtime_ns
    api.op_get_job({"job_id": "job1"})
    assert f1.stat().st_mtime_ns == before  # 终态后不再回写，幂等且不产生副作用


def test_b4_failed_job_has_error(jobs_tmp):
    make_job(jobs_tmp, with_json=False, pid=dead_pid())
    log = jobs_tmp / ".mcp_jobs" / "job1.log"
    log.write_text("Traceback: bad file\n", encoding="utf-8")
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "failed"
    assert "bad file" in res["error"]


def test_b1_watcher_gone_job_finishes_after_restart(jobs_tmp):
    """MCP server 被杀 → watcher 消失；子进程随后写完产物。查询侧必须判 completed。"""
    make_job(jobs_tmp, with_json=False, pid=alive_pid())
    # 子进程在重启后继续写日志和产物
    log = jobs_tmp / ".mcp_jobs" / "job1.log"
    log.write_text(f"working...\n{FINAL_JSON}\n", encoding="utf-8")
    out = jobs_tmp / "out"
    for name in ("breakdown.json", "report.html", "report.md"):
        (out / name).write_text("{}" if name.endswith(".json") else "x", encoding="utf-8")
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["exit_code"] == 0
    assert res["summary"]["shots"] == 24
    assert res["artifacts"]["breakdown.json"]


def test_b2_watcher_dead_pid_and_log_has_summary(jobs_tmp):
    """重启前任务已结束但回写没落盘；PID 已死，日志有最终 JSON。"""
    make_job(jobs_tmp, with_json=True, pid=dead_pid(), status="running")
    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["finished"] is not None
    assert api.read_job("job1")["exit_code"] == 0


def test_b3_legacy_completed_job_reports_exit_code_zero(jobs_tmp):
    """旧版本把死 PID 的任务写成 completed，却留下占位 exit_code=-1。

    那个值读起来像失败；completed 的任务必须报 0。
    """
    make_job(jobs_tmp, with_json=True, pid=dead_pid(), status="completed")
    # 模拟旧版本留下的痕迹
    job = api.read_job("job1")
    job["exit_code"] = -1
    api.write_job(job)

    res = api.op_get_job({"job_id": "job1"})
    assert res["status"] == "completed"
    assert res["exit_code"] == 0, "completed 的任务不该带失败语义的退出码"
    assert api.read_job("job1")["exit_code"] == 0, "修正要落盘"
