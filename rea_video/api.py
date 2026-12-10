"""rea-video 的对外接口契约：给其他智能体调用的操作目录、统一返回格式和错误码。

这里是唯一的真相来源。CLI（`rea-video api <op>`）和 MCP 服务（`scripts/rea_video_mcp.py`）
都从这里取操作名、参数说明和返回结构，所以两边不会出现同一件事两套叫法。

设计要点：

* **一个操作 = 一个名字 + 一组参数 + 一个稳定的结果形状。** 名字用动宾结构
  （`probe_video` / `start_breakdown` / `get_breakdown`），不暴露 CLI 的子命令风格。
* **长任务走后台 job。** 完整拆解要几分钟，不能占着 MCP 连接干等；所以拆解拆成
  `start_breakdown` → `get_job` 两步，中间可以随时查进度。
* **返回一律是 JSON 可序列化的 dict**，且带固定的信封（envelope）：
  `{"ok": bool, "op": str, "data": {...}}` 或 `{"ok": false, "op": str, "error": {...}}`。
  错误用稳定的 `code`（不是一段自然语言），调用方可以按 code 分支处理。
* **不新增依赖。** 这里只用标准库和本包已有的模块；MCP 的适配层在 scripts/ 里。

操作目录见 `OPERATIONS`，用法说明见 `docs/api.md`。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .i18n import LANGS, U

# ----------------------------------------------------------------------------------------------
# 错误码：调用方按 code 分支，不要去匹配 error 里的文字
# ----------------------------------------------------------------------------------------------

E_INVALID_ARG = "invalid_argument"     # 参数不合法（类型、取值范围、缺必填）
E_NOT_FOUND = "not_found"             # 文件 / 目录 / job 不存在
E_UNSUPPORTED = "unsupported"         # 环境不支持（没装 ffmpeg、缺可选依赖、没配 VLM）
E_FAILED = "failed"                   # 执行失败（工具报错、退出码非 0）
E_TIMEOUT = "timeout"                 # 超时
E_INTERNAL = "internal_error"         # 未预期的异常（会带 traceback 摘要）

# 退出码：让 CLI 的退出码也能表达失败类型，脚本可以直接判断
EXIT_OK = 0
EXIT_FAILED = 1        # 操作本身失败了
EXIT_INVALID = 2       # 参数或用法错了
EXIT_NOT_FOUND = 3     # 找不到目标
EXIT_UNSUPPORTED = 4   # 环境不支持

# env 文件只读一次：MCP 服务是常驻进程，每个操作都重读会拖慢每次调用。
_env_loaded = False

_EXIT_BY_CODE = {
    E_INVALID_ARG: EXIT_INVALID,
    E_NOT_FOUND: EXIT_NOT_FOUND,
    E_UNSUPPORTED: EXIT_UNSUPPORTED,
    E_FAILED: EXIT_FAILED,
    E_TIMEOUT: EXIT_FAILED,
    E_INTERNAL: EXIT_FAILED,
}


class ApiError(Exception):
    """一次可预期的失败：带着稳定的 code，调用方按 code 处理，不用去猜文字。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    @property
    def exit_code(self) -> int:
        return _EXIT_BY_CODE.get(self.code, EXIT_FAILED)

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            err["details"] = self.details
        return err


# ----------------------------------------------------------------------------------------------
# 参数校验：不用 pydantic，标准库够用，且不改变依赖树
# ----------------------------------------------------------------------------------------------

def _require(params: dict[str, Any], name: str) -> Any:
    if name not in params or params[name] is None:
        raise ApiError(E_INVALID_ARG, U(f"缺少必填参数 {name}", f"missing required argument {name}"), argument=name)
    return params[name]


def _as_str(params: dict[str, Any], name: str, default: str | None = None) -> str | None:
    v = params.get(name, default)
    if v is None:
        return None
    if not isinstance(v, str):
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是字符串", f"argument {name} must be a string"), argument=name)
    return v


def _as_bool(params: dict[str, Any], name: str, default: bool = False) -> bool:
    v = params.get(name, default)
    if isinstance(v, bool):
        return v
    raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是布尔值", f"argument {name} must be a boolean"), argument=name)


def _as_int(params: dict[str, Any], name: str, default: int | None = None, lo: int | None = None,
             hi: int | None = None) -> int | None:
    v = params.get(name, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是整数", f"argument {name} must be an integer"), argument=name)
    if lo is not None and v < lo:
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 不能小于 {lo}", f"argument {name} must be >= {lo}"), argument=name, value=v)
    if hi is not None and v > hi:
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 不能大于 {hi}", f"argument {name} must be <= {hi}"), argument=name, value=v)
    return v


def _as_float(params: dict[str, Any], name: str, default: float | None = None, lo: float | None = None,
              hi: float | None = None) -> float | None:
    v = params.get(name, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是数字", f"argument {name} must be a number"), argument=name)
    v = float(v)
    if lo is not None and v < lo:
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 不能小于 {lo}", f"argument {name} must be >= {lo}"), argument=name, value=v)
    if hi is not None and v > hi:
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 不能大于 {hi}", f"argument {name} must be <= {hi}"), argument=name, value=v)
    return v


def _as_choice(params: dict[str, Any], name: str, choices: tuple[str, ...], default: str | None = None) -> str | None:
    v = params.get(name, default)
    if v is None:
        return None
    if v not in choices:
        raise ApiError(E_INVALID_ARG,
                       U(f"参数 {name} 只能是 {', '.join(choices)} 之一，收到 {v!r}",
                         f"argument {name} must be one of {', '.join(choices)}, got {v!r}"),
                       argument=name, value=v, allowed=list(choices))
    return v


def _as_str_list(params: dict[str, Any], name: str) -> list[str]:
    v = params.get(name) or []
    if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
        raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是字符串数组", f"argument {name} must be an array of strings"), argument=name)
    return list(v)


# ----------------------------------------------------------------------------------------------
# 路径处理：所有对外接口都以绝对路径为准，相对路径按项目根解析
# ----------------------------------------------------------------------------------------------

def project_root() -> Path:
    """包所在仓库的根目录（包的上一级）。"""
    return Path(__file__).resolve().parents[1]


def resolve_path(path: str, *, must_exist: bool = False, expect: str = "file") -> Path:
    """把调用方给的路径解析成绝对路径。相对路径按项目根解析（调用方的工作目录未知）。"""
    if not isinstance(path, str) or not path.strip():
        raise ApiError(E_INVALID_ARG, U("路径不能为空", "path must not be empty"))
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = project_root() / p
    p = p.resolve()
    if must_exist:
        if expect == "dir" and not p.is_dir():
            raise ApiError(E_NOT_FOUND, U(f"目录不存在：{p}", f"directory not found: {p}"), path=str(p))
        if expect == "file" and not p.is_file():
            raise ApiError(E_NOT_FOUND, U(f"文件不存在：{p}", f"file not found: {p}"), path=str(p))
    return p


def resolve_out_dir(path: str | None, default: Path) -> Path:
    """输出目录：不给就用默认；给了就解析成绝对路径（不要求已存在）。"""
    if not path:
        return default
    return resolve_path(path)


# ----------------------------------------------------------------------------------------------
# 后台任务（长操作）
# ----------------------------------------------------------------------------------------------

def jobs_dir() -> Path:
    return project_root() / ".mcp_jobs"


def _job_path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.json"


def read_job(job_id: str) -> dict[str, Any]:
    path = _job_path(job_id)
    if not path.is_file():
        raise ApiError(E_NOT_FOUND, U(f"找不到任务 {job_id}", f"unknown job id: {job_id}"), job_id=job_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ApiError(E_FAILED, U(f"任务 {job_id} 的记录读不出来：{exc}", f"cannot read job {job_id}: {exc}"), job_id=job_id) from exc


def write_job(job: dict[str, Any]) -> None:
    jobs_dir().mkdir(parents=True, exist_ok=True)
    _job_path(job["id"]).write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")


def _job_kind(job: dict[str, Any]) -> str:
    """判定一条任务记录的来源：`"user"`（用户真实任务）或 `"test"`（仓库自测任务）。

    新记录带 `kind` 字段，直接采信；存量记录没有这个字段，只能按路径回推。

    判据用**路径分段**而不是「文件名里有没有中文」：中文文件名既不是用户任务的
    充分条件也不是必要条件——用户完全可能传英文名的真视频，那条必须照常显示。
    真正的信号是「视频来自本仓自带的测试素材、输出落在本仓的 smoke 目录」。
    同样不能用 `project_root()` 做前缀匹配：仓库会被挪位置 / 改名，存量记录里的
    旧路径（`C:\\rea-video\\...`）和当前 checkout 不在一处，前缀匹配会漏判。
    路径分段匹配（分隔符归一成 `/`）不受盘符和仓库所在位置影响。
    """
    kind = job.get("kind")
    if kind in ("user", "test"):
        return kind

    video = str(job.get("video") or "").replace("\\", "/")
    out = str(job.get("out") or "").replace("\\", "/")
    if "/docs/cases/videos/" in f"/{video}/":
        return "test"
    # 输出必须落在本仓的 out/ 下，且目录名含 smoke —— 避免误伤名字里带 smoke 的用户视频。
    # 同样按路径分段找 repo/out/：仓库挪位置后旧的 out 路径仍能被认出来。
    repo = project_root().name
    parts = [part for part in out.split("/") if part]
    if repo in parts:
        tail = parts[parts.index(repo) + 1:]
        if tail and tail[0] == "out" and any("smoke" in part.lower() for part in tail[1:]):
            return "test"
    return "user"


def list_jobs(*, include_test: bool = False) -> list[dict[str, Any]]:
    """列出后台任务；默认只列用户任务，`include_test=true` 时把仓库自测任务也带上。"""
    jobs_dir().mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    for path in sorted(jobs_dir().glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        data = _sync_job_status(data)
        kind = _job_kind(data)
        if kind == "test" and not include_test:
            continue
        out.append({"job_id": data.get("id"), "status": data.get("status"), "video": data.get("video"),
                    "out_dir": data.get("out"), "kind": kind,
                    "started": data.get("started"), "finished": data.get("finished")})
    return out


def tail_log(path: str | Path, limit: int = 4000) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return ""


def last_json_object(text: str) -> dict[str, Any] | None:
    """从日志尾部里捡出最后一个 JSON 对象（CLI 成功时打印的就是它）。"""
    decoder = json.JSONDecoder()
    best: dict[str, Any] | None = None
    for idx, char in enumerate(text):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            best = obj
    return best


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# 一次拆解真正写出的收尾产物：breakdown.json 与两份报告。日志尾部 JSON 之外，这是另一个
# 独立信号——即便日志被截断，产物齐全也说明任务确实跑完了。
_FINAL_ARTIFACTS = ("breakdown.json", "report.html", "report.md")


def _artifacts_complete(out: str | None) -> bool:
    if not out:
        return False
    root = Path(out)
    return all((root / name).is_file() for name in _FINAL_ARTIFACTS)


def _decompose_summary(tail: str) -> dict[str, Any] | None:
    """日志尾部 CLI 成功时打印的 JSON；必须带 verdict/shots 才算最终摘要，避免误认进度 JSON。"""
    obj = last_json_object(tail)
    if not isinstance(obj, dict):
        return None
    # decompose 的成功 JSON 带 out/verdict/shots/report；VLM 的中间输出没有这四个键。
    if not all(k in obj for k in ("out", "verdict", "shots", "report")):
        return None
    return obj


def _infer_job(job: dict[str, Any], tail: str) -> tuple[str | None, int | None, dict[str, Any] | None]:
    """从日志与产物推导终态。返回 (status, exit_code, summary)；running 时全为 None。

    判定顺序刻意不把 PID 存活当充分条件：重启后 PID 可能已被复用，也可能与任务脱钩。
    只有「日志里有最终 JSON」或「产物目录完整」才认 completed；反之只有 PID 已死且
    两个信号都没有才认 failed。否则继续 running。
    """
    summary = _decompose_summary(tail)
    done = summary is not None or _artifacts_complete(job.get("out"))
    if done:
        return "completed", 0, summary
    if not _pid_alive(job.get("pid")):
        return "failed", job.get("exit_code") if job.get("exit_code") is not None else -1, None
    return None, None, None


def _sync_job_status(job: dict[str, Any]) -> dict[str, Any]:
    """把文件推导出的终态回写一次；幂等，终态已落盘时连日志都不读。"""
    if job.get("status") in ("completed", "failed", "cancelled"):
        # A job that was written as "completed" by an older build may still
        # carry the placeholder exit code the dead-PID path used to leave
        # behind (-1). That reads as a failure to whoever inspects the job,
        # so a completed job always reports 0.
        if job.get("status") == "completed" and job.get("exit_code") != 0:
            job["exit_code"] = 0
            try:
                write_job(job)
            except OSError:
                pass
        return job
    tail = tail_log(job.get("log", ""), 40000)
    status, exit_code, summary = _infer_job(job, tail)
    if status is None:
        return job
    job.update(status=status, exit_code=exit_code, finished=time.time(), summary=summary)
    if status == "failed":
        job["error"] = (tail[-2000:] or U("进程意外退出", "process exited unexpectedly")).strip()
    try:
        write_job(job)
    except OSError:
        # 查询路径不该因为写失败而崩掉；内存里的结果仍返回，下次再试。
        pass
    return job


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def run_cli(args: list[str], timeout: int = 300) -> dict[str, Any]:
    """在子进程里跑一条 rea-video 命令，返回 {ok, exit_code, data, stdout, stderr}。

    用子进程而不是直接调函数：CLI 里那些命令各自管理临时目录、缓存和全局语言状态，
    在同一个进程里连着跑容易互相污染。
    """
    try:
        cp = subprocess.run(
            [sys.executable, "-m", "rea_video.cli", *args],
            cwd=str(project_root()),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ApiError(E_TIMEOUT, U(f"命令超时（{timeout}s）", f"command timed out after {timeout}s"), command=args)
    except OSError as exc:
        raise ApiError(E_FAILED, U(f"命令起不来：{exc}", f"cannot start command: {exc}"), command=args) from exc
    out = (cp.stdout or "").strip()
    err = (cp.stderr or "").strip()
    data: Any = None
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        pass
    return {"ok": cp.returncode == 0, "exit_code": cp.returncode, "data": data, "stdout": out, "stderr": err}


def run_cli_checked(args: list[str], timeout: int = 300) -> Any:
    """跑命令，失败就把 stderr 当成错误抛出去；成功则返回解析出的 JSON（没有 JSON 就返回原始输出）。"""
    res = run_cli(args, timeout=timeout)
    if not res["ok"]:
        detail = res["stderr"] or res["stdout"] or U("命令失败", "command failed")
        code = E_UNSUPPORTED if _looks_unsupported(detail) else E_FAILED
        raise ApiError(code, detail[-1500:], command=args, exit_code=res["exit_code"])
    return res["data"] if res["data"] is not None else res["stdout"]


_UNSUPPORTED_MARKERS = ("not found on PATH", "未找到", "ModuleNotFoundError", "No module named",
                        "install ffmpeg", "找不到 ffmpeg", "command not found")


def _looks_unsupported(text: str) -> bool:
    low = text.lower()
    return any(m.lower() in low for m in _UNSUPPORTED_MARKERS)


# ----------------------------------------------------------------------------------------------
# 结果信封
# ----------------------------------------------------------------------------------------------

def ok_envelope(op: str, data: Any = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True, "op": op, "data": data if data is not None else {}}
    payload.update(extra)
    return payload


def error_envelope(op: str, exc: ApiError) -> dict[str, Any]:
    return {"ok": False, "op": op, "error": exc.to_dict()}


def envelope(op: str, fn: Callable[[], Any]) -> dict[str, Any]:
    """跑一个操作，把它（成功或失败）包成统一信封。"""
    try:
        return ok_envelope(op, fn())
    except ApiError as exc:
        return error_envelope(op, exc)
    except FileNotFoundError as exc:
        return error_envelope(op, ApiError(E_NOT_FOUND, U(f"找不到文件：{exc.filename}", f"file not found: {exc.filename}")))
    except Exception as exc:  # noqa: BLE001  未预期的错误也要让调用方看见，而不是让整个服务崩掉
        return error_envelope(op, ApiError(E_INTERNAL, f"{type(exc).__name__}: {exc}",
                                          traceback=_short_traceback()))


def _short_traceback() -> str:
    import traceback

    return "".join(traceback.format_exc().splitlines(keepends=True)[-8:])


# ----------------------------------------------------------------------------------------------
# 操作实现
# ----------------------------------------------------------------------------------------------

def op_probe_video(params: dict[str, Any]) -> dict[str, Any]:
    """视频的容器元数据和来源线索（快，不做拆解）。"""
    from .media import MediaError, require_tools, video_info
    from .probe import provenance

    video = resolve_path(_require(params, "video_path"), must_exist=True)
    tags = _as_bool(params, "tags", False)
    try:
        require_tools(("ffprobe",))
        info = video_info(video)
    except MediaError as exc:
        raise ApiError(E_UNSUPPORTED, str(exc)) from exc
    prov = provenance(info)
    if not tags:
        prov.pop("tags", None)
    return {
        "video": str(video),
        "width": info.width,
        "height": info.height,
        "fps": info.fps,
        "duration": info.duration,
        "vcodec": info.vcodec,
        "aspect_ratio": info.aspect_ratio,
        "provenance": prov,
    }


def op_start_breakdown(params: dict[str, Any]) -> dict[str, Any]:
    """启动一次完整拆解（后台跑），返回 job_id。"""
    video = resolve_path(_require(params, "video_path"), must_exist=True)
    lang = _as_choice(params, "lang", LANGS, "zh") or "zh"
    vlm = _as_bool(params, "vlm", False)
    if vlm:  # fail here, in the contract, rather than in a job that only dies in the CLI's _vlm_client
        from .vlm import make_client

        if make_client() is None:
            raise ApiError(E_INVALID_ARG, U("vlm=true 需要先配好 VLM：设置 GEMINI_API_KEY，或 REA_VLM_BASE_URL / "
                                            "REA_VLM_API_KEY / REA_VLM_MODEL；也可以先调 capabilities 看 vlm 字段",
                                            "vlm=true needs a configured VLM: set GEMINI_API_KEY, or REA_VLM_BASE_URL / "
                                            "REA_VLM_API_KEY / REA_VLM_MODEL; call capabilities to check the vlm field"),
                           argument="vlm")
    out = resolve_out_dir(params.get("out_dir"), project_root() / "out" / video.stem)
    out.mkdir(parents=True, exist_ok=True)
    extra = _as_str_list(params, "extra_args")
    no_cache = _as_bool(params, "no_cache", False)

    args = ["decompose", str(video), "-o", str(out), "--lang", lang]
    if vlm:
        args.append("--vlm")
    if no_cache:
        args.append("--no-cache")
    args.extend(extra)

    job_id = uuid.uuid4().hex[:12]
    jobs_dir().mkdir(parents=True, exist_ok=True)
    log_path = jobs_dir() / f"{job_id}.log"
    with log_path.open("w", encoding="utf-8") as log:
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                [sys.executable, "-m", "rea_video.cli", *args],
                cwd=str(project_root()),
                env=_subprocess_env(),
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except OSError as exc:
            raise ApiError(E_FAILED, U(f"任务起不来：{exc}", f"cannot start job: {exc}")) from exc

    job = {
        "id": job_id,
        "status": "running",
        "op": "start_breakdown",
        "video": str(video),
        "out": str(out),
        "args": args,
        "pid": proc.pid,
        "log": str(log_path),
        "started": time.time(),
        "finished": None,
        "exit_code": None,
        "summary": None,
        "kind": "user",  # 经本接口起的都是用户任务；仓库自测脚本不写 .mcp_jobs，存量测试记录靠 _job_kind 回推
    }
    write_job(job)
    threading.Thread(target=_watch_job, args=(job_id, proc, log_path), daemon=True).start()
    return {
        "job_id": job_id,
        "status": "running",
        "video": str(video),
        "out_dir": str(out),
        "cache_dir": str(out / ".cache") if not no_cache else None,  # 中间结果落在这里，重跑靠它跳过最贵的三步
        "started": job["started"],  # 客户端据此立刻显示已运行时长
        "log": str(log_path),
        "next": "Poll get_job with this job_id until status is 'completed' or 'failed'.",
    }


def _watch_job(job_id: str, proc: subprocess.Popen, log_path: Path) -> None:
    """后台线程：等子进程结束，把状态和摘要写回 job 文件。

    这是正常路径的快车道；MCP server 被杀后线程消失也不影响，查询侧会按同样的证据推导。
    """
    try:
        rc = proc.wait()
        job = read_job(job_id)
        tail = tail_log(log_path, 40000)
        summary = _decompose_summary(tail)
        if rc == 0 or summary is not None or _artifacts_complete(job.get("out")):
            job.update(status="completed", exit_code=0, finished=time.time(), summary=summary)
        else:
            job.update(status="failed", exit_code=rc, finished=time.time(), summary=summary)
            job["error"] = (tail[-2000:] or f"exit code {rc}").strip()
        write_job(job)
    except Exception as exc:  # noqa: BLE001  监视线程不能静默死掉
        try:
            job = read_job(job_id)
            job.update(status="failed", error=f"watcher error: {exc}", finished=time.time())
            write_job(job)
        except Exception:
            pass


def op_get_job(params: dict[str, Any]) -> dict[str, Any]:
    """查一个后台任务的状态、进度和产物。"""
    job_id = _require(params, "job_id")
    if not isinstance(job_id, str):
        raise ApiError(E_INVALID_ARG, U("参数 job_id 必须是字符串", "argument job_id must be a string"), argument="job_id")
    job = read_job(job_id)
    # 状态以日志尾部的最终 JSON / 产物为准，不依赖进程是否还活着：MCP server 重启后
    # 监视线程没了、子进程也可能还在跑，这条推导是唯一可靠的真相来源。
    job = _sync_job_status(job)
    result = {k: job.get(k) for k in ("id", "status", "video", "out", "exit_code", "started", "finished", "error", "summary")}
    result["log_tail"] = tail_log(job.get("log", ""))
    result["artifacts"] = _artifacts(Path(job.get("out", "")))
    out_dir = job.get("out")
    result["progress"] = _job_progress(job, Path(out_dir)) if out_dir else 8
    result["cache"] = _job_cache(Path(out_dir)) if out_dir else {}
    return result


def op_list_jobs(params: dict[str, Any]) -> dict[str, Any]:
    """列出后台任务；默认只列用户任务，include_test=true 时连仓库自测任务一起列。"""
    include_test = _as_bool(params, "include_test", False)
    return {"jobs": list_jobs(include_test=include_test)}


def op_cancel_job(params: dict[str, Any]) -> dict[str, Any]:
    """停掉一个正在跑的后台任务。"""
    job_id = _require(params, "job_id")
    job = read_job(job_id)
    if job.get("status") != "running":
        raise ApiError(E_FAILED, U(f"任务状态是 {job.get('status')}，不是 running", f"job is {job.get('status')}, not running"),
                       job_id=job_id, status=job.get("status"))
    pid = job.get("pid")
    if pid:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
    job.update(status="cancelled", finished=time.time())
    write_job(job)
    return {"job_id": job_id, "status": "cancelled"}


def _artifacts(out: Path) -> dict[str, Any]:
    """输出目录里已经产出的东西。"""
    found: dict[str, Any] = {}
    if not out.is_dir():
        return found
    for name in ("report.html", "report.md", "breakdown.json", "VIDEO.md", "storyboard.jpg", "video", "stems", "shots",
                 "frames", "code", "remake", "moments", "packaging"):
        p = out / name
        if p.exists():
            found[name] = str(p)
    pack = out / "video"
    if pack.is_dir():
        found["pack_files"] = sorted(f.name for f in pack.glob("*.md"))
        shots_dir = pack / "shots"
        if shots_dir.is_dir():
            found["pack_shot_files"] = len(list(shots_dir.glob("*.md")))
    return found


# 每完成一步就落一个产物；这些产物就是“走到哪了”的唯一证据。
# 百分比是相对耗时给的，只求单调、能看出在动，不追求精确。
# 用通配符而不是目录：重跑时文件是被覆盖写的，目录本身的 mtime 不会变。
_PROGRESS_LADDER: tuple[tuple[str, int], ...] = (
    ("shots/*_first.jpg", 40),   # 镜头切完，首尾帧落地
    ("frames/*", 55),            # 逐镜头抽帧/OCR
    ("stems/vocals.wav", 68),    # 人声/配乐分离完
    ("video/*.md", 85),          # 包装层
    ("packaging/*", 85),
    ("report.html", 95),
)


def _downloading(now: float) -> tuple[str, int] | None:
    """(model name, percent) of a model download that is running right now, or None.

    The separation / classifier checkpoints are 67–149 MB and come off GitHub; a first run can spend
    minutes on them. Without this the bar sits on 68% (stems done) and the job looks dead, which is
    exactly how a slow download gets reported as "卡住". Files older than 30 s count as abandoned.
    """
    root = Path(os.getenv("REA_VIDEO_MODELS") or str(Path.home() / ".cache/rea-video/models")).expanduser() / ".progress"
    try:
        entries = list(root.glob("*.json"))
    except OSError:
        return None
    best: tuple[str, int] | None = None
    for path in entries:
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(got, dict) or now - float(got.get("updated") or 0) > 30:
            continue
        total = got.get("total")
        done = got.get("got")
        if not isinstance(done, (int, float)) or not isinstance(total, (int, float)) or total <= 0:
            continue
        pct = max(0, min(100, int(100 * done / total)))
        if best is None or pct > best[1]:
            best = (str(got.get("name") or "model"), pct)
    return best


def _job_progress(job: dict[str, Any], out: Path) -> int:
    """这个任务已经走到百分之几。

    输出目录是按视频名共用的，里面可能还留着上一次运行的产物；只看“文件存在”
    会让新任务一启动就显示接近完成。所以只认 mtime 不早于 started 的产物。

    命中缓存时产物是上次写的（mtime 远早于 started），这条判据会把进度按在 8% 不动。
    所以先读 decompose 写的 .cache/steps/state.json（每步开始 / 结束时更新），
    读不到（老目录、刚开始、缓存关掉）再回退到上面那套 mtime 阶梯。
    """
    if job.get("status") == "completed":
        return 100
    started = job.get("started")
    cached = _state_progress(out, job)
    if cached is not None:
        return cached
    since = float(started) if isinstance(started, (int, float)) else 0.0
    progress = 8
    for pattern, pct in _PROGRESS_LADDER:
        try:
            for p in out.glob(pattern):
                if p.is_file() and p.stat().st_mtime >= since - 1.0:
                    progress = max(progress, pct)
                    break
        except OSError:  # 任务正在写，stat 偶发失败不该让查询整个失败
            continue
    # 逐镜头分析是耗时最长的一段（几十秒）。只靠里程碑会让进度在 68% 上停住，
    # 所以按“已分析镜头 / 总镜头”把它摊开。
    try:
        total = len(list(out.glob("shots/*_first.jpg")))
        done = 0
        if total:
            for p in out.glob("shots/*_elements.jpg"):
                try:
                    if p.stat().st_mtime >= since - 1.0:
                        done += 1
                except OSError:
                    continue
        # 一个镜头都还没分析完时不能抬进度：那只是上一次运行留下的文件。
        if done:
            progress = max(progress, 40 + min(45, int(45 * done / total)))
    except OSError:
        pass
    # 首次运行要拉 67~149 MB 的分离 / 分类模型：下载本身在干活，进度就不该停在 68%
    if job.get("status") == "running" and progress < 85:
        dl = _downloading(time.time())
        if dl is not None:
            progress = max(progress, 68 + min(8, int(8 * dl[1] / 100)))
    return progress


def _state_progress(out: Path, job: dict[str, Any]) -> int | None:
    """进度从 .cache/steps/state.json 来；那次状态不是本任务的（老状态 / 另一个任务）或读不到，返回 None。"""
    try:
        from .stepcache import read_state

        state = read_state(out)
    except Exception:  # noqa: BLE001  进度查询不能因为缓存文件坏了而失败
        return None
    if not isinstance(state, dict):
        return None
    progress = state.get("progress")
    if isinstance(progress, bool) or not isinstance(progress, (int, float)):
        return None
    # 只认本任务写的状态：目录里的旧状态会把新任务的进度抬到接近完成
    since = job.get("started")
    began = state.get("job_started")
    if isinstance(since, (int, float)) and isinstance(began, (int, float)) and began < since - 1.0:
        return None
    return int(max(8, min(99, progress)))


def _job_cache(out: Path) -> dict[str, Any]:
    """get_job 的 cache 字段：各步这次是命中还是重算（由 decompose 写进 state.json 的步骤状态）。"""
    if not out or not Path(out).is_dir():
        return {"stems": "off", "asr": "off", "ocr": "off"}
    try:
        from .stepcache import read_state

        state = read_state(out)
    except Exception:  # noqa: BLE001
        state = {}
    steps = state.get("steps") if isinstance(state.get("steps"), dict) else {}
    got = {k: steps.get(k, "off") for k in ("stems", "asr", "ocr")}
    if state.get("phase"):
        got["phase"] = state["phase"]
    return got


def op_get_breakdown(params: dict[str, Any]) -> dict[str, Any]:
    """读一份拆解结果的摘要（不返回几十万字的 breakdown.json 全文）。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    breakdown_file = out / "breakdown.json"
    if not breakdown_file.is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    from .util import read_json

    b = read_json(breakdown_file)
    return _breakdown_view(b, out)


def _breakdown_view(b: dict[str, Any], out: Path) -> dict[str, Any]:
    """把 breakdown.json 压成调用方真的会用到的字段。"""
    from .util import round_floats

    summary = b.get("summary") or {}
    shots = []
    for rec in b.get("shots") or []:
        base = rec.get("base") or {}
        probs = base.get("probs") or {}
        runner_up = next((k for k, v in sorted(probs.items(), key=lambda kv: -kv[1]) if k != base.get("label")), None)
        material = rec.get("material") or {}
        shots.append({
            "id": rec.get("id"),
            "index": rec.get("index"),
            "start": rec.get("start"),
            "end": rec.get("end"),
            "duration": rec.get("duration"),
            "label": base.get("label"),
            "label_zh": base.get("label_zh"),
            "confidence": base.get("confidence"),
            "runner_up": runner_up,
            "decided_by": base.get("decided_by"),
            "uncertain": base.get("uncertain"),
            "material_origin": material.get("origin"),
            "overlays": sorted({l.get("kind") for l in (rec.get("layers") or []) if l.get("kind")}),
        })
    plan = b.get("production_plan") or {}
    return round_floats({
        "out_dir": str(out),
        "source": b.get("source"),
        "summary": {
            "verdict": summary.get("verdict"),
            "confidence": summary.get("confidence"),
            "shots": summary.get("shots"),
            "duration": summary.get("duration"),
            "production_mix": summary.get("production_mix"),
            "overlay_kinds": summary.get("overlay_kinds"),
            "vlm": summary.get("vlm"),
            "production": summary.get("production"),
            "real_material": summary.get("real_material"),
            "references": summary.get("references"),
        },
        "shots": shots,
        "low_confidence_shots": [s["id"] for s in shots if (s.get("confidence") or 0) < 0.6],
        "remake_plan": {
            "model": plan.get("model"),
            "model_name": plan.get("model_name"),
            "summary": plan.get("summary"),
            "units": [{"id": u.get("id"), "kind": u.get("kind"), "label": u.get("label"), "shots": u.get("shots"),
                       "strategy": u.get("strategy"), "calls": u.get("calls"), "model": u.get("model")} for u in (plan.get("units") or [])],
            "checks": plan.get("checks") or [],
        },
        "artifacts": _artifacts(out),
    })


def op_get_pack(params: dict[str, Any]) -> dict[str, Any]:
    """读拆片包（VIDEO.md + video/）里的一个文件——给 agent 逐层读，省 token。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    topic = _as_str(params, "topic", "VIDEO.md") or "VIDEO.md"
    safe = topic.replace("\\", "/").lstrip("/")
    if ".." in safe.split("/"):
        raise ApiError(E_INVALID_ARG, U("topic 不能包含 ..", "topic must not contain '..'"), topic=topic)
    target = (out / safe).resolve()
    try:
        target.relative_to(out.resolve())
    except ValueError:
        raise ApiError(E_INVALID_ARG, U("topic 必须指向拆解目录里面", "topic must point inside the breakdown directory"),
                       topic=topic) from None
    if not target.is_file():
        available = sorted(p.name for p in (out / "video").glob("*.md")) if (out / "video").is_dir() else []
        raise ApiError(E_NOT_FOUND, U(f"拆片包里没有 {topic}", f"no {topic} in the pack"), topic=topic, available=available)
    text = target.read_text(encoding="utf-8", errors="replace")
    return {"path": str(target), "topic": topic, "content": text, "chars": len(text)}


def op_list_pack(params: dict[str, Any]) -> dict[str, Any]:
    """列出拆片包里有哪些文件、各自大概多少 token。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    entry = out / "VIDEO.md"
    if not entry.is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 VIDEO.md：{out}", f"no VIDEO.md in {out}"), out_dir=str(out))
    files: list[dict[str, Any]] = []
    for p in sorted((out / "video").rglob("*.md")) if (out / "video").is_dir() else []:
        text = p.read_text(encoding="utf-8", errors="replace")
        files.append({"path": str(p.relative_to(out)).replace("\\", "/"), "chars": len(text), "approx_tokens": len(text) // 4})
    return {"out_dir": str(out), "entry": str(entry), "files": files}


def op_review_tasks(params: dict[str, Any]) -> dict[str, Any]:
    """生成逐镜看图的任务和答案模板——能看图的智能体用它当 VLM。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    breakdown_file = out / "breakdown.json"
    if not breakdown_file.is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    from .review import build_tasks
    from .util import dumps_rows, read_json

    b = read_json(breakdown_file)
    tasks, answers = build_tasks(b, str(out))
    (out / "review_tasks.json").write_text(dumps_rows(tasks), encoding="utf-8")
    answers_file = out / "review_answers.json"
    if not answers_file.is_file():
        answers_file.write_text(dumps_rows(answers), encoding="utf-8")
    shots = tasks.get("shots") or []
    high = [s.get("id") for s in shots if s.get("priority") == "high"]
    return {
        "out_dir": str(out),
        "tasks_file": str(out / "review_tasks.json"),
        "answers_file": str(answers_file),
        "shots_to_review": len(shots),
        "high_priority_shots": high,
        "next": "Look at the images listed in review_tasks.json, fill review_answers.json, then call apply_review.",
    }


def op_apply_review(params: dict[str, Any]) -> dict[str, Any]:
    """把看图复核的答案并入结论，重写 breakdown.json 和报告。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    breakdown_file = out / "breakdown.json"
    if not breakdown_file.is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    from .util import read_json

    answers_path = params.get("answers_file")
    answers_file = resolve_path(answers_path, must_exist=True) if answers_path else out / "review_answers.json"
    if not answers_file.is_file():
        raise ApiError(E_NOT_FOUND, U(f"找不到答案文件：{answers_file}", f"answers file not found: {answers_file}"),
                       path=str(answers_file))
    by = _as_str(params, "by") or None
    lang = _as_choice(params, "lang", LANGS) or None
    args = ["apply-review", str(out), str(answers_file)]
    if by:
        args += ["--by", by]
    if lang:
        args += ["--lang", lang]
    run_cli_checked(args)
    b = read_json(breakdown_file)
    return _breakdown_view(b, out)


def op_find_moments(params: dict[str, Any]) -> dict[str, Any]:
    """找特殊时刻（魔术揭秘、反转、高潮、穿帮）。

    没有 VLM 时是两步：第一次返回 waiting 和要看的图，智能体看完把答案写进 waiting 文件，
    再调一次同样的操作就出结果。
    """
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    if not (out / "breakdown.json").is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    vlm = _as_bool(params, "vlm", False)
    redo = _as_bool(params, "redo", False)
    args = ["moments", str(out)]
    if vlm:
        args.append("--vlm")
    if redo:
        args.append("--redo")
    # moments 的「等回答」状态只在命令的输出里（breakdown.json 里始终是 pending），
    # 所以这里直接用命令返回的 JSON，不要自己猜状态。
    res = run_cli_checked(args)
    run = res if isinstance(res, dict) else {}
    from .util import read_json

    b = read_json(out / "breakdown.json")
    moments = b.get("moments") or {}
    items = moments.get("items") or []
    status = run.get("status") or moments.get("status") or ("done" if items else "pending")
    result: dict[str, Any] = {
        "out_dir": str(out),
        "status": status,
        "genre": moments.get("genre"),
        "count": len(items),
        "items": [{"id": it.get("id"), "t0": it.get("t0"), "t1": it.get("t1"), "kind": it.get("kind"),
                   "what": it.get("what") or it.get("title"), "files": it.get("files")} for it in items],
        "artifacts": _artifacts(out),
    }
    if status == "waiting":
        # 要看的图和要写的答案文件：智能体看完填好，再调一次同样的操作
        result["stage"] = run.get("stage")
        result["tasks"] = run.get("tasks") or []
        result["waiting"] = run.get("waiting") or []
        result["images"] = run.get("images") or []
        result["next"] = run.get("next") or (
            "Look at the images, answer into the waiting file (set filled to true), then call find_moments again.")
    return result


def op_correct_shot(params: dict[str, Any]) -> dict[str, Any]:
    """用户指出判错时改结论，并记进记忆（以后同类镜头会提示复核）。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    if not (out / "breakdown.json").is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    shots = _as_str(params, "shots") or None
    label = _as_str(params, "label") or None
    real = params.get("real")
    if real is not None and real not in ("yes", "no"):
        raise ApiError(E_INVALID_ARG, U("参数 real 只能是 yes 或 no", "argument real must be 'yes' or 'no'"), argument="real")
    if not shots and not label and real is None and not params.get("start") and not params.get("end"):
        raise ApiError(E_INVALID_ARG, U("至少要给 shots、label、real、start 或 end 其中之一",
                                       "give at least one of shots, label, real, start or end"))
    args = ["correct", str(out)]
    if shots:
        args += ["--shots", shots]
    if label:
        args += ["--label", label]
    if real is not None:
        args += ["--real", real]
    if params.get("note"):
        args += ["--note", str(params["note"])]
    start = _as_float(params, "start")
    end = _as_float(params, "end")
    if start is not None:
        args += ["--start", str(start)]
    if end is not None:
        args += ["--end", str(end)]
    run_cli_checked(args)
    from .util import read_json

    return _breakdown_view(read_json(out / "breakdown.json"), out)


def op_plan_remake(params: dict[str, Any]) -> dict[str, Any]:
    """按用户要用的视频模型出复刻方案（报告第二部分）。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    if not (out / "breakdown.json").is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    model = _as_str(params, "model") or None
    mode = _as_choice(params, "mode", ("match", "ai", "shoot")) or None
    generate = _as_choice(params, "generate", ("ai", "all")) or None
    strategy = _as_choice(params, "strategy", ("auto", "edit", "remix", "keyframes", "frames", "text")) or None
    args = ["plan", str(out)]
    if model:
        args += ["--model", model]
    if mode:
        args += ["--mode", mode]
    if generate:
        args += ["--generate", generate]
    if strategy:
        args += ["--strategy", strategy]
    res = run_cli(args)
    if not res["ok"]:
        detail = res["stderr"] or res["stdout"]
        # 能力地图里没有这个模型：这是调用方能自己解决的事，给出可操作的提示
        code = E_UNSUPPORTED if _looks_unsupported(detail) else E_FAILED
        raise ApiError(code, detail[-1500:], command=args, stdout=res["stdout"])
    from .util import read_json

    b = read_json(out / "breakdown.json")
    view = _breakdown_view(b, out)
    view["plan_output"] = res["stdout"]
    view["plan_checks_failed"] = res["exit_code"] != 0
    return view


def op_storyboard_export(params: dict[str, Any]) -> dict[str, Any]:
    """把 breakdown.json 的逐镜事实导出成影棚认得的锁定分镜 storyboard.json（给 Octop 的结构化分镜交接）。

    out_dir 是拆解输出目录（含 breakdown.json）。返回的绝对路径落在影棚的 <capsule_root>/output/ 下、以
    storyboard.json 结尾——这是 Octop 侧 storyboardPath 的路径守卫要求。契约是纯数据，不 import 影棚代码。
    """
    from .integrations.storyboard import export_storyboard
    from .memory import capsule_root
    from .util import read_json

    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    breakdown = out / "breakdown.json"
    if not breakdown.is_file():
        raise ApiError(E_NOT_FOUND, U(f"目录里没有 breakdown.json：{out}", f"no breakdown.json in {out}"), out_dir=str(out))
    b = read_json(breakdown)
    root = capsule_root(str(params["capsule_root"]) if params.get("capsule_root") else None)
    lang = _as_choice(params, "lang", LANGS, "zh") or "zh"
    keep = _as_bool(params, "keep_source_text", False)
    # keep the destination deterministic: same breakdown dir -> same path, so re-runs overwrite instead of piling up
    import hashlib
    import re
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", out.name)[:40] or "storyboard"
    tag = hashlib.sha256(str(out).encode("utf-8")).hexdigest()[:8]
    dest = root / "output" / f"rea_storyboard_{slug}_{tag}"
    path = export_storyboard(b, dest, lang=lang, keep_source_text=keep)
    return {
        "path": str(path),
        "output_path": str(path),
        "out_dir": str(out),
        "capsule_root": str(root),
        "scene_count": len(b.get("shots") or []),
        "next": "Pass this path to Capsule Cinema produce_video(storyboard_path=...); the Agno planner is skipped.",
    }


def op_list_models(params: dict[str, Any]) -> dict[str, Any]:
    """列出能力地图里的生成模型。"""
    from .plan import Planner

    pl = Planner()
    live = {k: m for k, m in pl.models.items() if m.get("status") not in ("shutdown", "deprecated")}
    category = _as_choice(params, "category", ("video", "image", "character")) or None
    models = []
    for mid, m in sorted(live.items()):
        if category and m.get("category") != category:
            continue
        lim = (m.get("limits") or {}).get("duration_s") or {}
        models.append({
            "id": mid,
            "name": m.get("name"),
            "category": m.get("category"),
            "max_clip_s": lim.get("max"),
            "min_clip_s": lim.get("min"),
            "multi_shot": "video.multi_shot" in (m.get("primitives") or []),
            "first_frame": "video.i2v_first_frame" in (m.get("primitives") or []),
            "reference_video": "video.reference_video" in (m.get("primitives") or []),
            "has_prompt_guide": mid in pl.prompting,
            "verified": (m.get("verified") or {}).get("date"),
        })
    return {"count": len(models), "models": models}


def op_get_prefs(_params: dict[str, Any]) -> dict[str, Any]:
    """看用户偏好和记忆。"""
    from .memory import load_prefs, summary_lines

    return {"prefs": load_prefs(), "memory": summary_lines()}


def op_set_pref(params: dict[str, Any]) -> dict[str, Any]:
    """设置一项偏好。"""
    from .memory import PREF_KEYS, set_pref

    key = _require(params, "key")
    if not isinstance(key, str) or key not in PREF_KEYS:
        raise ApiError(E_INVALID_ARG, U(f"未知偏好 {key!r}（可选：{', '.join(PREF_KEYS)}）",
                                       f"unknown preference {key!r} (choose from: {', '.join(PREF_KEYS)})"),
                       argument="key", allowed=list(PREF_KEYS))
    value = params.get("value")
    if value is not None and not isinstance(value, str):
        raise ApiError(E_INVALID_ARG, U("参数 value 必须是字符串", "argument value must be a string"), argument="value")
    try:
        set_pref(key, value)
    except ValueError as exc:
        raise ApiError(E_INVALID_ARG, str(exc), argument="key") from exc
    from .memory import load_prefs

    return {"key": key, "value": value, "prefs": load_prefs()}


def op_cache_info(params: dict[str, Any]) -> dict[str, Any]:
    """看一个拆解目录里的中间结果缓存：各步是否已缓存、什么时候写的、占多少空间。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    from .stepcache import cache_info

    return cache_info(out)


def op_cache_clear(params: dict[str, Any]) -> dict[str, Any]:
    """删掉一个拆解目录的 .cache（只删中间结果，产物照旧留着），返回释放的字节。"""
    out = resolve_path(_require(params, "out_dir"), must_exist=True, expect="dir")
    from .stepcache import of as cache_of

    cache = cache_of(out)
    freed = cache.clear()
    return {"out_dir": str(out), "cache_dir": str(cache.root), "exists": cache.root.is_dir(), "freed_bytes": freed}


def op_capabilities(params: dict[str, Any]) -> dict[str, Any]:
    """这次运行环境的能力：有没有 ffmpeg、装没装可选依赖、配没配 VLM。"""
    import shutil as _shutil

    from .media import MediaError, require_tools

    report: dict[str, Any] = {"ffmpeg": bool(_shutil.which("ffmpeg")), "ffprobe": bool(_shutil.which("ffprobe"))}
    try:
        require_tools()
    except MediaError as exc:
        report["media_tools"] = False
        report["media_tools_error"] = str(exc)
    else:
        report["media_tools"] = True
    # One probe per capability: the first module that imports wins, and a missing one must not stop the next
    # capability being probed (a single loop over all of them reported ocr and silently never looked at asr).
    for mods, key in ((("rapidocr_onnxruntime", "rapidocr"), "ocr"), (("sherpa_onnx",), "asr")):
        for mod in mods:
            try:
                __import__(mod)
            except Exception:  # noqa: BLE001  可选依赖，缺了就是没有
                continue
            report[key] = True
            break
        else:
            report[key] = False
    # Report whether a run would actually read images, not merely that the variables parse: a caller reads this to
    # decide whether to pass vlm=true, so "true" with no key set sends it into a job that dies in _vlm_client.
    try:
        from .vlm import VLMConfig, make_client

        cfg = VLMConfig.from_env()
        client = make_client()
        report["vlm"] = client is not None
        if cfg is not None:  # REA_VLM_* endpoint: the models come from there
            report["vlm_model"] = ",".join(cfg.models)
        elif client is not None:  # Gemini's own API: the model is REA_GEMINI_MODEL or the built-in default
            report["vlm_model"] = getattr(client, "model", None)
        else:
            report["vlm_model"] = None
            report["vlm_error"] = ("no VLM configured: set GEMINI_API_KEY, or REA_VLM_BASE_URL / "
                                   "REA_VLM_API_KEY / REA_VLM_MODEL")
    except Exception as exc:  # noqa: BLE001
        report["vlm"] = False
        report["vlm_error"] = str(exc)[:300]
    from .memory import capsule_root

    report["capsule_cinema_root"] = str(capsule_root(params.get("capsule_root")))
    report["python"] = sys.version.split()[0]
    return report


_INSTALLABLE_EXTRAS = ("ocr", "asr")
_INSTALL_MODULES = {"ocr": ("rapidocr_onnxruntime", "rapidocr"), "asr": ("sherpa_onnx",)}


def _pip_available() -> bool:
    try:
        import pip  # noqa: F401
        return True
    except ImportError:
        return False


def _extras_installed() -> dict[str, bool]:
    """Re-probe after an install, same modules as `capabilities`, so the caller can refresh its status."""
    import importlib.util as _util

    return {
        name: any(_util.find_spec(mod) is not None for mod in mods)
        for name, mods in _INSTALL_MODULES.items()
    }


def op_install_extras(params: dict[str, Any]) -> dict[str, Any]:
    """在本机 Python 环境里装可选依赖（OCR / ASR），给外部应用的一键安装按钮用。

    参数白名单：只接受 ocr / asr 两个名字，不接受任意 pip 参数字符串——这条操作会被
    MCP 暴露给模型，不能让模型拼命令。受管组件打包时剔除了 pip，所以先 ensurepip 引导；
    Python 3.13 上 ocr extra 由 pyproject 的 marker 自动换成 rapidocr 3，这里只传名字。
    """
    raw = params.get("extras", "ocr,asr")
    names = [x.strip().lower() for x in str(raw).split(",") if x.strip()]
    if not names:
        raise ApiError(E_INVALID_ARG, U("至少要装一项：ocr / asr", "select at least one extra: ocr / asr"), extras=raw)
    bad = [x for x in names if x not in _INSTALLABLE_EXTRAS]
    if bad:
        raise ApiError(
            E_INVALID_ARG,
            U(f"只能安装 {', '.join(_INSTALLABLE_EXTRAS)}，收到 {', '.join(bad)}",
              f"only {', '.join(_INSTALLABLE_EXTRAS)} can be installed, got {', '.join(bad)}"),
            extras=raw, allowed=list(_INSTALLABLE_EXTRAS),
        )
    extras = ",".join(dict.fromkeys(names))

    def run(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [sys.executable, "-m", *args],
                cwd=str(project_root()), env=_subprocess_env(), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ApiError(E_TIMEOUT, U(f"安装超时（{timeout}s）", f"install timed out after {timeout}s"), extras=extras) from exc
        except OSError as exc:
            raise ApiError(E_FAILED, U(f"安装起不来：{exc}", f"cannot start install: {exc}"), extras=extras) from exc

    steps: list[str] = []
    if not _pip_available():
        # 受管组件只带标准库的 ensurepip，pip 被打包脚本排除；先自举，否则 install 必失败。
        boot = run(["ensurepip", "--upgrade"], 180)
        if boot.returncode != 0:
            raise ApiError(
                E_FAILED,
                U("恢复 pip 失败，无法一键安装", "could not bootstrap pip for the install"),
                extras=extras, step="ensurepip", stderr=(boot.stderr or "")[-800:],
            )
        steps.append("ensurepip")

    cp = run(["pip", "install", "-e", f".[{extras}]"], 900)
    if cp.returncode != 0:
        raise ApiError(
            E_FAILED,
            U(f"安装失败（{extras}）", f"install failed ({extras})"),
            extras=extras, step="pip_install", exit_code=cp.returncode,
            stderr=(cp.stderr or "")[-1500:],
        )
    steps.append("pip_install")

    import importlib
    importlib.invalidate_caches()
    result = _extras_installed()
    missing = [x for x in names if not result.get(x)]
    if missing:
        raise ApiError(
            E_FAILED,
            U(f"装完了但检测不到：{', '.join(missing)}，请重新检测本机环境",
              f"install finished but not detected: {', '.join(missing)}; recheck this machine"),
            extras=extras, step="verify", missing=missing, installed=result, steps=steps,
        )
    return {"extras": extras, "installed": result, "steps": steps, "python": sys.version.split()[0],
            "stdout": (cp.stdout or "")[-1500:]}


# ----------------------------------------------------------------------------------------------
# 操作目录
# ----------------------------------------------------------------------------------------------

class Op:
    """一个对外操作的登记条目。"""

    def __init__(self, name: str, summary: str, params: dict[str, str], fn: Callable[[dict[str, Any]], Any],
                 returns: str = "", long_running: bool = False,
                 schema: dict[str, dict[str, Any]] | None = None) -> None:
        self.name = name
        self.summary = summary
        self.params = params          # 参数名 -> 说明（必填的写在说明里）
        self.fn = fn
        self.returns = returns
        self.long_running = long_running
        # 参数的类型契约：{参数名: {"type": "string"|"boolean"|"integer"|"number"|"array",
        #                          "required": bool, "default": Any, "enum": [...], "items": {...}}}
        # MCP 的工具 schema 和 CLI 的参数校验都从这里来，避免两边各写一套。
        self.schema = schema or {}

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "summary": self.summary, "params": self.params,
                "returns": self.returns, "long_running": self.long_running,
                "schema": self.schema}


def _p(type_: str, desc: str, *, required: bool = False, default: Any = None,
       enum: list[str] | None = None, items: dict[str, Any] | None = None) -> dict[str, Any]:
    """一个参数的类型契约。"""
    spec: dict[str, Any] = {"type": type_, "description": desc, "required": required}
    if default is not None:
        spec["default"] = default
    if enum:
        spec["enum"] = enum
    if items:
        spec["items"] = items
    return spec


_TYPE_CHECKS: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "number": (int, float),
    "array": (list,),
}


def validate_params(op: Op, params: dict[str, Any]) -> dict[str, Any]:
    """按操作的类型契约检查参数，返回补过默认值的副本。

    CLI 和 MCP 都走这一步，所以「参数不合法」在两个入口是同一套错误码和同一段说明。
    """
    out: dict[str, Any] = {}
    for name, spec in op.schema.items():
        if name not in params or params[name] is None:
            if spec.get("required"):
                raise ApiError(E_INVALID_ARG,
                               U(f"缺少必填参数 {name}：{spec.get('description', '')}",
                                 f"missing required argument {name}: {spec.get('description', '')}"),
                               argument=name)
            if "default" in spec:
                out[name] = spec["default"]
            continue
        value = params[name]
        expected = _TYPE_CHECKS.get(spec.get("type", "string"), (str,))
        # bool 是 int 的子类，number/integer 要把 True/False 排除掉
        if spec.get("type") in ("integer", "number") and isinstance(value, bool):
            raise ApiError(E_INVALID_ARG, U(f"参数 {name} 必须是{spec['type']}", f"argument {name} must be a {spec['type']}"),
                           argument=name, value=value)
        if not isinstance(value, expected):
            raise ApiError(E_INVALID_ARG,
                           U(f"参数 {name} 必须是 {spec['type']}，收到 {type(value).__name__}",
                             f"argument {name} must be a {spec['type']}, got {type(value).__name__}"),
                           argument=name, value=value)
        enum = spec.get("enum")
        if enum and value not in enum:
            raise ApiError(E_INVALID_ARG,
                           U(f"参数 {name} 只能是 {', '.join(enum)} 之一，收到 {value!r}",
                             f"argument {name} must be one of {', '.join(enum)}, got {value!r}"),
                           argument=name, value=value, allowed=enum)
        items = spec.get("items")
        if items and isinstance(value, list):
            item_type = _TYPE_CHECKS.get(items.get("type", "string"), (str,))
            for item in value:
                if not isinstance(item, item_type) or (items.get("type") in ("integer", "number") and isinstance(item, bool)):
                    raise ApiError(E_INVALID_ARG,
                                   U(f"参数 {name} 的每一项都必须是 {items.get('type')}",
                                     f"every item of {name} must be a {items.get('type')}"),
                                   argument=name)
        out[name] = value
    # 没登记在契约里的参数：放行，但不让它悄悄被忽略
    for name, value in params.items():
        if name not in out and name not in op.schema and value is not None:
            out[name] = value
    return out


OPERATIONS: dict[str, Op] = {}


def _register(op: Op) -> Op:
    OPERATIONS[op.name] = op
    return op


_register(Op(
    "probe_video",
    "读视频的容器元数据和来源线索。快，不做拆解；先用它确认文件能读。",
    {"video_path": "视频路径（必填，绝对路径或相对项目根）", "tags": "是否带上原始 metadata tags，默认 false"},
    op_probe_video,
    "width/height/fps/duration/vcodec/aspect_ratio/provenance",
    schema={
        "video_path": _p("string", "视频路径（绝对路径，或相对项目根目录）", required=True),
        "tags": _p("boolean", "是否带上原始 metadata tags", default=False),
    },
))
_register(Op(
    "start_breakdown",
    "启动一次完整拆解（后台跑，几分钟）。返回 job_id，用 get_job 查进度。",
    {"video_path": "视频路径（必填）", "out_dir": "输出目录，默认 out/<视频名>",
     "lang": "报告语言 zh / en，默认 zh", "vlm": "是否启用多模态模型看画面，默认 false",
     "no_cache": "不复用上次的中间结果，全量重算，默认 false",
     "extra_args": "额外的 decompose 参数数组，如 [\"--no-stems\"]"},
    op_start_breakdown,
    "job_id/status/out_dir/cache_dir/next",
    long_running=True,
    schema={
        "video_path": _p("string", "视频路径（绝对路径，或相对项目根目录）", required=True),
        "out_dir": _p("string", "输出目录；默认 out/<视频名>"),
        "lang": _p("string", "报告语言", default="zh", enum=list(LANGS)),
        "vlm": _p("boolean", "是否启用多模态模型看画面（需要已配置的 VLM）", default=False),
        "no_cache": _p("boolean", "不复用上次的中间结果（人声分离 / 语音识别 / 整片 OCR），全量重算；默认 false", default=False),
        "extra_args": _p("array", "额外的 decompose 参数，例如 [\"--no-stems\"]",
                         items={"type": "string"}),
    },
))
_register(Op(
    "get_job",
    "查后台任务的进度、结果摘要和已产出的文件。",
    {"job_id": "任务 id（必填）"},
    op_get_job,
    "status/progress/cache/exit_code/summary/artifacts/log_tail",
    schema={"job_id": _p("string", "start_breakdown 返回的任务 id", required=True)},
))
_register(Op(
    "list_jobs",
    "列出后台拆解任务；默认只列用户任务，include_test=true 时连仓库自测任务一起列。",
    {"include_test": "是否把仓库自测任务也列出来，默认 false"},
    op_list_jobs,
    "jobs[]（每条带 kind: user / test）",
    schema={"include_test": _p("boolean", "是否包含仓库自测任务（默认 false，只列用户任务）", default=False)},
))
_register(Op(
    "cancel_job",
    "停掉一个正在跑的后台任务。",
    {"job_id": "任务 id（必填）"},
    op_cancel_job,
    "job_id/status",
    schema={"job_id": _p("string", "要停掉的任务 id", required=True)},
))
_register(Op(
    "cache_info",
    "看一个拆解目录的中间结果缓存：人声分离 / 语音识别 / 整片 OCR 各自是否已缓存、什么时候写的、占多少空间。",
    {"out_dir": "拆解输出目录（必填）"},
    op_cache_info,
    "exists/bytes/steps{stems,asr,ocr}",
    schema={"out_dir": _p("string", "拆解输出目录（decompose 的 -o）", required=True)},
))
_register(Op(
    "cache_clear",
    "删掉一个拆解目录的中间结果缓存（.cache/）。产物照旧留着，下次拆解会重建，只是慢一些。",
    {"out_dir": "拆解输出目录（必填）"},
    op_cache_clear,
    "freed_bytes/exists",
    schema={"out_dir": _p("string", "拆解输出目录（decompose 的 -o）", required=True)},
))
_register(Op(
    "get_breakdown",
    "读拆解结果的摘要：结论、逐镜分类和置信度、复刻方案、产物路径。",
    {"out_dir": "拆解输出目录（必填）"},
    op_get_breakdown,
    "summary/shots[]/low_confidence_shots/remake_plan/artifacts",
    schema={"out_dir": _p("string", "拆解输出目录（decompose 的 -o）", required=True)},
))
_register(Op(
    "list_pack",
    "列出拆片包（VIDEO.md + video/）里的文件和大概 token 数，用来决定先读哪个。",
    {"out_dir": "拆解输出目录（必填）"},
    op_list_pack,
    "entry/files[]",
    schema={"out_dir": _p("string", "拆解输出目录", required=True)},
))
_register(Op(
    "get_pack",
    "读拆片包里的一个文件（topic 相对拆解目录，例如 video/timeline.md）。",
    {"out_dir": "拆解输出目录（必填）", "topic": "包内文件路径，默认 VIDEO.md"},
    op_get_pack,
    "path/content/chars",
    schema={
        "out_dir": _p("string", "拆解输出目录", required=True),
        "topic": _p("string", "包内文件路径，例如 video/timeline.md；默认 VIDEO.md", default="VIDEO.md"),
    },
))
_register(Op(
    "review_tasks",
    "生成逐镜看图的任务和答案模板——能看图的智能体用它当 VLM。",
    {"out_dir": "拆解输出目录（必填）"},
    op_review_tasks,
    "tasks_file/answers_file/high_priority_shots",
    schema={"out_dir": _p("string", "拆解输出目录", required=True)},
))
_register(Op(
    "apply_review",
    "把看图复核的答案并入结论，重写 breakdown.json 和报告。",
    {"out_dir": "拆解输出目录（必填）", "answers_file": "答案文件，默认 <out_dir>/review_answers.json",
     "by": "复核者名字", "lang": "报告语言 zh / en"},
    op_apply_review,
    "summary/shots[]/low_confidence_shots",
    schema={
        "out_dir": _p("string", "拆解输出目录", required=True),
        "answers_file": _p("string", "答案文件；默认 <out_dir>/review_answers.json"),
        "by": _p("string", "复核者名字，写进报告"),
        "lang": _p("string", "报告语言", enum=list(LANGS)),
    },
))
_register(Op(
    "find_moments",
    "找特殊时刻（魔术揭秘、反转、高潮、穿帮）。没配 VLM 时要调两次：第一次 waiting，填完答案再调。",
    {"out_dir": "拆解输出目录（必填）", "vlm": "是否用已配置的 VLM 自动作答，默认 false",
     "redo": "是否丢掉上次的答案重找，默认 false"},
    op_find_moments,
    "status/count/items[]/waiting",
    schema={
        "out_dir": _p("string", "拆解输出目录", required=True),
        "vlm": _p("boolean", "是否用已配置的 VLM 自动作答", default=False),
        "redo": _p("boolean", "是否丢掉上次的答案重找", default=False),
    },
))
_register(Op(
    "correct_shot",
    "用户指出判错时改结论，并记进记忆。",
    {"out_dir": "拆解输出目录（必填）", "shots": "镜头编号，如 \"3,5\" 或 shot_003",
     "label": "正确的底层类别", "real": "是否用了用户真实素材，yes / no",
     "start": "时间段起点（秒）", "end": "时间段终点（秒）", "note": "用户的原话或理由"},
    op_correct_shot,
    "summary/shots[]",
    schema={
        "out_dir": _p("string", "拆解输出目录", required=True),
        "shots": _p("string", "镜头编号，如 \"3,5\" 或 shot_003；all 表示整条"),
        "label": _p("string", "正确的底层类别"),
        "real": _p("string", "是否用了用户真实素材", enum=["yes", "no"]),
        "start": _p("number", "时间段起点（秒）"),
        "end": _p("number", "时间段终点（秒）"),
        "note": _p("string", "用户的原话或理由"),
    },
))
_register(Op(
    "plan_remake",
    "按用户要用的视频模型出复刻方案（报告第二部分）。",
    {"out_dir": "拆解输出目录（必填）", "model": "模型 id 或名称", "mode": "match / ai / shoot",
     "generate": "ai 只生成 AI 镜头，all 整条生成", "strategy": "auto / edit / remix / keyframes / frames / text"},
    op_plan_remake,
    "remake_plan/checks/plan_output",
    schema={
        "out_dir": _p("string", "拆解输出目录", required=True),
        "model": _p("string", "模型 id 或名称，用 list_models 查"),
        "mode": _p("string", "复刻方式", enum=["match", "ai", "shoot"]),
        "generate": _p("string", "生成范围", enum=["ai", "all"]),
        "strategy": _p("string", "AI 视频生成模态",
                       enum=["auto", "edit", "remix", "keyframes", "frames", "text"]),
    },
))
_register(Op(
    "storyboard_export",
    "把拆解结果导出成影棚认得的锁定分镜 storyboard.json（Octop 的结构化分镜交接）。",
    {"out_dir": "拆解输出目录（含 breakdown.json，必填）", "capsule_root": "影棚仓库路径（可选）",
     "lang": "分镜语言 zh / en，默认 zh", "keep_source_text": "是否保留原片字幕/画面文案，默认 false"},
    op_storyboard_export,
    "path/output_path/capsule_root/scene_count",
    schema={
        "out_dir": _p("string", "拆解输出目录（decompose 的 -o，含 breakdown.json）", required=True),
        "capsule_root": _p("string", "capsule-cinema 仓库路径；默认取 prefs / $CAPSULE_CINEMA_ROOT"),
        "lang": _p("string", "分镜提示词语言", default="zh", enum=list(LANGS)),
        "keep_source_text": _p("boolean", "是否把原片的字幕和画面文案写进提示词（可能含个人信息，默认 false）", default=False),
    },
))
_register(Op(
    "list_models",
    "列出能力地图里的生成模型（复刻方案按模型的限制来排）。",
    {"category": "video / image / character，留空给全部"},
    op_list_models,
    "models[]",
    schema={"category": _p("string", "模型类别", enum=["video", "image", "character"])},
))
_register(Op(
    "get_prefs",
    "看用户偏好和记住了什么。",
    {},
    op_get_prefs,
    "prefs/memory[]",
))
_register(Op(
    "set_pref",
    "设置一项偏好（默认引擎、是否开 VLM、报告语言等）。",
    {"key": "偏好名（必填）", "value": "偏好值，传 null 表示清除"},
    op_set_pref,
    "key/value/prefs",
    schema={
        "key": _p("string", "偏好名：engine / vlm / env_file / stems / reviewer / ocr_lang / asr_lang / capsule_root / lang",
                  required=True),
        "value": _p("string", "偏好值；不传表示清除"),
    },
))
_register(Op(
    "capabilities",
    "这次运行环境的能力：ffmpeg、OCR、ASR、VLM、capsule-cinema 是否就绪。",
    {"capsule_root": "capsule-cinema 仓库路径（可选）"},
    op_capabilities,
    "ffmpeg/ocr/asr/vlm/capsule_cinema_root",
    schema={"capsule_root": _p("string", "capsule-cinema 仓库路径")},
))
_register(Op(
    "install_extras",
    "在当前 Python 环境安装可选依赖（ocr / asr），供一键安装按钮使用；只能装白名单里的名字。",
    {"extras": "要装的依赖，ocr / asr，逗号分隔；默认两个都装"},
    op_install_extras,
    "extras/installed/steps/python",
    schema={"extras": _p("string", "要装的依赖名（ocr / asr，逗号分隔）", default="ocr,asr")},
))


def list_operations() -> list[dict[str, Any]]:
    return [op.describe() for op in OPERATIONS.values()]


def load_env_once() -> None:
    """把 VLM 等配置从 env 文件读进进程环境（只做一次）。

    CLI 在 `cli.py` 的 `_env()` 里做这件事，所以 `rea-video api <op>` 看得见配置。
    MCP 服务不走 CLI：它直接调 `api.call()`，于是以前只能看到进程启动时自带的
    环境变量，`capabilities` 永远报「没配 VLM」，`start_breakdown` 带 `vlm=true`
    直接被拒——用户明明在 `.env` 里配好了。

    这里补上同一套规则：仓库根的 `.env`，加上 `prefs` 里的 `env_file`（优先）。
    已有环境变量优先（`load_env_files` 的语义），所以显式传入的变量不会被覆盖。
    """
    global _env_loaded
    if _env_loaded:
        return
    _env_loaded = True
    try:
        from .memory import pref
        from .util import load_env_files
    except Exception:  # noqa: BLE001 - 读不到偏好就不读文件，不能让契约层起不来
        return
    files: list[Path] = [project_root() / ".env"]
    env_file = pref("env_file")
    if env_file:
        path = Path(str(env_file)).expanduser()
        if path.is_file():
            files.insert(0, path)
    load_env_files(files)


def call(op_name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """调一个操作，返回统一信封。名字不存在也是一封带错误码的信封。"""
    load_env_once()
    op = OPERATIONS.get(op_name)
    if op is None:
        return error_envelope(op_name, ApiError(
            E_INVALID_ARG,
            U(f"没有这个操作：{op_name}。可用：{', '.join(OPERATIONS)}",
              f"unknown operation: {op_name}. Available: {', '.join(OPERATIONS)}"),
            operation=op_name, available=list(OPERATIONS)))
    return envelope(op_name, lambda: op.fn(validate_params(op, params or {})))


def exit_code_for(result: dict[str, Any]) -> int:
    """从信封反推进程退出码（CLI 用）。"""
    if result.get("ok"):
        return EXIT_OK
    code = ((result.get("error") or {}).get("code")) or E_FAILED
    return _EXIT_BY_CODE.get(code, EXIT_FAILED)
