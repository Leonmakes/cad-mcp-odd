"""一次采集墙体、洞口与标签，识别房间并按平面范围匹配名称。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ...errors import CadError, ErrorCode
from ..geometry import Box
from ..plan import FloorPlan
from . import harvest as tz
from .extraction import RoomExtractor, match_seeds
from .naming import assign_names_from_text


def analyze(
    ctrl: Any,
    *,
    region: Sequence[float] | None,
    plan_index: int | None,
    resolution: float,
    wall_dilate: float,
    min_area: float,
    max_area: float,
) -> FloorPlan:
    if region is not None and len(region) != 4:
        raise CadError(ErrorCode.INVALID_ARGS, "region 需要 4 个数 [x1,y1,x2,y2]")
    region_box = Box(*region).normalised() if region else None
    harvest = tz.harvest(ctrl, region=region_box)
    plans = tz.cluster_plans(harvest.walls)
    walls, openings = harvest.walls, harvest.openings
    scope = region_box
    if plan_index is not None:
        if not 0 <= plan_index < len(plans):
            raise CadError(
                ErrorCode.INVALID_ARGS,
                f"plan_index {plan_index} 越界，共 {len(plans)} 组平面",
                hint="先省略 plan_index 预览分组及 plan_bounds。",
                details={"plans": len(plans)},
            )
        b = plans[plan_index]
        scope = Box(b.x1 - 2000, b.y1 - 2000, b.x2 + 2000, b.y2 + 2000)
        walls = [w for w in walls if w.box.overlaps(scope)]
        openings = [op for op in openings if op.overlaps(scope)]

    extractor = RoomExtractor(walls, openings=openings, resolution=resolution, wall_dilate=wall_dilate)
    rooms = extractor.find_regions(min_area=min_area, max_area=max_area)
    texts = [(text, pt) for text, pt in harvest.texts if scope is None or scope.contains(pt)]
    named_by_text = assign_names_from_text(rooms, texts)

    # 无坐标的同面积记录不能可靠跨楼层匹配。局部选区只使用有位置依据的标签。
    unlocated = sum(not s.anchor_usable for s in harvest.seeds)
    local = region_box is not None or (plan_index is not None and len(plans) > 1)
    seeds = [
        s
        for s in harvest.seeds
        if not local or (s.anchor_usable and s.anchor and scope and scope.contains(s.anchor))
    ]
    matched = match_seeds(rooms, seeds)
    named_by_area = 0
    for region_idx, seed_idx in matched.items():
        seed, room = seeds[seed_idx], rooms[int(region_idx)]
        if not room.name and seed.name:
            room.name = seed.name
            named_by_area += 1
        room.declared_area, room.handle = seed.declared_area, seed.handle
    for i, room in enumerate(rooms, start=1):
        if not room.name:
            room.name = f"区域{i}"

    return FloorPlan(
        rooms,
        source="tianzheng",
        scan_complete=harvest.scan_complete,
        metadata={
            "harvest": harvest.summary(),
            "plans_detected": len(plans),
            "plan_bounds": [[b.x1, b.y1, b.x2, b.y2] for b in plans],
            "unlocated_labels": unlocated,
            "unmatched_labels_in_scope": len(seeds) - len(matched),
            "area_checked_rooms": len(matched),
            "rooms_named_by_text": named_by_text,
            "rooms_named_by_area": named_by_area,
        },
    )
