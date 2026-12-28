from copy import deepcopy
from types import SimpleNamespace

import pytest

from cad_mcp_odd.errors import CadError
from cad_mcp_odd.snapshots import compare_snapshots, snapshot_document


class Collection:
    def __init__(self, items):
        self.items = items

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        return self.items[index]


def entity(handle="312", kind="AcDbPolyline"):
    return SimpleNamespace(
        Handle=handle,
        ObjectName=kind,
        Layer="0",
        Color=256,
        Linetype="ByLayer",
        LinetypeScale=1.0,
        Lineweight=-1,
        Visible=True,
        TrueColor=SimpleNamespace(ColorMethod=192, Red=255, Green=255, Blue=255),
        Coordinates=(0.0, 0.0, 10.0, 0.0, 10.0, 5.0),
        Closed=False,
        Elevation=0.0,
        Normal=(0.0, 0.0, 1.0),
        Thickness=0.0,
        ConstantWidth=0.0,
        GetWidth=lambda i: (0.0, 0.0),
        GetBulge=lambda i: 0.0,
        Center=(40.0, 0.0, 0.0),
        Radius=2.0,
        StartPoint=(0.0, 0.0, 0.0),
        EndPoint=(5.0, 0.0, 0.0),
        GetBoundingBox=lambda: ((0.0, 0.0, 0.0), (10.0, 5.0, 0.0)),
    )


def document(items=None):
    layer = SimpleNamespace(
        Name="0",
        Color=7,
        Linetype="Continuous",
        Lineweight=-3,
        TrueColor=SimpleNamespace(ColorMethod=195, Red=255, Green=255, Blue=255),
        LayerOn=True,
        Freeze=False,
        Lock=False,
        Plottable=True,
    )
    return SimpleNamespace(ModelSpace=Collection(items or [entity()]), Layers=Collection([layer]))


def snap(doc):
    result = snapshot_document(doc, sentinels={"P1": "312"})
    result["document_key"] = "same-document"
    return result


def test_snapshot_identical_complete_scope_is_comparable():
    before = snap(document())
    assert before["capture_complete"] is True
    assert before["counts"]["model_space"] == 1
    assert before["entities"]["312"]["constant_width"] == 0.0
    result = compare_snapshots(before, deepcopy(before))
    assert result["no_changes_in_captured_scope"] is True
    assert "block_definitions" in result["excluded_scopes"]


def test_width_change_and_added_sentinel_are_reported():
    doc = document()
    before = snap(doc)
    doc.ModelSpace.items[0].ConstantWidth = 2.5
    # A real ConstantWidth setter updates every segment; keep the fake host consistent.
    doc.ModelSpace.items[0].GetWidth = lambda i: (2.5, 2.5)
    doc.ModelSpace.items.append(entity("314", "AcDbCircle"))
    result = compare_snapshots(before, snap(doc))
    assert result["no_changes_in_captured_scope"] is False
    assert any("constant_width" in x["path"] for x in result["changes"])
    assert any("314" in x["path"] for x in result["changes"])


def test_extents_error_is_recorded_and_equal_failures_are_not_no_damage():
    doc = document()

    def fail():
        raise RuntimeError("eNullExtents")

    doc.ModelSpace.items[0].GetBoundingBox = fail
    before = snap(doc)
    assert before["capture_complete"] is False
    assert any("eNullExtents" in x["error"] for x in before["gaps"])
    assert before["entities"]["312"]["object_name"] == "AcDbPolyline"
    result = compare_snapshots(before, deepcopy(before))
    assert result["no_changes_in_captured_scope"] is None
    assert result["status"] == "incomplete"


def test_missing_field_and_missing_sentinel_are_explicit():
    doc = document([entity("313")])
    del doc.ModelSpace.items[0].Linetype
    result = snap(doc)
    assert result["capture_complete"] is False
    assert any(x["path"].endswith("linetype") for x in result["gaps"])
    assert any("sentinels.P1" == x["path"] for x in result["gaps"])


def test_different_documents_or_scopes_cannot_be_compared():
    before = snap(document())
    after = deepcopy(before)
    after["document_key"] = "other"
    with pytest.raises(CadError):
        compare_snapshots(before, after)
    after = deepcopy(before)
    after["scope"]["include_bounds"] = False
    with pytest.raises(CadError):
        compare_snapshots(before, after)


def test_truncated_snapshot_cannot_claim_no_changes():
    result = snapshot_document(document([entity("312"), entity("313")]), max_entities=1)
    assert result["capture_complete"] is False
    assert result["counts"]["model_space"] == 2
    assert len(result["entities"]) == 1


def test_vertex_limit_marks_incomplete_and_preserves_known_counts():
    result = snapshot_document(document(), max_vertices=1)
    assert result["entities"]["312"]["vertex_count"] == 3
    assert len(result["entities"]["312"]["vertex_details"]) == 1
    assert result["capture_complete"] is False


def test_unknown_template_object_retains_type_handle_and_geometry_gap():
    result = snap(document([entity(kind="TCH_UNKNOWN")]))
    assert result["entities"]["312"]["object_name"] == "TCH_UNKNOWN"
    assert result["capture_complete"] is False
    assert any("unsupported geometry" in g["error"] for g in result["gaps"])


def test_layer_rgb_and_lock_changes_are_detected():
    doc = document()
    before = snap(doc)
    doc.Layers.items[0].Lock = True
    doc.Layers.items[0].TrueColor.Red = 5
    result = compare_snapshots(before, snap(doc))
    assert any("locked" in g["path"] for g in result["changes"])
    assert any("true_color" in g["path"] for g in result["changes"])


def test_store_rejects_tampered_artifacts_and_unknown_paths(tmp_path):
    from pathlib import Path

    from cad_mcp_odd.snapshots import SnapshotStore

    store = SnapshotStore(tmp_path, "session")
    before = store.save(snap(document()))
    after = store.save(snap(document()))
    assert store.compare(before["snapshot_id"], after["snapshot_id"])["no_changes_in_captured_scope"] is True
    Path(after["path"]).write_text("{}", encoding="utf-8")
    with pytest.raises(CadError):
        store.compare(before["snapshot_id"], after["snapshot_id"])
    with pytest.raises(CadError):
        store.load("../../anything.json")


def test_diff_output_is_bounded_without_hiding_changed_verdict():
    before = snap(document())
    after = deepcopy(before)
    after["entities"]["312"]["coordinates"] = list(range(5000))
    result = compare_snapshots(before, after, max_changes=1)
    assert result["no_changes_in_captured_scope"] is False
    assert result["values_truncated"] is True
    assert result["changes"][0]["after"]["value_truncated"] is True


def test_malformed_numeric_property_is_not_complete_evidence():
    doc = document()
    doc.ModelSpace.items[0].ConstantWidth = "bad"
    doc.ModelSpace.items[0].GetBoundingBox = lambda: ((), ())
    result = snap(doc)
    assert result["capture_complete"] is False
    assert result["entities"]["312"]["constant_width"] is None
    assert result["entities"]["312"]["bounds"]["status"] == "unavailable"


@pytest.mark.parametrize(
    ("prop", "value"),
    [
        ("Handle", None),
        ("Handle", ""),
        ("Layer", ""),
        ("StartPoint", (1, 2)),
        ("EndPoint", ()),
        ("Normal", (0, 0, 0)),
        ("Visible", "False"),
        ("Color", True),
    ],
)
def test_invalid_evidence_is_never_equal(prop, value):
    obj = entity(kind="AcDbLine")
    setattr(obj, prop, value)
    before = snapshot_document(document([obj]))
    before["document_key"] = "one"
    result = compare_snapshots(before, before)
    assert before["gap_count"] > 0
    assert result["status"] == "incomplete"
    assert result["no_changes_in_captured_scope"] is None


def test_missing_snapshot_file_is_a_local_io_failure(tmp_path):
    from cad_mcp_odd.errors import ErrorCode
    from cad_mcp_odd.snapshots import SnapshotStore

    store = SnapshotStore(tmp_path, "local")
    result = store.save(snap(document()))
    store.artifacts[result["snapshot_id"]][0].unlink()
    with pytest.raises(CadError) as err:
        store.load(result["snapshot_id"])
    assert err.value.code is ErrorCode.IO_ERROR
