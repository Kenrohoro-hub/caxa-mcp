# CAXA MCP 便携版（Windows x64）

这是给支持本地 MCP 的 Agent 使用的 CAXA 工具，不是独立绘图软件。包内包含 MCP、Python、DXF 与 EXB 读取依赖，以及预编译的 CRX 0.7。不需要另外安装 Python 或 Visual Studio。不包含 CAXA 电子图板、用户图纸或旧电脑的配置。

## 在另一台电脑上使用

1. **完整解压** ZIP 到本机，例如 `D:\工具\CAXA-MCP-Portable`，保留 `runtime` 和 `crx` 目录。不要在 ZIP 内直接双击执行。
2. **连接 Agent。** 双击 `run-app.cmd`，复制它按当前电脑路径生成的 `[mcp_servers.caxa]` 配置到 Codex 的 MCP 配置文件 `config.toml`。如果已有 `caxa` 条目，替换原条目，不要重复添加。保存后重新连接 Codex。该脚本只输出配置，不自动改设置、不启动图板。移动文件夹后重新生成配置。
3. **按需要连接 CAXA。** 只做离线 DXF 出图、改孔或离线 EXB 查圆、读字段和统计明细时，可跳过这一步。要打开 EXB、读当前页、使用 `native_file` 或填写副本，启动 **CAXA 电子图板 2027 x64**，在「文件 → 模块管理器 → 指定文件」加载 `crx/CaxaNativeControl.crx`；已经加载旧模块时先卸载旧模块。只勾「加载」，不必设置永久自动加载。开启新的图板会话后如未加载，再加载一次。
4. **检查连接。** 在新对话中说「用 CAXA MCP 检查连接」。`caxa_status` 的 `crx` 字段应返回 `plugin_connected=true`、`plugin_version=0.7`。只有新版 MCP 接通后才会出现新工具。多个 2027 实例并行时，插件不会猜选目标。多版本或非标准目录时，给 MCP 的 `CAXA_PATH` 指定 **2027 安装目录下的 `Bin/CDRAFT_M.exe`** 完整路径。

## 常用命令

从解压目录打开命令提示符；不需要 PowerShell。

```bat
run-app.cmd --config codex
run-app.cmd --config generic
run-app.cmd --check
```

`generic` 输出使用 `mcpServers` 的 JSON 配置。`--check` 只查本机 CAXA 安装和窗口，不证明 CRX 已加载。

| 我想做什么 | 可用能力 |
| --- | --- |
| 生成一张法兰 DXF，或更改 DXF 上匹配的四孔 | 可离线生成或另存新文件，不覆盖原件。 |
| 打开 EXB，确认图纸路径，再检查圆心和直径 | CRX 0.7 在运行中的 2027 打开图纸并读取当前页的独立圆；可同磁盘上的 EXB 核对。测试请用副本，不要对工程原图试验。 |
| 读取标题栏、图框、序号并统计明细 | `caxa_inspect_drawing_info`、`caxa_read_bom` 默认读离线显示缓存；`source="native_file"` 用图板独立数据库读已保存文件，`source="native"` 读指定的活动图。 |
| 导出明细表 Excel | `caxa_export_bom_excel` 另存新 `.xlsx`，保留原行并按材料、采购和单位分组。Excel 导出另需本机工作簿运行环境（不随 ZIP 分发），默认使用用户目录下 `.cache/codex-runtimes/codex-primary-runtime/dependencies/node`；也可指定 `CAXA_REPORT_NODE` 为带 `@oai/artifact-tool` 的运行环境 `bin/node.exe` 绝对路径。 |
| 核对整套 EXB | `caxa_check_drawing_set` 按文件夹核对标题栏与明细代号，默认只查本层，不改图。可选 `recursive=true`；指定新 `.xlsx` 路径才会生成报告，需同上工作簿运行环境。 |
| 批量填写并按图号另存 | 新版源码入口的 `caxa_batch_update_titleblocks` 先预览，确认后整批另存到新目录。只改名可离线；改字段须加载 CRX 0.7。[选择范围与示例](../README.md#批量填写和按图号另存)。历史 ZIP 不含此工具。 |
| 填写单页 EXB 已有字段 | 用 `caxa_update_titleblock` 按准确字段名预览，传相同参数和 `preview_id` 才另存新文件。只基于已保存版本，不含未保存的窗口修改。必须返回 `fields_verified` 和 `published=true`，不代表全图几何已验收。 |
| 在 EXB 中改孔、保存 | 本版 CRX 不改孔；现有流程是准备工作副本、在 CAXA 界面编辑保存、从磁盘核验。几何核验不自动修改标注。 |

`BUILD-INFO.txt` 记录源码提交、内置 Python 版本和 CRX 校验值。Python 许可在 `runtime/LICENSE.txt`，第三方依赖的许可随各自的软件包保留。
