"""房间数据提供者与消费方的接口。提供者传递几何和采集质量，回绘统一走 CAD 写入链路。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import Field, field_validator

from ..errors import CadError, ErrorCode
from ..inputs import _Input
from ..ops import AnyOp, execute_ops
from .geometry import Room


class FloorSelection(_Input):
    plan_index: int | None = Field(
        default=None,
        ge=0,
        description="只处理第几组平面（图上常并排多张）。先不填跑一次看分组数",
    )
    region: list[float] | None = Field(
        default=None,
        min_length=4,
        max_length=4,
        description="限定范围 [x1,y1,x2,y2]，只识别落在其中的内容",
    )
    resolution: float = Field(
        default=50.0,
        ge=5.0,
        le=500.0,
        description="栅格分辨率（图形单位）。越小越精确也越慢，50mm 通常够用",
    )
    wall_dilate: float = Field(
        default=60.0,
        ge=0.0,
        le=500.0,
        description="墙体膨胀量，用来弥合墙端头的细小错位。太大会吃掉窄通道",
    )

    @field_validator("region")
    @classmethod
    def nonempty_region(cls, region):
        if region is not None and (region[0] == region[2] or region[1] == region[3]):
            raise ValueError("region 必须具有非零宽度和高度")
        return region


@dataclass
class FloorPlan:
    rooms: list[Room]
    source: str
    scan_complete: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {**self.metadata, "source": self.source, "scan_complete": self.scan_complete}

    def draw(self, ctrl: Any, ops: Sequence[AnyOp]) -> None:
        """全部图元先通过校验，再进同一撤销组。大图不主动 Regen。"""
        if not self.scan_complete:
            raise CadError(
                ErrorCode.COM_ERROR,
                "采集不完整，未回绘",
                hint="检查无法读取的实体或嵌套参照后重新预览。",
                details={**self.summary(), "submitted": False},
            )
        if not ops:
            return
        result = execute_ops(ctrl, ops, regen=False, atomic=False)
        if not result["ok"]:
            raise CadError(
                ErrorCode.BATCH_FAILED,
                "房间或候选点回绘中断，可能已写入部分图元",
                hint="先核对图纸与已成功的 handle，不要重发整批。",
                details={key: result[key] for key in ("outcome_unknown", "succeeded", "skipped", "handles")}
                | {"failure": result.get("error") or result["results"][-1]},
            )


RoomProvider = Callable[..., FloorPlan]
