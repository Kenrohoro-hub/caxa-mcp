# CAXA 原生测试入口

用途：验证 **MCP → 本机 CRX → 新 EXB → 重新打开并量取几何**。这是第一阶段的受限测试，不是面向生产图纸的编辑器；交付和待验状态以[项目方案](../docs/crx-agent-design.md)为准。

## 先检查，不动图纸

在项目目录运行 `run-native.cmd --check`。`host_running` 是经程序路径核对的进程，`plugin_connected` 是该进程内插件返回的握手，两者含义不同。`plugin_not_connected` 时不要让原有窗口工具代画。状态检查退出码 0 表示插件回应，1 表示未接通。

## 构建和加载（目标机流程，尚待实机验证）

1. 需要 CAXA 2020 x64、安装目录内的 `CRX/Inc`、`CRX/Lib` 及官方 Hello1 示例。示例使用微软 v140 x64 C++ 工具集、动态 MFC 和 Windows SDK；只有运行库不能编译。脚本不下载或安装工具。
2. 使用 PowerShell 7，在项目目录执行 `./native/build.ps1 -CheckOnly` 检查入口，再执行 `./native/build.ps1`。自定义安装可传 `-CaxaRoot`、`-MsBuildPath`；需选择特定 SDK 时传 `-WindowsSdkVersion`。构建输出位于 `build/native/CaxaNativeProbe.crx`；没有成功产物不要尝试加载。
3. 用目标版 CAXA 支持的应用插件加载入口选择上述 `.crx`，在空闲、无阻塞弹窗的交互桌面上核对状态。测试不改 CAXA 安装目录、系统启动项或其他 MCP 配置。
4. 把项目根的 `run-native.cmd` 作为独立的本地 stdio 入口（Windows 启动器如需要，可用 `cmd.exe /d /c` 启动带引号的完整 `.cmd` 路径）。已有 DXF 服务仍用原入口。原生入口只公开下列两个工具；尚未接通前不建议替换原服务。

## 一次端到端测试

- 先调用 `caxa_native_status`；要看到 `plugin_connected: true`，而不只是“进程运行”。
- 生成一个新的 UUIDv4，调用 `caxa_native_apply`，`operation` 为 `test_circle_roundtrip`，`request_id` 为该 UUID。它不接收文件路径，不读取已有图纸来绘制。测试只在本机临时目录中新建 `caxa-mcp-probe-<UUID>/circle.exb`。同一路径已存在时拒绝，不覆盖。
- 插件应在 CAXA 应用上下文中建立独立数据库，添加圆心 `(20, 30, 0)`、半径 `10` 的圆（绘图单位），读回，保存并释放数据库，再在 CAXA 打开该文件、持读锁量取。成功回执应含 `saved_path`、`before_save`、`after_reopen`。两组值相同且窗口中看到正确测试图才完成这项验收；程序不会把截图或目视检查冒充为已完成。当前用户文档不会被写入、保存或关闭，成功后测试图留在窗口供复核。
- `queued` 表示尚未开始，`running` 表示已开始；断线或超时不代表失败。用 `caxa_native_status(request_id=原UUID)` 查同一笔；不能为了重试换新 UUID。`unknown_request` 表示会话不再有这条回执，不证明没执行。此测试端只保留最近一笔回执，不留持久操作日志。

`tests/test_native_bridge.py` 使用真正的 Windows 命名管道和独立测试对端来检查传输；即使全部通过，也**不能**替代真实 `.crx` 的编译、加载和 EXB 读回。
