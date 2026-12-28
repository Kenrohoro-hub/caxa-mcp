# CAXA MCP 便携版（Windows x64）

服务版本和工具数见 `BUILD-INFO.txt`。这是给支持本地 MCP 的 Agent 使用的 CAXA 工具，不是独立绘图软件。包内包含 MCP、Python、DXF 与 EXB 读取依赖，以及预编译的 CRX 1.6。不需要另外安装 Python 或 Visual Studio。不包含 CAXA 电子图板、用户图纸或旧电脑的配置。

## 在另一台电脑上使用

1. **完整解压** ZIP 到本机，例如 `D:\工具\CAXA-MCP-Portable`，保留 `runtime` 和 `crx` 目录。不要在 ZIP 内直接双击执行。
2. **连接 Agent。** 双击 `run-app.cmd`，复制它按当前电脑路径生成的 `[mcp_servers.caxa]` 配置到 Codex 的 MCP 配置文件 `config.toml`。如果已有 `caxa` 条目，替换原条目，不要重复添加。保存后重新连接 Codex。该脚本只输出配置，不自动改设置、不启动图板。移动文件夹后重新生成配置。
3. **配置自动加载（可选）。** 中文 CAXA 电子图板 2027 x64 首次运行后正常退出，在本目录运行 `./manage-crx.cmd install`。日后需要原生读写时自动启动，使用官方 Pic8 样图的独立副本避开“新建”弹窗。单纯快速读取无需配置。纯便携模式可手动加载配套插件。见[维护说明](maintenance.md)。
4. **验证读图。** `caxa_status` 只检查状态，不启动图板。已安装自动加载时，运行 `.\manage-crx.cmd verify`，看到 `sample_verified` 后再用 Agent 查状态。此时应看到 `crx.plugin_connected=true`、`crx.plugin_version=1.6` 和 `service.manifest_consistent=true`。若 `print_session.next_action` 为 `check_package`，先核对解压目录。多个 2027 实例并行时，插件不会猜选目标。多版本或非标准目录时，给 MCP 的 `CAXA_PATH` 指定 **2027 安装目录下的 `Bin/CDRAFT_M.exe`** 完整路径。

### 使用 AGY 命令行接入

仅适用于有 `server.py` 的 MCP 目录，不是图纸助手目录。在 PowerShell 7 中进入该目录，先运行 `agy mcp list`。如果已存在 `caxa`，先核对原配置；以下注册命令会更新同名项，不要覆盖需要保留的设置。确认要登记时执行：

```powershell
$python = (Resolve-Path -LiteralPath '.\runtime\python.exe' -ErrorAction Stop).Path
$server = (Resolve-Path -LiteralPath '.\server.py' -ErrorAction Stop).Path
agy mcp add caxa -- "$python" -B -u "$server"
```

移动目录后需要更新 AGY 中的启动路径，不需要重复登记 CRX。另一种方法是执行 `.\run-app.cmd --config generic`，按客户端支持的格式合并其中的 `caxa` 配置，不要替换其他服务。

注册后新开 AGY 对话，提供官方 `Samples\S00-000\HM-00.exb` 副本的完整路径，要求“只调用 `caxa_read_bom`，指定 `source=native_file`，报告来源和明细行数，不保存、不改图”。原版样图应读到 8 行，来源为 `native_file`。只看到工具列表、离线读取成功或 `verify` 通过，都不能证明 AGY 已成功调用。若仍未连接，先执行 `.\run-app.cmd --diagnose`，保留脱敏结果再处理，避免反复重载。

**整套图纸核对**：`caxa_check_drawing_set` 可传 `expected_title_fields`、`expected_frame_fields`，例如核对阶段标记和图框登记。按实际模板字段名和原文比较，空字符串要求该格存在且为空。将同样要求传给 `caxa_prepare_delivery` 后，差异或无法核实会阻止交付。离线只能核对显示缓存，不替代原生读取。

**整图批量打印**：`caxa_batch_print_pdf` 需要中文版 CAXA 2027、CRX 1.6 和自带的 `EXB To PDF.drv`。便携包已内置 `pypdf`、`pypdfium2` 和 `Pillow`。先查 `caxa_status.plot_pdf` 的组件诊断和 `caxa_status.actions.batch_print_pdf` 的整体条件。便携版默认使用包内环境；显式配置 `CAXA_REPORT_PYTHON` 后只检查该路径。保持一张已保存的工作图处于活动状态，打印期间勿操作图板。默认按单页标准图幅和横竖方向选纸，极限图形、自动填满，输出到原图目录 `PDF/A3`、`PDF/A4` 等。`output_folder` 可另选绝对路径，`group_by_paper=false` 平放，`paper_sizes=["A3","A4"]` 筛选图幅，`book_by_paper=true` 按图幅分册，`book_name` 可同时另存总册。先预览，核对清单后原参数附 `preview_id` 执行，不覆盖。旧版轮廓 PDF 与整图打印是两个入口。

原生新建 EXB 需要 `draw_copy`。CRX 1.1 另支持对齐和直径尺寸、中心线和矩形剖面细线。简单轮廓可用 `caxa_inspect_native_profile` 重读；定位图可选 `source="native_file"`，不显示标注与文字。用 `caxa_create_native_exb` 先预览线、圆、弧或文字，核对后带 `preview_id` 另存，不能覆盖已有文件。

`caxa_generate_native_part` 可按尺寸预览并生成法兰、圆角安装板孔阵列和阶梯轴的单视图轮廓。

`caxa_export_part_parameters` 创建三页示例参数表，删除不用的示例行。`caxa_generate_part_series` 先预览，再带原 `preview_id` 在新目录内生成 1–32 份图，允许指定一张未签批的单页 EXB 母版；需要下述工作簿组件。

## 常用命令

从解压目录打开命令提示符；不需要 PowerShell。

```bat
run-app.cmd --config codex
run-app.cmd --config generic
run-app.cmd --check
```

`generic` 输出使用 `mcpServers` 的 JSON 配置。双击 `check-env.cmd` 或执行 `--check`，检查实际运行目录、版本、工具数、组件和 CRX 连接。不改系统配置。图板未安装时检查返回码为 1，离线功能仍可用。`service.manifest_consistent` 应为 `true`；`actions` 列出当前可用功能和缺少的条件。Excel 仅检查组件位置，实际导出才验证工作簿。

| 我想做什么 | 可用能力 |
| --- | --- |
| 生成一张法兰 DXF，或更改 DXF 上匹配的四孔 | 可离线生成或另存新文件，不覆盖原件。 |
| 打开 EXB，确认图纸路径，再检查圆心和直径 | CRX 在运行中的 2027 打开图纸并读取当前页的独立圆；可同磁盘上的 EXB 核对。测试请用副本，不要对工程原图试验。 |
| 读取标题栏、图框、序号并统计明细 | `caxa_inspect_drawing_info`、`caxa_read_bom` 默认读离线显示缓存；`source="native_file"` 用图板独立数据库读已保存文件，`source="native"` 读指定的活动图。 |
| 导出明细表 Excel | `caxa_export_bom_excel` 另存新 `.xlsx`，保留原行并按材料、采购和单位分组。Excel 导出另需本机工作簿运行环境（不随 ZIP 分发），默认使用用户目录下 `.cache/codex-runtimes/codex-primary-runtime/dependencies/node`；也可指定 `CAXA_REPORT_NODE` 为带 `@oai/artifact-tool` 的运行环境 `bin/node.exe` 绝对路径。 |
| 核对整套 EXB | `caxa_check_drawing_set` 按文件夹核对标题栏与明细代号，默认只查本层，不改图。可选 `recursive=true`；指定新 `.xlsx` 路径才会生成报告，需同上工作簿运行环境。 |
| 批量填写并按图号另存 | `caxa_batch_update_titleblocks` 先预览，确认后整批另存到新目录。只改名可离线；改字段须加载支持 `fill_copy` 的 CRX。输出目录必须是原图目录外的新目录。 |
| 批量转换 EXB 版本 | `caxa_batch_convert_exb_version` 先预览，再通过 CRX 官方 `saveAs(CRxDbExbVersion)` 转换到 `2011/2013/2015/2018/2022/2024`；输出到输入目录外的新目录，逐张重开并比较可读图页、字段和明细后才整体发布；不代表目标旧版实机打开已验证。`2025/2023/2021` 当前会拒绝。 |
| 填写单页 EXB 已有字段 | 用 `caxa_update_titleblock` 按准确字段名预览，传相同参数和 `preview_id` 才另存新文件。只基于已保存版本，不含未保存的窗口修改。必须返回 `fields_verified` 和 `published=true`，不代表全图几何已验收。 |
| 在 EXB 中改孔、保存 | 用 `caxa_inspect_native_design` 读取已保存单页图，`caxa_resize_native_circles` 每次改 1–16 个独立圆。不会同步修改尺寸、文字或约束。原来的界面工作副本流程也保留。 |
| 阶段标记改为空、S、D | `caxa_batch_update_titleblocks(stage_mark="SD")` 支持单格和已识别的三格布局。先核对 `stage_fields`。手工逐格填写时先原生读取实际三格名称。单图或批量填写时把第一格放进 `clear_title_fields`，第二、三格用 `title_fields` 赋值；图框可用 `clear_frame_fields`。清空需要 CRX 1.2 的 `explicit_clear`，不要传空字符串。 |
| 整套联动改图号 | `caxa_renumber_drawing_set` 传项目目录、原图树外的新目录，以及 `number_map`（旧号 → 新号）或 `old_prefix` 和 `new_prefix`。按唯一标题栏图号同步同值图框和各级装配的编号，不动序号。先核对预览，再传相同参数和 `preview_id`。仅 `renumber_verified` 且 `published=true` 才已交付。默认含目录与改号明细，缺工作簿环境可设 `include_catalog=false`。`include_pdf=true` 另附全套同名整图 PDF，打印条件见上。 |
| 修改图号，不改序号 | `caxa_read_bom(source="native_file")` 的 `statistics.column_roles` 区分序号、编 号和名 称。用 `caxa_update_bom` 的 `allow_code_change=true` 改图号；文本格可用 `clear:true` 代替 `new`。批量工具每图的 `bom` 下传 `file_revision`、`space_name`、`edits` 和改号开关，可同时改标题栏、图框和明细。一律预览、复核、另存，不自动同步未指定图纸。 |
| 编辑明细表、换图框 | `caxa_update_bom` 修改单元格；`caxa_edit_bom_rows` 增行、排序、删除无引线的普通二维行；暂不增删明细列。指定 `sort_by="code"` 按编号自然升序。排序不重编号，删行会重建表，不用于三维关联表。`caxa_replace_frame_template` 可用 `templates_by_paper` 选同幅面同方向空白 `.cfm` 图框，不替换标题栏。 |
| 通过 Excel 批量修改 | `caxa_export_titleblocks_excel` 与 `caxa_import_titleblocks_excel` 处理标题栏；`caxa_export_bom_edit_excel` 与 `caxa_import_bom_excel` 处理明细，并可选择联动唯一配套零件图。请使用对应填写表，不要回传统计报表。 |


## 批量转换 EXB 版本

对 Agent 说：“把这个项目目录下的 EXB 全部转换成 2024 版，保存到新的 `EXB-2024` 目录，不要改原图。”
工具会先给出扫描预览，确认后再逐张使用官方 CRX `CRxDbDatabase::saveAs(..., CRxDbExbVersion)`，并重新打开每个输出文件核验。目标版本只支持 `2011`、`2013`、`2015`、`2018`、`2022`、`2024`；当前 CRX 不支持的版本会拒绝，不能把文件扩展名或缓存文本当成版本转换。输出目录必须不存在且位于输入目录之外；任意一张失败或回执不明，整批都不发布，回执不明只按原请求号查询。

## 图纸复核

- “列出这张 EXB 的图页，检查第二页的直径标注候选和明细序号。”使用 `caxa_list_exb_pages` 和 `caxa_review_exb`。同值不是关联证明。
- “高亮选中的独立圆。”`caxa_preview_exb` 使用 `caxa_inspect_exb` 的实体 ID 与文件版本，返回定位图，省略图块、尺寸和文字。它不是生产图。
- “对比这两份 EXB，列出图框字段、标题栏、明细和孔径变化。”`caxa_compare_exb` 默认读显示缓存，当前版单页图可用 `source="native_file"`。不比较所有图元，歧义需人工复核。

## 整机用量与反查

`standard_part_totals` 从末级小计中单列标准件标注和标准代号候选，不重复累加。规格和型号不同的行分开统计，代号匹配不代表已核准采购。

`assembly_tree` 显示每次引用，`material_totals` 按来源、材料和单位汇总末级用量。缺有效单重、原总重与计算值不一致时保留数量，不计重量。重量单位未注明不推定为千克。

对 Agent 说：“以目录里的 HM-00 图号为根，统计两台的用量，反查 HM-00-02-0201，并列出没算进去的分支。”`caxa_analyze_assembly` 依赖唯一标题栏图号。`known_leaf_totals` 是可确认的小计；`issues` 说明缺图、重号、循环或无效数量。`references` 仅限指定根图下已到达的分支。可在首页指定新的 `.xlsx` 导出整机用量、未计入分支和反查路径。禁止用不完整小计直接下采购单。

## 技术要求

对 Agent 说：“在该工程里查含‘毛刺’的技术要求，给我看原文和图页坐标。”`caxa_read_technical_requirements` 能读取单图或目录中已放置的可见文字。单独图块正文仅是候选，不支持写回。

## 工程变更

对 Agent 说：“比较两个版本的工程目录，找出改名、用量和材料变更，列出每版受影响的上级装配，另存变更报告。”`caxa_compare_drawing_sets` 只按唯一标题栏图号匹配，不能确定的关联单列。默认离线，反复扫描会校验文件内容再复用解析。不是全图几何审查。

## 整套交付

用 `caxa_check_drawing_set` 的 `project_index` 查看图纸分类和总装候选，`direct_links` 查看明细引用。普通 EXB 交付可传 `organize="kind"` 按类型分目录，或用 `organize="source"` 和 `recursive=true` 保留原目录结构。

仅适用于工具列表含 `caxa_prepare_delivery` 的版本，旧版压缩包不会自动更新。可让 Agent“列出整个文件夹的 EXB，按图号和图名整理，要求图号唯一，明细序号重复时拦下”。先看预览、复核提示和目标路径，确认后另存到原目录外的新目录。原件按字节复制，附 `changes.json` 和图纸目录；没有工作簿组件时用 `include_catalog=false`。

只对本工具无母版的系列原始目录，可另选毫米轮廓 `dxf`、`pdf`、`pdf_book`。`source="series"` 依赖同目录原始 `changes.json`，核对文件摘要后按记录的参数重绘，不解读图页。`native_file` 还需图板与 CRX 1.1 逐项核对。合订本按目录排序带书签，不是原图转换，不会发送打印任务。轮廓 PDF 已内置 `reportlab` 和 `pypdf`，另需微软雅黑字体；可把 `CAXA_REPORT_PYTHON` 指向其 `python.exe`。Excel 工作簿组件仍需另配。`caxa_status.profile_pdf` 只检查路径，不保证实际导出成功。

## 第一次试用

让 Agent 先“检查连接并列出当前工具，再用一张样图副本读取标题栏、明细和独立圆，不保存”。如果工具数与 `BUILD-INFO.txt` 不同或连接的是旧模块，请核对客户端启动路径与随包清单。自动加载使用本机固定版本目录，运行 `manage-crx.cmd verify` 核对实际加载路径、摘要与样图读回；纯便携模式则核对手动加载的文件是否为当前包内 CRX。不要同时运行两个目标图板实例。

原生编辑以磁盘已保存版本为准。要求 Agent 先展示新旧值和输出路径，确认后使用原参数和 `preview_id`，仅另存新文件或新目录。结果为 `published=true` 后再验收，必要时用 `native_file` 重读；请求状态不明时凭 `request_id` 查询原回执，不要重复写入。`cleanup_pending` 表示临时目录可能仍被使用，请保留；迟到的原生回执不等于已经核验、发布成品。更改圆径后须复核尺寸标注、视图和技术要求。本工具不替代人工审图。

`BUILD-INFO.txt` 记录源码提交、内置 Python 版本和 CRX 校验值。Python 许可在 `runtime/LICENSE.txt`，第三方依赖的许可随各自的软件包保留。


## 工程自动化

- 对选区内的配套图用 `role_fields` 指定新值，或沿用已有标题栏。`caxa_batch_update_titleblocks` 传 `sync_bom_from_titles=["name","material"]`，仅按唯一图号联动装配明细。核对 `bom_sync.skipped_counts` 与每格 `title_source`。不能同时改号或手工传 `bom`。`caxa_scan_titleblock_templates` 的 `template_folder` 可另列出本地模板库。
- 增量任务可设 `max_prints` 限制本轮新打印页数。另一个客户端可用 `caxa_status(plot_output_folder=...)` 只读查询，向 `caxa_publish_plot_set` 仅传原输入、输出目录及当前页的 `pause_after_request_id` 请求页后暂停。`pause_requested` 不代表已经暂停，原任务返回 `paused` 后按原目录重新预览并确认。不会强制取消驱动。
- 已保存图纸可用 `caxa_search_projects` 跨目录检索，`caxa_inspect_papers` 查图页和幅面。`examples/engineering-rules.json` 是示例，不是默认企业标准。先复制、按单位要求修改，再交给 `caxa_audit_project`；修复建议不会自动改图。
- 例：“按根图号核对齐套，只交付确定引用的图纸；将两版按十台用量对比，把未核实项单列。”对应 `caxa_prepare_delivery` 的 `root_number` 和 `caxa_compare_usage`。改号追踪须保留原来的 `changes.json`。
- 例：“只打印新版的变化页和缺页，按 A3、A4 分册，再出总册。”用 `caxa_publish_plot_set`，指定新的输出目录和含 `plots.json` 的旧目录。需可见、空闲、原图无未保存修改的图板。遇到中断保留断点；未知回执只查原请求。`caxa_review_pdf` 可脱离图板审查或红绿叠图。
- `caxa_apply_title_template` 用 .chd 添加或更换标题栏；`caxa_replace_notes` 只处理可核验的单页直接文字。`caxa_check_profile` 和 `caxa_transform_profile` 仅用于简单二维轮廓。尺寸与文字适配需人工复核。所有改图先预览、另存新件。明细的编号/代号是图号，不是序号。
