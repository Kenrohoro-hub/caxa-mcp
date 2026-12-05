# CAXA 2027 原生 CRX 控制

Agent 通过独立的 `run-native.cmd` 和加载到 **CAXA 电子图板 2027 x64** 的 CRX 模块通信，不模拟按键，不依赖 Codex 的桌面控制权限。图板需要运行。旧的 DXF 和 EXB 工作副本入口保留，见[项目说明](../README.md)。

**当前阶段：**插件 0.3 只读查询活动图纸空间中的圆。可将查询结果与同一份 EXB 的磁盘数据逐圆核对。旧版试验写入曾使图板退出；没有证据能定位失败步骤，新版未开放写入和保存。0.3 已在 CAXA 2027 实机通过 MCP 连接检查。在原图板进程中通过 Windows 的 EXB 文件关联打开测试副本，窗口标题确认是该副本。插件查询仍在获取读取锁时收到宿主的 `eNotImplementedYet`，尚未读到图纸空间和圆。磁盘基准为 `Paper1` 的 41 个独立圆（其中 8 个 Ø10），副本与原样图的 SHA-256 一致。

## 一次加载，核对同一份图

1. 在 CAXA 的「文件 → 模块管理器 → 指定文件」选择 `build/native-2027/CaxaNativeProbe.crx`，只勾「加载」，不勾「自动加载」。如正加载旧版，先通过模块管理器卸载旧版。
2. 打开测试副本。可将 CAXA 2027 安装目录中的 `Samples/Mng/Pic8.exb` 复制为项目下的 `build/native-2027/Pic8-CRX-ReadOnly.exb`，在图板中打开副本并保持 `Paper1` 图纸空间为当前页。不要用工程原图做验收。
3. 在项目根目录执行以下命令。第一条区分图板进程与插件连接，应看到 `plugin_connected: true` 和 `plugin_version: 0.3`。第二条用项目的可选 `ezexb` 依赖（见[安装说明](../README.md#原生-exb-改孔径本地开发版)）读取磁盘基准，再通过 CRX 查圆。此处 `-7` 是样图 `Paper1` 的 `space_id`；其他文件用 `caxa_inspect_exb` 返回的 ID。

   ```powershell
   ./run-native.cmd --check
   ./run-native.cmd --verify-circles "build/native-2027/Pic8-CRX-ReadOnly.exb" -7
   ```

看到 `circles_verified` 才表示路径、图纸空间、圆的数量及每个圆的圆心和半径均一致。样图预期 41 个独立圆。验收只读，不切图、不保存，也不检查图块内部、关联标注或其他实体。

| 验收没有通过 | 检查 |
| --- | --- |
| `plugin_not_connected` / `plugin_update_required` | 启动 2027 并手动加载 0.3；仅看到图板窗口或旧版握手不算通过。 |
| `different_or_unsaved_document` / `drawing_space_mismatch` | 核对当前打开的是指定磁盘副本，且当前页就是待核验的图纸空间。 |
| `lock_for_read_1` | 宿主在获取读取锁时返回 `eNotImplementedYet`，未读取图元。指定副本打开后已复现，不能通过切页或改用写锁当作解决；需验证由宿主在文档上下文执行的只读查询。 |
| `native_query_incomplete` / `exb_baseline_incomplete` / `circle_geometry_mismatch` | 不能将部分几何或不一致结果当作通过；保留失败回执用于定位。 |

**Agent 入口：**`run-native.cmd` 不带参数启动 MCP。`caxa_native_status` 查连接；`caxa_native_query` 返回活动文件路径、图纸空间、圆心、半径和截断状态。单次最多查 4096 个实体、返回 64 个圆，数值为图纸坐标单位。排队或执行中的查询可用 `request_id` 继续查状态，不重发请求。

**下一步：**先在测试副本验证只读和前台行为，通过后再用独立测试会话分步验证写入、原生保存和重开。不在用户当前打开的图纸中试写。

## 构建

使用 2027 的 `CRX/Inc`、`CRX/Lib` 和官方 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`。该版本示例依赖 **MSVC v142 x64、对应的 MFC、Windows 10 SDK 与 MSBuild**。VS2019 或装齐这些组件的 [Visual Studio Build Tools 2022](https://learn.microsoft.com/visualstudio/install/workload-component-id-vs-build-tools?view=vs-2022) 就能构建，不需要 VC++ 2010。绘图机不必安装编译器。

在项目根目录用 PowerShell 7 运行。非默认 SDK 或 MSBuild 路径可分别传 `-CaxaRoot`、`-MsBuildPath`。脚本不会安装软件。

```powershell
./native/build.ps1 -CheckOnly
./native/build.ps1
```

构建产物为 `build/native-2027/CaxaNativeProbe.crx`。`tests/test_native_bridge.py` 用 Windows 本机命名管道、测试对端和真实 MCP 连接检查请求及回执；不代替图板内加载和读图验收。
