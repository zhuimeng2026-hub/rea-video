# Octop 便携集成说明

更新时间：2026-12-02

## 当前基线

- Fork：zhuimeng2026-hub/rea-video
- 原始上游：JuneYaooo/rea-video
- main/develop：7a623e92cae35b21879423d14092c95eba006317
- 专项分支：feat/octop-portable-integration

main 已完成上游同步；develop 原先为 e377f89e，较 main 落后 25 个提交且无独有提交，已 fast-forward 对齐。后续 Octop 集成以专项分支和锁定 SHA 为准。

## 集成边界

rea-video 只负责参考视频拆解和交接数据生成，不嵌入 Octop 源码。Octop 通过公开 CLI/API/MCP 入口调用，并把工作目录、输出目录、缓存目录和运行时路径显式传入。

重点复用并在 P0A 逐项核验：

- rea_video/api.py
- rea_video/stepcache.py
- scripts/rea_video_mcp.py
- docs/api.md
- rea_video/integrations/capsule_cinema.py

需要确认的事实包括：MCP 传输方式、工具名称、进度/取消语义、缓存键、输出文件格式、依赖版本、Windows 便携运行方式和许可证再分发义务。

## 便携运行要求

不得要求用户全局安装 Python、FFmpeg 或修改 PATH。优先由 Octop 提供组件专属运行时或经测试的独立打包产物。所有临时文件、缓存和日志都必须落在 Octop 启动目录下的受控目录。

## 验收重点

中文/空格路径、无全局环境、MCP stdio、长任务进度、取消、缓存命中、关键帧回退、VIDEO.md/breakdown.json 输出，以及与 capsule-cinema 的交接。
