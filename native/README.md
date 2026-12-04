# CAXA 2027 原生 CRX 控制

Agent 通过独立的 `run-native.cmd` 和加载到 **CAXA 电子图板 2027 x64** 的 CRX 模块通信，不模拟按键，不依赖 Codex 的桌面控制权限。图板需要运行。旧的 DXF 和 EXB 工作副本入口保留，见[项目说明](../README.md)。

**当前阶段：**读取活动图纸空间中的原生圆。旧插件曾在 2027 实机接通，但试验写入让图板退出，未生成 EXB；该写入接口已从新版撤下。新版通过编译和 MCP 通信测试，仍需在实际图板加载后核对圆心和半径，暂不能出图、改图或保存。

## 使用和验收

1. 安全保存好自己的工作。在 CAXA 的「文件 → 模块管理器 → 指定文件」选择 `build/native-2027/CaxaNativeProbe.crx`，只勾「加载」，不勾「自动加载」。如果仍加载着旧试件，先通过模块管理器卸载旧试件再加载新版。
2. 打开一个测试 EXB 副本。例如，将 2027 安装目录中的 `Samples/Mng/Pic8.exb` 复制到本机测试目录，在图板中打开副本。不要打开样图原件做写入测试。
3. 在项目根目录执行 `./run-native.cmd --check`，应取得 `plugin_connected: true`、`plugin_version: 0.2`。只有程序运行不是接通；`plugin_not_connected` 时在 CAXA 中检查新版模块是否已加载。
4. 用 `run-native.cmd` 作为独立本地 MCP 入口。`caxa_native_status` 查连接；`caxa_native_query` 读取活动空间的独立圆，返回图纸标题、圆心和半径。实机验收须得到 `state: queried`，图纸标题和当前测试副本一致，并与预先读到的圆几何核对。查询不切图、不保存，也不进入嵌套图块；最多查 4096 个实体、返回 64 个圆，`truncated: true` 时不是全量；数值为图纸坐标单位。若回执仍为排队或执行中，用返回的 `request_id` 查 `caxa_native_status`。

**下一步：**完成实机只读验收后，先在无重要图纸的测试会话验证新建、单圆写入、原生保存与重开。验证通过之前，不在真实图纸上启用 CRX 写入。

## 构建

使用 2027 的 `CRX/Inc`、`CRX/Lib` 和官方 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`。该版本示例依赖 **MSVC v142 x64、对应的 MFC、Windows 10 SDK 与 MSBuild**。VS2019 或装齐这些组件的 [Visual Studio Build Tools 2022](https://learn.microsoft.com/visualstudio/install/workload-component-id-vs-build-tools?view=vs-2022) 就能构建，不需要 VC++ 2010。绘图机不必安装编译器。

在项目根目录用 PowerShell 7 运行。非默认 SDK 或 MSBuild 路径可分别传 `-CaxaRoot`、`-MsBuildPath`。脚本不会安装软件。

```powershell
./native/build.ps1 -CheckOnly
./native/build.ps1
```

构建产物为 `build/native-2027/CaxaNativeProbe.crx`。`tests/test_native_bridge.py` 用 Windows 本机命名管道、测试对端和真实 MCP 连接检查请求及回执；不代替图板内加载和读图验收。
