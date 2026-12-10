# 对外接口（给其他智能体调用）

rea-video 是命令行工具，agent 通常按 [SKILL.md](../skills/rea-video/SKILL.md) 的流程去跑它。
但有些智能体更希望能**直接调工具**，而不是靠解析命令行输出——这份文档讲的就是那层接口。

两种入口，同一份契约：

| 入口 | 怎么用 | 适合谁 |
| --- | --- | --- |
| **MCP 服务**（stdio） | 注册成 MCP server，工具名 = 操作名 | 支持 MCP 的智能体（WorkBuddy、Claude Code、Octop 等） |
| **CLI** | `rea-video api <op> --参数 值` | 脚本、管道、不支持 MCP 的环境 |

**契约只有一份**，定义在 [`rea_video/api.py`](../rea_video/api.py)：操作名、参数类型、返回结构、错误码。
两个入口都从那里取，所以不存在「MCP 叫 A、CLI 叫 B」这种事。改契约只要改一个文件。

---

## 为什么两个都留，优先用 MCP

集成成本上 **MCP 更高**（要装 `mcp` SDK、要注册配置），调用稳定性上 **MCP 更好**。综合下来推荐 MCP，理由：

1. **调用更稳**：MCP 的工具 schema 由契约生成（参数名、类型、必填项、说明），模型传参前就被校验，
   错了当场返回「哪个参数不对」，而不是跑出一条命令失败再从 stderr 里猜原因。CLI 这边参数是自由字符串，
   类型错误只能在函数内部才发现。
2. **不用解析输出**：MCP 直接返回结构化 JSON（`structured_content`），不用从 stdout 里抠 JSON。
   CLI 也返回 JSON，但参数要自己拼、退出码要自己判。
3. **长任务不占连接**：完整拆解要几分钟，走 `start_breakdown` → `get_job` 两步，
   中途连接断了也不影响任务（任务记录落在 `.mcp_jobs/`）。
4. **CLI 仍然保留**：调试最方便——一条命令就能看某个操作返回什么，不用起服务；
   也能直接进管道。`rea-video api list` 打印全部操作和参数。

> MCP 依赖（`mcp>=2`）是**可选依赖**，不装也能用 CLI 和本仓库原有的所有功能。
> `rea-video api` 不依赖任何新东西。

---

## 返回格式

所有接口都返回同一层信封。

成功：

```json
{
  "ok": true,
  "op": "get_breakdown",
  "data": { "summary": {...}, "shots": [...], "artifacts": {...} }
}
```

失败：

```json
{
  "ok": false,
  "op": "get_breakdown",
  "error": {
    "code": "not_found",
    "message": "目录里没有 breakdown.json：C:\\rea-video\\out",
    "details": { "out_dir": "C:\\rea-video\\out" }
  }
}
```

MCP 里失败会变成 `isError=true`，`message` 前面带错误码：`[not_found] 目录里没有 breakdown.json：...`。

**按 `code` 分支，不要去匹配 `message` 的文字**——文字会随语言变（`--lang en` 时是英文）。

### 错误码

| code | 什么意思 | CLI 退出码 |
| --- | --- | --- |
| `invalid_argument` | 参数不合法：缺必填、类型不对、不在允许范围 | 2 |
| `not_found` | 文件 / 目录 / job 不存在 | 3 |
| `unsupported` | 环境不支持：没装 ffmpeg、缺可选依赖、能力地图里没这个模型 | 4 |
| `failed` | 执行失败（工具报错、退出码非 0） | 1 |
| `timeout` | 超时 | 1 |
| `internal_error` | 未预期的异常（带 traceback 摘要） | 1 |

---

## 操作一览

18 个操作。`rea-video api list` 或 MCP 的 `tools/list` 能拿到同样的信息（含完整参数类型）。

### 拆解

| 操作 | 作用 |
| --- | --- |
| `probe_video` | 读容器元数据和来源线索。快，不做拆解——先用它确认文件能读。 |
| `start_breakdown` | 启动完整拆解（后台跑）。返回 `job_id` 和 `cache_dir`。 |
| `get_job` | 查任务状态、进度、各步缓存命中情况、摘要、已产出的文件。 |
| `list_jobs` | 列出用户发起的后台任务；`include_test=true` 时连仓库自测任务一起列。 |
| `cancel_job` | 停掉正在跑的任务。 |
| `get_breakdown` | 读拆解结果摘要（结论、逐镜分类和置信度、复刻方案、产物路径）。 |
| `list_pack` | 列出拆片包里的文件和大概 token 数。 |
| `get_pack` | 读拆片包里的一个文件。 |
| `capabilities` | 看这次环境有没有 ffmpeg / OCR / ASR / VLM。 |
| `install_extras` | 在本机 Python 环境装可选依赖：`extras=ocr,asr`（默认）。只接受白名单名字，不接任意命令；受管组件里 pip 被剔除时先自动 `ensurepip`。装完复核模块，失败返回稳定 `code`。 |

### 缓存

| 操作 | 作用 |
| --- | --- |
| `cache_info` | 看拆解目录的中间结果缓存：人声分离 / 语音识别 / 整片 OCR 各自是否已缓存、什么时候写的、占多少空间。 |
| `cache_clear` | 删掉 `.cache/`（只删中间结果，产物照旧留着），返回释放的字节。 |

### 复核与纠错

| 操作 | 作用 |
| --- | --- |
| `review_tasks` | 生成逐镜看图的任务和答案模板（能看图的智能体用它当 VLM）。 |
| `apply_review` | 把看图复核的答案并入结论，重写报告。 |
| `find_moments` | 找特殊时刻（魔术揭秘、反转、高潮、穿帮）。 |
| `correct_shot` | 用户指出判错时改结论，并记进记忆。 |

### 复刻

| 操作 | 作用 |
| --- | --- |
| `plan_remake` | 按指定视频模型出复刻方案（报告第二部分）。 |
| `list_models` | 列出能力地图里的生成模型。 |
| `storyboard_export` | 把拆解结果导出成影棚认得的锁定分镜 storyboard.json（给 Octop 的结构化分镜交接）。 |

### 偏好

| 操作 | 作用 |
| --- | --- |
| `get_prefs` | 看用户偏好和记住了什么。 |
| `set_pref` | 设置一项偏好。 |

---

## 典型流程

```text
probe_video          确认文件能读
      ↓
start_breakdown      → job_id（后台跑，几分钟）
      ↓
get_job              轮询到 completed / failed
      ↓
get_breakdown        结论 + 逐镜分类 + 置信度 + 复刻方案
      ↓
list_pack → get_pack  按主题逐层读拆片包，省 token
      ↓
review_tasks → apply_review   能看图的话，做一轮复核并入
```

---

## 用法

### CLI

```bash
# 列出全部操作和参数
rea-video api list

# 调一个操作；参数是 --key value 或 --key=value
rea-video api probe_video --video_path ~/Movies/ref.mp4
rea-video api get_breakdown --out_dir out/ref
rea-video api get_pack --out_dir out/ref --topic video/timeline.md
rea-video api start_breakdown --video_path ~/Movies/ref.mp4 --out_dir out/ref --lang zh --vlm false

# 布尔参数：--flag 相当于 --flag true
rea-video api capabilities
```

输出一段 JSON 到 stdout，退出码见上面的错误码表（成功是 0）。

### MCP

把服务注册到智能体的 MCP 配置里：

```json
{
  "mcpServers": {
    "rea-video": {
      "command": "/abs/path/to/rea-video/.venv/bin/python",
      "args": ["/abs/path/to/rea-video/scripts/rea_video_mcp.py"]
    }
  }
}
```

Windows 上 `command` 是 `.venv\Scripts\python.exe`。

注册完先确认一下：

```bash
.venv/Scripts/python.exe scripts/rea_video_mcp.py   # 直接跑会等 stdio 输入，正常
```

工具名就是操作名，参数 schema 自动生成：

```json
{
  "name": "start_breakdown",
  "description": "启动一次完整拆解（后台跑，几分钟）。返回 job_id，用 get_job 查进度。",
  "inputSchema": {
    "properties": {
      "video_path":  {"description": "视频路径（绝对路径，或相对项目根目录）", "type": "string"},
      "out_dir":    {"description": "输出目录；默认 out/<视频名>", "type": "string"},
      "lang":       {"description": "报告语言", "type": "string", "enum": ["zh", "en"], "default": "zh"},
      "vlm":        {"description": "是否启用多模态模型看画面（需要已配置的 VLM）", "type": "boolean", "default": false},
      "no_cache":   {"description": "不复用上次的中间结果（人声分离 / 语音识别 / 整片 OCR），全量重算", "type": "boolean", "default": false},
      "extra_args": {"description": "额外的 decompose 参数，例如 [\"--no-stems\"]", "type": "array"}
    },
    "required": ["video_path"]
  }
}
```

---

## 约定

- **路径**：绝对路径最稳。相对路径按**项目根**解析（不是当前工作目录——调用方的工作目录通常是未知的）。
- **out_dir**：指 decompose 的输出目录（`-o`），里面是 `breakdown.json`、`report.html`、`VIDEO.md`、`video/` 等。
- **不返回大文件**：`get_breakdown` 只给摘要和逐镜的紧凑列表，不返回几十万字的 `breakdown.json` 全文；
  要细节用 `get_pack` 按主题读拆片包（`video/timeline.md`、`video/sound.md` 等）。
- **长任务**：`start_breakdown` 立刻返回 `job_id`，拆解在后台跑。任务状态存在 `.mcp_jobs/`（已 gitignore）。
  状态判定以**日志尾部的最终 JSON**和**产物目录完整性**为准，不依赖子进程 PID 是否存活：
  MCP server 重启后监视线程会消失，子进程可能还在跑，PID 也可能被复用。
  `get_job` / `list_jobs` 每次查询都会按这套证据推导并幂等回写，因此重启前后结论一致。
  只有日志无最终 JSON、产物也不完整、且 PID 已死时才判 `failed`。
- **拆解历史只列真实任务**：`list_jobs` 默认只返回用户任务，仓库自带的冒烟测试任务不出现在 UI 的
  「拆解历史」里；每条记录带 `kind`：`user`（用户任务）/ `test`（仓库自测任务）。
  传 `include_test=true` 时两类都返回，供开发者排查。存量记录没有 `kind` 字段，按路径分段回推：
  `video` 路径里含 `docs/cases/videos` 段，或 `out` 落在仓库 `out/` 下且目录名含 `smoke`，判为 `test`；
  其余判为 `user`。判据不看文件名是否含中文，也不要求路径在当前仓库目录下——用户可能传英文名真视频，
  仓库也可能被挪位置。`get_job` 不受影响，测试任务仍可按 id 查到。
- **幂等**：除了 `correct_shot`（会记入记忆）和 `set_pref`，读类操作不改状态；
  唯一例外是 `get_job` / `list_jobs` 把推导出的终态回写一次（已是终态则不再写）。
- **`find_moments` 要调两次**：没配 VLM 时第一次返回 `status: "waiting"` 和要看的图，
  智能体看完把答案写进 waiting 文件，再调一次同样的操作就出结果。
- **缓存是纯优化**：`<out_dir>/.cache/` 存着人声分离 / 语音识别 / 整片 OCR 的中间结果，重跑同一条视频
  时跳过这三步（同视频同参数实测 150 s → 30 s）。默认开，`no_cache=true` 关。命中时产物是上次写的，
  所以进度别看文件 mtime：`get_job` 的 `progress` 由 decompose 写的 `state.json` 算，`cache` 字段
  给出 `stems` / `asr` / `ocr` 各自这次是 `hit` / `miss` / `partial` / `skipped` / `off`。
  缓存出任何问题都降级为全量运行，不会让拆解失败。

---

## 扩展一个操作

1. 在 `rea_video/api.py` 里写 `op_xxx(params)`，返回可 JSON 序列化的 dict。
2. 在文件底部的 `_register(Op(...))` 里登记，给上参数契约（`schema`）。
3. 完成。CLI 和 MCP 都会自动带上它——不用改这两个入口。

参数校验靠契约里的 `schema`：类型、必填、枚举、默认值都在那里写一次，
CLI 和 MCP 共用（`validate_params`）。
