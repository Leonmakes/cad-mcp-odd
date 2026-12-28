# CAD 命令、证据与宿主验收

适用于 0.2.0，`api_revision=2026-12-28-modular-v4`。[返回安装与模块选择](../README.md)

真实 CAD 验收使用可丢弃的图纸副本和独立输出目录。关闭、放弃保存、替换文件和插件命令都可能带来不可逆的修改。以下示例使用虚构路径和绑定值，运行时请使用同一连接中刚刚读到的完整对象。这里列出的是验收步骤，不代表某个实际宿主已经通过。

## 1. 连接后固定目标

1. 先调用 `cad_status`。检查模块、权限、`com_available` 和 `connected`。离线状态可以拿到版本与工具配置。
2. 调用 `cad_connect`，传 `{"launch_if_absent":false}`。核对进程、窗口、图名和文件路径后保留 `binding`。不要仅按标题判断多个版本的 CAD。
3. 每次读写传最近确认的 `expected_binding`。`drawing_snapshot`、`close_document`、`reopen_document` 必须提交全量字段。以下参数用于 `query_entities`。

```json
{
  "expected_binding": {
    "session_id": "example-session",
    "process_id": 1234,
    "hwnd": 123456,
    "document_id": 1,
    "document": "sample.dwg",
    "path": "C:\\CAD-Lab\\sample.dwg"
  },
  "types": ["line", "circle", "polyline"],
  "geometry": true,
  "bbox": false,
  "cursor": 0,
  "limit": 100,
  "max_scan": 20000
}
```

`cursor` 是模型空间的原始索引。每次沿用相同条件，把上页 `next_cursor` 作为下页 `cursor`，直至其为 `null`。一页零匹配仍可能需要继续。`matched` 只统计本次实际扫描的匹配数。旧 `offset` 会从头跳过匹配项，不要与游标混用。每页都应检查 `read_error_count`、`read_errors`、`modelspace_changed`，必要时再看实体的 `geometry_error` 和细节完整性。扫描期间保持图纸不变，数量未变也可能存在替换实体或修改属性。

多段线应检查 `width_status`、`polyline_details_complete` 和各顶点宽度。`non_uniform` 时 `constant_width=null`，有完整逐顶点证据时可保留原始属性异常。`unknown` 和缺失值不能折算成 0。读取已知对象可直接调用 `get_entity`，`handle` 只在相应文件内有意义。

主动切换使用 `list_documents` 和 `activate_document`，重名用 `index`，保留新绑定。手动切图后普通工具拒绝继续。核对 `cad_status.current_target`，确认是预期目标后向 `cad_bind_session` 传其中的 `session_id`、`process_id` 和 `document_id`。如果进程断连，重启 MCP 并重新确认。被关闭流程锁定的会话需先查询文档操作记录。

## 2. 批量绘图与撤销

在测试副本上向 `cad_batch` 提交以下对象，实际调用时补入本次 `expected_binding`。

```json
{
  "ops": [
    {"op":"line","start":[0,0],"end":[100,0],"layer":"QA","color":"red"},
    {"op":"circle","center":[50,30],"radius":10,"layer":"QA"},
    {"op":"text","position":[0,50],"text":"Section A","height":3,"layer":"QA"}
  ],
  "atomic": true,
  "stop_on_error": true,
  "zoom_extents": false
}
```

按 `results` 核对每一步。一次 `offset` 可能返回多个 `handles`。`succeeded` 是成功的操作数。图层、颜色、线宽、旋转和闭合等显式属性可能触发写后检查。

| 结果 | 处理 |
| --- | --- |
| `rolled_back=false` | 没有确认回滚。按 `handles` 和 `results` 检查保留的修改。 |
| `rolled_back=null` | 无法确定撤销结果。逐项句柄仅供定位，回图纸核对。 |
| `rollback_submitted=false / true / null` | 分别表示未提交、已提交、无法确认是否提交。 |
| `outcome_unknown=true` | 立即停止后续写入。检查原图、截图、回执和文件，避免重发。 |

`atomic=true` 是有条件的撤销请求。启动时已有活动命令、已有撤销组、撤销被关闭或身份不确定时会拒绝相关操作。只有能确认刚结束的非空组、模型空间数量变化等条件时才可能提交 `U`。只改属性或移动图元时可能没有可证明的数量变化。不要在测试中并发手工编辑。请求过期会阻止后续业务提交，不能打断已进入 CAD 的调用。结束本次撤销组或恢复原打印状态等清理仍可能继续。

## 3. 发送插件命令和读取回执

`send_command` 可执行任意宿主命令、插件或 AutoLISP。仅执行已理解并信任的内容。优先一次提交完整命令与参数。示例在测试图画一条线，最后一项空字符串用于结束连续绘制。

```json
{
  "request_id": "lab-line-001",
  "text": "._LINE",
  "responses": ["100,0,0", "200,0,0", ""],
  "mode": "command",
  "append_enter": true,
  "wait": true,
  "timeout_seconds": 30
}
```

- 同样可以只用 `"text":"._LINE\n100,0,0\n200,0,0\n\n"`。JSON 解码后需要真实换行。已有空行会保留。`responses` 仅用于单行命令和单行参数，要求 `append_enter=true`。`mode=input` 只是交互兼容入口，遇到弹窗或忙碌的 COM 可能无法继续。
- `request_id` 在当前 MCP 进程中用于防止重复提交，只能匹配原输入及原目标。每个新意图使用新 ID。重启后不恢复去重。`wait=false` 省去后续空闲等待，宿主的 `SendCommand` 本身仍可能阻塞。
- `command_receipt({"request_id":"lab-line-001"})` 可在工作线程阻塞时读取当前会话的回执。关注 `wire_text`、`trailing_enters`、事件时间线和 `journal_error`。迟到的 `send_returned` 不会把先前超时改成业务成功。`command-journal/*.jsonl` 可能包含完整命令、项目路径和参数，须与图纸一起保护。
- `command_status` 读取活动状态，不能可靠区分等待输入与计算。`wait_for_idle` 只观察连续空闲。`submitted`、`idle_observed` 及 `command_succeeded=null` 均不足以判定插件业务通过。用 `query_entities` 断言数量、端点、半径等，或比较前后快照。
- `cancel_command` 在活动命令且宿主可响应时尝试发送两次 Ctrl+C，已完成的图元保留。命令超时不自动取消。遇到模态弹窗、长时间忙碌或结果不明时先查看原窗口，必要时由操作者处理。

### 运行现有示例

```powershell
python .\examples\plugin_test_runner.py .\examples\plugin_smoke_suite.json --output-dir C:\CAD-Lab\run-001
```

[示例套件](../examples/plugin_smoke_suite.json) 使用原生命令。运行器附着已经打开的 CAD，核对绑定后**新建一张测试图并实际发送命令**。它不自动保存、关闭图纸或重试。`--output-dir` 要使用新路径。各用例共享该图，数量断言是绝对数量。没有结果断言只能标为 `unknown`。第一次失败或结果未知后停止，查 `summary.json`、截图和命令日志。不要在没有隔离的工作图上执行交互超时诊断用例。

## 4. 截图与快照

- `capture_view` 的 `scope=drawing` 尝试裁出绘图区，裁剪失败不会改发整窗。`scope=window` 可包含可见命令行和项目标题，无法保证独立弹窗入图。整窗未确认文档，`document_verified=false`。绘图区截图默认按配置先缩放，保持视图时传 `zoom_extents=false`。只读模式强制不缩放且不接受 `save_path`。
- `drawing_snapshot` 接受 `sentinels={"mainLine":"1AF","outline":"2B7"}` 和采集上限。当前 `schema_version=2`。默认最多 5,000 个实体、每个最多 4,096 个顶点。其证据覆盖模型空间、部分实体几何、宽度、基础属性和图层。不能推断未覆盖的布局、块定义、代理对象内部或所有扩展数据。
- `diff_snapshots` 用同一进程返回的 `before_id` 和 `after_id` 比较同来源、同范围的两个快照。哈希不符、来源不同或版本冲突不能混比。任一 `capture_complete=false` 时，`no_changes_in_captured_scope=null`。截断、读失败和不完整顶点都需要单独解释。

只读探针要求实际 PID。实体探针使用完整路径和新 JSON 文件名，快照探针使用图纸名称和新输出目录。

```powershell
python .\examples\read_only_entity_probe.py --process-id 1234 --document C:\CAD-Lab\sample.dwg --handles 1AF 2B7 --output C:\CAD-Lab\entity-check.json
python .\examples\read_only_snapshot_probe.py --process-id 1234 --document sample.dwg --sentinel mainLine=1AF --output C:\CAD-Lab\snapshot-check
```

## 5. 保存、关闭和重开

1. `save_drawing` 向新的 DWG 路径另存并更新绑定。需要保留原文件时使用新文件名。指定已有目标必须显式允许 `overwrite=true`。保存到当前路径还需要当前图纸可写。
2. 调用 `close_document` 时传完整 `expected_binding`、唯一 `request_id` 和 `save_policy`。`save` 用于已有可写文件，`discard` 会丢弃未保存修改。检查 `closed_verified`、`reopen_available`。`persistence_verified=false` 表示需要重开核对。
3. 关闭后的自动接替文档不会成为当前测试目标。超时用 `document_operation_status` 查原请求。只对本会话确认关闭且可重开的文件执行 `reopen_document`，传关闭前完整绑定、`close_request_id` 和新的 `request_id`，默认 `read_only=true`。
4. 重开后保留新的绑定，用同一组哨兵和同一采集范围核对落盘结果。已在进程里打开的同路径文件不能充当重开证据。未命名图纸放弃关闭后可能无法重开。

## 6. 打印和离线机械工具

先用 `list_layouts`、`list_plot_configs` 和 `list_paper_sizes` 确认本机名称。`plot_to_pdf` 默认打印范围为 `extents`。按布局打印指定 `area=layout`。核查纸张、内容范围、方向、原活动布局、打印参数及后台打印设置是否恢复。PDF 文件结构检查无法验证页面内容。

`generate_three_view` 使用统一的板件和通孔尺寸。`generate_support_frame_drawing` 是待复核示意图。默认 D1 参数中孔中心半径 32 mm 减孔半径 9 mm 小于轴半径 30 mm，需核对 `geometry_warnings`，本版保留输入尺寸。

安装 `.[cad]` 后用 `generate_step_model` 或 `generate_assembly_step` 输出 STEP，再用 `project_step_to_dxf` 投影。装配件为显式定义的长方体或圆柱。`reference_image_path` 只记录来源。`write_step=false` 或 `write_dxf=false` 仍写出配套 Python 源码。只读模式禁用这三项文件工具。STEP 回读、DXF 回读和文件配对发布均需成功。遇到文件占用或恢复失败时先检查报错中的路径，保留恢复副本。

## 7. 实机验收记录表

每轮记录 CAD 产品与版本、插件版本、图纸副本、MCP 版本与配置，并保留分支实际结果。下表均待目标宿主验证。

| 场景 | 应核对的结果 |
| --- | --- |
| 只读连接、多版本、多文档 | 不新开宿主，切图或换进程后旧绑定被拒绝，同名文件不串图 |
| 批量绘图、首次失败、撤销组占用 | 不撤用户旧修改，检查每一步句柄和部分写入 |
| 原生命令、插件输入、交互弹窗 | 只发送一次，回执可追踪，几何断言与截图吻合 |
| 文字、图层、块、填充、三维折线 | 不改变活动文字样式，检查字体、块基点、填充边界和 Z |
| 保存、关闭、重开 | 旧绑定失效，目标文件和哨兵属性落盘正确，未操作其他文档 |
| PDF、GDI 截图 | 打印状态恢复，绘图区裁剪正确，整窗标明未核实文档 |
| 天正平面 | 用已知房间表核对墙体、嵌套块、内孔、同面积房间及漏识别情况 |
| 独立消防、组合使用 | 只预览时不画图，单位和候选图层正确，结果保留人工复核状态 |
