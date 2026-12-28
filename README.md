# CAD-MCP-ODD 0.2.0

[English quick start](README.en.md) · [插件命令与验收](docs/commands-and-acceptance.md) · [本次审查与迁移依据](docs/2026-12-28-deep-review.md)

通过本地 MCP stdio 连接 Windows CAD。通用工具覆盖查图、绘图、块、布局、出图、命令回执和离线机械几何。目标宿主为 AutoCAD、浩辰 CAD 和中望 CAD，具体版本需实机验证。

**默认只启用 47 个通用工具。** 天正识别与消防候选布点分别启用。使用普通 CAD 无需天正，也无需安装 NumPy、SciPy 或三维建模库。只读模式单独选择。

## 先选使用方式

| 需求 | 启动参数 | 工具数 | 加 `--read-only` | 额外依赖 |
| --- | --- | ---: | ---: | --- |
| 通用 CAD | 省略或 `--modules core` | 47 | 22 | 无 |
| 通用 + 天正房间 | `--modules tianzheng` | 48 | 23 | `[tianzheng]` |
| 通用 + 消防候选 | `--modules fire` | 49 | 24 | 无，提供房间轮廓 |
| 通用 + 两个扩展 | `--modules all` | 50 | 25 | `[tianzheng]` |

`--modules tianzheng,fire` 等同 `--modules all`。两个扩展随同一个 Python 包分发，只有选中后才加载及注册。消防包含一个旧名称兼容入口。`[cad]` 单独安装 build123d 和 ezdxf，用于生成 STEP 和投影 DXF，不影响模块选择。

### 安装和检查

需要 Python 3.11 或更高版本。含三维后端的环境建议先用本次验证过的 Python 3.12。以下 PowerShell 命令在源码根目录执行。

```powershell
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -e .
& $python -m cad_mcp_odd --version
& $python -m cad_mcp_odd --list-tools
& $python -m cad_mcp_odd --modules fire --read-only --list-tools
```

需要天正时执行以下命令。安装 Python 依赖不会安装天正软件。读天正对象仍需能识别相应对象的 CAD 宿主。

```powershell
& $python -m pip install -e ".[tianzheng]"
& $python -m cad_mcp_odd --modules all --list-tools
```

`--list-tools` 打印 JSON 后退出，不连接 CAD。去掉它即在 stdio 上等待 MCP 客户端。也可安装构建好的 wheel，使用控制台命令 `cad-mcp-odd`。

### 接入 MCP 客户端

把 `command` 换成上面 `$python` 的完整路径。以下例子仅附着已运行的宿主，适合先读图。需要修改图纸时，移除 `--read-only` 并重新启动 MCP 进程。

```json
{
  "mcpServers": {
    "cad": {
      "command": "C:\\cad-mcp-odd\\.venv\\Scripts\\python.exe",
      "args": ["-m", "cad_mcp_odd", "--modules", "core", "--read-only"]
    }
  }
}
```

如果 `cad-mcp-odd` 已在客户端的 PATH 中，可直接采用 [通用只读](examples/mcp.core.json)、[完整只读](examples/mcp.all.json) 或 [英文只读](examples/mcp.en.json)。加 `--tool-language en` 会切换握手提示、工具说明及输入字段说明。默认中文，语言选择不改变参数值、权限或图纸。部分运行提示、业务结果及报错仍为中文。

### 升级 0.1.x

1. 原有普通启动命令现在得到通用清单。需要旧版全部 50 个名称时安装 `.[tianzheng]`，将客户端参数设为 `["-m","cad_mcp_odd","--modules","all"]`。重新启动 MCP 连接，客户端若缓存工具表也应刷新。
2. 在 `cad_status` 核对 `api_revision = 2026-12-28-modular-v4`、`modules`、`read_only` 和 `tool_language`。`com_available` 表示 COM 支持库可用，宿主连接状态看 `connected`。
3. 天正和消防都默认 `draw=false`。写入候选图必须显式传 `true`。已有 DWG、PNG、PDF、STEP、DXF 和配套脚本默认拒绝覆盖。严格检查未知键、重复配置键、非有限数、批量 `op` 和参数类型。
4. `place_fire_devices` 是 `suggest_fire_device_layout` 的兼容别名。旧的包内 `rooms`、`tianzheng`、`fire` 导入和 `CadService` 上的专用方法已移到 `extensions/`。Python 集成优先通过 MCP 工具，或使用 `build_registry(config.modules)` 查看当前注册表。
5. 旧 `cad.regen_after_each_op` 和 `capture.method=auto/window` 只为读取既有配置而保留，移除它们即可。截图范围用 `capture.scope` 指定。旧 `capture.method=export` 不受支持。历史文档中的版本号、工具数与实测数据属于对应旧版。

## 两个独立扩展

### 天正

`extract_rooms` 按毫米读取墙体、洞口和标签，返回外环 `polygon`、内环 `holes`、面积与匹配依据。先传 `{"draw":false}` 查看 `plans_detected` 和 `plan_bounds`，再指定从 0 开始的 `plan_index` 或 `region=[x1,y1,x2,y2]`。`resolution` 默认 50 mm，`wall_dilate` 默认 60 mm。栅格算法会近似边界，注意小房间、窄通道、异形墙和图块变换。

检查 `scan_complete`、`harvest`、`area_checked_rooms`、`unmatched_labels_in_scope` 及每个房间的 `warnings`。`area_matches=null` 表示没有可比的声明面积。等面积且缺少可靠位置的标签保留未匹配。采集不完整时拒绝回绘。回绘默认使用 `AI-房间识别` 图层，绿色表示面积在容差内且无警告，黄色需核对，红色表示已发现面积不符。

### 消防

`suggest_fire_device_layout` 可以直接使用二维外环和孔洞。只启用 `fire` 时 `rooms` 必填，预览不需要 CAD。两个扩展都启用时，省略 `rooms` 可从当前毫米图纸采集。显式传入 `rooms` 时不能再传 `region`、`plan_index`、`resolution` 或 `wall_dilate`。

```powershell
& $python .\examples\fire_preview.py
```

该脚本通过真实 MCP stdio 读取 [房间样例](examples/fire_rooms.json) 和 [合成规则](examples/fire_rules_demo.json)。8 m × 6 m 的外环扣除 2 m × 2 m 内孔，有效面积 44 m²，示例返回两个候选点。下面是直接调用工具时的参数，`rules_path` 需指向服务器可读的文件。

```json
{
  "devices": ["demo"],
  "units": "m",
  "rooms": [{
    "name": "Office A",
    "polygon": [[0,0],[8,0],[8,6],[0,6]],
    "holes": [[[3,2],[5,2],[5,4],[3,4]]]
  }],
  "rules_path": "C:/cad-mcp-odd/examples/fire_rules_demo.json",
  "draw": false
}
```

- `units` 支持 `mm`、`m`、`in`、`ft`。返回坐标、离墙距离和回绘均沿用输入单位，回绘前自行确认当前图纸单位一致。规则距离固定为 mm，面积固定为 m²。完整的 `extract_rooms.rooms` 记录只能按 mm 输入，面积按实际轮廓重算。显式输入只代表本次传入的轮廓，传递前需核对上游采集质量。
- 规则优先级为 `rules_path`、`CAD_MCP_ODD_FIRE_RULES`、[内置中国地区示例](src/cad_mcp_odd/extensions/fire/fire_rules.json)。使用当地要求时复制并审查单独的 JSON。`devices` 键须存在，`label` 需可用于图层名，`protect_radius` 必须为正。带 `_` 前缀的注释被忽略。`skip_small` 只影响被分类为小房间的 `smoke` 和 `heat`，内置示例默认跳过，自定义默认保留。
- 内置示例候选层以 `AI-消防-候选-` 开头，自定义规则以 `AI-Fire-Candidate-` 开头。显式回绘画圆形占位符。单次请求最多尝试 20,000 个网格候选位置。检查 `rules_origin`、`unverified_rule_fields`、`missing_constraints`、各设备的 `warnings` 与 `rooms_processed`。
- **仅供人工复核。** `coverage_2d` 只描述已处理房间中有效二维抽样点的覆盖情况。连续区域、梁、吊顶、送回风口、标高、分区、疏散条件及属地规范仍要由专业人员核对。`status=review_required`，`compliance_verified=false`。

## 使用通用工具

| 工作 | 工具 |
| --- | --- |
| 连接与绑定 | `cad_status` · `cad_connect` · `cad_bind_session` |
| 文档 | `list_documents` · `activate_document` · `open_drawing` · `new_drawing` · `save_drawing` · `close_document` · `reopen_document` · `document_operation_status` |
| 读取与取证 | `drawing_summary` · `query_entities` · `get_entity` · `capture_view` · `drawing_snapshot` · `diff_snapshots` |
| 绘图与编辑 | `cad_batch` · `draw_line` · `draw_circle` · `draw_arc` · `draw_polyline` · `draw_rectangle` · `draw_text` · `zoom_extents` · `set_current_layer` · `drawing_settings` |
| 块与属性 | `create_block` · `list_blocks` · `block_attributes` · `add_attribute_definition` · `explode_block` |
| 布局与打印 | `list_layouts` · `activate_layout` · `list_plot_configs` · `list_paper_sizes` · `plot_to_pdf` |
| 插件与命令 | `send_command` · `command_receipt` · `command_status` · `wait_for_idle` · `cancel_command` |
| 机械与文件 | `generate_three_view` · `generate_support_frame_drawing` · `generate_step_model` · `generate_assembly_step` · `project_step_to_dxf` |

先调用 `cad_connect({"launch_if_absent":false})` 并核对进程、窗口、图名和路径。普通图纸工具只尝试附着。可写模式下直接调用 `cad_connect` 且省略参数，会允许启动宿主。保留返回的完整 `binding`，向接受该字段的工具传 `expected_binding`。切图、重开及另存后使用新绑定。手动切图后核对 `cad_status.current_target`，再用 `cad_bind_session` 确认。断连时重建 MCP 会话。

`cad_batch` 支持 20 个 `op`。绘制使用 `line`、`circle`、`arc`、`polyline`、`rectangle`、`text`、`hatch`、`insert_block`。编辑使用 `move`、`rotate`、`scale`、`copy`、`mirror`、`offset`、`erase`。标注使用 `dim_aligned`、`dim_rotated`、`dim_radial`、`dim_diametric`、`dim_angular`。每批最多 5,000 项，角度以度计。单次调用的撤销组不保证失败后恢复原图。出现超时或 `outcome_unknown=true` 先核对图纸，禁止自动重发。

`--read-only` 同时限制工具发现和服务端执行，不启动、切换、缩放或修改 CAD。只读允许本地快照、指定的离线预览以及读取现有文件。截图不允许指定落盘路径。命令、输出目录和日志可能包含项目数据，仅向受信任的本地客户端开放。详细操作见[命令与验收指南](docs/commands-and-acceptance.md)。

## 配置与开发

通过 `--config` 或 `CAD_MCP_ODD_CONFIG` 显式指定 [JSON 配置](config.example.json)。命令行优先于环境变量、配置文件和内置值。可设置 `CAD_MCP_ODD_MODULES`、`CAD_MCP_ODD_READ_ONLY`、`CAD_MCP_ODD_TOOL_LANGUAGE`、`CAD_MCP_ODD_CAD_TYPE`、`CAD_MCP_ODD_OUTPUT_DIR` 和 `CAD_MCP_ODD_LOG_LEVEL`。JSON 使用 `"modules":[]` 或 `"modules":["fire","tianzheng"]`。环境变量使用逗号分隔名称。未知、重复模块会阻止启动。

`cad.type` 支持 `autocad`、`gcad` / `gstarcad`、`zwcad`。`cad.text_style.mode` 默认 `auto`，只对含汉字的标签套用配置样式。使用本地图纸字体时选 `drawing`，全部使用指定字体时选 `always`。不会切换活动文字样式。相对输出路径限于 `output.directory`，绝对路径由调用方明确指定。

```powershell
& $python -m pip install -e ".[dev,tianzheng,cad]"
& $python -m pytest -q
& $python -m ruff check src tests examples
& $python -m ruff format --check src tests examples
& $python -m mypy src/cad_mcp_odd
& $python .\examples\benchmark_rooms.py
```

仅做核心和模块测试可省略 `cad`，实际建模用例会跳过。完整测试需要 `tianzheng` 的科学计算依赖。测试使用模拟宿主、真实 stdio 和可选的本地几何后端，宿主验收需单独执行。

项目声明采用 MIT 许可。早期思路参考 [Followmyself/CAD-MCP](https://github.com/Followmyself/CAD-MCP)。
