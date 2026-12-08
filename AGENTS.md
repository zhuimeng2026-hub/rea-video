# rea-video：给 Agent 的说明

- 第一次使用：运行 `bash scripts/install_skill.sh`（安装 CLI 并把 skill 链接到常见 agent 目录；需要 ffmpeg、Python ≥ 3.10），再 `rea-video --help` 确认。
- 用户要拆解视频、判断制作方式、标真实素材、拆音乐音效、复刻时，**先读 `skills/rea-video/SKILL.md`**，按里面的流程做，并复核低置信镜头。
- 别的智能体要直接调本工具时：接口契约在 `rea_video/api.py`，用法见 `docs/api.md`。
  两种入口共用这份契约——MCP 服务 `scripts/rea_video_mcp.py`（工具名 = 操作名），CLI `rea-video api <op>`。
  改契约只改 `rea_video/api.py` 一个地方，两个入口自动同步。
- 仓库分工：
  - `skills/rea-video/`：给 agent 用的 skill（流程 + references），只写怎么用，不放开发文档
  - `rea_video/`：CLI 和拆解逻辑；模型能力地图在 `rea_video/capabilities/`，capsule-cinema 对接脚本在 `rea_video/integrations/`，对外接口契约在 `rea_video/api.py`
  - `docs/`：给人看的文档；`docs/dev/` 是开发文档（扩充评测集、加拍法维度）
  - `eval/`：本地评测集（只有 `eval/RESULTS.md` 进仓库）；`tests/`：本地测试；两者都在 .gitignore 里，不进仓库
- 开发约定：
  - 开发环境：`pip install -e ".[ocr,dev]"`（dev 带 pytest 和 jsonschema，测试和能力地图校验要用）
  - 规则改动后跑 `python3 -m pytest -q` 和 `rea-video eval eval/labels.yaml` / `eval/holdout*.yaml`，结果更新到 `eval/RESULTS.md`
  - 能力地图改完跑 `python3 scripts/validate_capabilities.py --matrix`
- 后台任务（`start_breakdown` / `get_job`）的状态**以日志尾部的最终 JSON 和产物目录为准**，
  不以子进程 PID 是否存活为准：MCP server 重启后监视线程会消失，PID 也可能与任务脱钩。
  PID 只作辅助信号——只有「日志有最终 JSON」或「产物齐全」才判 `completed`。
- 不要提交任何密钥；VLM 配置通过 `--env-file` 读取。
