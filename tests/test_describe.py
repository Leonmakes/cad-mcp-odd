"""实体描述测试 —— 用假 COM 实体，不需要 CAD。"""

from __future__ import annotations

import math

from cad_mcp_odd.describe import MAX_VERTICES, describe, friendly_type


class FakeEntity:
    """按属性字典模拟 COM 实体；未定义的属性抛错（真实 COM 就是这行为）。"""

    def __init__(self, **props):
        self._props = props

    def __getattr__(self, name):
        if name in self._props:
            value = self._props[name]
            if isinstance(value, Exception):
                raise value
            return value
        raise AttributeError(name)


def test_friendly_type_maps_acdb_names():
    assert friendly_type("AcDbLine") == "line"
    assert friendly_type("AcDbPolyline") == "polyline"
    assert friendly_type("AcDbBlockReference") == "block"
    assert friendly_type("AcDbRotatedDimension") == "dimension"


def test_friendly_type_degrades_for_unknown_types():
    """行业插件（天正等）会引入自定义实体类型，不能因此崩掉。"""
    assert friendly_type("AcDbTchWall") == "tchwall"
    assert friendly_type("SomethingElse") == "somethingelse"
    assert friendly_type("") == "unknown"


def test_line_geometry_extracted():
    entity = FakeEntity(
        ObjectName="AcDbLine",
        Handle="1A2",
        Layer="轮廓",
        Color=1,
        StartPoint=(0.0, 0.0, 0.0),
        EndPoint=(100.0, 0.0, 0.0),
        Length=100.0,
        Angle=0.0,
    )
    info = describe(entity)
    assert info["type"] == "line"
    assert info["handle"] == "1A2"
    assert info["layer"] == "轮廓"
    assert info["start"] == [0.0, 0.0, 0.0]
    assert info["end"] == [100.0, 0.0, 0.0]
    assert info["length"] == 100.0


def test_angles_are_reported_in_degrees():
    """COM 里角度是弧度，但给模型的必须是度——和输入侧保持一致。"""
    entity = FakeEntity(
        ObjectName="AcDbArc",
        Handle="7F",
        Layer="0",
        Center=(0, 0, 0),
        Radius=50.0,
        StartAngle=0.0,
        EndAngle=math.pi / 2,
        TotalAngle=math.pi / 2,
    )
    info = describe(entity)
    assert info["start_angle"] == 0.0
    assert info["end_angle"] == 90.0
    assert info["total_angle"] == 90.0


def test_lwpolyline_flat_coordinates_become_points():
    entity = FakeEntity(
        ObjectName="AcDbPolyline",
        Handle="3C",
        Layer="0",
        Coordinates=(0.0, 0.0, 10.0, 0.0, 10.0, 5.0),
        Closed=True,
    )
    info = describe(entity)
    assert info["vertices"] == [[0.0, 0.0], [10.0, 0.0], [10.0, 5.0]]
    assert info["vertex_count"] == 3
    assert info["closed"] is True


def test_huge_polyline_is_truncated():
    """一条上万点的多段线不能整个塞进模型上下文。"""
    coords = []
    for i in range(500):
        coords.extend([float(i), float(i)])
    entity = FakeEntity(
        ObjectName="AcDbPolyline",
        Handle="9",
        Layer="0",
        Coordinates=tuple(coords),
        Closed=False,
    )
    info = describe(entity)
    assert info["vertex_count"] == 500
    assert info["vertices_truncated"] is True
    assert len(info["vertices"]) == MAX_VERTICES


def test_text_content_is_extracted():
    entity = FakeEntity(
        ObjectName="AcDbText",
        Handle="B1",
        Layer="文字",
        TextString="底板 200×120",
        InsertionPoint=(0, -30, 0),
        Height=10.0,
        Rotation=0.0,
        StyleName="CAD_MCP_ODD_CN",
    )
    info = describe(entity)
    assert info["text"] == "底板 200×120"
    assert info["height"] == 10.0


def test_unreadable_property_does_not_break_the_whole_entity():
    """某个属性读不出来时，其余信息仍要能返回——批量查询不能因一个实体而中断。"""
    entity = FakeEntity(
        ObjectName="AcDbCircle",
        Handle="C3",
        Layer="孔",
        Center=(1, 2, 0),
        Radius=5.0,
        Diameter=RuntimeError("这个属性读不了"),
    )
    info = describe(entity)
    assert info["type"] == "circle"
    assert info["center"] == [1.0, 2.0, 0.0]
    assert info["radius"] == 5.0
    assert "diameter" not in info


def test_unknown_entity_type_still_reports_common_fields():
    """天正等插件的自定义实体没有几何提取器，但公共字段必须照常给出。"""
    entity = FakeEntity(ObjectName="AcDbTchWall", Handle="FF", Layer="墙体", Color=7)
    info = describe(entity)
    assert info == {
        "handle": "FF",
        "type": "tchwall",
        "object_name": "AcDbTchWall",
        "layer": "墙体",
        "color": 7,
    }


def test_bbox_is_optional():
    entity = FakeEntity(
        ObjectName="AcDbLine",
        Handle="1",
        Layer="0",
        StartPoint=(0, 0, 0),
        EndPoint=(1, 1, 0),
    )
    entity.GetBoundingBox = lambda: ((0.0, 0.0, 0.0), (1.0, 1.0, 0.0))

    assert "bbox" not in describe(entity, bbox=False)
    assert describe(entity, bbox=True)["bbox"] == {"min": [0, 0, 0], "max": [1, 1, 0]}


def test_geometry_can_be_skipped_for_cheap_listing():
    entity = FakeEntity(ObjectName="AcDbCircle", Handle="1", Layer="0", Center=(0, 0, 0), Radius=1.0)
    info = describe(entity, geometry=False)
    assert "radius" not in info
    assert info["type"] == "circle"


def test_polyline_widths_and_bulges_are_evidence_not_defaults():
    entity = FakeEntity(
        ObjectName="AcDbPolyline",
        Coordinates=(0, 0, 10, 0, 10, 5),
        Closed=False,
        ConstantWidth=2.5,
        GetWidth=lambda i: (2.5, 2.5),
        GetBulge=lambda i: [0, 0.5, 0][i],
    )
    info = describe(entity)
    assert info["constant_width"] == 2.5
    assert info["vertex_details"][1] == dict(index=1, start_width=2.5, end_width=2.5, bulge=0.5)
    assert info["polyline_details_complete"] is True


def test_polyline_unreadable_width_is_null_and_marked_incomplete():
    entity = FakeEntity(
        ObjectName="AcDbPolyline",
        Coordinates=(0, 0, 10, 0),
        Closed=False,
        ConstantWidth=RuntimeError("variable widths"),
        GetWidth=lambda i: (0, 3),
        GetBulge=RuntimeError("unreadable"),
    )
    info = describe(entity)
    assert info["constant_width"] is None
    assert info["vertex_details"][0]["start_width"] == 0
    assert info["vertex_details"][0]["bulge"] is None
    assert info["polyline_details_complete"] is False
    assert any(e["field"] == "constant_width" for e in info["polyline_read_errors"])


def test_truncated_polyline_details_keep_original_vertex_indices():
    entity = FakeEntity(
        ObjectName="AcDbPolyline",
        Coordinates=tuple(range(200)),
        Closed=False,
        ConstantWidth=0,
        GetWidth=lambda i: (i, i + 1),
        GetBulge=lambda i: i / 100,
    )
    info = describe(entity)
    assert len(info["vertex_details"]) == MAX_VERTICES
    assert info["vertex_details"][-1]["index"] == 99
    assert info["vertex_details"][-1]["start_width"] == 99
    assert info["polyline_details_complete"] is False
