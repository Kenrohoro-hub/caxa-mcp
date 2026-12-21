# CAXA 2027 原生 CRX 控制

通过[同一个 MCP 入口](../README.md#本地开发版连接)调用 **CAXA 电子图板 2027 x64** 已加载的 CRX 模块。0.7 能打开 EXB、切回已打开的文档，读取标题栏、图框、明细表和序号对象，以及读取和核对当前页的独立圆。不模拟按键，也不直接改写磁盘上的 EXB。图板仍需运行；不保证完全无窗口或所有文件都不会弹出对话框。**仅允许在独立数据库中填写单图页标题栏、图框的已有字段并另存新 EXB。不修改活动图或覆盖原件。**

## 一次加载，按路径控制

1. 在 CAXA 的「文件 → 模块管理器 → 指定文件」加载 `build/native-2027/CaxaNativeControl.crx`。只勾「加载」，不勾「自动加载」；若正加载旧版，先卸载旧版。
2. Agent 调用 `caxa_status`，确认 `crx.plugin_connected=true`、`plugin_version=0.7`，并且能力列表含 `open_exb`、`read_sheet`、`inspect_copy`、`fill_copy`。也可单独调用 `caxa_native_status`。
3. Agent 将 EXB 的完整路径传给 `caxa_open_drawing`。成功须核对 CAXA 活动文档的路径；`already_open=true` 表示复用已经打开的文档。请求 `zoom_extents` 不会在 CRX 路线上发送按键。可明确选择 `use_window=true` 使用旧窗口路线，但 CRX 不可用或结果未知时不会自动切换。
4. Agent 调用 `caxa_native_query`，用 `expected_path` 和 `expected_space` 核对读图结果。最多扫描 4096 个图元、返回 64 个独立圆，不遍历图块；数值按图纸坐标单位。查询不切图，路径或页名不符时不返回圆数据。
5. 如需和文件逐圆核对，调用 `caxa_native_verify_circles`，传 `file_path` 和 `caxa_inspect_exb` 查到的 `space_id`。这一步需要[可选的 `ezexb` 依赖](../README.md#原生-exb-改孔径本地开发版)。`circles_verified` 只证明路径、图纸空间和独立圆匹配，不表示标注或其他图元均已核对。
6. 通过 `caxa_inspect_drawing_info` 和 `caxa_read_bom` 传入 `source="native"`、完整路径和页名；插件在读图前后核对活动文档。数据表为当前图页的 CRX 表，不把空序号文字当作缺件。上限 4096 行、128 列、32768 个单元格、约 254 KiB 的单次原生快照；超限整表拒绝，不拿截断结果统计。

7. 对已经保存的 EXB，可直接选 `source="native_file"`，不需先激活。填写通过 `caxa_update_titleblock` 预览、复核参数、提交。插件仅接收请求号对应的临时输入和字段，不接收任意写路径。先释放独立数据库，再在新数据库内重读输出；MCP 核对后才以不覆盖方式发布。具体见[调用示例](../README.md#在不切换活动图的情况下填写副本)。

**0.7 实机验收：** 主 MCP 入口使用已编译模块，图板保持 Pic8 为活动图。对 Pic8 改名称和材料、对 RS250 改单位名称和图框登记、对 HM-00 改图纸名称，三份输出均通过独立数据库重读，再作为新文档打开核对。重名输出被拒绝，四个测试输入与官方样图的哈希相同。CAXA 的 `getPaperSize` 只读跨图测试曾返回上一个数据库的宽高，因此不作为当前图纸证据。原生序号文字仍可能缺失。0.7 未验收用户自定义模板、多页写入或第二台电脑。

**0.6 实机验收：** 主 MCP 连接独立的 2027，按路径打开官方 Pic8、RS250、HM-00、samples07 副本。三张有明细表的样图分别 33、8、31 行，数量分别为 137、8、39。忽略样图原生序号的 `$` 前缀及原生独有列后，显示缓存与原生共有列一致。原生可数序号对象，但样图返回空序号文字；离线可读缓存文字，不代表关联完整。错误路径与图页均不返回字段。

**0.5 实机验收：**通过标准 MCP 入口连接隔离运行的 CAXA 2027 和 CRX 0.5，打开了带中文和空格的 `Samples/Mng/Pic8.exb` 测试副本。重复打开和切回已开文档都复用了原文档。同名异路径及错误页名被拒绝；`Paper1`（磁盘 `space_id=-7`）扫描了 203 个图元，未截断，41 个独立圆的圆心与半径逐一和磁盘一致。原样图及副本的 SHA-256 不变。该测试不代表日常使用实例已经加载新模块。

| 回执 | 如何处理 |
| --- | --- |
| `plugin_not_connected` / `plugin_update_required` | 确认 CAXA 2027 已加载 0.7。只看到程序窗口或旧版握手不算接通新版。 |
| `host_not_unique_or_unverified` | 不会猜选图板实例或连接身份不明的进程。 |
| `host_window_unavailable_or_modal` | 先核对图板是否正在等待对话框处理。模块不替用户确认对话框。 |
| `different_or_unsaved_document` / `drawing_space_mismatch` | 核对活动图的完整路径和图纸空间。 |
| `native_query_incomplete` / `exb_baseline_incomplete` / `circle_geometry_mismatch` | 不把部分几何或不一致结果当作通过。 |
| `outcome_unknown` / `queued` / `running` | 用原 `request_id` 查 `caxa_native_status`，不要重发或改用按键。状态返回插件回执；取回的路径和图纸空间仍需与目标核对。 |

`run-native.cmd --check` 和 `run-native.cmd --verify-circles EXB_PATH SPACE_ID` 可独立诊断连接及读图；日常控制不必另接一个 MCP。复测时请用自带样图的副本，不用工程原图。

**报表开发版 0.8：** [明细表 Excel 导出](../README.md#导出明细表到-excel)在 MCP 端实现，沿用 CRX 0.7，不改变插件协议。主入口离线导出官方 RS250 的 33 行，合计 137，明确外购 14 行合计 106。`native_file` 复用原生读表，本轮未在图板中重新验收。

**批量核对开发版：** [整套图纸核对](../README.md#整套图纸核对)支持只读检查、直接引用比对和另存 Excel。通过 `server.py` 按目录递归离线读取官方 RS250_R2、S00-000 的 36 份副本，覆盖 67 行明细，分页共 41 条核对提示，包含 3 份图号空白和 2 份图号重复。两类 Excel 均通过保存后读回、重名拒绝，36 份输入哈希未变。Excel 导出需独立的本机工作簿组件。

**批量填写开发版：** [批量填写和按图号另存](../README.md#批量填写和按图号另存)复用 0.7 的独立数据库、单页字段校验和重开比对，不增加 CRX 命令。`preview_id` 绑定选择范围、源文件内容、字段、命名与目标；通过暂存及 Windows 不覆盖的目录重命名整批交付，不是对活动图的编辑事务。

- 真实 MCP 离线改名验证：官方 RS250-1 副本生成 `RS250-1-机体.exb`，字节相同。真实 CAXA 2027 + CRX 0.7 验证：缺图号的 RS250-5 阻止四图整批执行。明确选其余三图后，机体、端盖和总装图的单位名称、登记号均通过发布后再次原生读取；`caxa_check_drawing_set(source="native_file")` 读到 3 份图、33 行明细，总装图数量合计 137。五份测试输入与官方样图哈希一致。
- 活动 Pic8 的路径及图页快照前后一致。退出测试图板时出现 Pic8 保存提示，未保存该临时输入；不能据此承诺窗口修改标记不变或全程无弹窗。测试实例和临时加载项已移除。未验证企业自定义模板、第二台电脑或新版便携包。现有历史 ZIP 不代表源码功能。

## 当前进度与验收

`server.py` 提供 30 项工具。[Excel 与标题栏、图框双向联动](../README.md#用-excel-批量修改标题栏和图框)复用本机工作簿组件和 CRX 0.7，不改插件协议。Excel 只提供建议改动；文件选择、图页、字段和原值仍由 MCP 及原生数据库核对。原图版本及底稿不符须重新导出，工作簿版本与预览绑定，只发布有变化的 EXB 副本。

- 2026-12-21 通过主 MCP 入口验证离线及 `native_file` 导出；三张 RS250 样图原样读回均无改动。实际 XLSX 调换两行、修改单位名称及图框登记后，预览列出两张图、四项变更。CAXA 2027 另存、重开，并再次读取最终文件，机体和端盖的单位名称均为“示例机械厂”，登记分别为 `0001`、`0002`；未修改的总装图没有输出。三份输入、填写表及活动样图的字节校验一致，活动图路径和图页快照未变。退出时仍有 Pic8 保存提示，未保存样图，测试实例及临时加载项已清理。
- 实际工作簿验证：清空已有值、改底稿、数值、公式、预览后修改表格均被拒绝，未发布结果。76 项自动化测试通过，含原生旧值不符和写入途中工作簿改变的模拟用例。表格读写用本机组件，不代表已在 Microsoft Excel 或其他办公软件中逐一验证。
- 下一步：企业模板字段识别和差异提示。暂不做模板替换、自动签批、多页回写、增删明细行或原生几何修改。企业样图、其他电脑和新版便携包待验。

## 构建

使用 2027 的 `CRX/Inc`、`CRX/Lib` 和官方 `ObjectCRX_Samples/Chapter01_HelloWorld/Hello1`。该版本示例依赖 **MSVC v142 x64、对应的 MFC、Windows 10 SDK 与 MSBuild**。VS2019 或装齐这些组件的 [Visual Studio Build Tools 2022](https://learn.microsoft.com/visualstudio/install/workload-component-id-vs-build-tools?view=vs-2022) 就能构建，不需要 VC++ 2010。绘图机不必安装编译器。

在项目根目录用 PowerShell 7 运行。非默认 SDK 或 MSBuild 路径可分别传 `-CaxaRoot`、`-MsBuildPath`。脚本不会安装软件。

```powershell
./native/build.ps1 -CheckOnly
./native/build.ps1
```

构建产物为 `build/native-2027/CaxaNativeControl.crx`。`tests/test_native_bridge.py` 用 Windows 本机命名管道、测试对端和真实 MCP 连接检查请求及回执；不代替图板内加载和读图验收。
