"""工具的名称、模型、调用方式和只读策略集中登记。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from .config import normalize_modules
from .inputs import (
    ActivateDocumentInput,
    AddAttributeDefInput,
    AssemblyStepInput,
    BatchInput,
    BindSessionInput,
    BlockAttributesInput,
    CancelCommandInput,
    CaptureInput,
    CloseDocumentInput,
    CommandReceiptInput,
    CommandStatusInput,
    ConnectInput,
    CreateBlockInput,
    DrawingSettingsInput,
    DrawingSnapshotInput,
    EmptyInput,
    HandleInput,
    LayerInput,
    LayoutInput,
    ListBlocksInput,
    NewDrawingInput,
    OpenDrawingInput,
    PaperSizesInput,
    PlotInput,
    QueryInput,
    ReopenDocumentInput,
    SaveInput,
    SendCommandInput,
    SnapshotDiffInput,
    StepModelInput,
    StepProjectionInput,
    SupportFrameInput,
    ThreeViewInput,
    WaitForIdleInput,
)
from .ops import (
    ArcOp,
    CircleOp,
    LineOp,
    PolylineOp,
    RectangleOp,
    TextOp,
    _Op,
)
from .service import CadService
from .tool_spec import Handler, ToolSpec

_BATCH_HINT = "画多个图元时请改用 cad_batch：一次往返画完，共用一个撤销组。"


def _forward(method: str, *, binding: bool = False) -> Handler:
    """只转发注册表指定的方法。别名由模型处理，嵌套参数统一序列化。"""

    async def call(service: CadService, params: BaseModel) -> dict[str, Any]:
        kwargs = params.model_dump(by_alias=True)
        if binding:
            kwargs["expected_binding"] = service._request_binding.get()
        return await getattr(service, method)(**kwargs)

    return call


async def _single_op(service: CadService, params: _Op) -> dict[str, Any]:
    result = await service.run_ops([params], atomic=True, stop_on_error=True)
    if result["ok"] and result["handles"]:
        return {"handle": result["handles"][0], "op": params.op, "binding": result.get("binding")}
    first = next((r for r in result["results"] if not r.get("ok")), None)
    return {**result, "ok": False, "error": first["error"] if first else result["error"]}


async def _batch(service: CadService, params: BatchInput) -> dict[str, Any]:
    # 判别联合必须保留已校验的操作对象，不能先转换为字典。
    return await service.run_ops(params.ops, **params.model_dump(exclude={"ops"}))


# ============================================================ 注册表
_SINGLE_DRAW: list[tuple[str, type[_Op], str]] = [
    ("draw_line", LineOp, "绘制一条直线。"),
    ("draw_circle", CircleOp, "绘制一个圆。"),
    ("draw_arc", ArcOp, "绘制一段圆弧（角度用度数，逆时针方向）。"),
    ("draw_polyline", PolylineOp, "绘制多段线，可闭合。"),
    ("draw_rectangle", RectangleOp, "绘制矩形（生成单个闭合多段线实体）。"),
    ("draw_text", TextOp, "添加单行文字。默认沿用图纸样式，含汉字时使用配置的文字样式。"),
]


def build_registry(modules: tuple[str, ...] = ()) -> dict[str, ToolSpec]:
    specs: list[ToolSpec] = [
        ToolSpec(
            name="cad_connect",
            description=(
                "连接 CAD（AutoCAD / 浩辰CAD / 中望CAD）。优先附着到已经运行的实例，"
                "没有则按需启动。首次连接固定进程与文档并返回 binding；后续切图会拒绝普通操作，需显式确认。launch_if_absent=false 不新建图纸、不初始化文字样式。"
            ),
            model=ConnectInput,
            handler=_forward("connect"),
            read_only_args={"launch_if_absent": False},
        ),
        ToolSpec(
            name="cad_status",
            description=(
                "查询连接状态：当前文档名、路径、是否已保存、当前图层、已跟踪实体数，"
                "以及 COM 工作线程的队列情况。绘图出问题时先调它排查。"
            ),
            model=EmptyInput,
            handler=_forward("status"),
            read_only_args={},
        ),
        ToolSpec(
            name="cad_bind_session",
            description="确认 cad_status.current_target 中的会话、进程和文档ID后显式重新绑定图纸。不切换CAD进程，不自动重连；其他工具发现切图会拒绝操作。",
            model=BindSessionInput,
            handler=_forward("bind_session"),
            read_only_args={},
        ),
        ToolSpec(
            name="command_receipt",
            description="按请求ID取本MCP会话的命令原文、发送前状态、时间线、超时及迟到返回证据。不访问COM，CAD阻塞时仍可读取。记录是传输层证据，不等于CAD命令成功；日志路径可离线审阅，重启不恢复去重。",
            model=CommandReceiptInput,
            handler=_forward("command_receipt"),
            read_only_args={},
        ),
        ToolSpec(
            name="close_document",
            description="关闭完整 expected_binding 指定的活动文档。save/discard 必填；拒绝活动命令、未绑定或切图误操作。仅调用单个Document.Close一次并枚举确认消失，不采用自动激活的另一图纸。超时结果未知且不重试；用document_operation_status取记录。",
            model=CloseDocumentInput,
            handler=_forward("close_document", binding=True),
        ),
        ToolSpec(
            name="reopen_document",
            description="按本会话确认关闭的close_request_id，从原文件重开到同一CAD进程。必须传关闭前expected_binding；同路径已打开时拒绝冒充磁盘重开。默认只读，成功返回新binding供后续查询。不能据打开成功判定保存属性正确。",
            model=ReopenDocumentInput,
            handler=_forward("reopen_document", binding=True),
        ),
        ToolSpec(
            name="document_operation_status",
            description="零COM访问读取本会话关闭/重开的回执及迟到completion。caller超时仍为outcome_unknown，closed_verified/reopened_verified仅证明目标生命周期，不证明图纸属性持久化。",
            model=CommandReceiptInput,
            handler=_forward("document_operation_status"),
            read_only_args={},
        ),
        ToolSpec(
            name="drawing_snapshot",
            description="只读保存结构化快照：模型空间数量、线/圆/二维多段线几何及宽度、基础属性和图层。必须传expected_binding。schema_version=2；width_status区分uniform/non_uniform/unknown，已证实的非统一宽度保留ConstantWidth原始异常但不单独算缺口。其余读取失败、eNullExtents、截断仍不完整。不覆盖布局或块定义，不是全图无旁损证明。",
            model=DrawingSnapshotInput,
            handler=_forward("drawing_snapshot"),
            read_only_args={},
        ),
        ToolSpec(
            name="diff_snapshots",
            description="离线比较当前MCP会话生成的两个快照ID，不访问CAD。验证文件hash、相同文档来源和采集范围；字段差异逐项输出。任何快照不完整时no_changes_in_captured_scope=null，不能以相同读取错误证明无旁损。",
            model=SnapshotDiffInput,
            handler=_forward("diff_snapshots"),
            read_only_args={},
        ),
        ToolSpec(
            name="cad_batch",
            description=(
                "一次调用执行一批操作——**多图元绘制和批量修改、标注可合并到一次调用**。\n"
                "优势：只有一次进程往返（几十上百个操作也是一次），整批包在一个撤销组里，"
                "失败时仅在条件允许时请求撤销，须核对逐项结果及图纸。\n"
                "ops 里每项都要带 op 字段，共 20 种：\n"
                "  绘制 — line / circle / arc / polyline / rectangle / text / hatch / insert_block\n"
                "  修改 — move / rotate / scale / copy / mirror / offset / erase（都要给 handle）\n"
                "  标注 — dim_aligned / dim_rotated / dim_radial / dim_diametric / dim_angular\n"
                "修改类操作的 handle 来自绘制返回值或 query_entities。"
            ),
            model=BatchInput,
            handler=_batch,
        ),
        ToolSpec(
            name="send_command",
            description="向当前CAD命令行一次提交完整插件命令和参数或AutoLISP。可修改图纸或调用插件，按用户意图使用。新命令只在空闲时发送；mode=input仅兼容性接口，本机2020交互提示下COM可能拒绝，不能保证分步续输入。只发送一次、不自动重试。request_id防当前会话重复提交。返回submitted/idle_observed不代表命令成功，需查询实体或插件结果断言。",
            model=SendCommandInput,
            handler=_forward("send_command"),
        ),
        ToolSpec(
            name="command_status",
            description="读取CMDACTIVE/CMDNAMES与可用时的IsQuiescent；返回图纸ID和idle/active/dialog。不能区分计算或等待输入。指定request_id且实时读取失败时返回unavailable与缓存回执；零COM等待取记录请用command_receipt。不读取CAD命令行历史。",
            model=CommandStatusInput,
            handler=_forward("command_status"),
            read_only_args={},
        ),
        ToolSpec(
            name="wait_for_idle",
            description="等待当前图纸持续空闲，遇切图或超时停止。只观测状态，不取消命令、不重发；idle_observed不是业务成功证明，适合截图/实体断言前等待。",
            model=WaitForIdleInput,
            handler=_forward("wait_for_idle"),
            read_only_args={},
        ),
        ToolSpec(
            name="cancel_command",
            description="COM可响应时显式发送两次Ctrl+C取消，不撤销已完成图形。兼容性接口：本机2020交互等待或COM阻塞时不可依赖它恢复，应人工Esc；不保证关闭模态弹窗。空闲时不发送。超时不自动重试。",
            model=CancelCommandInput,
            handler=_forward("cancel_command"),
        ),
        ToolSpec(
            name="generate_three_view",
            description=(
                "根据已经从截图/技术图纸中确认的结构化尺寸，生成主视图、俯视图和右视图。"
                "当前支持矩形板和沿厚度方向的贯穿圆孔，采用同一套参数生成三个投影，"
                "避免分别画图造成尺寸不一致。\n"
                "默认只返回候选几何计划，不修改 CAD；设置 draw=true 才会通过一次批量操作"
                "画入 AI-机械-三视图-* 图层。图像理解、圆角/倒角/盲孔/螺纹和三维 STEP"
                "实体暂不由此接口猜测，返回的 compliance_verified 固定为 false。"
            ),
            model=ThreeViewInput,
            handler=_forward("generate_three_view"),
            read_only_args={"draw": False},
        ),
        ToolSpec(
            name="generate_support_frame_drawing",
            description=(
                "根据已确认的 MSFA-001 支架尺寸生成更接近原图的总成候选图："
                "主视图、俯视图、右视图、底板安装孔、立柱、顶梁、斜撑、轴、轴承座、"
                "托盘以及 D1 法兰细节均使用统一参数绘制。默认只返回计划；draw=true 才画入 CAD。"
                "轴承具体型号、焊缝和剖面内部结构不会从截图猜测，返回结果必须人工复核。"
            ),
            model=SupportFrameInput,
            handler=_forward("generate_support_frame_drawing"),
            read_only_args={"draw": False},
        ),
        ToolSpec(
            name="generate_step_model",
            description=(
                "STEP-first 参数化模型接口。当前支持矩形板和沿厚度方向的贯穿圆孔，"
                "会生成可审阅的 .step.py 源文件；安装 build123d 后可实际生成 STEP。"
                "它是 text-to-cad/build123d 路线的几何后端，不直接解析图片像素，也不直接修改"
                "AutoCAD 当前 DWG；复杂装配体需要后续显式模型族。默认拒绝覆盖已有文件。"
            ),
            model=StepModelInput,
            handler=_forward("generate_step_model"),
        ),
        ToolSpec(
            name="generate_assembly_step",
            description=(
                "STEP-first 显式装配体接口。调用方必须列出每个构件的 kind、尺寸和三维 origin；"
                "当前支持 box/cylinder，可生成可审阅的 .step.py source plan，安装 build123d 后可生成 STEP。"
                "它不从截图像素猜梁高、孔位、配合或焊缝，也不直接修改 AutoCAD 当前 DWG；"
                "reference_image_path 只记录图纸来源，默认拒绝覆盖已有文件。"
            ),
            model=AssemblyStepInput,
            handler=_forward("generate_assembly_step"),
        ),
        ToolSpec(
            name="project_step_to_dxf",
            description=(
                "把已有 STEP 用 build123d 正投影为可由 AutoCAD 打开的 DXF，输出 front/top/right 三视图。"
                "默认生成 DXF 及配套源码，需 build123d 和 ezdxf。write_dxf=false 只写 .dxf.py。"
                "圆与圆弧保留为原生实体，其他曲线按采样 LINE 近似，隐藏线进入独立虚线图层。不生成尺寸标注、GD&T，"
                "不从截图猜测方向或尺寸，也不直接修改当前 DWG。"
            ),
            model=StepProjectionInput,
            handler=_forward("project_step_to_dxf"),
        ),
        ToolSpec(
            name="drawing_summary",
            description=(
                "图纸概览：实体总数、按类型和图层的分布、图层清单、图形范围。\n"
                "**面对一张陌生的已有图纸，先调它**，再决定要细查什么——"
                "真实图纸动辄几万个实体，直接全量拉取既慢也装不进上下文。"
            ),
            model=EmptyInput,
            handler=_forward("drawing_summary"),
            read_only_args={},
        ),
        ToolSpec(
            name="query_entities",
            description=(
                "查询图纸中的实体，返回结构化几何信息（坐标、半径、角度、文字内容等）。\n"
                "按图层、短类型名或完整 AcDb 类名筛选。建议 cursor 从 0 开始，按 next_cursor 续查，空页也可能有后续。"
                "matched 是本次扫描匹配数。任一页有 read_error_count 或 modelspace_changed 时无法确认精确总数。"
                "返回的 handle 可用于 cad_batch。"
                "多段线返回width_status和逐顶点宽度；non_uniform的constant_width为null，不得按0处理。"
            ),
            model=QueryInput,
            handler=_forward("query_entities"),
            read_only_args={},
        ),
        ToolSpec(
            name="get_entity",
            description="按 handle 读取单个实体的几何信息，尝试读取包围盒。多段线width_status为uniform/non_uniform/unknown，保留逐顶点宽度及原始异常；检查polyline_details_complete，不能把null当0或把异常列表非空直接当业务失败。",
            model=HandleInput,
            handler=_forward("get_entity"),
            read_only_args={},
        ),
        ToolSpec(
            name="open_drawing",
            description=(
                "打开一张已有的 DWG/DXF 图纸并切为当前文档。\n"
                "该文件若已经打开，则直接激活它，不会重复打开。"
                "只是要读内容时建议 read_only=true。"
            ),
            model=OpenDrawingInput,
            handler=_forward("open_drawing"),
        ),
        ToolSpec(
            name="new_drawing",
            description="新建一张图纸，可指定 .dwt 模板。新建后自动切为当前文档。",
            model=NewDrawingInput,
            handler=_forward("new_drawing"),
        ),
        ToolSpec(
            name="list_documents",
            description="列出 CAD 中所有已打开的图纸：名称、路径、是否已保存、哪张是当前的。",
            model=EmptyInput,
            handler=_forward("list_documents"),
            read_only_args={},
        ),
        ToolSpec(
            name="activate_document",
            description=(
                "切换当前图纸：给 name 或 index（重名时必须用 index）。"
                "切换后实体 handle 缓存会自动作废——handle 只在单张图内唯一。"
            ),
            model=ActivateDocumentInput,
            handler=_forward("activate_document"),
        ),
        ToolSpec(
            name="capture_view",
            description=(
                "截取 CAD 当前视图并返回图片。画完之后调它**看一眼实际效果**再决定要不要改——"
                "整窗截图无法确认当前图纸，精确的几何变化请结合实体查询或快照核对。"
            ),
            model=CaptureInput,
            handler=_forward("capture_view"),
            read_only_args={"zoom_extents": False, "save_path": None},
            image_key="data",
        ),
        ToolSpec(
            name="zoom_extents",
            description="缩放视图以显示全部图形。",
            model=EmptyInput,
            handler=_forward("zoom_extents"),
        ),
        ToolSpec(
            name="set_current_layer",
            description="切换当前图层，图层不存在时自动创建。之后画的图元默认落在该图层。",
            model=LayerInput,
            handler=_forward("set_current_layer"),
        ),
        ToolSpec(
            name="save_drawing",
            description="把当前图纸另存为 DWG 文件。",
            model=SaveInput,
            handler=_forward("save_drawing"),
        ),
        # ---------------- 图块
        ToolSpec(
            name="create_block",
            description=(
                "把已有实体收进一个块定义，实现复用（图框、设备符号、标准件都靠它）。\n"
                "base_point 是块基点——插入时对齐到插入点的那个点，通常取图形的左下角或中心。\n"
                "默认会把原实体替换成一个块参照，等同 CAD 的 BLOCK 命令。"
            ),
            model=CreateBlockInput,
            handler=_forward("create_block"),
        ),
        ToolSpec(
            name="list_blocks",
            description=(
                "列出图中的块定义，含每个块声明的属性标签（attributes）——"
                "插入属性块前先看这个，就知道要填哪些字段。"
            ),
            model=ListBlocksInput,
            handler=_forward("list_blocks"),
            read_only_args={},
        ),
        ToolSpec(
            name="block_attributes",
            description=(
                "读或写块参照上的属性值。**填标题栏就靠它**：图号、比例、设计人、日期"
                "通常都是属性块的字段。给 values 就是写入，省略就是读取。\n"
                "标签不区分大小写；写入不存在的标签会明确报错并列出可用标签。"
            ),
            model=BlockAttributesInput,
            handler=_forward("block_attributes"),
            read_only_args={"values": None},
        ),
        ToolSpec(
            name="add_attribute_definition",
            description="给块定义增加一个属性字段。自己搭标题栏时用。",
            model=AddAttributeDefInput,
            handler=_forward("add_attribute_definition"),
        ),
        ToolSpec(
            name="explode_block",
            description="炸开块参照，返回炸出来的各实体 handle。",
            model=HandleInput,
            handler=_forward("explode_block"),
        ),
        # ---------------- 出图
        ToolSpec(
            name="plot_to_pdf",
            description=(
                "把图纸打印成 PDF —— 工程交付物通常是 PDF 而不是 DWG，这是出图的终点。\n"
                "默认按图形范围（extents）布满图纸。要按图框出图就先 activate_layout "
                "切到布局，再用 area='layout'。"
            ),
            model=PlotInput,
            handler=_forward("plot_to_pdf"),
        ),
        ToolSpec(
            name="list_layouts",
            description="列出所有布局（图纸空间）及其打印配置和图纸尺寸。Model 也算一个布局。",
            model=EmptyInput,
            handler=_forward("list_layouts"),
            read_only_args={},
        ),
        ToolSpec(
            name="activate_layout",
            description="切换当前布局。模型空间用 'Model'，图纸空间用布局名。",
            model=LayoutInput,
            handler=_forward("activate_layout"),
        ),
        ToolSpec(
            name="list_plot_configs",
            description=(
                "列出本机 CAD 实际可用的打印设备，并标出其中能出 PDF 的候选。\n"
                "打印失败时先调它——设备名因安装而异，不同机器差别很大"
                "请以本机实际返回的设备名为准。"
            ),
            model=EmptyInput,
            handler=_forward("list_plot_configs"),
            read_only_args={},
        ),
        ToolSpec(
            name="list_paper_sizes",
            description="列出打印配置支持的图纸尺寸名，供 plot_to_pdf 的 paper_size 使用。",
            model=PaperSizesInput,
            handler=_forward("list_paper_sizes"),
            read_only_args={"config_name": None},
        ),
        ToolSpec(
            name="drawing_settings",
            description=(
                "读或设置图纸的单位与比例：insunits（图形单位）、dim_scale（标注全局比例）、"
                "linetype_scale、text_size 等。\n"
                "**这些值直接决定图面可读性**：dim_scale 不对，标注要么细成一条线要么盖满全图；"
                "insunits 不对，插入的块会差几个数量级。画新图前建议先读一次确认。"
            ),
            model=DrawingSettingsInput,
            handler=_forward("drawing_settings"),
            read_only_args={"values": None},
        ),
    ]

    for name, op_cls, desc in _SINGLE_DRAW:
        specs.append(
            ToolSpec(
                name=name,
                description=f"{desc} {_BATCH_HINT}",
                model=op_cls,
                handler=_single_op,
            )
        )

    selected = normalize_modules(modules)
    if selected:
        from .extensions import extension_tools

        specs.extend(extension_tools(selected))
    registry = {spec.name: spec for spec in specs}
    if len(registry) != len(specs):
        raise ValueError("MCP 工具名重复")
    return registry
