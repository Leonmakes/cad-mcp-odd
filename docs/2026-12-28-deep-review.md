# CAD-MCP-ODD 深度审查与重构记录

2026-12-28 · 0.1.0 → 0.2.0 · [使用手册](../README.md) · [实机验收步骤](commands-and-acceptance.md) · [项目术语](../CONTEXT.md)

## 结论

默认提供 47 个通用工具。天正提供毫米房间数据，消防消费二维轮廓和地区规则。两个扩展可以各自启用，也可以组合。普通 CAD 用户不必安装天正、NumPy 或 SciPy。读写权限与模块选择分开控制。优先修复的风险是写错图、重复执行、误撤销、把不完整读取当作成功，以及候选几何被误当作已验收结果。

本轮对照了改动前的源码副本、工具输入定义及测试结果。保留原有 50 个 MCP 工具名称，删除固定加载的房间和消防流水线、对异步方法的批量反射包装、重复的参数处理及过期构建缓存。包内模块路径有调整。没有改变既有地区规则数值，没有接触真实业务图纸、替换宿主插件或发布到外部仓库。

## 一、主要发现与处理

| 优先级 | 旧路径与影响 | 已落实的改动 | 复验入口 |
| --- | --- | --- | --- |
| P0 | 普通读取与写操作共用 COM 重试。创建对象、打开文件或发送命令在返回丢失时可能执行多次 | `controller._retry` 用于可重试读取，`_write` 单次提交。命令和关闭流程在提交前再次核对状态，保留可能已执行的信息 | [控制器](../tests/test_controller.py) · [命令](../tests/test_commands.py) |
| P0 | 排队、切图、重开同路径和再次绑定可能改变一次请求的实际目标。文件名不足以区分文档实例 | [会话](../src/cad_mcp_odd/session.py) 在异步等待前保留目标，串行作业内校验会话、进程、窗口、文档实例及路径。切换后核对实际返回对象。关闭流程不采用自动接替的图纸 | [绑定](../tests/test_binding.py) · [生命周期](../tests/test_document_lifecycle.py) |
| P0 | 调用者超时后，排队的工作仍可能启动。进入宿主后的命令也可能迟到 | [STA 工作线程](../src/cad_mcp_odd/com_worker.py) 区分排队与执行。过期作业和后续写入受限，已提交操作记录未知状态，清理原生资源仍可继续 | [队列](../tests/test_com_worker.py) · [命令](../tests/test_commands.py) |
| P0 | 批量第一个操作就失败时盲发 `U`，可能撤销用户之前的编辑。撤销请求返回也无法证明恢复 | 检查活动命令、`UNDOCTL`、既有撤销组、文档身份、模型空间数量。拒绝未能确认的撤销。分离 `rollback_submitted`、`rolled_back`、`outcome_unknown` | [操作](../tests/test_ops.py) · [模拟宿主工作流](../tests/test_sta_workflow.py) |
| P0 | 直接写正式文件或未检查打印结果，可能替换已有成果、留下半套文件或改变布局设置 | [输出发布](../src/cad_mcp_odd/outputs.py) 默认拒绝覆盖。PNG、PDF、STEP、DXF 先验证临时产物。配套源码发布失败可恢复，恢复失败保留备份。DWG 直接保存并核对绑定、路径和文件。PDF 核查打印返回值、文件头尾、布局及后台打印恢复 | [文件](../tests/test_artifacts.py) · [打印](../tests/test_blocks_and_publish.py) |
| P1 | 所有用户都安装科学计算依赖并看到地区工具。旧房间与点位入口省略 `draw` 会回绘 | [组合入口](../src/cad_mcp_odd/extensions/__init__.py) 仅按显式选择导入。消防单独运行时 `rooms` 必填，组合时注入房间提供者。两个模块先预览，采集不完整禁止回绘 | [模块矩阵](../tests/test_modules.py) · [策略](../tests/test_tool_policy.py) |
| P1 | 过滤查询反复跳过已读内容，扫描上限和坏实体可能被解释为已全部读取 | [模型空间扫描](../src/cad_mcp_odd/query.py) 增加原始索引游标、可继续的空页、失败计数及集合数量变化标识。快照保留缺口和非统一宽度，缺失证据不能证明一致 | [查询](../tests/test_query.py) · [快照](../tests/test_snapshots.py) |
| P1 | 每个房间复制全图掩膜。仅按面积匹配容易把相同面积的客房互换，内孔与块基点处理影响实际可用区域 | 连通区域只处理对应窗口，保留内环与实际内点。嵌套变换考虑块原点、旋转、镜像和缩放。位置、文字、面积有歧义时保留未匹配，缺少声明面积返回 `null` | [房间](../tests/test_rooms.py) · [天正](../tests/test_tianzheng.py) |
| P1 | 消防计算依赖天正读取，空样本和局部规则易让结果被误解 | 独立支持带孔轮廓和四种长度单位。按轮廓重算面积，校验自交、孔洞关系、规则键和计算量。列出未验证字段，覆盖只统计有效内部样本，始终保留人工核对状态 | [消防](../tests/test_fire.py) · [模块矩阵](../tests/test_modules.py) |
| P1 | 三维坐标、块属性、全局字体及 GDI 对象生命周期可能造成图元失真、其他标签被改或资源泄漏 | 区分二维和三维多段线，核对关键写入属性，块替换前核查复制结果。字体按标签决定。原生截图使用正确的句柄宽度，读位图前复位选中对象，裁剪失败拒绝扩大截图范围 | [控制器](../tests/test_controller.py) · [截图](../tests/test_capture.py) · [块](../tests/test_blocks_and_publish.py) |
| P1 | 右视图、装配圆柱旋转和投影重叠边会造成图形错误，仅按文件存在判定成功无法发现 | 共享孔位与体积校验。绕装配 Z 旋转按正确顺序组合。可见边优先，圆和圆弧保留原生图元，其他曲线采样。支架默认 D1 干涉给出警告，保留原始尺寸 | [机械](../tests/test_mechanical.py) · [装配](../tests/test_assembly_backend.py) · [投影](../tests/test_step_projection.py) · [支架](../tests/test_support_frame.py) |
| P2 | 工具注册文件同时维护输入模型、转发、说明、域逻辑，改参数容易漏传。旧构建元数据遗漏已有依赖 | [工具注册](../src/cad_mcp_odd/tools.py) 由 1,442 行缩至 476 行，模型和策略各自集中，英文发现文本单独加载。版本由一个文件提供，清除旧构建产物 | [转发](../tests/test_tool_routes.py) · [stdio](../tests/test_server_e2e.py) |

### 模块依赖与行为

| 模块 | 职责 | 依赖方向 |
| --- | --- | --- |
| 通用工具 | MCP 握手、输入约束、会话、读写、命令、几何与文件 | 默认加载不导入 `extensions`。只读清单和直接调用都受服务端限制 |
| `extensions/geometry.py` 与 `plan.py` | 二维轮廓、内孔、平面、采集状态及回绘前检查 | 只依赖通用能力。内部长度用 mm，面积用 m² |
| `extensions/tianzheng/` | 从宿主采集对象并产出 `FloorPlan` | 延迟使用 NumPy 和 SciPy，独立于消防规则 |
| `extensions/fire/` | 校验外部轮廓、读取规则、计算候选和抽样结果 | 不导入天正实现。直接预览不接触 COM，组合时才可委托采集 |
| `extensions/__init__.py` | 组合工具，选择是否注入房间提供者 | 只接受内置名称，未请求的模块不参与注册和英文说明加载 |

同一 wheel 内保留扩展代码。以启动参数划分可发现工具和运行依赖，未建立多个独立发布仓库。`cad` 建模 extra 仍可独立安装。新增地区规则只需维护独立 JSON，属地的合规逻辑和专业判断需另行验证。

### 升级核对

- `--modules all` 下比较新旧 schema，工具名、顶层参数和原有必填字段均保留。`query_entities` 增加 `cursor/max_scan`，DWG 与 PDF 增加 `overwrite`，消防增加 `rooms/units/skip_small`。
- `extract_rooms` 与两个消防名称的 `draw` 由 `true` 改为 `false`。仅启用 `fire` 时输入契约需要 `rooms`。严格客户端也能验证完整房间记录。过期的程序内模块导入路径需迁移。未知键、拼错的规则、非有限数以及隐式字符串转数值会被拒绝。
- 中英文只切换握手提示和发现说明，公开参数、默认值和只读限制保持一致。错误代码保持稳定，部分运行消息和工程警告仍然是中文。
- 未把插件命令当作可随意重播的普通工具。回执仅在当前进程去重。保留完整输入的本地日志须作为项目资料保护。

## 二、可复现结果

| 环境 | 结果 | 范围 |
| --- | --- | --- |
| 改造前 Python 3.12、3.14 | 各 373 通过、2 跳过、1 未选 | 基线未运行会实际探测宿主的缺失实例用例 |
| Python 3.11.17 · MCP 2.0.0 | 749 通过、6 跳过 | 未安装三维建模后端 |
| Python 3.12.15 · MCP 2.4.1 | **755 通过，零跳过** | 含 build123d 0.11.1、ezdxf 1.4.5，语句覆盖 5,309 / 6,077，87.36% |
| Python 3.14.3 · MCP 2.0.0 | 749 通过、6 跳过 | 未安装三维建模后端 |
| Ruff 与 mypy | 87 个 Python 文件通过静态检查和格式检查，51 个源码文件通过类型检查 | 使用 `pyproject.toml` 的配置，类型检查允许缺失的第三方存根 |
| 干净的基础 wheel 安装 | 通用 47 / 只读 22，消防 49 / 只读 24 | 无 NumPy、SciPy、build123d、ezdxf。缺失天正依赖时明确拒绝启用 |
| 干净的完整 wheel 安装 | 天正 48 / 只读 23，全部 50 / 只读 25 | 通过依赖检查、实际控制台及 MCP 调用、STEP 到 DXF 回读 |

测试环境与业务输出目录分离。服务器启动、发现、读写策略和离线预览通过真实 stdio 测试。COM、宿主对象、操作切换和部分 Win32 路径使用替身。覆盖率按父进程的源码语句统计，独立 CLI 和几何子进程的实际执行未全部计入。对迟到回执的测试使用进入发送函数的线程信号，单独用虚拟时间验证记录日志期间过期的请求不会发出。

**房间提取。** [基准脚本](../examples/benchmark_rooms.py) 构造 20 × 15 个房间。Python 3.14 下先预热，再对同一配置独立测量三次。栅格为 925 × 1,425，分辨率 50 mm，墙膨胀 0。只计 `find_regions`，不包含导入、构造墙体或 COM 采集。

| 版本 | 三次耗时（秒） | 中位数 | 房间数 | 合计面积 |
| --- | --- | ---: | ---: | ---: |
| 改造前 | 1.751 / 1.894 / 1.828 | 1.8285 | 300 | 2,681.25 m² |
| 当前 | 0.06884 / 0.07438 / 0.06692 | 0.06884 | 300 | 2,681.25 m² |

此样例的中位耗时比约 26.6 倍。房间个数与面积相同不代表所有真实图纸的拓扑、文字归属或耗时都相同。另有内孔、镜像、同面积歧义和随机栅格测试。

**独立消防。** [示例](../examples/fire_preview.py) 使用 8 × 6 m 房间和 2 × 2 m 内孔，读取自定义规则，得到 44 m² 和两个候选点。内置示例也由基础安装包直接加载测试，运行时 CAD 工作线程未启动。

**离线机械。** 长方体旧版得到 24 条线，去重后为 12 条可见边。带偏心通孔板为 40 × 30 × 10 mm，孔中心 (7, 11) mm，孔半径 3 mm。旧投影产生 316 条线段，当前实际 STEP 回读体积 11,717.256661 mm³，与理论体积相符。DXF 重新读取为 17 个图元，其中 4 条隐藏线、1 个原生圆。该样例未覆盖任意复杂装配的遮挡与曲面投影。

## 三、参考项目与技术取舍

对照日期为 2026-12-28。日期取自 GitHub 公共仓库 `pushed_at`（UTC），表示推送时间，不能据此判断稳定性。此次独立实现功能，没有复制第三方项目源文件。

| 参考仓库 | 推送日期 | 对本项目的影响 |
| --- | --- | --- |
| [Followmyself/CAD-MCP](https://github.com/Followmyself/CAD-MCP) | 2026-08-14 | 保留原项目注明的早期参考，继续提供本地 Python 与 COM 接入 |
| [C48H74/autocad-mcp](https://github.com/C48H74/autocad-mcp/blob/main/docs/support-quality.md) | 2026-12-27 | 借鉴服务端执行只读限制的方式，另为混合工具约束实际字段 |
| [bimwright/dwg-mcp](https://github.com/bimwright/dwg-mcp) | 2026-12-27 | 对照工具集、进程与文档绑定以及原生事务。该项目列出的目标范围为 AutoCAD 2022–2027，本项目仍有 2020 和多宿主需求 |
| [U-C4N/Autocad-MCP](https://github.com/U-C4N/Autocad-MCP/blob/main/docs/engines.md) | 2026-12-22 | 借鉴同一输入约定可接入在线宿主和离线几何的思路，先用于房间来源。当前没有实现离线 DWG 编辑 |
| [codesknight/AutoCAD-MCP](https://github.com/codesknight/AutoCAD-MCP) | 2026-12-01 | 对照 COM 与原生桥的能力差异。保留 STA 兼容路径，未来如需真正的宿主事务应单独评估原生桥 |

### 宿主行为依据

- COM 撤销标记只负责分组，需检查撤销状态。参考 [StartUndoMark](https://help.autodesk.com/cloudhelp/2024/ENU/AutoCAD-ActiveX-Reference/files/GUID-7C669949-1327-4CFD-96CF-CE65EC38DAA8.htm) 与 [UNDOCTL](https://help.autodesk.com/cloudhelp/2027/ENG/AutoCAD-Core/files/GUID-A28ACE3A-D8BB-4933-8FFC-3AF0F7BA0330.htm)。
- 命令可能进入交互等待，通信失败时不能假定写入没有发生。参考 [SendCommand](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-E13A580D-04CA-46C1-B807-95BB461A0A57.htm) 与 [Microsoft RPC 返回值](https://learn.microsoft.com/en-us/windows/desktop/Rpc/rpc-return-values)。
- 核查打印返回值、前台打印与布局恢复时参考 [PlotToFile](https://help.autodesk.com/cloudhelp/2026/KOR/AutoCAD-ActiveX-Reference/files/GUID-85A6B1AF-80AA-4F56-8305-6EFD4A4D8CF8.htm)、[CopyFrom](https://help.autodesk.com/cloudhelp/2022/ENU/AutoCAD-ActiveX-Reference/files/GUID-1C8C71DB-C258-403B-8A41-07CE45AEC087.htm) 和 [CenterPlot](https://help.autodesk.com/cloudhelp/2025/ENU/AutoCAD-ActiveX-Reference/files/GUID-6EF7CA15-1F94-4279-A6B2-CA072A71F388.htm)。
- 三维折线和填充的建立顺序参考 [AddPolyline](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-ActiveX-Reference/files/GUID-ED02917C-D1D6-46B8-95C6-736163C31362.htm)、[Add3DPoly](https://help.autodesk.com/cloudhelp/2023/KOR/AutoCAD-ActiveX-Reference/files/GUID-21D7283A-552F-4DD8-BB4D-AEA1632186B9.htm) 与 [Hatch](https://help.autodesk.com/cloudhelp/2025/ENU/AutoCAD-ActiveX-Reference/files/GUID-92A2B30F-1B74-4894-850A-5505F3B5944B.htm)。
- 截图回收与同步调用行为参考 [GetWindowDC](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getwindowdc)、[SelectObject](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-selectobject)、[GetDIBits](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/nf-wingdi-getdibits) 和 [PrintWindow](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-printwindow)。

## 四、仍然存在的限制

1. **本轮未验收真实 CAD。** 先在隔离副本运行[宿主验收表](commands-and-acceptance.md)，优先核对 AutoCAD 2020 + T20 的旧版 COM、切图、闭合与内孔、中文字体、GDI 和 PDF。浩辰、中望及其他版本也要分别实测。保留原配置的 `charset=136`，实际字形需要目标机器确认。
2. **COM 无事务隔离。** 活动图纸和对象在宿主调用之间仍可能被外部编辑。窗口截图也不保证能捕获独立弹窗。只读只约束本服务的 CAD 操作，允许快照和日志落盘。可写模式中的命令、AutoLISP 和绝对输出路径均需受信任的本地调用方。
3. **文件操作存在中断窗口。** 配套文件恢复面向同一进程的发布失败，未提供跨进程或断电事务。DWG SaveAs 需保持宿主实际文件绑定，直接写目标文件。PDF 结构校验无法代替目视审图。
4. **候选图仍需复核。** 天正依赖对象可读性，栅格边界、斜墙与房间名仍有不确定性。消防内置 JSON 保持原值，未核查任何地区的现行规范。抽样、规则字段与占位圆不能代替正式设计。支架默认 D1 孔与轴存在几何冲突，处理前不可据图加工。
5. **部署与授权。** 源码保留原 `MIT` 元数据。改造前没有单独的 LICENSE 正文，本轮没有代填权利人或对外发布。安装包核验使用独立环境，既有系统安装和本机客户端配置未被覆盖。
