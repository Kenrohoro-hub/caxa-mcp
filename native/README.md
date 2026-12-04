# CAXA 电子图板 2027 原生 CRX 测试

只构建 **2027 x64**，不再构建旧版，不需要 VS2010。此入口独立于[常用 CAXA MCP](../README.md)，只验证 **MCP → CRX → 新建 EXB → 保存后重开量圆**，不接受现有图纸路径，也不改动用户图纸。

**当前状态：**已用 MSVC v142、动态 MFC 和 Windows 10 SDK 19041 编译 2027 x64 插件，实际在电子图板 2027 中手动加载，并通过 MCP 收到 `plugin_connected: true`。**原生 EXB 往返未通过**：空白会话中的写图测试曾使图板退出，未生成 EXB；改用新建文档的试验也未通过空闲检查。暂只做只读状态诊断，不启用试验写图工具。常用 DXF／EXB 工作流不依赖此 CRX 试验。

## 构建

1. 构建机须有 2027 的 `CRX/Inc`、`CRX/Lib` 和 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`，以及 **MSVC v142 x64、配套 v142 x64/x86 MFC、Windows 10 SDK 和 MSBuild**。2027 的官方 `Hello1.vcxproj` 使用 v142，图板与自带 CRX 使用 `mfc140u.dll`。只装运行库不够。可用已经包含上述组件的 VS2019，也可以在 [Microsoft Visual Studio Build Tools 2022](https://learn.microsoft.com/visualstudio/install/workload-component-id-vs-build-tools?view=vs-2022) 选装 **C++ 生成工具核心功能、MSVC v142 x64/x86（14.29）、对应的 C++ MFC 和 Windows 10 SDK**，不需要完整 IDE。
2. 在项目根目录用 PowerShell 7 预检并构建。默认查找本机 2027 安装和 Visual Studio 的 MSBuild；非默认位置可传 `-CaxaRoot`（其下应有 `CRX`）或 `-MsBuildPath`。脚本不会安装软件。

```powershell
.\native\build.ps1 -CheckOnly
.\native\build.ps1
```

3. 构建通过时，验证产物 `build/native-2027/CaxaNativeProbe.crx` 为 x64、导出 CRX 入口、依赖 MFC 14。构建机和绘图机可以分开，绘图机不必装编译器。不要用 `Hello1.crx` 或旧试件替代本项目插件。

## 加载和验收

以下的 EXB 写图步骤是修复后的验收标准；当前不要调用步骤 2 的写图操作。

1. 仅在空白测试会话中做加载诊断：新建一张空白图，通过「文件 → 模块管理器 → 指定文件」选择 `CaxaNativeProbe.crx`，只勾「加载」，不勾「自动加载」。先执行 `./run-native.cmd --check`，确认 `plugin_connected: true`；看到进程或 `plugin_not_connected` 都不是接通。
2. 把 `run-native.cmd` 作为独立本地 MCP 入口。它只有 `caxa_native_status` 和 `caxa_native_apply` 两项工具。验证时用新的 UUIDv4 作 `request_id`，调用 `caxa_native_apply(operation="test_circle_roundtrip", request_id=...)`。插件只新建本机临时目录中的 `caxa-mcp-probe-<UUID>/circle.exb`，同路径存在时停止。
3. 验收以 `state=verified`、真实测试窗口，以及 `before_save`、`after_reopen` 均为圆心 `(20, 30, 0)`、半径 `10` 为准。断线或超时不等于失败，用原 UUID 查询 `caxa_native_status`，不要用新 UUID 重发。确认完毕后关闭测试图，再清理该次测试文件。原图不需要参与。

`tests/test_native_bridge.py` 用真实 Windows 命名管道与测试对端验证通信和回执；不代替真实插件的编译、加载或原生保存验证。
