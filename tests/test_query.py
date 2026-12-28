"""ModelSpace 页码、证据缺口及变化检测，全部使用本地替身。"""

from types import SimpleNamespace

import pytest

from cad_mcp_odd.config import CadConfig
from cad_mcp_odd.controller import CadController
from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.inputs import QueryInput


def controller(*names, drift=0):
    ctrl = CadController(CadConfig(retry_base_delay=0))
    calls = []

    class ModelSpace:
        @property
        def Count(self):
            return len(names) + (drift if calls else 0)

        def Item(self, index):
            calls.append(index)
            if names[index] is None:
                raise RuntimeError("unreadable")
            if names[index] == "busy":
                raise CadError(ErrorCode.COM_BUSY, "busy")
            return SimpleNamespace(ObjectName=names[index], Layer="MEP", Handle=f"{index + 1:X}")

    ctrl.app = object()
    ctrl.doc = SimpleNamespace(ModelSpace=ModelSpace())
    return ctrl, calls


def test_empty_filtered_window_can_resume_and_legacy_offset_keeps_its_count():
    ctrl, calls = controller("AcDbLine", "AcDbArc", "AcDbBlockReference", "AcDbBlockReference")
    opts = QueryInput(layer="mep", types=["block"], max_scan=2, cursor=0, limit=1)
    first = ctrl.query_entities(**opts.model_dump())
    assert first["entities"] == [] and first["next_cursor"] == 2
    assert first["scan_truncated"] and not first["scan_complete"]
    page = ctrl.query_entities(**{**opts.model_dump(), "cursor": first["next_cursor"]})
    assert page["entities"][0]["handle"] == "3" and page["next_cursor"] == 3
    last = ctrl.query_entities(**{**opts.model_dump(), "cursor": page["next_cursor"]})
    assert last["entities"][0]["handle"] == "4" and last["scan_complete"]
    assert last["next_cursor"] is None and not last["has_more"]
    assert calls == [0, 1, 2, 3]
    old = ctrl.query_entities(types=["AcDbBlockReference"], offset=1)
    assert old["matched"] == 2 and old["entities"][0]["handle"] == "4"


def test_failed_indices_consume_budget_and_are_counted_in_summary():
    ctrl, calls = controller(None, None, "AcDbCircle")
    result = ctrl.query_entities(max_scan=2)
    assert calls == [0, 1] and result["scanned"] == 2
    assert result["read_error_count"] == 2 and not result["scan_complete"]
    ctrl.list_layers = lambda: []
    summary = ctrl.drawing_summary()
    assert summary["by_type"] == {"circle": 1}
    assert not summary["scan_complete"] and summary["read_error_count"] == 2


def test_count_drift_and_missing_types_cannot_prove_absence():
    ctrl, _ = controller("AcDbLine", "", drift=1)
    result = ctrl.query_entities(types=["circle"])
    assert result["modelspace_changed"] and not result["scan_complete"]
    assert result["read_error_count"] == 1
    assert result["matched"] == 0


def test_busy_is_not_a_missing_entity():
    ctrl, _ = controller("busy")
    with pytest.raises(CadError) as exc:
        ctrl.query_entities()
    assert exc.value.code == ErrorCode.COM_BUSY


@pytest.mark.parametrize("opts", [{"cursor": -1}, {"cursor": 0, "offset": 1}, {"max_scan": 0}])
def test_reject_invalid_cursors(opts):
    with pytest.raises(ValueError):
        QueryInput(**opts)
