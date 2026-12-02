# CAXA 原生测试入口

用途：验证 **MCP → 本机 CRX → 新 EXB → 重新打开并量取几何**。这是第一阶段的受限测试，不是面向生产图纸的编辑器；交付和待验状态以[项目方案](../docs/crx-agent-design.md)为准。

## 先检查，不动图纸

在项目目录运行 `run-native.cmd --check`。`host_running` 是经程序路径核对的进程，`plugin_connected` 是该进程内插件返回的握手，两者含义不同。`plugin_not_connected` 时不要让原有窗口工具代画。状态检查退出码 0 表示插件回应，1 表示未接通。

## 构建和加载（目标机流程，尚待实机验证）

1. 此测试目标是 **CAXA 电子图板 2020 x64 的 VC10 构建**。在该安装上，`Bin64/CDRAFT_M.exe` 和 `CRX/ObjectCRX_Samples/bin/Hello1.crx` 都导入 `mfc100u.dll` 和 `MSVCR100.dll`；Hello1 是动态 MFC 扩展。[微软对 MFC 扩展的要求](https://learn.microsoft.com/cpp/build/extension-dlls)是宿主与扩展使用同版 MFC。SDK 里也有 v120/v140 工程，但不因此把本项目改用其他 MFC 版本。本结论不外推至其他 CAXA 发行版。
2. 构建机需要 **Visual C++ 2010 (v100) x64 编译器、MFC 10 的头文件和 x64 库、配套 Windows SDK（7.x 布局）及 C++ 的 MSBuild 项目文件**，并能读取同一版本的 `CRX/Inc`、`CRX/Lib` 和 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`。运行库或单独一个 `MSBuild.exe` 不够。在项目根用 PowerShell 7 执行 `./native/build.ps1 -CheckOnly`，通过后执行 `./native/build.ps1`；可用 `-CaxaRoot`、`-MsBuildPath` 指定已有工具的位置。`MSB4019` 且报缺 `Microsoft.Cpp.Default.props` 时先检查 VC10 的 C++ 工程支持，不要自行下载单个 props 文件。脚本不安装软件，预检通过也不等于编译成功。
3. 可在已有上述环境的另一台 Windows 构建机上编译，不必在绘图电脑安装旧版 IDE。也可在 VS2010 开发者命令提示符中从项目根执行 `MSBuild.exe native\NativeProbe.vcxproj /t:Build /p:Configuration=Release /p:Platform=x64 "/p:CaxaCrxSdk=<CAXA安装目录>\CRX"`（先替换占位符）。只在成功构建后，将该次生成的 `build/native/CaxaNativeProbe.crx` 带回目标机。在空闲的 CAXA 中通过**模块管理器**（本安装的 `CX_modmanager` 命令）选择它，再检查握手。不要选官方 `Hello1.crx` 代替本项目插件。此步骤不改安装目录、启动项或其他 MCP 配置。
4. 把项目根的 `run-native.cmd` 作为独立的本地 stdio 入口（Windows 启动器如需要，可用 `cmd.exe /d /c` 启动带引号的完整 `.cmd` 路径）。已有 DXF 服务仍用原入口。原生入口只公开下列两个工具；尚未接通前不建议替换原服务。

## 一次端到端测试

- 先调用 `caxa_native_status`；要看到 `plugin_connected: true`，而不只是“进程运行”。
- 生成一个新的 UUIDv4，调用 `caxa_native_apply`，`operation` 为 `test_circle_roundtrip`，`request_id` 为该 UUID。它不接收文件路径，不读取已有图纸来绘制。测试只在本机临时目录中新建 `caxa-mcp-probe-<UUID>/circle.exb`。同一路径已存在时拒绝，不覆盖。
- 插件应在 CAXA 应用上下文中建立独立数据库，添加圆心 `(20, 30, 0)`、半径 `10` 的圆（绘图单位），读回，保存并释放数据库，再在 CAXA 打开该文件、持读锁量取。成功回执应含 `saved_path`、`before_save`、`after_reopen`。两组值相同且窗口中看到正确测试图才完成这项验收；程序不会把截图或目视检查冒充为已完成。当前用户文档不会被写入、保存或关闭，成功后测试图留在窗口供复核。
- `queued` 表示尚未开始，`running` 表示已开始；断线或超时不代表失败。用 `caxa_native_status(request_id=原UUID)` 查同一笔；不能为了重试换新 UUID。`unknown_request` 表示会话不再有这条回执，不证明没执行。此测试端只保留最近一笔回执，不留持久操作日志。

`tests/test_native_bridge.py` 使用真正的 Windows 命名管道和独立测试对端来检查传输；即使全部通过，也**不能**替代真实 `.crx` 的编译、加载和 EXB 读回。
