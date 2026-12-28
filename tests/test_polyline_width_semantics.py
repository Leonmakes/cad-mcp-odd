"""Offline reproduction of the reported P4 host response, through both public readers."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from cad_mcp_odd.describe import describe
from cad_mcp_odd.errors import CadError
from cad_mcp_odd.snapshots import compare_snapshots, snapshot_document


class HostInvalidInput(Exception):
    hresult = -2147352567
    excepinfo = (0, "AutoCAD.Application", "输入无效", "", 0, -2145386493)


class Polyline:
    def __init__(self, *, constant=None, widths=None, closed=False):
        self.Handle = "19E"
        self.ObjectName = "AcDbPolyline"
        self.Layer = "0"
        self.Color = 256
        self.Linetype = "ByLayer"
        self.LinetypeScale = 1.0
        self.Lineweight = -1
        self.Visible = True
        self.TrueColor = SimpleNamespace(ColorMethod=192, Red=255, Green=255, Blue=255)
        self.Coordinates = (0.0, 0.0, 10.0, 0.0, 20.0, 0.0)
        self.Closed = closed
        self.Elevation = self.Thickness = 0.0
        self.Normal = (0.0, 0.0, 1.0)
        self.constant = HostInvalidInput("输入无效") if constant is None else constant
        self.widths = widths or [(0.5, 1.0), (0.0, 0.0), (0.0, 0.0)]

    @property
    def ConstantWidth(self):
        if isinstance(self.constant, Exception):
            raise self.constant
        return self.constant

    def GetWidth(self, index):
        value = self.widths[index]
        if isinstance(value, Exception):
            raise value
        return value

    def GetBulge(self, index):
        return 0.0

    def GetBoundingBox(self):
        return ((0.0, 0.0, 0.0), (20.0, 1.0, 0.0))


class Collection:
    def __init__(self, items):
        self.items = items
        self.Count = len(items)

    def Item(self, index):
        return self.items[index]


def snap(polyline, **options):
    doc = SimpleNamespace(ModelSpace=Collection([polyline]), Layers=Collection([]))
    result = snapshot_document(doc, **options)
    result["document_key"] = "fixture"
    return result


@pytest.mark.parametrize("reader", ["describe", "snapshot"])
def test_non_uniform_width_is_known_not_a_missing_value(reader):
    e = Polyline()
    result = describe(e) if reader == "describe" else snap(e)["entities"]["19E"]
    assert result["width_status"] == "non_uniform"
    assert result["constant_width"] is None
    assert result["width_details_complete"] is True
    assert result["polyline_details_complete"] is True
    assert result["polyline_read_errors"][0]["expected"] is True
    assert result["polyline_read_errors"][0]["description"] == "输入无效"
    assert result["vertex_details"][0]["start_width"] == 0.5


def test_unchanged_p4_can_be_compared_and_width_change_cannot_hide():
    e = Polyline()
    before = snap(e)
    assert before["capture_complete"] is True
    assert compare_snapshots(before, snap(e))["status"] == "equal"
    e.widths[0] = (0.75, 1.0)
    assert compare_snapshots(before, snap(e))["status"] == "changed"
    e.constant = 2.5
    e.widths = [(2.5, 2.5)] * 3
    after = snap(e)
    assert after["capture_complete"] is True
    assert after["entities"]["19E"]["width_status"] == "uniform"
    assert compare_snapshots(before, after)["status"] == "changed"


@pytest.mark.parametrize(
    "case",
    [
        "generic_error",
        "message_only",
        "missing_segment",
        "nan",
        "negative",
        "uniform_but_error",
        "contradiction",
        "closed_unknown",
        "bad_coords",
    ],
)
def test_unknown_or_inconsistent_data_never_becomes_complete(case):
    e = Polyline()
    if case == "generic_error":
        e.constant = RuntimeError("CAD busy")
    elif case == "message_only":
        e.constant = RuntimeError("Invalid input")
    elif case == "missing_segment":
        e.widths[1] = RuntimeError("failed GetWidth")
    elif case == "nan":
        e.widths[0] = (float("nan"), 1.0)
    elif case == "negative":
        e.widths[0] = (-0.5, 1.0)
    elif case == "uniform_but_error":
        e.widths = [(0.0, 0.0)] * 3
    elif case == "contradiction":
        e.constant = 2.5
    elif case == "closed_unknown":
        e.Closed = None
    else:
        e.Coordinates = (0.0, 0.0, 10.0, 0.0, 20.0)
    info = describe(e)
    result = snap(e)
    assert info["width_status"] == "unknown"
    assert info["polyline_details_complete"] is False
    assert result["entities"]["19E"]["width_status"] == "unknown"
    assert result["capture_complete"] is False
    assert compare_snapshots(result, deepcopy(result))["status"] == "incomplete"


def test_open_last_vertex_is_not_an_effective_segment_but_its_values_are_retained():
    e = Polyline(constant=2.5, widths=[(2.5, 2.5), (2.5, 2.5), (7.0, 9.0)])
    for info in (describe(e), snap(e)["entities"]["19E"]):
        assert info["width_status"] == "uniform"
        assert info["vertex_details"][-1]["start_width"] == 7.0
    e.Closed = True
    assert describe(e)["width_status"] == "unknown"  # conflicting host/segment evidence


def test_closed_last_segment_and_tiny_width_difference_are_not_rounded_away():
    e = Polyline(closed=True, widths=[(0.0, 0.0), (0.0, 0.0), (0.0, 1e-8)])
    for info in (describe(e), snap(e)["entities"]["19E"]):
        assert info["width_status"] == "non_uniform"
        assert info["vertex_details"][-1]["end_width"] == 1e-8


def test_truncation_other_geometry_errors_and_old_schema_remain_fail_closed():
    e = Polyline()
    limited = snap(e, max_vertices=1)
    assert limited["entities"]["19E"]["width_status"] == "unknown"
    assert limited["capture_complete"] is False

    def fail(index):
        raise RuntimeError("bulge unavailable")

    e.GetBulge = fail
    assert describe(e)["width_status"] == "non_uniform"
    assert describe(e)["polyline_details_complete"] is False
    assert snap(e)["capture_complete"] is False
    current = snap(Polyline())
    assert current["schema_version"] == 2
    old = deepcopy(current)
    old["schema_version"] = 1
    with pytest.raises(CadError, match="相同版本"):
        compare_snapshots(old, current)


@pytest.mark.parametrize("description", ["Invalid input", "输入无效。"])
def test_structured_supported_host_messages_keep_raw_evidence(description):
    exc = HostInvalidInput(description)
    exc.excepinfo = (0, "AutoCAD.Application", description, "help.chm", 0, -2145386493)
    e = Polyline(constant=exc)
    for info in (describe(e), snap(e)["entities"]["19E"]):
        assert info["width_status"] == "non_uniform"
        assert info["polyline_read_errors"][0]["error"] == description
        assert info["polyline_read_errors"][0]["scode"] == -2145386493


def test_other_host_error_and_unknown_source_are_not_whitelisted():
    for source, description in [("AutoCAD.Application", "CAD busy"), ("Other.Application", "输入无效")]:
        exc = HostInvalidInput(description)
        exc.excepinfo = (0, source, description, "", 0, -2145386493)
        result = snap(Polyline(constant=exc))
        assert result["capture_complete"] is False
        assert result["entities"]["19E"]["width_status"] == "unknown"


def test_expected_width_error_does_not_hide_bounds_or_layer_failures():
    e = Polyline()

    def fail():
        raise RuntimeError("eNullExtents")

    e.GetBoundingBox = fail
    result = snap(e)
    assert result["entities"]["19E"]["width_status"] == "non_uniform"
    assert result["capture_complete"] is False
    assert any(g["path"].endswith("bounds") for g in result["gaps"])
    del e.Layer
    result = snap(e)
    assert any(g["path"].endswith("layer") for g in result["gaps"])


def test_legacy_2d_polyline_and_truncated_entity_query_use_same_rule():
    e = Polyline()
    e.ObjectName = "AcDb2dPolyline"
    e.Coordinates = (0.0, 0.0, 0.0, 10.0, 0.0, 0.0, 20.0, 0.0, 0.0)
    assert describe(e)["width_status"] == "non_uniform"
    assert snap(e)["entities"]["19E"]["width_status"] == "non_uniform"
    e.Coordinates = tuple(float(i) for i in range(300))
    e.widths = [(0.5, 1.0)] * 100
    info = describe(e)
    assert info["vertices_truncated"] is True
    assert info["width_status"] == "unknown"
    assert info["polyline_details_complete"] is False


def test_real_pywin32_exception_shape_without_accessing_cad():
    pywintypes = pytest.importorskip("pywintypes")
    error = pywintypes.com_error(-2147352567, "发生意外。", HostInvalidInput.excepinfo, None)
    result = snap(Polyline(constant=error))
    assert result["capture_complete"] is True
    info = result["entities"]["19E"]
    assert info["width_status"] == "non_uniform"
    assert info["polyline_read_errors"][0]["error"] == str(error)
