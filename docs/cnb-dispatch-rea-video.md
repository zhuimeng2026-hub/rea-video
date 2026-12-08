@npc/CodeBuddy(deepseek-v4.1-flash)

## 背景

本仓库 `rea-video`（逐镜拆解）与 `capsule-cinema`（胶囊影 studio，分镜生成 / 配音 / 字幕 / 出片）
是 Octop-electron（统筹层）下的**两个独立下级应用**。2026-12-08 核实了两者之间的全部交接面。

**上游已完成的（Octop-electron 仓，本派单无需重做）**：
Octop 侧交接已支持传结构化分镜 —— `capHandoff.ts` 新增 `storyboardPath` 入参，
并通过**新 MCP 工具 `storyboard_export`**（payload `{ out_dir }`）调用本仓库导出分镜。
→ **本仓库必须提供这个 `storyboard_export` 操作**，否则 Octop 侧只能降级回「传一句文本」。

**规格全文在 Octop-electron 仓**（本派单的权威依据，请先读）：
- `docs/rea-video-capsule-cinema-handoff.md` —— 交接面全貌
- `docs/cnb-handoff-rea-video-capsule-gaps.md` —— **逐条规格**（本派单对应其中的 A / D / E 节）

### 实测证据（已核实到行号，非推测）

**① 交接的关键契约在 `rea_video/integrations/capsule_cinema.py`**
- `HANDOFF_SCHEMA = "rea_video.remake_handoff.v1"` —— **line 256**
- 写 handoff 文件 —— **line 296**
- `export_capsule_analysis()` —— **line 59-213**，产出影棚**自己认得**的契约结构
  （`segments[]` / `capsule_recipe` / `content_scope`），R2 胶囊草稿路线正在用它。

**② 影棚已有的「锁定分镜」读取契约（本仓库产出必须对齐它）**
影棚 `lib/video_workflows/general_video/flow.py`：
- `:258-275` `_load_locked_storyboard()` —— 校验存在的 `.json`、≤ 5 MiB（`MAX_LOCKED_STORYBOARD_BYTES`）
- `:465-471` 有 `locked_storyboard_path` 就 `🔒 读取服务器锁定分镜，跳过 Agno 规划器`
- `:434` `locked_storyboard_path` ← `kwargs.get('storyboard_path')`

**③ 影棚的 schema 校验会因版本漂移直接报错**
影棚 `lib/src/remake_assembly.py:42` 的 `load_handoff()`：
```python
raise AssemblyError(f"{path}: unknown handoff schema {data.get('schema')!r}; update rea-video and Capsule Cinema")
```
→ schema 常量在两仓各写一份（**line 256** vs 影棚 **line 27**），**漏改一边就 AssemblyError**。

**④ 两个 runner 能力不对齐 → 付费任务中断后重跑会重复付费**
- 本仓库 `rea_video/integrations/run_remake.py`：**不支持 `task_id` 断点续跑**
- 影棚 `lib/src/remake_runner.py`：**支持** —— `task_fingerprint()`（`:83-86`）、
  `resume_task_id`（`:178-182`）、`keep_task()` 任务创建即落盘（`:166-168`）

## 任务范围

### A. 产出结构化分镜 JSON（★ 最高优先级，上游在等这个）

| # | 内容 | 落点 |
|---|---|---|
| A1 | 新增 `storyboard_export` 操作：把 `breakdown.json` 的逐镜事实（时长、景别、机位、切点、字幕、音频）导出成**影棚认得的 `storyboard.json` 结构** | 新文件 `rea_video/integrations/storyboard.py` |
| A2 | **复用而不是重造**：影棚的分镜结构契约在 `flow.py:258-360` 的 `_load_locked_storyboard()`；**先读它**，按它的字段产出 | 读影棚 `flow.py:258-360` |
| A3 | ★ **复用 `export_capsule_analysis()`**（`capsule_cinema.py:59`）—— 它**已经**产出影棚自己认得的契约结构。**不要新造一套 JSON 契约**，扩展它即可 | `capsule_cinema.py:59-213` |
| A4 | 暴露为 MCP 操作 **`storyboard_export`**，payload `{ out_dir }`，返回**绝对路径**（`path` 或 `output_path`），供 Octop 侧读取 | `rea_video/api.py` 的 `OPERATIONS` 字典 |
| A5 | 落盘位置：写到**影棚的 `output/` 下**（影棚只肯在自己 `output/` 里读；且 Octop 侧有路径守卫会校验 `output/` 前缀），文件名 `storyboard.json` | 参照 `build_remake_jobs()` 的 `run_dir` 构造（`capsule_cinema.py:233`） |
| A6 | 同时提供 CLI 子命令 `rea-video storyboard-export <breakdown.json> -o <out.json>`，便于手工验证 | `rea_video/cli.py` |

> **A4/A5 是上游对接的硬要求**：Octop 侧已经按
> 「MCP 工具名 `storyboard_export`、payload `{ out_dir }`、返回绝对路径、
> 路径含 `output/` 且以 `storyboard.json` 结尾」实现。若你选别的契约，请**明确说明**，
> 否则两侧对不上。

### D. G3 —— handoff schema 版本协商

| # | 内容 | 落点 |
|---|---|---|
| D1 | 定**版本协商规则**：新增版本时**影棚先兼容旧版本**，rea-video 后发新版本 | `capsule_cinema.py:256` 附近 |
| D2 | 写 handoff 时把支持版本写进文件（`schema` 保留 + 新增 `schema_compat`），让消费方能自省 | `capsule_cinema.py:296` |
| D3 | 加**最小单测**：用影棚侧的 schema 串校验，确认不会因版本漂移而误报 | 本仓库测试目录 |

> ⚠️ **不要让两边共享一个 Python 包** —— 两个仓库是独立发行物，
> 跨仓装依赖会破坏「组件可独立更新」的约定。
> 正确做法是**版本协商 + 兼容已知版本集合**（影棚侧实现由另一派单负责）。

### E. G4 —— runner 断点续跑对齐

| # | 内容 | 落点 |
|---|---|---|
| E1 | 补上断点续跑，与影棚版对齐：`task_fingerprint()` 同算法（引擎 + 参数的 sha256）、`results.json` 存 `task_id` 与 `task_fingerprint`、命中则传 `resume_task_id` | `rea_video/integrations/run_remake.py` |
| E2 | 引擎工具支持 `on_task_id` 回调时，**任务创建即落盘** `task_id`（影棚版 `keep_task()` 的做法，`remake_runner.py:166-168`），避免崩溃丢失付费结果 | 同上 |
| E3 | 在 `docs/capsule-cinema.md` 明确写出「付费任务请优先用影棚版 runner」，或改写为「两版能力已对齐」 | `docs/capsule-cinema.md` |
| E4 | 加**断点续跑一致性测试**：同一份 jobs.json，产出的 `results.json` 键名与 `task_id` 落盘时机与影棚版一致 | 本仓库测试目录 |

## 执行顺序

```
第一批（优先）  A1–A6  storyboard_export + storyboard-export CLI
第二批          D1–D3  G3 schema 版本协商
第三批          E1–E4  G4 runner 断点续跑对齐
```

## ⚠️ 请开好权限

**需要 bot 具备向目标分支推送代码的权限。**

请确认以下状态：

- 你的工作分支已存在且 SHA 可解析（可直接 `git fetch origin` 后从它起）：
  - 仓库 `mengxa.com/rea-video`
  - 分支 `feature/rea-video-capsule-handoff`
  - SHA `6a907059fc69`
- 起点是本仓的 `develop`（CNB 上 `develop` = `6a907059fc69`）；
  新工作请先执行 `git fetch origin && git merge origin/develop`
- 若推新分支，确保具备该分支写权限；**不要直接推 `develop`**
- 推送后**回帖说明分支名与提交号**，便于复核

> **注意**：本仓在 CNB 上只有 `main` 与 `develop`，**没有 `main` 之外的默认分支**，
> `develop` 是开发基线。

## 验收

| # | 用例 | 判定 |
|---|---|---|
| 1 | `rea-video storyboard-export <breakdown.json>` | 产出 `storyboard.json`，每镜 `duration` 与 `breakdown.json` 的 `shots[].duration` **逐条相等** |
| 2 | MCP 调用 `storyboard_export`（payload `{ out_dir }`） | 返回**绝对路径**，且路径在影棚 `output/` 下、以 `storyboard.json` 结尾 |
| 3 | 把该 JSON 喂给影棚 `produce_video(storyboard_path=…)`（**无 capsule**） | 影棚产出的工作区分镜与传入一致，**不是 LLM 重排的结果** |
| 4 | G3：用影棚侧的 schema 串校验 | 不因版本漂移误报；本仓单测通过 |
| 5 | G4：中断后重跑 | `results.json` 里 `task_id` 被复用，**不重复提交付费任务** |

**本地只做冒烟**：改动文件的 lint + typecheck、**相关单文件用例**。
**全量测试交 CI，不要在本地跑全量。**

## 可直接采纳的参考实现

- 本仓库已有的结构化导出：`rea_video/integrations/capsule_cinema.py:59-213`
  （`export_capsule_analysis()`）—— **A3 复用它**
- 影棚的锁定分镜读取契约：影棚 `lib/video_workflows/general_video/flow.py:258-360`
  —— **A2 按它产出，不要另立标准**
- 影棚的断点续跑实现：影棚 `lib/src/remake_runner.py:83-86`、`166-182`
  —— **E1 照它对齐**
