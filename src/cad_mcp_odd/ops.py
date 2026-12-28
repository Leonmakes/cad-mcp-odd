"""单图元和批量共用校验与执行。COM 撤销组不提供数据库事务隔离。"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .colors import resolve_color, resolve_lineweight
from .controller import CadController
from .errors import CadError, ErrorCode, classify

logger = logging.getLogger(__name__)

Point = Annotated[
    list[float],
    Field(min_length=2, max_length=3, description="坐标点 [x, y] 或 [x, y, z]"),
]


def _xyz(point: list[float]) -> tuple[float, float, float]:
    return point[0], point[1], point[2] if len(point) == 3 else 0.0


class _Op(BaseModel):
    """所有操作的共同基类：认识自己的 op 标签，知道怎么执行自己。"""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    op: str

    def execute(self, ctrl: CadController) -> str | list[str]:  # pragma: no cover - 抽象
        raise NotImplementedError


class _OpBase(_Op):
    """新建类操作的公共外观属性（修改类操作没有这些）。"""

    layer: str | None = Field(default=None, description="目标图层，不存在会自动创建")
    color: int | str | None = Field(
        default=None,
        description="颜色：ACI 索引 0-256，或颜色名（如 '红色' / 'red'）。省略则随图层",
    )
    lineweight: int | None = Field(default=None, description="线宽（百分之一毫米），如 30 表示 0.30mm")

    @field_validator("color")
    @classmethod
    def known_color(cls, value):
        if value is not None and resolve_color(value) is None:
            raise ValueError("需要有效的颜色名或 0–256 之间的 ACI 索引")
        return value

    @field_validator("lineweight")
    @classmethod
    def known_lineweight(cls, value):
        if value is not None and resolve_lineweight(value) is None:
            raise ValueError("线宽必须是 CAD 支持的标准值")
        return value

    def _props(self) -> dict[str, Any]:
        return {"layer": self.layer, "color": self.color, "lineweight": self.lineweight}


class LineOp(_OpBase):
    """直线。"""

    op: Literal["line"] = "line"
    start: Point
    end: Point

    @model_validator(mode="after")
    def valid_geometry(self) -> LineOp:
        if _xyz(self.start) == _xyz(self.end):
            raise ValueError("直线起终点不能重合")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_line(self.start, self.end, **self._props())


class CircleOp(_OpBase):
    """圆。"""

    op: Literal["circle"] = "circle"
    center: Point
    radius: float = Field(gt=0)

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_circle(self.center, self.radius, **self._props())


class ArcOp(_OpBase):
    """圆弧。角度用度数，自起始角逆时针画到终止角。"""

    op: Literal["arc"] = "arc"
    center: Point
    radius: float = Field(gt=0)
    start_angle: float = Field(description="起始角（度），0 度为 X 正方向")
    end_angle: float = Field(description="终止角（度），逆时针为正")

    @model_validator(mode="after")
    def valid_geometry(self) -> ArcOp:
        if (self.end_angle - self.start_angle) % 360 == 0:
            raise ValueError("圆弧起止方向重合，整圆请用 circle")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_arc(self.center, self.radius, self.start_angle, self.end_angle, **self._props())


class PolylineOp(_OpBase):
    """多段线。全部点在 z=0 平面时自动使用 LWPOLYLINE。"""

    op: Literal["polyline"] = "polyline"
    points: list[Point] = Field(min_length=2)
    closed: bool = False

    @model_validator(mode="after")
    def valid_geometry(self) -> PolylineOp:
        if len({_xyz(p) for p in self.points}) < (3 if self.closed else 2):
            raise ValueError("多段线的不同顶点数不足")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_polyline(self.points, closed=self.closed, **self._props())


class RectangleOp(_OpBase):
    """矩形（生成单个闭合多段线实体，而非四条独立直线）。"""

    op: Literal["rectangle"] = "rectangle"
    corner1: Point
    corner2: Point

    @model_validator(mode="after")
    def valid_geometry(self) -> RectangleOp:
        x1, y1, z1 = _xyz(self.corner1)
        x2, y2, z2 = _xyz(self.corner2)
        if abs(z1 - z2) > 1e-9 or min(abs(x1 - x2), abs(y1 - y2)) < 1e-9:
            raise ValueError("矩形对角点须位于同一水平面，宽高均大于零")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_rectangle(self.corner1, self.corner2, **self._props())


class TextOp(_OpBase):
    """单行文字。根据 text_style.mode 选择文字样式。"""

    op: Literal["text"] = "text"
    position: Point
    text: str = Field(min_length=1)
    height: float = Field(default=2.5, gt=0, description="字高（图形单位）")
    rotation: float = Field(default=0.0, description="旋转角（度）")

    @model_validator(mode="after")
    def valid_geometry(self) -> TextOp:
        if "\r" in self.text or "\n" in self.text or "\0" in self.text:
            raise ValueError("单行文字不能包含换行或空字符")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_text(
            self.position,
            self.text,
            height=self.height,
            rotation=self.rotation,
            **self._props(),
        )


class HatchOp(_OpBase):
    """图案填充。边界二选一：已有闭合实体的 handle，或一圈点。"""

    op: Literal["hatch"] = "hatch"
    boundary_handles: list[str] | None = Field(default=None, description="作为边界的闭合实体 handle 列表")
    points: list[Point] | None = Field(default=None, min_length=3, description="边界点，会自动生成闭合多段线")
    pattern: str = Field(default="SOLID", description="图案名，如 SOLID / ANSI31 / NET")
    scale: float = Field(default=1.0, gt=0, description="图案比例（SOLID 无效）")
    angle: float = Field(default=0.0, description="图案角度（度）")
    associative: bool = Field(default=False, description="关联填充。开启后改边界会触发重算，容易变慢")

    @model_validator(mode="after")
    def _need_boundary(self) -> HatchOp:
        if (self.boundary_handles is None) == (self.points is None):
            raise ValueError("必须给出 boundary_handles 或 points 之一作为填充边界")
        if self.boundary_handles is not None:
            keys = {h.casefold() for h in self.boundary_handles if h.strip()}
            if not keys or len(keys) != len(self.boundary_handles):
                raise ValueError("边界句柄不能为空或重复")
        if self.points:
            if len({_xyz(p)[2] for p in self.points}) != 1:
                raise ValueError("点列填充只支持同一水平面的边界")
            x, y = self.points[0][:2]
            area2 = math.fsum(
                (a[0] - x) * (b[1] - y) - (b[0] - x) * (a[1] - y)
                for a, b in zip(self.points, self.points[1:], strict=False)
            )
            if not math.isfinite(area2) or area2 == 0:
                raise ValueError("填充边界面积无效")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.draw_hatch(
            boundary_handles=self.boundary_handles,
            points=self.points,
            pattern=self.pattern,
            scale=self.scale,
            angle=self.angle,
            associative=self.associative,
            **self._props(),
        )


class InsertBlockOp(_OpBase):
    """插入块参照。name 也可以是 .dwg 文件路径。"""

    op: Literal["insert_block"] = "insert_block"
    name: str = Field(min_length=1, description="块名，或要作为块插入的 .dwg 路径")
    position: Point
    scale: float = Field(default=1.0, gt=0, description="缩放系数，必须为正")
    rotation: float = Field(default=0.0, description="旋转角（度）")
    attributes: dict[str, str] | None = Field(
        default=None, description="属性块的字段值，按标签填写（不区分大小写）"
    )

    def execute(self, ctrl: CadController) -> str:
        from .blocks import insert_block

        return insert_block(
            ctrl,
            self.name,
            self.position,
            scale=self.scale,
            rotation=self.rotation,
            attributes=self.attributes,
            **self._props(),
        )["handle"]


# ==========================================================================
# 修改操作 —— 作用于已有实体，靠 handle 定位
# ==========================================================================
class _EditOp(_Op):
    """修改类操作。不带图层/颜色等新建属性，只认 handle。"""

    handle: str = Field(min_length=1, description="目标实体的 handle（由绘制或查询返回）")


class MoveOp(_EditOp):
    """按位移向量移动实体。"""

    op: Literal["move"] = "move"
    displacement: Point = Field(description="位移向量 [dx, dy] 或 [dx, dy, dz]")

    def execute(self, ctrl: CadController) -> str:
        return ctrl.move_entity(self.handle, self.displacement)


class RotateOp(_EditOp):
    """绕基点旋转实体。"""

    op: Literal["rotate"] = "rotate"
    base_point: Point
    angle: float = Field(description="旋转角（度），逆时针为正")

    def execute(self, ctrl: CadController) -> str:
        return ctrl.rotate_entity(self.handle, self.base_point, self.angle)


class ScaleOp(_EditOp):
    """绕基点等比缩放。"""

    op: Literal["scale"] = "scale"
    base_point: Point
    factor: float = Field(gt=0, description="缩放系数，必须大于 0")

    def execute(self, ctrl: CadController) -> str:
        return ctrl.scale_entity(self.handle, self.base_point, self.factor)


class CopyOp(_EditOp):
    """复制实体并平移。返回新实体的 handle。"""

    op: Literal["copy"] = "copy"
    displacement: Point

    def execute(self, ctrl: CadController) -> str:
        return ctrl.copy_entity(self.handle, self.displacement)


class MirrorOp(_EditOp):
    """沿两点确定的镜像轴镜像。返回新实体的 handle。"""

    op: Literal["mirror"] = "mirror"
    point1: Point
    point2: Point
    delete_source: bool = Field(default=False, description="是否删除原实体")

    @model_validator(mode="after")
    def valid_geometry(self) -> MirrorOp:
        if self.point1[:2] == self.point2[:2]:
            raise ValueError("镜像轴的两个 XY 点不能重合")
        return self

    def execute(self, ctrl: CadController) -> str:
        return ctrl.mirror_entity(self.handle, self.point1, self.point2, delete_source=self.delete_source)


class OffsetOp(_EditOp):
    """偏移。正负号决定偏移方向，返回全部新实体的 handle。"""

    op: Literal["offset"] = "offset"
    distance: float = Field(description="偏移距离，不能为 0；正负决定方向")

    @field_validator("distance")
    @classmethod
    def nonzero(cls, value: float) -> float:
        if value == 0:
            raise ValueError("偏移距离不能为 0")
        return value

    def execute(self, ctrl: CadController) -> list[str]:
        return ctrl.offset_entity(self.handle, self.distance)


class EraseOp(_EditOp):
    """删除实体。"""

    op: Literal["erase"] = "erase"

    def execute(self, ctrl: CadController) -> str:
        return ctrl.erase_entity(self.handle)


# ==========================================================================
# 标注操作
# ==========================================================================
class _DimOp(_OpBase):
    """标注与新建图元共用外观参数。"""

    def _dim_props(self) -> dict[str, Any]:
        return self._props()


class DimAlignedOp(_DimOp):
    """对齐标注：标注线平行于两个测量点的连线。"""

    op: Literal["dim_aligned"] = "dim_aligned"
    point1: Point
    point2: Point
    text_position: Point = Field(description="标注文字位置，决定标注线偏离多远")

    def execute(self, ctrl: CadController) -> str:
        return ctrl.dim_aligned(self.point1, self.point2, self.text_position, **self._dim_props())


class DimRotatedOp(_DimOp):
    """线性标注：rotation=0 为水平尺寸，90 为垂直尺寸。"""

    op: Literal["dim_rotated"] = "dim_rotated"
    point1: Point
    point2: Point
    dim_line_point: Point = Field(description="标注线经过的位置")
    rotation: float = Field(default=0.0, description="标注方向角（度）：0 水平、90 垂直")

    def execute(self, ctrl: CadController) -> str:
        return ctrl.dim_rotated(
            self.point1,
            self.point2,
            self.dim_line_point,
            self.rotation,
            **self._dim_props(),
        )


class DimRadialOp(_DimOp):
    """半径标注。"""

    op: Literal["dim_radial"] = "dim_radial"
    center: Point
    chord_point: Point = Field(description="圆周上的点，标注引线从这里引出")
    leader_length: float = Field(default=5.0, gt=0)

    def execute(self, ctrl: CadController) -> str:
        return ctrl.dim_radial(self.center, self.chord_point, self.leader_length, **self._dim_props())


class DimDiametricOp(_DimOp):
    """直径标注。两个点是圆周上的一对对径点。"""

    op: Literal["dim_diametric"] = "dim_diametric"
    chord_point: Point
    far_chord_point: Point
    leader_length: float = Field(default=5.0, gt=0)

    def execute(self, ctrl: CadController) -> str:
        return ctrl.dim_diametric(
            self.chord_point,
            self.far_chord_point,
            self.leader_length,
            **self._dim_props(),
        )


class DimAngularOp(_DimOp):
    """角度标注。"""

    op: Literal["dim_angular"] = "dim_angular"
    vertex: Point = Field(description="角的顶点")
    point1: Point
    point2: Point
    text_position: Point

    def execute(self, ctrl: CadController) -> str:
        return ctrl.dim_angular(
            self.vertex,
            self.point1,
            self.point2,
            self.text_position,
            **self._dim_props(),
        )


AnyOp = Annotated[
    LineOp
    | CircleOp
    | ArcOp
    | PolylineOp
    | RectangleOp
    | TextOp
    | HatchOp
    | InsertBlockOp
    | MoveOp
    | RotateOp
    | ScaleOp
    | CopyOp
    | MirrorOp
    | OffsetOp
    | EraseOp
    | DimAlignedOp
    | DimRotatedOp
    | DimRadialOp
    | DimDiametricOp
    | DimAngularOp,
    Field(discriminator="op"),
]


def execute_ops(
    ctrl: CadController,
    ops: Sequence[_Op],
    *,
    atomic: bool = True,
    stop_on_error: bool = True,
    regen: bool = True,
    zoom_extents: bool = False,
) -> dict[str, Any]:
    """在一个 STA 作业中执行。结果不确定时停止，绝不盲发撤销命令。"""
    if not ops:
        raise CadError(ErrorCode.INVALID_ARGS, "操作列表为空", hint="ops 至少要包含一个操作。")

    results: list[dict[str, Any]] = []
    handles: list[str] = []
    unknown = False
    final_error = None
    applied = 0
    ctrl.start_undo_mark()
    try:
        for index, op in enumerate(ops):
            write_count = getattr(ctrl, "_writes_attempted", 0)
            try:
                output = op.execute(ctrl)
                values = output if isinstance(output, list) else [output]
                if not values or not all(isinstance(v, str) and v for v in values):
                    raise CadError(ErrorCode.COM_ERROR, "未获得有效句柄", details={"outcome_unknown": True})
            except Exception as exc:
                err = classify(exc, context=f"第 {index} 个操作（{op.op}）")
                unknown = bool(err.details.get("outcome_unknown")) or not isinstance(exc, CadError)
                if getattr(ctrl, "_writes_attempted", 0) != write_count or err.code == ErrorCode.TIMEOUT:
                    unknown = True
                    err.retryable = False
                    err.details["outcome_unknown"] = True
                results.append({"index": index, "op": op.op, "ok": False, "error": err.to_dict()})
                logger.warning("批量操作第 %d 项失败: %s", index, err.message)
                if stop_on_error or unknown:
                    break
            else:
                applied += 1
                handles.extend(values)
                results.append(
                    {"index": index, "op": op.op, "ok": True, "handle": values[0], "handles": values}
                )
    finally:
        try:
            ctrl.end_undo_mark()
        except Exception as exc:
            unknown = True
            final_error = {"stage": "end_undo_mark", "cause": str(exc)}

    failed = len(results) - applied
    rollback: bool | None = False
    rollback_submitted: bool | None = False
    if failed and atomic:
        # 首项失败时可能没有撤销记录。U 此时会撤销用户此前的操作。
        if handles and not unknown:
            try:
                rollback = ctrl.undo_last_group()
                rollback_submitted = rollback is not False
            except Exception as exc:
                # 拒绝提交、已提交且无回执、无法确认提交是三种不同的事实。
                delivery = exc.details.get("submitted") if isinstance(exc, CadError) else None
                rollback_submitted = delivery if isinstance(delivery, bool) else None
                rollback = False if rollback_submitted is False else None
                final_error = {"stage": "rollback", "cause": str(exc)}
            unknown = rollback is None
    elif not unknown:
        if regen:
            ctrl.regen()
        if zoom_extents:
            try:
                ctrl.zoom_extents()
            except CadError as exc:
                logger.debug("批量结束时 ZoomExtents 失败: %s", exc.message)

    result: dict[str, Any] = {
        "ok": not failed and final_error is None,
        "requested": len(ops),
        "succeeded": applied if rollback is False else 0,
        "failed": failed,
        "skipped": len(ops) - len(results),
        "rolled_back": rollback,
        "rollback_submitted": rollback_submitted,
        "outcome_unknown": unknown,
        "handles": handles if rollback is False else [],
        "results": results,
    }
    if failed or final_error:
        result["error"] = CadError(
            ErrorCode.BATCH_FAILED,
            "撤销未完成或状态无法确认" if final_error else f"批量操作有 {failed} 项失败",
            hint="请检查逐项 results 并核实图纸。可能有部分改动，禁止自动重发整批。",
            details={
                "outcome_unknown": unknown,
                "rolled_back": rollback,
                "rollback_submitted": rollback_submitted,
                **(final_error or {}),
            },
        ).to_dict()
    return result
