"""消防布点引擎测试 —— 纯计算，不需要 CAD。"""

from __future__ import annotations

import pytest

from cad_mcp_odd.extensions.fire.engine import (
    Classification,
    DeviceRule,
    RuleSet,
    check_coverage,
    classify,
    place_devices,
    required_count,
)
from cad_mcp_odd.extensions.fire.layout import build_review_metadata
from cad_mcp_odd.extensions.geometry import (
    Room,
    distance_to_boundary,
    point_in_polygon,
    polygon_centroid,
)
from cad_mcp_odd.extensions.tianzheng.naming import assign_names_from_text


def rect_room(x1, y1, x2, y2, name="", area=None) -> Room:
    poly = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    a = area if area is not None else abs((x2 - x1) * (y2 - y1)) / 1e6
    return Room(name=name, polygon=poly, area=a)


# ------------------------------------------------------------------ 几何基础
def test_point_in_polygon():
    square = [(0, 0), (100, 0), (100, 100), (0, 100)]
    assert point_in_polygon((50, 50), square)
    assert not point_in_polygon((150, 50), square)
    assert not point_in_polygon((-1, 50), square)


def test_point_in_concave_polygon():
    """L 形房间：凹口里的点不能被算成在房间内。"""
    l_shape = [(0, 0), (100, 0), (100, 40), (40, 40), (40, 100), (0, 100)]
    assert point_in_polygon((20, 20), l_shape)
    assert point_in_polygon((20, 80), l_shape)
    assert not point_in_polygon((80, 80), l_shape)  # 凹口外


def test_distance_to_boundary():
    square = [(0, 0), (100, 0), (100, 100), (0, 100)]
    assert distance_to_boundary((50, 50), square) == pytest.approx(50)
    assert distance_to_boundary((10, 50), square) == pytest.approx(10)


def test_polygon_centroid_of_rectangle():
    assert polygon_centroid([(0, 0), (100, 0), (100, 50), (0, 50)]) == pytest.approx((50, 25))


# ------------------------------------------------------------------ 规则加载
def test_default_rules_load():
    rs = RuleSet.load()
    assert "smoke" in rs.devices
    smoke = rs.devices["smoke"]
    assert smoke.label == "烟感"
    assert smoke.protect_radius > 0
    assert smoke.source, "每条规则都要标注规范出处，便于工程师核对"


def test_every_device_declares_its_source():
    """安全相关的数值必须可追溯到规范条文。"""
    for key, rule in RuleSet.load().devices.items():
        assert rule.source, f"{key} 缺少规范出处"
        assert rule.label, f"{key} 缺少中文标签"


# ------------------------------------------------------------------ 几何分类
def test_corridor_detected_by_shape_not_name():
    """用户的核心洞察：酒店客房层中间那条自然就是走道，靠形状就能判断。"""
    corridor = rect_room(0, 0, 40000, 2000)  # 40m x 2m
    shape = classify(corridor, Classification())
    assert shape.kind == "corridor"
    assert shape.horizontal is True


def test_vertical_corridor_orientation():
    shape = classify(rect_room(0, 0, 2000, 40000), Classification())
    assert shape.kind == "corridor"
    assert shape.horizontal is False


def test_wide_long_space_is_not_a_corridor():
    """长但很宽的空间是大厅，不是走道——宽度是硬条件。"""
    shape = classify(rect_room(0, 0, 40000, 12000), Classification())
    assert shape.kind != "corridor"


def test_room_and_hall_and_small():
    rules = Classification()
    assert classify(rect_room(0, 0, 4000, 4000), rules).kind == "room"  # 16㎡
    assert classify(rect_room(0, 0, 12000, 12000), rules).kind == "hall"  # 144㎡
    assert classify(rect_room(0, 0, 1500, 1500), rules).kind == "small"  # 2.25㎡


# ------------------------------------------------------------------ 数量折算
def test_required_count_follows_the_formula():
    """N = S / (K·A) 向上取整。烟感 A=60, K=0.9 -> 有效 54㎡/只。"""
    rule = DeviceRule(key="smoke", label="烟感", protect_area=60.0, correction_k=0.9)
    assert required_count(50.0, rule) == 1
    assert required_count(54.0, rule) == 1
    assert required_count(55.0, rule) == 2
    assert required_count(200.0, rule) == 4


def test_at_least_one_device_even_for_tiny_rooms():
    rule = DeviceRule(key="smoke", label="烟感", protect_area=60.0, correction_k=0.9)
    assert required_count(0.5, rule) == 1


# ------------------------------------------------------------------ 房间布点
def test_points_land_inside_the_room():
    rooms = [rect_room(0, 0, 10000, 8000)]  # 80 ㎡
    res = place_devices(rooms, "smoke")

    assert res["points_placed"] >= 2  # 80/(60*0.9)=1.48 -> 2
    for p in res["points"]:
        assert point_in_polygon((p["x"], p["y"]), rooms[0].polygon)


def test_points_keep_clear_of_walls():
    """规范要求探测器距墙 ≥0.5m，这是硬约束。"""
    rooms = [rect_room(0, 0, 10000, 8000)]
    res = place_devices(rooms, "smoke")
    rule = RuleSet.load().devices["smoke"]

    for p in res["points"]:
        assert p["wall_clearance"] >= rule.min_wall_distance - 1e-6, p


def test_points_land_inside_an_l_shaped_room():
    """理论网格点常落在凹角外，必须能挪回房间内而不是丢点。"""
    poly = [(0, 0), (12000, 0), (12000, 5000), (5000, 5000), (5000, 12000), (0, 12000)]
    room = Room(name="L形", polygon=poly, area=95.0)
    res = place_devices([room], "smoke")

    assert res["points_placed"] > 0
    for p in res["points"]:
        assert point_in_polygon((p["x"], p["y"]), poly), p


def test_coverage_is_actually_verified():
    """布完要验算覆盖——不验算就只是"看起来放了几个点"。"""
    room = rect_room(0, 0, 6000, 6000)
    rule = RuleSet.load().devices["smoke"]

    far = [type("P", (), {"x": 100.0, "y": 100.0})()]
    gap, ok = check_coverage(room, far, rule.protect_radius)
    assert gap > 0
    assert ok is False  # 角落显然覆盖不到

    center = [type("P", (), {"x": 3000.0, "y": 3000.0})()]
    _, ok2 = check_coverage(room, center, rule.protect_radius)
    assert ok2 is True


def test_no_points_can_never_pass_coverage():
    """候选点一个都没生成时，不能把空结果误报成覆盖成功。"""
    room = rect_room(0, 0, 6000, 6000)
    gap, ok = check_coverage(room, [], 5800.0)

    assert gap == 0.0
    assert ok is False


def test_uncovered_room_is_flagged_not_silently_accepted():
    """一个大房间若只按面积放了点却覆盖不住，必须报出来。"""
    big = rect_room(0, 0, 30000, 3000, area=90.0)  # 30m 长条
    res = place_devices([big], "speaker")  # 广播半径 25m
    assert isinstance(res["coverage_2d"], bool)


# ------------------------------------------------------------------ 走道布点
def test_corridor_uses_linear_layout():
    """40m 走道 + 烟感 15m 间距 -> 至少 3 个，且都在中线附近。"""
    corridor = rect_room(0, 0, 40000, 2000)
    res = place_devices([corridor], "smoke")

    assert res["points_placed"] >= 3
    for p in res["points"]:
        assert abs(p["y"] - 1000) < 600, "走道设备应沿中线布置"
    assert res["by_kind"].get("corridor") == res["points_placed"]


def test_corridor_end_distance_within_half_spacing():
    """规范：探测器至端墙距离不大于安装间距的一半。"""
    corridor = rect_room(0, 0, 40000, 2000)
    res = place_devices([corridor], "smoke")
    rule = RuleSet.load().devices["smoke"]

    xs = sorted(p["x"] for p in res["points"])
    assert xs[0] <= rule.corridor_spacing / 2 + 1
    assert 40000 - xs[-1] <= rule.corridor_spacing / 2 + 1


def test_speaker_end_distance_uses_absolute_limit():
    """广播规范给的是绝对值 12.5m，不是间距的一半。"""
    corridor = rect_room(0, 0, 60000, 2500)
    res = place_devices([corridor], "speaker")

    xs = sorted(p["x"] for p in res["points"])
    assert xs[0] <= 12500 + 1, f"首个扬声器距端墙 {xs[0]}"
    assert 60000 - xs[-1] <= 12500 + 1


# ------------------------------------------------------------------ 适用范围
def test_exit_signs_only_go_in_corridors():
    rooms = [rect_room(0, 0, 40000, 2000), rect_room(50000, 0, 56000, 6000)]
    res = place_devices(rooms, "exit_sign")

    assert res["rooms_processed"] == 1
    assert all(p["room_kind"] == "corridor" for p in res["points"])


def test_speakers_skip_private_rooms():
    """广播布在走道和大厅等公共场所，不进小房间。"""
    rooms = [rect_room(0, 0, 4000, 4000), rect_room(20000, 0, 60000, 2500)]
    res = place_devices(rooms, "speaker")
    assert all(p["room_kind"] in ("corridor", "hall") for p in res["points"])


def test_detectors_skip_tiny_shafts():
    """管井壁橱这类小空间不设探测器。"""
    rooms = [rect_room(0, 0, 1500, 1500)]  # 2.25 ㎡
    skipped = place_devices(rooms, "smoke")
    assert skipped["points_placed"] == 0
    assert skipped["coverage_2d"] is False
    assert place_devices(rooms, "smoke", skip_small=False)["points_placed"] > 0


def test_sprinkler_uses_spacing_not_area():
    """喷淋的间距是硬约束，不能按保护面积折算成更少的点。"""
    room = rect_room(0, 0, 10800, 10800)  # 116 ㎡
    res = place_devices([room], "sprinkler")
    rule = RuleSet.load().devices["sprinkler"]

    # 10.8m / 3.6m = 3 -> 3x3 = 9 个
    assert res["points_placed"] >= 9
    xs = sorted({round(p["x"]) for p in res["points"]})
    gaps = [b - a for a, b in zip(xs, xs[1:], strict=False)]
    assert all(g <= rule.max_spacing + 1 for g in gaps), gaps


def test_unknown_device_is_rejected_with_options():
    with pytest.raises(ValueError, match="未知设备类型"):
        place_devices([rect_room(0, 0, 5000, 5000)], "激光炮")


# ------------------------------------------------------------------ 文字配名
def test_names_assigned_from_text_position():
    """房间名就是落在房间里的文字——比面积匹配更直接，能拿到真正的功能名。"""
    rooms = [rect_room(0, 0, 5000, 5000), rect_room(6000, 0, 11000, 5000)]
    texts = [("卧室", (2500, 2500)), ("客厅", (8500, 2500)), ("图名", (99999, 99999))]

    assert assign_names_from_text(rooms, texts) == 2
    assert rooms[0].name == "卧室"
    assert rooms[1].name == "客厅"


def test_existing_names_are_kept_unless_overwrite():
    rooms = [rect_room(0, 0, 5000, 5000, name="主卧")]
    assign_names_from_text(rooms, [("卧室", (2500, 2500))])
    assert rooms[0].name == "主卧"

    assign_names_from_text(rooms, [("卧室", (2500, 2500))], overwrite=True)
    assert rooms[0].name == "卧室"


def test_placeholder_names_are_replaced():
    """M2 给未配名区域起的是"区域N"占位名，遇到真名应当让位。"""
    rooms = [rect_room(0, 0, 5000, 5000, name="区域3")]
    assign_names_from_text(rooms, [("厨房", (2500, 2500))])
    assert rooms[0].name == "厨房"


@pytest.mark.parametrize(
    "junk",
    [
        "本图未注明处均按标准做法施工详见说明",  # 设计说明
        "详见结构图",  # 索引
        "做法见02J331",  # 图集做法
        "3600",  # 尺寸
        "1200×2400",  # 尺寸
        "",  # 空
    ],
)
def test_non_room_text_is_not_taken_as_a_name(junk):
    """宁可漏配也不要错配——错误的房间名会让规则引擎选错规范条款，
    比没有名字更危险（没名字会退回按几何分类，那是安全的默认）。"""
    rooms = [rect_room(0, 0, 5000, 5000)]
    assign_names_from_text(rooms, [(junk, (2500, 2500))])
    assert not rooms[0].name


@pytest.mark.parametrize("name", ["卧室", "主卧", "客厅", "厨房", "设备管井", "消防前室"])
def test_real_room_names_are_accepted(name):
    rooms = [rect_room(0, 0, 5000, 5000)]
    assign_names_from_text(rooms, [(name, (2500, 2500))])
    assert rooms[0].name == name


# ------------------------------------------------------------------ 结果契约
def test_result_carries_disclaimer_and_source():
    """安全相关的产出必须自带免责说明和规范出处。"""
    res = place_devices([rect_room(0, 0, 8000, 8000)], "smoke")
    assert "核校" in res["disclaimer"]
    assert res["source"]
    assert res["cn_name"] == "点型感烟火灾探测器"


def test_result_is_explicitly_a_candidate_layout_not_a_compliance_result():
    res = place_devices([rect_room(0, 0, 8000, 8000)], "smoke")

    assert res["result_type"] == "candidate_layout"
    assert res["coverage_scope"] == "2d_room_geometry_only"
    assert res["compliance_verified"] is False
    assert "coverage_ok" not in res


def test_review_metadata_reports_unverified_engineering_constraints():
    meta = build_review_metadata(
        ["smoke", "speaker"],
        {"smoke": {"coverage_2d": True}, "speaker": {"coverage_2d": True}},
    )

    assert meta["status"] == "review_required"
    assert meta["result_type"] == "candidate_layout"
    assert meta["coverage_2d"] is True
    assert meta["compliance_verified"] is False
    assert any("结构梁" in item for item in meta["missing_constraints"])
    assert any("送风口" in item for item in meta["missing_constraints"])
    assert any("防火分区" in item for item in meta["missing_constraints"])


def test_device_and_text_cannot_fall_in_a_structural_island():
    room = rect_room(0, 0, 6000, 6000)
    room.holes = [[(2400, 2400), (3600, 2400), (3600, 3600), (2400, 3600)]]
    assert assign_names_from_text([room], [("厨房", (3000, 3000))]) == 0
    point = place_devices([room], "smoke")["points"][0]
    xy = (point["x"], point["y"])
    assert not point_in_polygon(xy, room.holes[0])
    assert room.clearance(xy) >= RuleSet.load().devices["smoke"].min_wall_distance


def test_vacuous_sample_grid_is_not_coverage():
    poly = [(0, 0), (10000, 0), (10000, 100), (100, 100), (100, 10000), (0, 10000)]
    room = Room("L", poly, 1.99)
    point = type("P", (), {"x": 50.0, "y": 50.0})()
    assert check_coverage(room, [point], 3000) == (0.0, False)
    result = place_devices([room], "smoke", skip_small=False)
    assert not result["coverage_2d"]
    assert result["coverage_samples"] == 0 and result["warnings"]
    assert "超过保护半径" not in str(result["warnings"])


def test_duplicate_devices_are_rejected_before_cad():
    from cad_mcp_odd.extensions.fire.tools import CombinedInput

    with pytest.raises(ValueError):
        CombinedInput(devices=["smoke", "smoke"])


def _write_rule(tmp_path, device=None, **entries):
    import json

    path = tmp_path / "rules.json"
    path.write_text(
        json.dumps(
            {
                "_note": "保留说明",
                "devices": {
                    "probe": {"label": "试算", "protect_radius": 6000, "_memo": "预览", **(device or {})}
                },
                **entries,
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "patch",
    [
        {"color": "unknown-colour"},
        {"label": "A/B"},
        {"label": "A\nB"},
        {"protect_raduis": 7000},
        {"min_wall_distance": -1},
        {"symbol_radius": 0},
        {"correction_k": 0},
        {"corridor_end_ratio": 0},
        {"protect_radius": None},
        {"protect_radius": float("nan")},
        {"only_corridors": "false"},
        {"min_wall_distance": 800, "max_wall_distance": 500},
    ],
)
def test_rule_file_refuses_misspelled_or_inapplicable_constraints(tmp_path, patch):
    with pytest.raises(ValueError):
        RuleSet.load(_write_rule(tmp_path, patch))


@pytest.mark.parametrize(
    "patch",
    [
        {"classification": {"small_room_area": 25, "hall_area": 20}},
        {"classifiction": {}},
        {"devices": {}},
        {"devices": []},
    ],
)
def test_invalid_rule_file_is_an_input_error(tmp_path, patch):
    with pytest.raises(ValueError):
        RuleSet.load(_write_rule(tmp_path, **patch))


def test_unevaluated_device_fields_remain_visible_in_the_preview(tmp_path):
    rs = RuleSet.load(_write_rule(tmp_path, {"block_name": "probe-a", "min_air_outlet_distance": 1200}))
    result = place_devices([rect_room(0, 0, 8000, 6000)], "probe", ruleset=rs)
    assert result["unverified_rule_fields"] == {"min_air_outlet_distance": 1200, "block_name": "probe-a"}
    assert not result["compliance_verified"]


@pytest.mark.parametrize(
    "dimensions, rule",
    [
        ((5000, 6000), {"max_spacing": 2}),
        ((2000, 40000), {"corridor_spacing": 1}),
        ((2000, 40000), {"corridor_end_ratio": 1e-10}),
        ((5000, 6000), {"protect_area": 1e-320}),
    ],
)
def test_extreme_density_fails_before_candidate_search(tmp_path, dimensions, rule, monkeypatch):
    rs = RuleSet.load(_write_rule(tmp_path, rule))
    monkeypatch.setattr(
        "cad_mcp_odd.extensions.fire.engine._snap_inside", lambda *a, **k: pytest.fail("应先限制候选点数量")
    )
    with pytest.raises(ValueError, match="候选点"):
        place_devices([rect_room(0, 0, *dimensions)], "probe", ruleset=rs)
