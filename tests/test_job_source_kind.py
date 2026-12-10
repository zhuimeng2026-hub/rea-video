"""拆解历史来源区分回归：默认只列用户任务，仓库自测任务靠路径分段回推。"""
from __future__ import annotations

import os

import pytest

from rea_video import api


@pytest.fixture
def jobs_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "jobs_dir", lambda: tmp_path / ".mcp_jobs")
    return tmp_path


def make_job(jobs_tmp, job_id, video, out, *, kind=None):
    d = jobs_tmp / ".mcp_jobs"
    d.mkdir(parents=True, exist_ok=True)
    job = {
        "id": job_id, "status": "completed", "op": "start_breakdown",
        "video": video, "out": str(out), "args": [], "pid": None,
        "log": str(d / f"{job_id}.log"), "started": 1000.0,
        "finished": 1001.0, "exit_code": 0, "summary": None,
    }
    if kind is not None:
        job["kind"] = kind
    api.write_job(job)
    return job


def ids(jobs):
    return {j["job_id"] for j in jobs}


def test_c1_legacy_test_job_by_video_path_is_hidden(jobs_tmp):
    make_job(jobs_tmp, "legacy-test", "/repo/docs/cases/videos/dual_role.mp4", "/repo/out/api_smoke")
    assert api.op_list_jobs({})["jobs"] == []
    jobs = api.op_list_jobs({"include_test": True})["jobs"]
    assert jobs[0]["kind"] == "test"


def test_c2_legacy_user_video_with_chinese_name_is_listed(jobs_tmp):
    make_job(jobs_tmp, "real-user", r"C:\src-video\风靡全球的慢速英语启蒙动画.mp4",
             r"C:\rea-video\out\风靡全球的慢速英语启蒙动画")
    jobs = api.op_list_jobs({})["jobs"]
    assert jobs[0]["job_id"] == "real-user" and jobs[0]["kind"] == "user"


def test_c3_include_test_returns_both_with_correct_kind(jobs_tmp):
    make_job(jobs_tmp, "legacy-test", "/repo/docs/cases/videos/dual_role.mp4", "/repo/out/mcp_smoke")
    make_job(jobs_tmp, "real-user", "/other/english-name.mp4", "/other/out/english-name")
    default = api.op_list_jobs({})["jobs"]
    assert ids(default) == {"real-user"}
    assert all(j["kind"] == "user" for j in default)
    all_jobs = api.op_list_jobs({"include_test": True})["jobs"]
    assert ids(all_jobs) == {"legacy-test", "real-user"}
    assert {j["job_id"]: j["kind"] for j in all_jobs} == {"legacy-test": "test", "real-user": "user"}


def test_c4_new_job_record_has_kind_user(jobs_tmp, monkeypatch):
    """新任务写记录时带 kind=user，即使视频来自测试素材目录也不被误判（采信显式标记）。"""
    calls = {}

    class FakeProc:
        pid = os.getpid()

        def wait(self):
            return 0

    def fake_popen(args, **kwargs):
        calls["args"] = args
        return FakeProc()

    monkeypatch.setattr(api.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(api, "_watch_job", lambda *a, **kw: None)
    video = jobs_tmp / "video.mp4"
    video.write_bytes(b"")
    res = api.op_start_breakdown({"video_path": str(video)})
    job = api.read_job(res["job_id"])
    assert job["kind"] == "user"
    assert api._job_kind(job) == "user"
    assert ids(api.op_list_jobs({})["jobs"]) == {res["job_id"]}


def test_c5_old_checkout_path_still_classified_as_test(jobs_tmp):
    """仓库被挪位置：video 是旧路径 C:\\rea-video\\...，当前 checkout 不在那里。"""
    make_job(jobs_tmp, "old-path", r"C:\rea-video\docs\cases\videos\dual_role.mp4",
             r"C:\rea-video\out\mcp_smoke")
    assert api._job_kind(api.read_job("old-path")) == "test"
    assert api.op_list_jobs({})["jobs"] == []
    assert ids(api.op_list_jobs({"include_test": True})["jobs"]) == {"old-path"}


def test_smoke_out_dir_alone_classifies_as_test(jobs_tmp):
    """存量记录也可能只有 out 路径带 smoke 信号；仓库挪过位置也能认出来。"""
    repo = api.project_root().name
    # 用反斜杠拼出 Windows 旧路径；归一化后与当前 checkout 位置无关。
    def win(parts):
        return chr(92).join(parts)
    make_job(jobs_tmp, "smoke-out", win(["C:", "other", "my-video.mp4"]),
             win(["C:", "old-checkout", repo, "out", "api_smoke"]))
    assert api._job_kind(api.read_job("smoke-out")) == "test"
    assert api.op_list_jobs({})["jobs"] == []


def test_english_named_user_video_outside_repo_is_kept(jobs_tmp):
    """英文名不等于测试素材——仓外真视频必须照常显示。"""
    make_job(jobs_tmp, "english-user", r"C:\Users\me\Downloads\my_clip.mp4",
             r"C:\Users\me\Downloads\out\my_clip")
    assert api._job_kind(api.read_job("english-user")) == "user"
    assert ids(api.op_list_jobs({})["jobs"]) == {"english-user"}


def test_smoke_named_user_out_outside_repo_is_kept(jobs_tmp):
    """out 目录名含 smoke 但不在仓库 out/ 下，是用户任务。"""
    make_job(jobs_tmp, "user-smoke", "/other/smoke-test.mp4", "/other/out/smoke-test")
    assert api._job_kind(api.read_job("user-smoke")) == "user"
    assert ids(api.op_list_jobs({})["jobs"]) == {"user-smoke"}


def test_unknown_kind_falls_back_to_path_inference(jobs_tmp):
    make_job(jobs_tmp, "odd-kind", "/repo/docs/cases/videos/dual_role.mp4", "/repo/out/x", kind="legacy")
    assert api._job_kind(api.read_job("odd-kind")) == "test"
    assert api.op_list_jobs({})["jobs"] == []


def test_get_job_still_reads_test_job(jobs_tmp):
    """A6：过滤只作用于列表；测试任务仍可按 id 查到。"""
    make_job(jobs_tmp, "legacy-test", "/repo/docs/cases/videos/dual_role.mp4", "/repo/out/mcp_smoke")
    assert api.op_get_job({"job_id": "legacy-test"})["status"] == "completed"
    assert api.op_get_job({"job_id": "legacy-test"})["video"].endswith("dual_role.mp4")


def test_op_schema_exposes_include_test():
    op = api.OPERATIONS["list_jobs"]
    assert op.schema["include_test"]["type"] == "boolean"
    assert op.schema["include_test"]["default"] is False
