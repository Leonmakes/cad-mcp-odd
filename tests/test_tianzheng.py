"""离线模拟块定义、引用和天正实体的几何及采集缺口。"""

import math
from types import SimpleNamespace

import pytest

from cad_mcp_odd.config import CadConfig
from cad_mcp_odd.controller import CadController
from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.extensions.fire.layout import fire_pipeline
from cad_mcp_odd.extensions.geometry import Box
from cad_mcp_odd.extensions.tianzheng.analysis import analyze
from cad_mcp_odd.extensions.tianzheng.extraction import WallBox
from cad_mcp_odd.extensions.tianzheng.harvest import Transform, cluster_plans, harvest
from cad_mcp_odd.extensions.tianzheng.tools import rooms_pipeline


class Container:
    def __init__(self, *items, origin=(0, 0, 0)):
        self.Origin, self.items = origin, items
        self.Count = len(items)
        self.visits = 0

    def Item(self, i):
        self.visits += 1
        item = self.items[i]
        if isinstance(item, Exception):
            raise item
        return item


def entity(name, lo, hi, **attrs):
    return SimpleNamespace(ObjectName=name, GetBoundingBox=lambda: (lo, hi), **attrs)


def block(name, x, y=0, sx=1, sy=1):
    return SimpleNamespace(
        ObjectName="AcDbBlockReference",
        InsertionPoint=(x, y, 0),
        XScaleFactor=sx,
        YScaleFactor=sy,
        Rotation=0,
        Name=name,
        Normal=(0, 0, 1),
    )


def controller(model, blocks=None):
    ctrl = CadController(CadConfig(retry_base_delay=0))
    ctrl.app = object()
    ctrl.doc = SimpleNamespace(ModelSpace=model, Blocks=SimpleNamespace(Item=(blocks or {}).__getitem__))
    return ctrl


def square(*extra):
    return Container(
        entity("TDbWall", (0, 0), (6000, 200), TotalWidth=200),
        entity("TDbWall", (0, 5800), (6000, 6000), TotalWidth=200),
        entity("TDbWall", (0, 0), (200, 6000), TotalWidth=200),
        entity("TDbWall", (5800, 0), (6000, 6000), TotalWidth=200),
        entity("AcDbText", (900, 1800), (1100, 2200), TextString="办公室"),
        *extra,
    )


@pytest.mark.parametrize(
    "parent,child",
    [
        (Transform(sx=-1), Transform(rot=math.pi / 2)),
        (Transform(dx=700, dy=-200, sx=2, sy=3, rot=0.73), Transform(dx=-30, rot=-0.73)),
        (Transform(sx=1.2, sy=-0.75, rot=1.7), Transform(sx=-4, sy=-2, rot=-0.7)),
    ],
)
def test_nested_mirrors_and_nonuniform_scale(parent, child):
    combined = parent.compose(child)
    for xy in [(100, 0), (0, 5), (-15, 280)]:
        assert combined.apply_point(*xy) == pytest.approx(parent.apply_point(*child.apply_point(*xy)))
    assert combined.scale_magnitude == pytest.approx(parent.scale_magnitude * child.scale_magnitude)


def test_opposite_rotations_with_anisotropic_scale_may_leave_shear():
    tf = Transform(sx=2, sy=3, rot=0.73).compose(Transform(rot=-0.73))
    assert not tf.axis_preserving


def test_repeated_definition_scanned_once_including_text_and_nonzero_origin():
    definition = Container(
        entity("TDbWall", (100, 20), (900, 220), TotalWidth=200),
        entity("TDbSpace", (0, 0), (0, 0), UseArea=5, Name="消防室"),
        entity("AcDbText", (140, 50), (160, 70), TextString="电气间"),
        origin=(100, 20, 0),
    )
    ctrl = controller(Container(block("W", 1000, sx=-2, sy=3), block("W", 6000)), {"W": definition})
    result = harvest(ctrl)
    assert definition.visits == 3
    assert result.walls[0].box == Box(-600, 0, 1000, 600)
    assert result.walls[0].total_width == 600
    assert result.seeds[0].declared_area == pytest.approx(30)
    assert result.texts == [("电气间", (900, 120)), ("电气间", (6050, 40))]


def test_separate_vertically_stacked_floor_plans():
    walls = [WallBox(Box(0, y, 3000, y + 200)) for y in (0, 50000, 2000, 52000)]
    assert len(cluster_plans(walls)) == 2


def test_bad_index_cannot_be_hidden_or_drawn_as_a_full_plan():
    ctrl = controller(square(RuntimeError("unreadable")))
    suggestion = fire_pipeline(ctrl, ["smoke"], provider=analyze)
    assert not suggestion["harvest"]["scan_complete"]
    assert not suggestion["coverage_2d"]
    ctrl.start_undo_mark = lambda: pytest.fail("must not draw")
    with pytest.raises(CadError) as err:
        rooms_pipeline(ctrl, draw=True)
    assert err.value.code == ErrorCode.COM_ERROR
    assert err.value.details["submitted"] is False


def test_pipeline_preserves_interior_rings_and_batches_once():
    model = square(entity("TDbWall", (2400, 2400), (3600, 3600), TotalWidth=1200))
    ctrl = controller(model)
    calls = []
    ctrl.start_undo_mark = lambda: calls.append("start")
    ctrl.end_undo_mark = lambda: calls.append("end")
    ctrl.draw_polyline = lambda *a, **k: calls.append("polyline") or "A"
    ctrl.draw_text = lambda *a, **k: calls.append("text") or "T"
    ctrl.ensure_layer = lambda *a, **k: calls.append("layer")
    result = rooms_pipeline(ctrl, draw=True, wall_dilate=0)
    assert calls == ["start", "polyline", "polyline", "text", "end"]
    assert result["rooms"][0]["name"] == "办公室"
    assert result["drawn"] == 1


def test_fire_draw_stops_on_first_uncertain_error_and_does_not_regenerate():
    model = square()
    ctrl = controller(model)
    calls = []
    ctrl.start_undo_mark = lambda: calls.append("start")
    ctrl.end_undo_mark = lambda: calls.append("end")
    ctrl.ensure_layer = lambda *a, **k: None

    def fail(*a, **k):
        calls.append("circle")
        raise CadError(ErrorCode.COM_ERROR, "unknown", details={"outcome_unknown": True})

    ctrl.draw_circle = fail
    with pytest.raises(CadError) as err:
        fire_pipeline(ctrl, ["smoke", "heat"], provider=analyze, draw=True)
    assert err.value.details["outcome_unknown"]
    assert model.visits == model.Count
    assert calls == ["start", "circle", "end"]
