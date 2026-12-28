"""Session/document gates at the service queue seam; no live CAD."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from cad_mcp_odd.config import AppConfig
from cad_mcp_odd.errors import CadError
from cad_mcp_odd.service import CadService


@pytest.fixture
def bound(monkeypatch):
    service = CadService(AppConfig())
    target = dict(
        session_id="session-a", process_id=100, hwnd=10, document_id=1, document="A.dwg", path="E:/A.dwg"
    )
    service._binding = deepcopy(target)
    monkeypatch.setattr(service, "_read_target", lambda: deepcopy(target), raising=False)
    monkeypatch.setattr(service.controller, "is_running", lambda: True)
    monkeypatch.setattr(service.controller, "sync_active_document", lambda: False)

    async def call(fn, **kwargs):
        return fn()

    monkeypatch.setattr(service.worker, "call", call)
    return service, target


@pytest.mark.parametrize("field,value", [("document_id", 2), ("process_id", 200), ("hwnd", 20)])
async def test_target_switch_blocks_reads_and_writes(bound, field, value):
    service, target = bound
    target[field] = value
    touched = []
    for write in (False, True):
        with pytest.raises(CadError) as exc:
            await service._call(lambda: touched.append(True), label="probe", side_effects=write)
        assert exc.value.details["reason"] == "binding_changed"
    assert touched == []


async def test_rechecks_target_inside_worker_not_only_before_queue(bound, monkeypatch):
    service, target = bound
    touched = []

    async def queued(fn, **kwargs):
        target["document_id"] = 2
        return fn()

    monkeypatch.setattr(service.worker, "call", queued)
    with pytest.raises(CadError):
        await service._call(lambda: touched.append(True), label="write", side_effects=True)
    assert touched == []


async def test_disconnect_never_reattaches_implicitly(bound, monkeypatch):
    service, _ = bound
    monkeypatch.setattr(service.controller, "is_running", lambda: False)
    connect = AsyncMock()
    monkeypatch.setattr(service, "connect", connect)
    with pytest.raises(CadError):
        await service.ensure_connected()
    connect.assert_not_awaited()


async def test_explicit_rebind_requires_observed_target(bound):
    service, target = bound
    target["document_id"] = 2
    with pytest.raises(CadError):
        await service.bind_session(session_id="session-a", process_id=100, document_id=1)
    result = await service.bind_session(session_id="session-a", process_id=100, document_id=2)
    assert result["binding"]["document_id"] == 2
    assert (await service._call(lambda: {}, label="read"))["binding"]["document_id"] == 2


async def test_ordinary_operation_cannot_silently_repin(bound):
    service, target = bound

    def change():
        target["document_id"] = 2
        return {}

    with pytest.raises(CadError) as exc:
        await service._call(change, label="write", side_effects=True)
    assert exc.value.details["outcome_unknown"] is True
    assert service._binding["document_id"] == 1


async def test_explicit_document_transition_can_repin_same_process(bound):
    service, target = bound

    def change():
        service.controller._document_epoch = target["document_id"] = 2
        return {}

    result = await service._call(change, label="new", side_effects=True, document_transition=True)
    assert result["binding"]["document_id"] == 2
    assert service._binding["document_id"] == 2


async def test_public_entity_read_uses_gate(bound, monkeypatch):
    service, target = bound
    read = []
    monkeypatch.setattr(service.controller, "entity_info", lambda handle: read.append(handle) or {})
    assert (await service.get_entity("312"))["binding"]["process_id"] == 100
    target["document_id"] = 2
    with pytest.raises(CadError):
        await service.get_entity("312")
    assert read == ["312"]


async def test_pin_survives_await_between_ensure_and_read(bound, monkeypatch):
    service, target = bound
    touched = []
    monkeypatch.setattr(service.controller, "entity_info", lambda handle: touched.append(handle) or {})

    async def ensure():
        # Simulate a concurrent explicit new_drawing/bind while this request awaits.
        target["document_id"] = 2
        service._binding = deepcopy(target)

    monkeypatch.setattr(service, "ensure_connected", ensure)
    with pytest.raises(CadError):
        await service.get_entity("312")
    assert touched == []
    assert service._request_binding.get() is None


async def test_expired_queued_write_never_runs(bound, monkeypatch):
    service, _ = bound
    touched = []
    now = [10.0]
    monkeypatch.setattr("cad_mcp_odd.session.time.monotonic", lambda: now[0])

    async def queued(fn, **kwargs):
        now[0] = 12.0
        return fn()

    monkeypatch.setattr(service.worker, "call", queued)
    with pytest.raises(CadError) as exc:
        await service._call(lambda: touched.append(True), label="write", timeout=1, side_effects=True)
    assert exc.value.details["submitted"] is False
    assert touched == []


async def test_guard_that_returns_after_deadline_does_not_write(bound, monkeypatch):
    service, target = bound
    now = [10.0]
    monkeypatch.setattr("cad_mcp_odd.session.time.monotonic", lambda: now[0])

    def read():
        now[0] = 12.0
        return target

    monkeypatch.setattr(service, "_read_target", read)
    touched = []
    with pytest.raises(CadError):
        await service._call(lambda: touched.append(True), label="write", timeout=1, side_effects=True)
    assert touched == []


async def test_explicit_transition_cannot_change_process(bound):
    service, target = bound

    def change():
        target["process_id"] = 200
        return {}

    with pytest.raises(CadError):
        await service._call(change, label="new", side_effects=True, document_transition=True)
    assert service._binding["process_id"] == 100


async def test_mcp_dispatch_rejects_foreign_session_before_handler(bound):
    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service, target = bound
    expected = {**target, "session_id": "another-mcp-process"}
    result = await _dispatch(
        build_registry()["get_entity"], service, {"handle": "312", "expected_binding": expected}
    )
    assert result.is_error
    assert "binding_changed" in result.content[0].text
    assert service._request_binding.get() is None


async def test_mcp_dispatch_matching_binding_and_context_cleanup(bound, monkeypatch):
    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service, target = bound
    monkeypatch.setattr(service.controller, "entity_info", lambda handle: {"handle": handle})
    result = await _dispatch(
        build_registry()["get_entity"], service, {"handle": "312", "expected_binding": target}
    )
    assert not result.is_error
    assert '"handle": "312"' in result.content[0].text
    assert service._request_binding.get() is None


async def test_missing_current_identity_cannot_reuse_cached_identity(monkeypatch):
    from types import SimpleNamespace

    service = CadService(AppConfig())
    service.controller.app = SimpleNamespace(ActiveDocument=object())
    service.controller.doc = object()
    service.controller._doc_identity = 42
    monkeypatch.setattr(service.controller, "_com_identity", lambda doc: None)
    with pytest.raises(CadError):
        service._read_target()


async def test_first_auto_connection_pin_is_retained_across_await(bound, monkeypatch):
    service, target = bound
    service._binding = None
    monkeypatch.setattr(service.controller, "bind_thread", lambda: None)
    monkeypatch.setattr(service.controller, "connect", lambda **kwargs: {"connected": True})
    touched = []
    monkeypatch.setattr(service.controller, "entity_info", lambda handle: touched.append(handle) or {})

    async def ensure():
        await service.connect(launch_if_absent=False)
        target["document_id"] = 2
        service._binding = deepcopy(target)

    monkeypatch.setattr(service, "ensure_connected", ensure)
    with pytest.raises(CadError):
        await service.get_entity("312")
    assert touched == []


async def test_transition_does_not_adopt_an_unrelated_active_document(bound):
    service, target = bound

    def change():
        service.controller._document_epoch = 2  # B was requested
        target["document_id"] = 3  # C became active
        return {"document": "B.dwg"}

    with pytest.raises(CadError) as exc:
        await service._call(change, label="activate", side_effects=True, document_transition=True)
    assert exc.value.details["outcome_unknown"] is True
    assert service._binding["document_id"] == 1


async def test_external_save_as_rejects_stale_path_for_an_ordinary_write(bound):
    service, target = bound
    target["path"] = "E:/new-folder/A.dwg"
    with pytest.raises(CadError) as err:
        await service._call(lambda: pytest.fail("must not execute"), label="write", side_effects=True)
    assert err.value.details["reason"] == "binding_changed"


async def test_confirmed_save_as_refreshes_cached_path_but_cannot_adopt_another_document(
    bound, monkeypatch, tmp_path
):
    service, target = bound
    path = tmp_path / "new.dwg"

    def save(path, **kwargs):
        target.update(path=path, document="new.dwg")
        return path

    monkeypatch.setattr(service.controller, "save_as", save)
    result = await service.save_drawing(str(path))
    assert service._binding == result["binding"] == target

    def switched(path, **kwargs):
        target["document_id"] += 1
        return path

    monkeypatch.setattr(service.controller, "save_as", switched)
    with pytest.raises(CadError) as err:
        await service.save_drawing(str(path))
    assert err.value.details["outcome_unknown"] is True
    assert service._binding["document_id"] == 1


async def test_single_read_uses_one_sta_job_and_exactly_two_binding_reads(bound, monkeypatch):
    service, target = bound
    probes = []
    calls = []

    async def worker(fn, **kw):
        calls.append(kw["label"])
        return fn()

    monkeypatch.setattr(service.worker, "call", worker)
    monkeypatch.setattr(service, "_read_target", lambda: probes.append(True) or deepcopy(target))
    monkeypatch.setattr(service.controller, "entity_info", lambda handle: {"handle": handle})
    await service.get_entity("A")
    assert len(calls) == 1
    assert len(probes) == 2


async def test_lost_window_is_a_structured_connection_error(monkeypatch):
    from types import SimpleNamespace

    service = CadService(AppConfig())
    service.controller.doc = SimpleNamespace(Name="D", FullName="")
    service.controller.app = object()
    monkeypatch.setattr(service.controller, "sync_active_document", lambda: False)

    def missing(ctrl):
        raise RuntimeError("No window")

    monkeypatch.setattr("cad_mcp_odd.capture.window_target", missing)
    with pytest.raises(CadError) as err:
        service._read_target()
    assert err.value.code.value == "COM_DISCONNECTED"


async def test_slow_analysis_cannot_start_drawing_after_deadline(bound, monkeypatch):
    service, _ = bound
    clock = [1.0]
    monkeypatch.setattr("cad_mcp_odd.session.time.monotonic", lambda: clock[0])
    touched = []

    def analyze():
        clock[0] = 3.0
        return service.controller._write(lambda: touched.append(True), label="draw")

    with pytest.raises(CadError) as exc:
        await service._call(analyze, label="slow", timeout=1, side_effects=True)
    assert exc.value.details == {"submitted": False, "outcome_unknown": False}
    assert not touched


async def test_timeout_during_a_batch_skips_later_writes_and_permits_only_cleanup(bound, monkeypatch):
    service, _ = bound
    clock = [1.0]
    monkeypatch.setattr("cad_mcp_odd.session.time.monotonic", lambda: clock[0])
    writes = []

    def batch():
        service.controller._write(lambda: writes.append("first"), label="first")
        clock[0] = 3.0
        try:
            service.controller._write(lambda: writes.append("second"), label="second")
        finally:
            service.controller._write(lambda: writes.append("close"), label="close", cleanup=True)

    with pytest.raises(CadError) as exc:
        await service._call(batch, label="batch", timeout=1, side_effects=True)
    assert writes == ["first", "close"]
    assert exc.value.details["outcome_unknown"] and not exc.value.retryable


async def test_read_job_cannot_submit_a_write_even_if_a_handler_is_misclassified(bound):
    service, _ = bound
    touches = []

    def work():
        service.controller._write(lambda: touches.append(True), label="unexpected")

    with pytest.raises(CadError):
        await service._call(work, label="preview", side_effects=False)
    assert not touches


async def test_post_write_verification_busy_does_not_make_the_operation_retryable(bound):
    from cad_mcp_odd.errors import ErrorCode

    service, _ = bound

    def work():
        service.controller._write(lambda: True, label="write")
        raise CadError(ErrorCode.COM_BUSY, "cannot read back", retryable=True)

    with pytest.raises(CadError) as err:
        await service._call(work, label="write", side_effects=True)
    assert err.value.details["outcome_unknown"] and not err.value.retryable


async def test_cleanup_exemption_cannot_be_used_for_a_first_write_in_a_read_job(bound):
    service, _ = bound
    touched = []
    with pytest.raises(CadError):
        await service._call(
            lambda: service.controller._write(
                lambda: touched.append(True), label="mislabelled", cleanup=True
            ),
            label="read",
        )
    assert touched == []
