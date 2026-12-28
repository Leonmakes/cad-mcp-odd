"""房间提取引擎测试 —— 用合成户型，不需要 CAD。"""

from __future__ import annotations

import pytest

np = pytest.importorskip("numpy", reason="房间提取需要 numpy")

from cad_mcp_odd.extensions.geometry import Box, Room, polygon_area  # noqa: E402
from cad_mcp_odd.extensions.tianzheng.extraction import RoomExtractor, RoomSeed, WallBox, match_seeds  # noqa: E402

T = 200.0  # 墙厚


def wall(x1, y1, x2, y2) -> WallBox:
    """按中心线+厚度造一段轴对齐墙。"""
    if abs(x2 - x1) >= abs(y2 - y1):  # 横墙
        box = Box(min(x1, x2), y1 - T / 2, max(x1, x2), y1 + T / 2)
    else:  # 竖墙
        box = Box(x1 - T / 2, min(y1, y2), x1 + T / 2, max(y1, y2))
    return WallBox(box=box, total_width=T, usage="内墙")


def two_room_plan() -> list[WallBox]:
    """一个 8000x4000 的外框，中间一道隔墙分成左右两间。

    +---------+---------+
    |  左 4x4 |  右 4x4 |
    +---------+---------+
    """
    return [
        wall(0, 0, 8000, 0),  # 下
        wall(0, 4000, 8000, 4000),  # 上
        wall(0, 0, 0, 4000),  # 左
        wall(8000, 0, 8000, 4000),  # 右
        wall(4000, 0, 4000, 4000),  # 中间隔墙
    ]


# ------------------------------------------------------------------ 基础几何
def test_axis_aligned_wall_is_recognised():
    w = wall(0, 0, 5000, 0)
    assert w.axis_aligned is True
    assert w.box.height == pytest.approx(T)


def test_diagonal_wall_is_flagged_as_not_axis_aligned():
    """斜墙的 bbox 比墙本身大得多，必须能识别出来——否则会糊掉一大片。"""
    diagonal = WallBox(box=Box(0, 0, 3000, 3000), total_width=T)
    assert diagonal.axis_aligned is False


def test_arc_wall_is_flagged():
    arc = WallBox(box=Box(0, 0, 3000, 200), total_width=T, is_arc=True)
    assert arc.axis_aligned is False


def test_polygon_area_shoelace():
    square = [(0, 0), (100, 0), (100, 100), (0, 100)]
    assert polygon_area(square) == pytest.approx(10000)
    assert polygon_area([(0, 0), (1, 1)]) == 0.0


# ------------------------------------------------------------------ 提取主流程
def test_two_rooms_are_separated_by_the_partition():
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    rooms = ext.extract(
        [
            RoomSeed("左", (2000, 2000), declared_area=15.2),
            RoomSeed("右", (6000, 2000), declared_area=15.2),
        ]
    )

    assert len(rooms) == 2
    for r in rooms:
        # 净空 3800x3800 ≈ 14.4 ㎡，栅格误差容许几个百分点
        assert 13.0 < r.area < 16.0, f"{r.name} 面积异常 {r.area}"
        assert r.touched_border is False, f"{r.name} 漏水了"
        assert r.area_matches
        assert len(r.polygon) >= 4


def test_partition_actually_blocks_flood():
    """隔墙必须真的挡住——两间的掩膜不能有交集。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    left = ext.flood((2000, 2000))
    right = ext.flood((6000, 2000))
    assert left is not None and right is not None
    assert not (left & right).any(), "两个房间连通了，隔墙没起作用"


def test_gap_in_wall_leaks_and_is_reported():
    """门洞不补 → 房间顺着缺口漏到室外 → 必须报警，而不是悄悄给个错答案。"""
    walls = two_room_plan()
    walls[0] = wall(0, 0, 3000, 0)  # 下墙留出 3000-8000 的大缺口
    ext = RoomExtractor(walls, resolution=50, wall_dilate=0, margin=500)
    rooms = ext.extract([RoomSeed("左", (2000, 2000), declared_area=15.2)])

    room = rooms[0]
    assert room.touched_border is True
    assert any("漏水" in w for w in room.warnings)


def test_opening_patch_stops_the_leak():
    """把门洞位置补上，房间就不漏了——这正是 TDbOpening 的用途。"""
    walls = two_room_plan()
    walls[0] = wall(0, 0, 3000, 0)
    opening = Box(3000, -T / 2, 8000, T / 2)  # 补回缺失的那段

    ext = RoomExtractor(walls, openings=[opening], resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("左", (2000, 2000))])[0]

    assert room.touched_border is False
    assert 13.0 < room.area < 16.0


def test_area_mismatch_is_flagged():
    """算出来的面积和标注对不上 → 说明淹错了范围，必须标记出来。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("左", (2000, 2000), declared_area=99.0)])[0]

    assert room.area_matches is False
    assert any("面积不符" in w for w in room.warnings)


def test_anchor_on_a_wall_snaps_to_free_space():
    """标签锚点常常压在墙线或文字上，要能就近落到空地，而不是直接失败。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("左", (4000, 2000))])[0]  # 正压在中间隔墙上
    assert room.area > 10.0


def test_anchor_outside_the_plan_is_reported_not_crashed():
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("远方", (999999, 999999))])[0]
    assert room.area == 0.0
    assert room.warnings


def test_polygon_traces_the_room_outline():
    """多边形要贴合房间轮廓：其面积应与栅格实测面积接近。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("左", (2000, 2000))])[0]

    poly_m2 = polygon_area(room.polygon) / 1e6  # mm² -> m²
    assert poly_m2 == pytest.approx(room.area, rel=0.15)


def test_polygon_is_simplified_not_a_staircase():
    """矩形房间不该产出几百个锯齿顶点——简化必须真的起作用。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    room = ext.extract([RoomSeed("左", (2000, 2000))])[0]
    assert len(room.polygon) <= 12, f"顶点太多: {len(room.polygon)}"


def test_wall_dilation_bridges_hairline_gaps():
    """真实图纸的墙端头常有几毫米错位，膨胀应能弥合。

    缺口要开在远离中间隔墙的位置——隔墙自身厚 200，会顺手盖住 x≈4000 附近的缺口。
    """
    walls = two_room_plan()
    walls[0] = wall(0, 0, 1500, 0)  # 下墙在 x=1500~1600 断开 100mm
    walls.append(wall(1600, 0, 8000, 0))

    leaky = RoomExtractor(walls, resolution=25, wall_dilate=0)
    sealed = RoomExtractor(walls, resolution=25, wall_dilate=60)

    assert leaky.extract([RoomSeed("左", (2000, 2000))])[0].touched_border is True
    assert sealed.extract([RoomSeed("左", (2000, 2000))])[0].touched_border is False


def test_empty_walls_rejected():
    with pytest.raises(ValueError):
        RoomExtractor([])


# ------------------------------------------------------------------ 区域枚举
def test_find_regions_needs_no_seeds():
    """主路径：不给任何种子点也能把封闭区域全找出来。

    这是被真实数据逼出来的设计——天正 TDbSpace 根本给不出可用坐标
    （GetBoundingBox 多数返回 0），只能反过来先找区域再按面积配名。
    """
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    regions = ext.find_regions(min_area=1.0, max_area=100.0)

    assert len(regions) == 2
    for r in regions:
        assert 13.0 < r.area < 16.0
        assert len(r.polygon) >= 4
        assert r.anchor is not None


def test_find_regions_drops_the_outdoors():
    """外框以外那一大片"室外"必须被丢掉，否则会当成一个巨型房间。"""
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0, margin=5000)
    regions = ext.find_regions(min_area=1.0, max_area=1000.0)
    # 室外面积远大于两个房间，若没被丢会出现在结果里
    assert all(r.area < 20.0 for r in regions), [r.area for r in regions]


def test_find_regions_respects_area_filter():
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    assert ext.find_regions(min_area=100.0) == []
    assert len(ext.find_regions(min_area=1.0, max_area=100.0)) == 2


# ------------------------------------------------------------------ 面积配名
def test_seeds_are_matched_by_area_not_position():
    regions = [
        Room(name="", polygon=[], area=19.6),
        Room(name="", polygon=[], area=10.7),
    ]
    seeds = [
        RoomSeed(name="主卧", declared_area=10.73),
        RoomSeed(name="客厅", declared_area=19.60),
    ]
    matched = match_seeds(regions, seeds)

    assert matched == {"0": 1, "1": 0}  # 面积决定配对，与顺序无关


def test_each_region_is_claimed_at_most_once():
    """两条记录面积相近时，不能都抢同一个区域。"""
    regions = [Room(name="", polygon=[], area=10.0)]
    seeds = [
        RoomSeed(name="A", declared_area=10.1),
        RoomSeed(name="B", declared_area=10.2),
    ]
    matched = match_seeds(regions, seeds)

    assert len(matched) == 1
    assert matched["0"] == 0  # 更接近的 A 胜出


def test_unmatchable_seed_is_left_unpaired():
    """配不上就是配不上，不能硬塞——错误的房间名比没有房间名更糟。"""
    regions = [Room(name="", polygon=[], area=10.0)]
    seeds = [RoomSeed(name="巨厅", declared_area=200.0)]
    assert match_seeds(regions, seeds) == {}


def test_seeds_without_declared_area_are_skipped():
    regions = [Room(name="", polygon=[], area=10.0)]
    assert match_seeds(regions, [RoomSeed(name="无面积")]) == {}


def test_anchor_usable_detects_degenerate_bbox():
    """TDbSpace 的 bbox 常退化成 (0,0)，必须能识别出来而不是当成真坐标。"""
    assert RoomSeed(name="x", anchor=(0.0, 0.0)).anchor_usable is False
    assert RoomSeed(name="x", anchor=None).anchor_usable is False
    assert RoomSeed(name="x", anchor=(1000.0, -73143.0)).anchor_usable is True


def test_room_serialisation_shape():
    ext = RoomExtractor(two_room_plan(), resolution=50, wall_dilate=0)
    d = ext.extract([RoomSeed("左", (2000, 2000), declared_area=14.4)])[0].to_dict()

    assert d["name"] == "左"
    assert d["area_matches"] is True
    assert isinstance(d["polygon"], list) and len(d["polygon"]) >= 4
    assert all(len(pt) == 2 for pt in d["polygon"])


def test_island_is_preserved_in_anchor_and_footprint():
    walls = [
        wall(0, 0, 6000, 0),
        wall(0, 6000, 6000, 6000),
        wall(0, 0, 0, 6000),
        wall(6000, 0, 6000, 6000),
        WallBox(Box(2400, 2400, 3600, 3600)),
    ]
    ext = RoomExtractor(walls, resolution=50, wall_dilate=0)
    for room in (*ext.find_regions(), *ext.extract([RoomSeed("A", (1000, 1000))])):
        assert len(room.holes) == 1
        assert not room.contains((3000, 3000))
        assert not room.contains((3650, 3000))
        assert room.contains(room.anchor)
        assert room.clearance((2200, 3000)) == pytest.approx(200)
        assert polygon_area(room.polygon) - polygon_area(room.holes[0]) == pytest.approx(room.area * 1e6)
        assert len(room.to_dict()["holes"]) == 1


def test_ring_area_matches_grid_with_diagonal_contacts_and_thin_notches():
    from scipy import ndimage

    rng = np.random.default_rng(20261228)
    ext = RoomExtractor(two_room_plan(), resolution=1, wall_dilate=0)
    for _ in range(40):
        labels, count = ndimage.label(rng.random((10, 12)) > 0.28)
        for index in range(1, count + 1):
            mask = labels == index
            outer, holes = ext.trace_rings(mask)
            assert polygon_area(outer) - sum(map(polygon_area, holes)) == mask.sum()
            room = Room("", outer, 1, holes=holes)
            for r, c in np.ndindex(mask.shape):
                assert room.contains((c + 0.5, r + 0.5)) == bool(mask[r, c])


def test_world_coordinates_do_not_erase_small_rooms_by_cancellation():
    x, y = 1e10, -3e10
    assert polygon_area([(x, y), (x + 15, y), (x + 15, y + 10), (x, y + 10)]) == 150


def _adjacent_rooms():
    return [Room("", [(x, 0), (x + 5000, 0), (x + 5000, 2000), (x, 2000)], 10) for x in (0, 5000)]


def test_repeated_room_areas_do_not_imply_a_name_or_handle():
    rooms = _adjacent_rooms()
    seeds = [RoomSeed("A", declared_area=10), RoomSeed("B", declared_area=10)]
    assert match_seeds(rooms, seeds) == {}
    assert match_seeds(rooms, seeds[:1]) == {}
    assert match_seeds(rooms[:1], seeds) == {}


def test_located_labels_take_priority_and_cannot_migrate_to_another_room():
    rooms = _adjacent_rooms()
    seeds = [RoomSeed("B", (7000, 1200), 10), RoomSeed("A", (1000, 1000), 10)]
    assert match_seeds(rooms, seeds) == {"0": 1, "1": 0}
    assert match_seeds(rooms, [RoomSeed("outside", (13000, 1500), 10)]) == {}
    rooms[1].holes = [[(6900, 1100), (7300, 1100), (7300, 1400), (6900, 1400)]]
    assert match_seeds(rooms, seeds) == {"0": 1}


def test_text_name_cannot_be_paired_with_a_different_room_record():
    rooms = _adjacent_rooms()
    rooms[0].name = "Kitchen"
    rooms[1].name = "Office"
    seeds = [RoomSeed("Office", declared_area=10), RoomSeed("Kitchen", declared_area=10)]
    assert match_seeds(rooms, seeds) == {"0": 1, "1": 0}
    assert match_seeds(rooms, [RoomSeed("Closet", declared_area=10)]) == {}


def test_unverified_area_never_receives_the_green_verified_color():
    from cad_mcp_odd.extensions.tianzheng.tools import COLOR_SUSPECT, room_ops

    room = _adjacent_rooms()[0]
    assert room.to_dict()["area_matches"] is None
    assert room_ops([room], layer="check")[0].color == COLOR_SUSPECT
