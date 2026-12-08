# capsule-cinema 对接

`remake`、`remake-run`、`assemble` 会调用 `<capsule-root>/scripts/remake_reference.py`，`capsule-draft` 会用 **capsule-cinema 自己的 Python 环境**运行 `rea_video/integrations/to_capsule.py`（读取它的 `.env`）。解释器按 `--python` > `$CAPSULE_CINEMA_PYTHON` > `<capsule-root>/.venv/bin/python` 的顺序找。rea-video 本身只依赖 numpy/opencv/pillow/pyyaml。

```bash
CC=~/code/github/capsule-cinema          # capsule-cinema 仓库

# 1) 拆解（建议开 VLM，复用 capsule-cinema 的 Gemini 配置）
rea-video --env-file $CC/.env decompose ref.mp4 -o out/ref --vlm

# 2a) 生成胶囊草稿（不改 capsule-cinema 代码；通过 tool_factory 注入 rea-video 的拆解结果）
rea-video capsule-draft out/ref/breakdown.json \
    --capsule-root $CC --capsule-name my_ref_remake            # 加 --write-capsule 才落盘到 capsules/

# 2b) 复刻：按意图和模型出方案 → 生成任务 → 调 capsule-cinema 生成 → 按原时间线拼回并出对比片
rea-video plan out/ref --model seedance-2.5               # 读 out/ref/remake/intent.yaml；最终提示词放 remake/prompts.json
rea-video remake-plan out/ref/breakdown.json --capsule-root $CC
rea-video remake-run out/ref/remake/jobs.json --dry-run   # 先看任务
rea-video remake-run out/ref/remake/jobs.json             # 真正调用（会产生费用）
rea-video assemble out/ref/breakdown.json out/ref/remake/results.json
```

- 生成的镜头：一个生成单元的每次调用一个任务，输入方式照方案（参考原片视频 / 每镜一张原片关键帧 / 首尾帧 / 纯文字），提示词用 `remake/prompts.json` 里的最终版；方案检查有错误时不出任务。
- 静态图推拉、静帧：不调模型，`assemble` 用测得的缩放/平移参数在本地重建。
- 代码渲染、录屏镜头：默认保留原片（`keep_original`），重建请按报告中的文字轨/版式用 Remotion 实现。
- 只跑一部分：`remake-run ... --only G2`（生成单元），或 `--only 2,5` / `--only shot_002`（包含这些镜头的单元）。有镜头没生成出视频时，命令以非 0 退出，失败详情在 results.json。
- capsule-cinema 不在默认路径（`~/code/github/capsule-cinema`）时，用 `rea-video prefs capsule_root <路径>` 设一次；或者每次都带 `--capsule-root`，`remake-run` 要和 `remake-plan` 一致；jobs.json 里记录的路径对不上会拒绝执行。

## 结构化分镜交接（storyboard_export）

Octop 等统筹层可以把逐镜事实直接交给影棚，省掉 LLM 重新规划分镜：

```bash
# MCP 工具名 storyboard_export，payload 只需 { out_dir }；CLI 等价写法：
rea-video api storyboard_export --out_dir out/ref --capsule_root $CC
# 也支持手工验证：
rea-video storyboard-export out/ref/breakdown.json -o $CC/output/ref/storyboard.json
```

返回的 `path` / `output_path` 是绝对路径，落在 `$CC/output/rea_storyboard_<名字>_<hash>/storyboard.json`，
符合影棚只在自己 `output/` 下读、Octop 侧校验 `output/` 前缀的约定。把该路径作为
`produce_video(storyboard_path=...)` 传入，影棚会走「锁定分镜」路线：读出我们导出的镜头，跳过 Agno 规划器，
不再由 LLM 重排时长/景别/切点。文档结构是影棚 `flow.py::_load_locked_storyboard()` 认的那套
（`storyboard[]` / `planning_results` / `reference_design`），逐镜事实复用 `export_capsule_analysis()`，不另立契约。

## 付费任务与断点续跑

`rea-video remake-run` 与影棚 `lib/src/remake_runner.py` 的断点续跑能力已对齐：两者用同一套
`task_fingerprint()`（引擎 + 参数的 sha256，忽略 `output_dir`），`results.json` 在任务创建的瞬间就写入
`task_id` 与 `task_fingerprint`（引擎工具支持 `on_task_id` 回调时）。中断后重跑，若指纹一致就把
`task_id` 作为 `resume_task_id` 传回引擎，**不会重复提交付费任务**。

为了让两版能互相续跑，两边各自保留一份 `HANDOFF_SCHEMA` 字符串（`rea_video.remake_handoff.v1`）——
两个仓库是独立发行物，不共享 Python 包。版本升级顺序固定：**影棚先兼容旧版本，rea-video 后发新版本**；
handoff 文件里同时写 `schema` 和 `schema_compat`（支持版本列表），消费方据此自省，避免版本漂移时直接 AssemblyError。

> 如果 remake-run 走的是影棚 `scripts/remake_reference.py run` 那条通道，付费任务请优先用影棚版 runner
> （`lib/src/remake_runner.py`），它和这里的 rea-video runner 能力一致且在影棚自己的环境里跑。

