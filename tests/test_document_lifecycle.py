"""Destructive lifecycle contracts against a fake host, never a live drawing."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from cad_mcp_odd.config import AppConfig
from cad_mcp_odd.errors import CadError
from cad_mcp_odd.service import CadService


class Docs:
    def __init__(self):
        self.items = []
        self.open_calls = []

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        return self.items[index]

    def Open(self, path, read_only):
        self.open_calls.append((path, read_only))
        doc = Doc(path, self)
        doc.ReadOnly = read_only
        self.items.append(doc)
        self.app.ActiveDocument = doc
        return doc


class Doc:
    def __init__(self, path, docs):
        self.Name = "fixture.dwg"
        self.FullName = str(path)
        self.ReadOnly = False
        self.docs = docs
        self.identity = object()
        self.closed = False
        self.calls = []
        self.active = 0
        self.close_effect = "close"

    def GetVariable(self, name):
        return self.active if name == "CMDACTIVE" else ""

    def Close(self, save):
        self.calls.append(save)
        if self.close_effect == "throw":
            raise RuntimeError("COM failed")
        if self.close_effect == "noop":
            return
        self.docs.items.remove(self)
        self.closed = True
        self.docs.app.ActiveDocument = self.docs.items[0] if self.docs.items else None


@pytest.fixture
def host(monkeypatch, tmp_path):
    path = tmp_path / "fixture.dwg"
    path.write_bytes(b"fake drawing")
    service = CadService(AppConfig(output={"directory": tmp_path}))
    docs = Docs()
    app = SimpleNamespace(Documents=docs, ActiveDocument=None)
    docs.app = app
    doc = Doc(path, docs)
    docs.items.append(doc)
    app.ActiveDocument = doc
    service.controller.app = app
    monkeypatch.setattr(service.controller, "_com_identity", lambda d: d.identity if d is not None else None)
    monkeypatch.setattr("cad_mcp_odd.service.capture_mod.window_target", lambda ctrl: (10, 100))
    service.controller._bind_document(doc)
    service._binding = service._read_target()

    async def call(fn, **kwargs):
        return fn()

    monkeypatch.setattr(service.worker, "call", call)
    return service, doc, docs, deepcopy(service._binding)


@pytest.mark.parametrize("policy,save", [("save", True), ("discard", False)])
async def test_close_verifies_absence_and_reopen_uses_same_file(host, policy, save):
    service, doc, docs, binding = host
    result = await service.close_document(expected_binding=binding, save_policy=policy, request_id="close-1")
    assert result["completion"]["closed_verified"] is True
    assert doc.calls == [save]
    assert service.controller.doc is None
    assert service._binding == binding
    reopened = await service.reopen_document(
        expected_binding=binding, close_request_id="close-1", request_id="open-1"
    )
    assert reopened["completion"]["reopened_verified"] is True
    assert service._binding["document_id"] > binding["document_id"]
    assert docs.open_calls == [(doc.FullName, True)]


async def test_close_does_not_adopt_other_automatically_activated_drawing(host):
    service, doc, docs, binding = host
    other = Doc("E:/other.dwg", docs)
    docs.items.append(other)
    await service.close_document(expected_binding=binding, save_policy="discard", request_id="close-1")
    assert docs.app.ActiveDocument is other
    assert service.controller.doc is None
    with pytest.raises(CadError):
        await service.get_entity("312")
    assert other.calls == []


@pytest.mark.parametrize("field,value", [("document_id", 99), ("process_id", 99), ("session_id", "foreign")])
async def test_wrong_binding_never_closes(host, field, value):
    service, doc, docs, binding = host
    binding[field] = value
    result = await service.close_document(expected_binding=binding, save_policy="discard", request_id="wrong")
    assert result["ok"] is False
    assert doc.calls == []


async def test_active_command_is_not_closed(host):
    service, doc, docs, binding = host
    doc.active = 1
    result = await service.close_document(expected_binding=binding, save_policy="discard", request_id="busy")
    assert result["ok"] is False
    assert doc.calls == []


@pytest.mark.parametrize("effect", ["noop", "throw"])
async def test_unverified_close_remains_unknown_and_never_replays(host, effect):
    service, doc, docs, binding = host
    doc.close_effect = effect
    result = await service.close_document(
        expected_binding=binding, save_policy="discard", request_id="unknown"
    )
    assert result["status"] == "outcome_unknown"
    again = await service.close_document(
        expected_binding=binding, save_policy="discard", request_id="unknown"
    )
    assert again["deduplicated"] is True
    assert len(doc.calls) == 1
    with pytest.raises(CadError):
        await service.get_entity("312")


async def test_unsaved_save_policy_rejected_before_close(host):
    service, doc, docs, binding = host
    doc.FullName = "Drawing1.dwg"
    binding = service._read_target()
    result = await service.close_document(expected_binding=binding, save_policy="save", request_id="unnamed")
    assert result["ok"] is False
    assert doc.calls == []


async def test_close_receipt_does_not_call_worker(host, monkeypatch):
    service, doc, docs, binding = host
    await service.close_document(expected_binding=binding, save_policy="discard", request_id="receipt")

    async def blocked(*args, **kwargs):
        raise AssertionError("must not access COM")

    monkeypatch.setattr(service.worker, "call", blocked)
    result = await service.document_operation_status("receipt")
    assert result["completion"]["closed_verified"] is True


async def test_active_document_switch_blocks_close_even_with_old_cached_binding(host):
    service, doc, docs, binding = host
    other = Doc("E:/other.dwg", docs)
    docs.items.append(other)
    docs.app.ActiveDocument = other
    result = await service.close_document(
        expected_binding=binding, save_policy="discard", request_id="switch"
    )
    assert result["status"] == "rejected"
    assert doc.calls == other.calls == []


async def test_read_only_document_cannot_be_saved_by_close(host):
    service, doc, docs, binding = host
    doc.ReadOnly = True
    result = await service.close_document(expected_binding=binding, save_policy="save", request_id="readonly")
    assert result["status"] == "rejected"
    assert doc.calls == []


async def test_reopen_rejects_existing_same_path_and_does_not_adopt_it(host):
    service, doc, docs, binding = host
    await service.close_document(expected_binding=binding, save_policy="discard", request_id="close")
    same_path = Doc(doc.FullName, docs)
    docs.items.append(same_path)
    docs.app.ActiveDocument = same_path
    result = await service.reopen_document(
        expected_binding=binding, close_request_id="close", request_id="open"
    )
    assert result["status"] == "rejected"
    assert docs.open_calls == []
    assert service.controller.doc is None


async def test_reopen_preserves_document_lineage_for_snapshot_comparison(host):
    service, doc, docs, binding = host
    key = service.documents.document_key(binding)
    await service.close_document(expected_binding=binding, save_policy="save", request_id="close")
    await service.reopen_document(expected_binding=binding, close_request_id="close", request_id="open")
    assert service.documents.document_key(service._binding) == key


async def test_timeout_after_actual_close_keeps_verified_completion_and_never_retries(host, monkeypatch):
    from cad_mcp_odd.errors import ErrorCode

    service, doc, docs, binding = host

    async def timeout(fn, **kwargs):
        fn()
        raise CadError(ErrorCode.TIMEOUT, "caller expired", details={"outcome_unknown": True})

    monkeypatch.setattr(service.worker, "call", timeout)
    result = await service.close_document(expected_binding=binding, save_policy="discard", request_id="late")
    assert result["status"] == "outcome_unknown"
    assert result["completion"]["closed_verified"] is True
    again = await service.close_document(expected_binding=binding, save_policy="discard", request_id="late")
    assert again["deduplicated"] is True
    assert doc.calls == [False]


async def test_different_policy_cannot_reuse_close_request_id(host):
    service, doc, docs, binding = host
    await service.close_document(expected_binding=binding, save_policy="discard", request_id="id")
    with pytest.raises(CadError):
        await service.close_document(expected_binding=binding, save_policy="save", request_id="id")
    assert doc.calls == [False]


async def test_protocol_requires_explicit_policy_and_binding_before_any_close(host):
    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service, doc, docs, binding = host
    spec = build_registry()["close_document"]
    for args in (
        {"request_id": "a", "expected_binding": binding},
        {"request_id": "b", "save_policy": "discard"},
        {"request_id": "c", "expected_binding": binding, "save_policy": True},
    ):
        result = await _dispatch(spec, service, args)
        assert result.is_error
    assert doc.calls == []


async def test_renamed_path_requires_fresh_binding_before_close(host):
    service, doc, docs, binding = host
    doc.FullName = "E:/renamed.dwg"
    result = await service.close_document(
        expected_binding=binding, save_policy="discard", request_id="renamed"
    )
    assert result["status"] == "rejected"
    assert doc.calls == []


@pytest.mark.parametrize("change", ["path", "active", "readonly", "missing_name", "missing_path"])
async def test_close_rechecks_full_binding_and_idle_after_enumeration(host, change, monkeypatch):
    service, doc, docs, binding = host
    if change.startswith("missing"):
        binding.pop("path" if change == "missing_path" else "document")
    old = docs.Item

    def during_scan(index):
        if change == "path":
            doc.FullName += ".changed.dwg"
        if change == "active":
            doc.active = 1
        if change == "readonly":
            doc.ReadOnly = True
        return old(index)

    monkeypatch.setattr(docs, "Item", during_scan)
    result = await service.close_document(expected_binding=binding, save_policy="save", request_id=change)
    assert result["status"] == "rejected"
    assert doc.calls == []


async def test_reopen_cannot_report_read_only_if_host_ignored_it(host, monkeypatch):
    service, doc, docs, binding = host
    await service.close_document(expected_binding=binding, save_policy="discard", request_id="close")
    open_doc = docs.Open
    monkeypatch.setattr(docs, "Open", lambda path, read_only: open_doc(path, False))
    result = await service.reopen_document(
        expected_binding=binding, close_request_id="close", request_id="open"
    )
    assert result["ok"] is False and result["completion"] is None
    assert service.documents.blocked and service._binding == binding


async def test_exact_lifecycle_replay_after_reopen_only_returns_original_receipts(host):
    import json

    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service, doc, docs, binding = host
    registry = build_registry()
    operations = [
        ("close_document", {"expected_binding": binding, "save_policy": "discard", "request_id": "c"}),
        ("reopen_document", {"expected_binding": binding, "close_request_id": "c", "request_id": "r"}),
    ]
    for replay in (False, True):
        for name, args in operations:
            result = await _dispatch(registry[name], service, args)
            assert not result.is_error, result.content
            assert json.loads(result.content[0].text)["deduplicated"] is replay
    assert len(docs.open_calls) == len(doc.calls) == 1
    result = await _dispatch(registry["close_document"], service, {**operations[0][1], "save_policy": "save"})
    assert result.is_error
    assert not docs.app.ActiveDocument.calls
