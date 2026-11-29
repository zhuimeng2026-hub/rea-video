#!/usr/bin/env python3
"""rea-video 的 MCP 服务（stdio）：把对外接口契约暴露给其他智能体。

这个文件只是一层薄适配：操作名、参数、返回格式和错误码都定义在 `rea_video/api.py`，
CLI（`rea-video api <op>`）和这里共用同一份契约，改一处两边同时生效。

工具名 = 契约里的操作名，一一对应：

  probe_video      读容器元数据 / 来源线索（快）
  start_breakdown  启动完整拆解（后台跑，返回 job_id）
  get_job          查后台任务进度
  list_jobs        列出所有后台任务
  cancel_job       停掉后台任务
  get_breakdown    读拆解结果摘要
  list_pack        列出拆片包里的文件
  get_pack         读拆片包里的一个文件
  review_tasks     生成看图复核任务
  apply_review     并入看图复核答案
  find_moments     找特殊时刻
  correct_shot     改判并记入记忆
  plan_remake      出复刻方案
  list_models      列出生成模型
  get_prefs        看偏好和记忆
  set_pref         设置偏好
  capabilities     看运行环境能力

返回统一是一层信封：成功 `{"ok": true, "op": ..., "data": {...}}`，
失败 `{"ok": false, "op": ..., "error": {"code": ..., "message": ...}}`。
错误码是稳定的（invalid_argument / not_found / unsupported / failed / timeout / internal_error），
调用方按 code 分支，不要去匹配 message 的文字。

调试用：.venv/Scripts/python.exe scripts/rea_video_mcp.py
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Annotated, Any, TypedDict

# 允许从仓库外直接跑这个脚本：把仓库根加进 sys.path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp.server import MCPServer  # noqa: E402
from mcp.server.mcpserver.server import ToolError  # noqa: E402
from pydantic import Field  # noqa: E402

from rea_video import api  # noqa: E402


class Envelope(TypedDict):
    """工具的返回形状（和 CLI 的 `rea-video api` 输出的信封一致）。"""

    ok: bool
    op: str
    data: dict[str, Any]

mcp = MCPServer(
    name="rea-video",
    description="Reverse-engineer videos shot by shot: live action / AI / code render / mixed, "
                "with a remake plan. 逆向拆解视频：逐镜头判断实拍 / AI / 代码渲染，并给出复刻方案。",
    instructions=(
        "Typical flow: probe_video to check the file, start_breakdown to run a full breakdown "
        "(returns a job_id; poll get_job until it is completed), then get_breakdown for the summary "
        "and list_pack / get_pack to read the breakdown pack topic by topic. "
        "If you can look at images, run review_tasks, fill review_answers.json, then apply_review. "
        "Every tool returns a JSON envelope: {ok, op, data} or {ok, op, error:{code, message}}."
    ),
)

# 参数类型 -> pydantic 注解
_PY_TYPES: dict[str, Any] = {
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": float,
    "array": list,
}


def _tool_for(op_name: str):
    """把契约里的一个操作包成 MCP 工具函数。

    工具的输入 schema 由契约里的参数类型生成，所以模型看到的就是契约本身
    （参数名、类型、必填项、说明），不会有一份单独的、容易和契约走偏的副本。
    """
    op = api.OPERATIONS[op_name]
    params: list[inspect.Parameter] = []
    for name, spec in op.schema.items():
        py_type = _PY_TYPES.get(spec.get("type", "string"), str)
        default: Any = inspect.Parameter.empty
        if not spec.get("required"):
            default = spec.get("default")
            if default is None and spec.get("type") == "array":
                default = []
            if default is None and spec.get("type") == "boolean":
                default = False
        params.append(inspect.Parameter(
            name,
            inspect.Parameter.KEYWORD_ONLY,
            default=default,
            annotation=Annotated[py_type, Field(description=spec.get("description", name))],
        ))

    def _call(**kwargs: Any) -> Envelope:
        result = api.call(op_name, kwargs)
        if not result.get("ok"):
            # ToolError 让模型看到具体原因（而不是笼统的 "Error executing tool"），
            # 并且不会在服务端打整段 traceback。
            err = result.get("error") or {}
            code = err.get("code", api.E_FAILED)
            message = err.get("message", "")
            raise ToolError(f"[{code}] {message}")
        return result  # type: ignore[return-value]

    _call.__name__ = op_name
    _call.__doc__ = op.summary + (f"\n\nReturns: {op.returns}" if op.returns else "")
    _call.__signature__ = inspect.Signature(params, return_annotation=Envelope)
    return _call


for _op_name in api.OPERATIONS:
    mcp.add_tool(_tool_for(_op_name), name=_op_name, description=api.OPERATIONS[_op_name].summary)


if __name__ == "__main__":
    mcp.run(transport="stdio")
