# CAXA 2027 原生 CRX 控制

通过[同一个 MCP 入口](../README.md#本地开发版连接)调用 **CAXA 电子图板 2027 x64** 已加载的 CRX 模块。0.5 能原生打开 EXB、切回已打开的文档，以及读取和核对当前页的独立圆。不模拟按键，也不直接改写磁盘上的 EXB。图板仍需运行；不保证完全无窗口或所有文件都不会弹出对话框。**原生改图和保存未开放。**

## 一次加载，按路径控制

1. 在 CAXA 的「文件 → 模块管理器 → 指定文件」加载 `build/native-2027/CaxaNativeControl.crx`。只勾「加载」，不勾「自动加载」；若正加载旧版，先卸载旧版。
2. Agent 调用 `caxa_status`，确认 `crx.plugin_connected=true`、`plugin_version=0.5`，并且能力列表含 `open_exb`。也可单独调用 `caxa_native_status`。
3. Agent 将 EXB 的完整路径传给 `caxa_open_drawing`。成功须核对 CAXA 活动文档的路径；`already_open=true` 表示复用已经打开的文档。请求 `zoom_extents` 不会在 CRX 路线上发送按键。可明确选择 `use_window=true` 使用旧窗口路线，但 CRX 不可用或结果未知时不会自动切换。
4. Agent 调用 `caxa_native_query`，用 `expected_path` 和 `expected_space` 核对读图结果。最多扫描 4096 个图元、返回 64 个独立圆，不遍历图块；数值按图纸坐标单位。查询不切图，路径或页名不符时不返回圆数据。
5. 如需和文件逐圆核对，调用 `caxa_native_verify_circles`，传 `file_path` 和 `caxa_inspect_exb` 查到的 `space_id`。这一步需要[可选的 `ezexb` 依赖](../README.md#原生-exb-改孔径本地开发版)。`circles_verified` 只证明路径、图纸空间和独立圆匹配，不表示标注或其他图元均已核对。

**实机验收：**通过标准 MCP 入口连接隔离运行的 CAXA 2027 和 CRX 0.5，打开了带中文和空格的 `Samples/Mng/Pic8.exb` 测试副本。重复打开和切回已开文档都复用了原文档。同名异路径及错误页名被拒绝；`Paper1`（磁盘 `space_id=-7`）扫描了 203 个图元，未截断，41 个独立圆的圆心与半径逐一和磁盘一致。原样图及副本的 SHA-256 不变。该测试不代表日常使用实例已经加载新模块。

| 回执 | 如何处理 |
| --- | --- |
| `plugin_not_connected` / `plugin_update_required` | 确认 CAXA 2027 已加载 0.5。只看到程序窗口或旧版握手不算接通新版。 |
| `host_not_unique_or_unverified` | 不会猜选图板实例或连接身份不明的进程。 |
| `host_window_unavailable_or_modal` | 先核对图板是否正在等待对话框处理。模块不替用户确认对话框。 |
| `different_or_unsaved_document` / `drawing_space_mismatch` | 核对活动图的完整路径和图纸空间。 |
| `native_query_incomplete` / `exb_baseline_incomplete` / `circle_geometry_mismatch` | 不把部分几何或不一致结果当作通过。 |
| `outcome_unknown` / `queued` / `running` | 用原 `request_id` 查 `caxa_native_status`，不要重发或改用按键。状态返回插件回执；取回的路径和图纸空间仍需与目标核对。 |

`run-native.cmd --check` 和 `run-native.cmd --verify-circles EXB_PATH SPACE_ID` 可独立诊断连接及读图；日常控制不必另接一个 MCP。复测时请用自带样图的副本，不用工程原图。

**下一步：**在单独的 EXB 工作副本上验收写入、原生保存和重开，然后再开放改图。

## 构建

使用 2027 的 `CRX/Inc`、`CRX/Lib` 和官方 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`。该版本示例依赖 **MSVC v142 x64、对应的 MFC、Windows 10 SDK 与 MSBuild**。VS2019 或装齐这些组件的 [Visual Studio Build Tools 2022](https://learn.microsoft.com/visualstudio/install/workload-component-id-vs-build-tools?view=vs-2022) 就能构建，不需要 VC++ 2010。绘图机不必安装编译器。

在项目根目录用 PowerShell 7 运行。非默认 SDK 或 MSBuild 路径可分别传 `-CaxaRoot`、`-MsBuildPath`。脚本不会安装软件。

```powershell
./native/build.ps1 -CheckOnly
./native/build.ps1
```

构建产物为 `build/native-2027/CaxaNativeControl.crx`。`tests/test_native_bridge.py` 用 Windows 本机命名管道、测试对端和真实 MCP 连接检查请求及回执；不代替图板内加载和读图验收。
