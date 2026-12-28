"""MCP 输入模型。拒绝隐式类型转换、非有限数和未知参数。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .ops import AnyOp
from .plate import HoleSpec, plate_volume


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class BindingInput(_Input):
    session_id: str = Field(min_length=1)
    process_id: int = Field(gt=0)
    hwnd: int = Field(gt=0)
    document_id: int = Field(ge=1)
    document: str | None = None
    path: str | None = None


class FullBindingInput(BindingInput):
    document: str = Field(min_length=1)
    path: str  # 未命名文件可为空字符串，不允许缺省。


class BindSessionInput(_Input):
    session_id: str = Field(min_length=1)
    process_id: int = Field(gt=0)
    document_id: int = Field(ge=1)


class CommandReceiptInput(_Input):
    request_id: str = Field(min_length=1, max_length=128)


class CloseDocumentInput(_Input):
    save_policy: Literal["save", "discard"] = Field(
        description="必须显式指定；save 仅用于已有可写文件，discard 明确放弃未保存变更"
    )
    request_id: str = Field(
        min_length=1, max_length=128, description="唯一文档操作ID；相同请求不重发，重启不恢复去重"
    )


class ReopenDocumentInput(_Input):
    close_request_id: str = Field(min_length=1, max_length=128, description="本会话已确认关闭的请求ID")
    request_id: str = Field(min_length=1, max_length=128)
    read_only: bool = Field(default=True, description="默认只读重开用于验证持久化；继续修改须显式指定 false")


class DrawingSnapshotInput(_Input):
    sentinels: dict[str, str] = Field(
        default_factory=dict,
        description="哨兵名到模型空间handle的映射，如P1/P2/P3/P4/LINE/CIRCLE；缺失会记缺口",
    )
    include_bounds: bool = Field(
        default=True, description="读取包围盒；eNullExtents 等异常保留为缺口，不自动忽略"
    )
    max_entities: int = Field(default=5000, ge=1, le=10000)
    max_vertices: int = Field(default=4096, ge=1, le=10000)

    @model_validator(mode="after")
    def validate_sentinels(self):
        import re

        if len(self.sentinels) > 128 or any(
            not k or len(k) > 64 or not re.fullmatch(r"[0-9a-fA-F]{1,32}", v)
            for k, v in self.sentinels.items()
        ):
            raise ValueError("最多128个哨兵；名称1~64字符，handle必须是1~32位十六进制")
        return self


class SnapshotDiffInput(_Input):
    before_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    after_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    tolerance: float = Field(default=0, ge=0, le=0.01, allow_inf_nan=False)
    max_changes: int = Field(default=200, ge=1, le=1000)


class ConnectInput(_Input):
    launch_if_absent: bool = Field(default=True, description="没有运行中的 CAD 实例时，是否自动启动一个")


class EmptyInput(_Input):
    pass


class BatchInput(_Input):
    ops: list[AnyOp] = Field(
        min_length=1,
        max_length=5000,
        description="按顺序执行的绘图操作列表，每项必须带 op 字段指明类型",
    )
    atomic: bool = Field(
        default=True,
        description="失败时仅对可确认的非空撤销组尝试撤销。rolled_back=null 表示撤销结果未核实，提交状态见 rollback_submitted",
    )
    stop_on_error: bool = Field(default=True, description="遇到第一个错误就停止；false 则继续执行后续操作")
    zoom_extents: bool = Field(default=False, description="画完后缩放视图到全图，便于紧接着截图查看")


class CaptureInput(_Input):
    scope: Literal["drawing", "window"] | None = Field(
        default=None, description="drawing=绘图区，window=CAD主窗口（含可见命令行，不保证独立弹窗）"
    )
    save_path: str | None = Field(
        default=None, description="可选 PNG 保存路径；相对路径按 output.directory 解析"
    )
    overwrite: bool = Field(default=False, description="是否覆盖已有截图，默认不覆盖")

    zoom_extents: bool | None = Field(
        default=None,
        description="截图前是否先缩放到全图；整窗模式省略时为 false，绘图区模式沿用配置",
    )


class SendCommandInput(_Input):
    text: str = Field(max_length=65536, description="CAD命令或后续输入；真实换行表示回车，不是字面量反斜杠n")
    responses: list[str] | None = Field(
        default=None,
        max_length=1024,
        description="可选：text 为单行命令，各项为完整参数响应；末项空字符串明确结束选择。一次发送，不是逐提示交互，不推测是否需要额外回车。",
    )
    mode: Literal["command", "input"] = Field(
        default="command",
        description="command仅空闲时发完整命令和参数；input为兼容性接口，本机AutoCAD2020交互时可能拒绝COM，不能保证续输入",
    )
    append_enter: bool = Field(default=True, description="末尾没有回车时是否自动添加一次回车；保留已有空行")
    wait: bool = Field(
        default=False, description="发送返回后是否等待持续空闲；false不保证非阻塞，SendCommand自身仍可能阻塞"
    )
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    expected_document: str | None = Field(default=None, description="预期活动图名或完整路径；不符则不发送")
    document_id: int | None = Field(
        default=None, ge=0, description="command_status返回的会话内图纸ID，防止切图后误输入"
    )
    request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="调用方唯一请求ID；当前MCP进程内相同ID不会重复发送，重启后不保留",
    )

    @model_validator(mode="after")
    def valid_command_text(self) -> SendCommandInput:
        from .commands import normalize_text
        from .errors import CadError

        try:
            normalize_text(
                self.text, mode=self.mode, append_enter=self.append_enter, responses=self.responses
            )
        except CadError as exc:
            raise ValueError(exc.message) from exc
        return self


class CommandStatusInput(_Input):
    request_id: str | None = Field(default=None, description="可选，附带当前会话该请求的提交记录")


class WaitForIdleInput(_Input):
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    poll_interval: float = Field(default=0.2, ge=0.05, le=5)
    settle_seconds: float = Field(
        default=0.5, ge=0, le=5, description="连续观察到空闲的最短秒数；不代表业务测试通过"
    )
    document_id: int | None = Field(default=None, ge=0)


class CancelCommandInput(_Input):
    wait: bool = Field(default=True)
    timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    expected_document: str | None = None
    document_id: int | None = Field(default=None, ge=0)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)


class LayerInput(_Input):
    name: str = Field(min_length=1, description="图层名，不存在会自动创建")


class SaveInput(_Input):
    overwrite: bool = Field(default=False, description="确认覆盖已有 DWG 时才设为 true")
    file_path: str | None = Field(
        default=None, min_length=1, description="目标 .dwg 路径。省略则用配置中的默认输出路径"
    )


class OpenDrawingInput(_Input):
    file_path: str = Field(min_length=1, description="要打开的 .dwg / .dxf 文件路径")
    read_only: bool = Field(default=False, description="以只读方式打开。只是要读图纸内容时建议开启")


class NewDrawingInput(_Input):
    template: str | None = Field(default=None, description="可选的 .dwt 模板路径。省略则用 CAD 默认模板")


class ActivateDocumentInput(_Input):
    name: str | None = Field(default=None, description="文档名，如 'Drawing1.dwg'。重名时会报错，改用 index")
    index: int | None = Field(
        default=None, ge=0, description="文档序号（见 list_documents 的 index），精确定位"
    )

    @model_validator(mode="after")
    def one_target(self) -> ActivateDocumentInput:
        if (self.index is None) == (self.name is None) or (self.name is not None and not self.name.strip()):
            raise ValueError("必须且只能指定一个有效的 name 或 index")
        return self


class QueryInput(_Input):
    layer: str | None = Field(default=None, description="只返回该图层上的实体")
    types: list[str] | None = Field(
        default=None,
        description=(
            "只返回这些类型：line / circle / arc / polyline / text / mtext / "
            "block / hatch / dimension / ellipse / spline / point"
        ),
    )
    limit: int = Field(default=100, ge=1, le=1000, description="本次最多返回多少个实体")
    offset: int = Field(default=0, ge=0, description="旧式分页，跳过前 N 个匹配项。与 cursor 互斥")
    cursor: int | None = Field(
        default=None, ge=0, description="首次传 0，后续传上页 next_cursor，保持查询条件和图纸不变"
    )
    max_scan: int = Field(
        default=20000, ge=1, le=20000, description="本次最多访问的模型空间索引数，包括读取失败项"
    )

    @model_validator(mode="after")
    def check_pagination(self) -> QueryInput:
        if self.types is not None and (not self.types or any(not t.strip() for t in self.types)):
            raise ValueError("types 不能为空或包含空类型名")
        if self.cursor is not None and self.offset:
            raise ValueError("cursor 与非零 offset 不能同时使用")
        return self

    geometry: bool = Field(default=True, description="是否提取几何信息（坐标/半径等）")
    bbox: bool = Field(default=False, description="是否附带包围盒。每个实体多一次 COM 调用，按需开启")


class HandleInput(_Input):
    handle: str = Field(min_length=1, description="实体 handle")


class PartHoleInput(_Input):
    x: float = Field(description="孔中心沿构件长度方向的位置（mm）")
    y: float = Field(description="孔中心沿构件宽度方向的位置（mm）")
    diameter: float = Field(gt=0, description="孔径（mm）")


class _PlateInput(_Input):
    length: float = Field(gt=0, description="构件长度，主视图水平尺寸（mm）")
    width: float = Field(gt=0, description="构件宽度，俯视图竖直尺寸（mm）")
    thickness: float = Field(gt=0, description="构件厚度，主视图竖直尺寸（mm）")
    holes: list[PartHoleInput] = Field(
        default_factory=list,
        max_length=200,
        description="沿厚度方向的贯穿圆孔；坐标以构件左下角为原点（mm）",
    )

    @model_validator(mode="after")
    def validate_plate(self) -> _PlateInput:
        plate_volume(
            self.length, self.width, self.thickness, [HoleSpec(h.x, h.y, h.diameter) for h in self.holes]
        )
        return self


class ThreeViewInput(_PlateInput):
    projection: Literal["first_angle", "third_angle", "drawing_layout"] = Field(
        default="first_angle",
        description="投影版式：第一角法、第三角法，或原图式定制版式（俯视图下、右视图右）",
    )
    origin: list[float] = Field(
        default_factory=lambda: [0.0, 0.0],
        min_length=2,
        max_length=2,
        description="主视图左下角在当前 CAD 中的位置 [x, y]（mm）",
    )
    gap: float = Field(default=20.0, gt=0, description="三视图之间的间距（mm）")
    include_hidden_lines: bool = Field(default=True, description="是否生成隐藏线")
    include_centerlines: bool = Field(default=True, description="是否生成中心线")
    annotate_dimensions: bool = Field(default=False, description="是否生成基础尺寸标注")
    draw: bool = Field(
        default=False,
        description="是否将候选三视图一次性画入当前 CAD；默认只返回计划，不修改图纸",
    )
    zoom_extents: bool = Field(default=False, description="绘制后是否缩放到全图")
    layer_prefix: str = Field(default="AI-机械-三视图", min_length=1)


class SupportFrameInput(_Input):
    """MSFA-001 支架总成二维候选图的显式尺寸输入。"""

    length: float = Field(default=1200.0, gt=0, description="底板总长（mm）")
    width: float = Field(default=650.0, gt=0, description="底板总宽（mm）")
    base_thickness: float = Field(default=12.0, gt=0, description="底板厚度（mm）")
    overall_height: float = Field(default=880.0, gt=0, description="总高（mm）")
    shaft_diameter: float = Field(default=60.0, gt=0, description="轴径（mm）")
    shaft_axis_height: float = Field(default=180.0, gt=0, description="轴中心距底板上表面高度（mm）")
    shaft_length: float = Field(default=490.0, gt=0, description="轴的有效长度（mm）")
    column_thickness: float = Field(default=12.0, gt=0, description="立柱板厚（mm）")
    column_depth: float = Field(default=200.0, gt=0, description="立柱在俯视图中的深度（mm）")
    column_offset: float = Field(default=90.0, gt=0, description="立柱距底板端部偏置（mm）")
    top_beam_thickness: float = Field(default=12.0, gt=0, description="顶梁板厚（mm）")
    base_hole_diameter: float = Field(default=28.0, gt=0, description="底板安装孔径（mm）")
    base_hole_edge_x: float = Field(default=90.0, gt=0, description="安装孔距端部 X 偏置（mm）")
    base_hole_edge_y: float = Field(default=245.0, gt=0, description="安装孔距侧边 Y 偏置（mm）")
    flange_diameter: float = Field(default=90.0, gt=0, description="D1 法兰外径（mm）")
    flange_hole_diameter: float = Field(default=18.0, gt=0, description="D1 法兰孔径（mm）")
    flange_hole_count: int = Field(default=8, ge=3, le=64, description="D1 法兰孔数")
    flange_hole_circle_radius: float = Field(default=32.0, gt=0, description="D1 法兰孔中心圆半径（mm）")
    origin: list[float] = Field(
        default_factory=lambda: [0.0, 0.0],
        min_length=2,
        max_length=2,
        description="前视图左下角位置 [x, y]（mm）",
    )
    gap: float = Field(default=180.0, gt=0, description="视图与细节之间的间距（mm）")
    annotate_dimensions: bool = Field(default=True, description="是否生成基础尺寸标注")
    draw: bool = Field(default=False, description="是否一次性画入当前 CAD")
    zoom_extents: bool = Field(default=False, description="绘制后是否缩放到全图")
    layer_prefix: str = Field(default="AI-MSFA-001", min_length=1)


class StepModelInput(_PlateInput):
    model_name: str = Field(
        min_length=1,
        max_length=100,
        description="输出模型名；只用于生成 output_dir 下的 .step 和 .step.py 文件名",
    )
    backend: Literal["auto", "build123d"] = Field(
        default="auto",
        description="STEP 后端；auto 当前解析为本地 build123d 适配器",
    )
    output_path: str | None = Field(
        default=None,
        description="可选 .step/.stp 输出路径；相对路径按配置 output.directory 解析",
    )
    write_step: bool = Field(
        default=True,
        description="是否实际运行几何后端并写 STEP；false 只写出可审阅的 .step.py source plan",
    )
    overwrite: bool = Field(
        default=False,
        description="是否允许覆盖同名 .step/.step.py；默认拒绝覆盖",
    )
    validate_step: bool = Field(
        serialization_alias="validate", default=True, description="是否回读 STEP，检查实体数量和正体积"
    )
    reference_image_path: str | None = Field(
        default=None,
        description="可选参考图路径，仅记录来源；当前接口不从像素自动猜测几何",
    )


class AssemblyComponentInput(_Input):
    """一个显式装配体构件；不允许用未声明字段隐式猜几何。"""

    name: str = Field(
        min_length=1,
        max_length=100,
        description="构件名；装配体内必须唯一",
    )
    kind: Literal["box", "cylinder"] = Field(
        description="基础实体类型：box=长方体，cylinder=圆柱",
    )
    origin: list[float] = Field(
        min_length=3,
        max_length=3,
        description="构件局部原点在装配体坐标系中的位置 [x, y, z]（mm）",
    )
    rotation_z: float = Field(
        default=0.0,
        description="绕装配体 Z 轴的旋转角（度）；当前基础实体只支持该旋转",
    )
    length: float | None = Field(
        default=None,
        gt=0,
        description="box 长度（mm）；kind=box 时必填",
    )
    width: float | None = Field(
        default=None,
        gt=0,
        description="box 宽度（mm）；kind=box 时必填",
    )
    height: float | None = Field(
        default=None,
        gt=0,
        description="box/cylinder 高度（mm）；两种类型都必填",
    )
    axis: Literal["x", "y", "z"] = Field(
        default="z",
        description="cylinder 轴向；box 忽略该字段，轴方向必须显式指定",
    )
    radius: float | None = Field(
        default=None,
        gt=0,
        description="cylinder 半径（mm）；kind=cylinder 时必填",
    )

    @model_validator(mode="after")
    def dimensions_match_kind(self) -> AssemblyComponentInput:
        if self.kind == "box":
            if self.length is None or self.width is None or self.height is None:
                raise ValueError("kind=box 时必须提供 length、width、height")
            if self.radius is not None:
                raise ValueError("kind=box 不应提供 radius")
            if self.axis != "z":
                raise ValueError("kind=box 不应提供非默认 axis")
        else:
            if self.radius is None or self.height is None:
                raise ValueError("kind=cylinder 时必须提供 radius、height")
            if self.length is not None or self.width is not None:
                raise ValueError("kind=cylinder 不应提供 length 或 width")
        return self


class AssemblyStepInput(_Input):
    assembly_name: str = Field(
        min_length=1,
        max_length=100,
        description="输出装配体名；只用于生成 output 目录下的 .step/.step.py 文件名",
    )
    components: list[AssemblyComponentInput] = Field(
        min_length=1,
        max_length=200,
        description="显式构件列表；当前支持 box/cylinder，位置和尺寸必须给出",
    )
    backend: Literal["auto", "build123d"] = Field(
        default="auto",
        description="STEP 后端；auto 当前解析为本地 build123d 适配器",
    )
    output_path: str | None = Field(
        default=None,
        description="可选 .step/.stp 输出路径；相对路径按配置 output.directory 解析",
    )
    write_step: bool = Field(
        default=True,
        description="是否实际运行几何后端并写 STEP；false 只写可审阅的 source plan",
    )
    overwrite: bool = Field(
        default=False,
        description="是否允许覆盖同名 .step/.step.py；默认拒绝覆盖",
    )
    validate_step: bool = Field(
        serialization_alias="validate",
        default=True,
        description="是否回读 STEP，检查实体数量和正体积",
    )
    reference_image_path: str | None = Field(
        default=None,
        description="可选参考图路径，仅记录来源；当前接口不从像素自动猜测构件关系",
    )

    @model_validator(mode="after")
    def component_names_are_unique(self) -> AssemblyStepInput:
        names = [component.name for component in self.components]
        if len(names) != len(set(names)):
            raise ValueError("components[].name 必须唯一")
        return self


class StepProjectionInput(_Input):
    step_path: str = Field(
        min_length=1,
        description="已有 STEP/.stp 文件路径；必须先由模型族或外部 CAD 后端生成",
    )
    output_path: str | None = Field(
        default=None,
        description="可选 .dxf 输出路径；省略则使用 output.directory/<STEP名>.dxf",
    )
    projection: Literal["first_angle", "third_angle"] = Field(
        default="first_angle",
        description="三视图布局投影法；视线仍是 front/top/right 正投影",
    )
    scale: float = Field(
        default=1.0,
        gt=0,
        le=1000,
        description="输出图形相对 STEP 单位的比例；默认 1:1",
    )
    gap: float = Field(
        default=20.0,
        gt=0,
        description="三视图之间的间距（mm）",
    )
    include_hidden_lines: bool = Field(
        default=True,
        description="是否把投影后端返回的隐藏边写入虚线图层",
    )
    curve_samples: int = Field(
        default=24,
        ge=4,
        le=512,
        description="除直线、圆和圆弧外其他曲线的线段采样数",
    )
    backend: Literal["auto", "build123d"] = Field(
        default="auto",
        description="STEP 投影后端；auto 当前解析为 build123d + ezdxf",
    )
    write_dxf: bool = Field(
        default=True,
        description="是否实际运行投影并写 DXF；false 只写可审阅的 .dxf.py source plan",
    )
    overwrite: bool = Field(
        default=False,
        description="是否允许覆盖同名 .dxf/.dxf.py；默认拒绝覆盖",
    )
    validate_step: bool = Field(
        serialization_alias="validate",
        default=True,
        description="生成后是否用 ezdxf 重新读取并检查模型空间实体数量",
    )
    reference_image_path: str | None = Field(
        default=None,
        description="可选参考图路径，仅记录来源，不从像素猜测投影几何",
    )


# ---------------------------------------------------------------- 图块
class CreateBlockInput(_Input):
    name: str = Field(min_length=1, description="块名")
    base_point: list[float] = Field(
        min_length=2, max_length=3, description="块基点——插入时对齐到插入点的那个点"
    )
    entity_handles: list[str] = Field(min_length=1, description="要收进块的实体 handle")
    replace_source: bool = Field(default=True, description="把原实体换成一个块参照（等同 CAD 的 BLOCK 命令）")

    @field_validator("entity_handles")
    @classmethod
    def distinct_handles(cls, handles):
        if any(not key.strip() for key in handles) or len({h.casefold() for h in handles}) != len(handles):
            raise ValueError("块源句柄不能为空或重复")
        return handles


class ListBlocksInput(_Input):
    include_special: bool = Field(default=False, description="是否包含布局块和匿名块（*Model_Space 等）")


class BlockAttributesInput(_Input):
    handle: str = Field(min_length=1, description="块参照的 handle")
    values: dict[str, str] | None = Field(
        default=None,
        min_length=1,
        description="要写入的属性值（标签不区分大小写）。省略则只读取当前值",
    )


class AddAttributeDefInput(_Input):
    block_name: str = Field(min_length=1, description="要加属性的块定义名")
    tag: str = Field(min_length=1, description="属性标签，如 图号 / 比例 / 设计")
    position: list[float] = Field(min_length=2, max_length=3, description="属性在块内的位置")
    prompt: str = Field(default="", description="插入时的提示文字")
    default: str = Field(default="", description="默认值")
    height: float = Field(default=2.5, gt=0, description="字高")
    invisible: bool = Field(default=False, description="是否不可见属性")


# ---------------------------------------------------------------- 出图
class LayoutInput(_Input):
    name: str = Field(min_length=1, description="布局名。模型空间用 'Model'")


class PlotInput(_Input):
    overwrite: bool = Field(default=False, description="允许用本次生成的 PDF 替换同名文件")
    file_path: str = Field(min_length=1, description="输出 PDF 路径")
    layout: str | None = Field(default=None, description="要打印的布局名。省略则打印当前布局")
    area: Literal["extents", "display", "limits", "layout"] = Field(
        default="extents", description="打印范围。extents=图形范围，layout=按布局图纸"
    )
    config_name: str | None = Field(default=None, description="打印配置 .pc3。省略则自动找 'DWG To PDF.pc3'")
    paper_size: str | None = Field(default=None, description="图纸尺寸名（见 list_paper_sizes）")
    center: bool = Field(default=True, description="是否居中")
    fit_to_paper: bool = Field(default=True, description="布满图纸（关闭则用布局自身比例）")
    landscape: bool | None = Field(default=None, description="横向打印。省略则沿用布局设置")


class PaperSizesInput(_Input):
    config_name: str | None = Field(default=None, description="要查询的打印配置。省略则用当前布局的配置")


class DrawingSettingsInput(_Input):
    values: dict[str, float] | None = Field(
        default=None,
        min_length=1,
        description=(
            "要设置的项，省略则只读取。可设：insunits（4=毫米,6=米）、"
            "dim_scale（标注全局比例）、linetype_scale、text_size、"
            "length_format、length_precision、angle_precision、point_display"
        ),
    )
