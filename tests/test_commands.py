"""Command automation contracts without a running CAD or COM objects."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cad_mcp_odd import commands
from cad_mcp_odd.commands import CommandSession, command_state, normalize_text, submit_text
from cad_mcp_odd.errors import CadError, ErrorCode


class FakeDocument:
    Name = "test.dwg"
    FullName = "E:/tests/test.dwg"

    def __init__(self, *, active=0, names="", read_error=None, send_error=None):
        self.variables = {"CMDACTIVE": active, "CMDNAMES": names}
        self.read_error = read_error
        self.send_error = send_error
        self.sent = []

    def GetVariable(self, name):
        if self.read_error:
            raise self.read_error
        return self.variables[name]

    def SendCommand(self, text):
        self.sent.append(text)
        if self.send_error:
            raise self.send_error


class FakeController:
    def __init__(self, doc=None, *, quiescent=True):
        self.doc = doc if doc is not None else FakeDocument()
        self.app = SimpleNamespace(GetAcadState=lambda: SimpleNamespace(IsQuiescent=quiescent))
        self._document_epoch = 1

    def _check_thread(self):
        pass

    def require_doc(self):
        return self.doc

    def sync_active_document(self):
        return False

    def is_running(self):
        return True


class FakeService:
    def __init__(self, controller=None):
        self.controller = controller or FakeController()
        self.calls = []
        self.connect = AsyncMock()

    async def _call(self, fn, **kwargs):
        self.calls.append(kwargs)
        return fn()


class VirtualClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay


@pytest.fixture
def clock(monkeypatch):
    clock = VirtualClock()
    monkeypatch.setattr(commands, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(
        commands,
        "asyncio",
        SimpleNamespace(sleep=clock.sleep, CancelledError=asyncio.CancelledError),
    )
    return clock


def _submit(ctrl, *, text="TEST\r", mode="command", **kwargs):
    args = dict(document_id=None, expected_document=None, deadline=commands.time.monotonic() + 10)
    args.update(kwargs)
    return submit_text(ctrl, text, mode=mode, **args)


@pytest.mark.parametrize(
    ("text", "append_enter", "expected"),
    [
        ("TEST\r\n1\n2", True, "TEST\r1\r2\r"),
        ("TEST\n", True, "TEST\r"),
        ("TEST\n\n", True, "TEST\r\r"),
        ("TEST", False, "TEST"),
    ],
)
def test_normalizes_enter_without_discarding_explicit_blank_responses(text, append_enter, expected):
    assert normalize_text(text, mode="command", append_enter=append_enter) == expected


@pytest.mark.parametrize("text", ["", " ", "\r\n", "TEST\x00", "TEST\x03", "TEST\x1b"])
def test_invalid_new_command_or_control_character_is_rejected(text):
    with pytest.raises(CadError) as exc:
        normalize_text(text, mode="command", append_enter=True)
    assert exc.value.code == ErrorCode.INVALID_ARGS


def test_empty_input_can_press_enter_but_cannot_send_nothing():
    assert normalize_text("", mode="input", append_enter=True) == "\r"
    with pytest.raises(CadError):
        normalize_text("", mode="input", append_enter=False)


def test_active_command_rejects_new_command_and_accepts_continuation():
    ctrl = FakeController(FakeDocument(active=1, names="LINE"))
    with pytest.raises(CadError) as exc:
        _submit(ctrl)
    assert exc.value.code == ErrorCode.COM_BUSY
    assert ctrl.doc.sent == []
    result = _submit(ctrl, mode="input", text="10,20\r")
    assert result["submitted"] is True
    assert ctrl.doc.sent == ["10,20\r"]


def test_input_at_idle_is_rejected_to_prevent_repeat_last_command():
    ctrl = FakeController()
    with pytest.raises(CadError) as exc:
        _submit(ctrl, mode="input", text="\r")
    assert exc.value.code == ErrorCode.INVALID_ARGS
    assert ctrl.doc.sent == []


@pytest.mark.parametrize("pin", [{"document_id": 2}, {"expected_document": "wrong.dwg"}])
def test_wrong_document_pin_prevents_send(pin):
    ctrl = FakeController()
    with pytest.raises(CadError):
        _submit(ctrl, **pin)
    assert ctrl.doc.sent == []


def test_matching_document_path_pin_is_case_insensitive():
    ctrl = FakeController()
    result = _submit(ctrl, document_id=1, expected_document="E:/TESTS/TEST.DWG")
    assert result["submitted"] is True


def test_expired_queued_request_never_sends(clock):
    ctrl = FakeController()
    with pytest.raises(CadError) as exc:
        _submit(ctrl, deadline=clock.now)
    assert exc.value.code == ErrorCode.TIMEOUT
    assert exc.value.details["submitted"] is False
    assert ctrl.doc.sent == []


def test_send_failure_is_not_automatically_retried():
    ctrl = FakeController(FakeDocument(send_error=CadError(ErrorCode.COM_BUSY, "busy")))
    with pytest.raises(CadError) as exc:
        _submit(ctrl)
    assert ctrl.doc.sent == ["TEST\r"]
    assert exc.value.retryable is False
    assert exc.value.details["outcome_unknown"] is True


def test_unreadable_required_state_is_never_treated_as_idle():
    ctrl = FakeController(FakeDocument(read_error=CadError(ErrorCode.COM_BUSY, "busy")))
    with pytest.raises(CadError):
        command_state(ctrl)
    with pytest.raises(CadError):
        _submit(ctrl)
    assert ctrl.doc.sent == []


@pytest.mark.parametrize(
    ("active", "names", "quiescent", "state"),
    [(0, "", True, "idle"), (0, "LINE", True, "active"), (0, "", False, "active"), (8, "", True, "dialog")],
)
def test_state_requires_no_active_commands_and_never_claims_success(active, names, quiescent, state):
    result = command_state(FakeController(FakeDocument(active=active, names=names), quiescent=quiescent))
    assert result["state"] == state
    assert result["idle"] is (state == "idle")
    assert result["command_succeeded"] is None
    assert result["input_required"] is None


def test_cancel_at_idle_does_not_inject_a_repeat_command():
    ctrl = FakeController()
    result = _submit(ctrl, mode="cancel", text="\x03\x03")
    assert result["status"] == "already_idle"
    assert result["submitted"] is False
    assert ctrl.doc.sent == []


async def test_wait_requires_continuous_idle_and_resets_after_activity(clock):
    session = CommandSession(FakeService())
    states = [False, True, False, True, True, True]
    polls = []

    async def state(**kwargs):
        polls.append(clock.now)
        idle = states.pop(0) if states else True
        return {"idle": idle, "document_id": 1}

    session.state = state
    result = await session.wait_idle(timeout_seconds=3, poll_interval=0.2, settle_seconds=0.3)
    assert result["status"] == "idle_observed"
    assert result["command_succeeded"] is None
    assert len(polls) == 6
    assert result["elapsed_seconds"] == pytest.approx(1.0)


async def test_wait_timeout_does_not_cancel_or_resend(clock):
    ctrl = FakeController(FakeDocument(active=1, names="LINE"))
    session = CommandSession(FakeService(ctrl))
    result = await session.wait_idle(timeout_seconds=0.4, poll_interval=0.1)
    assert result["ok"] is False
    assert result["status"] == "timeout"
    assert result["error"]["retryable"] is False
    assert result["error"]["details"]["outcome_unknown"] is True
    assert ctrl.doc.sent == []


async def test_wait_stops_when_document_changes(clock):
    session = CommandSession(FakeService())
    session.state = AsyncMock(
        side_effect=[
            {"idle": False, "document_id": 1},
            {"idle": True, "document_id": 2},
        ]
    )
    result = await session.wait_idle(timeout_seconds=2)
    assert result["ok"] is False
    assert result["status"] == "document_changed"
    assert result["command_succeeded"] is None


async def test_wait_read_timeout_does_not_queue_repeated_polls(clock):
    session = CommandSession(FakeService())
    session.state = AsyncMock(side_effect=CadError(ErrorCode.TIMEOUT, "blocked worker"))
    result = await session.wait_idle(timeout_seconds=2)
    assert result["status"] == "timeout"
    assert result["state"] is None
    assert session.state.await_count == 1


async def test_same_request_id_deduplicates_and_different_text_is_rejected():
    service = FakeService()
    session = CommandSession(service)
    first = await session.send(text="TEST", request_id="case-1")
    second = await session.send(text="TEST", request_id="case-1")
    assert first["status"] == "submitted"
    assert first["command_succeeded"] is None
    assert second["deduplicated"] is True
    assert service.controller.doc.sent == ["TEST\r"]
    with pytest.raises(CadError):
        await session.send(text="OTHER", request_id="case-1")
    assert service.controller.doc.sent == ["TEST\r"]
    assert service.calls[0]["side_effects"] is True


async def test_duplicate_during_submission_is_not_queued_again():
    service = FakeService()
    session = CommandSession(service)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_call(fn, **kwargs):
        started.set()
        await release.wait()
        return fn()

    service._call = delayed_call
    task = asyncio.create_task(session.send(text="TEST", request_id="case-running"))
    await started.wait()
    duplicate = await session.send(text="TEST", request_id="case-running")
    assert duplicate["status"] == "submitting"
    assert duplicate["deduplicated"] is True
    release.set()
    await task
    assert service.controller.doc.sent == ["TEST\r"]


async def test_unknown_send_timeout_is_retained_and_never_resent():
    service = FakeService()

    async def timeout_after_send(fn, **kwargs):
        fn()
        raise CadError(ErrorCode.TIMEOUT, "caller timeout", details={"outcome_unknown": True})

    service._call = timeout_after_send
    session = CommandSession(service)
    first = await session.send(text="TEST", request_id="timeout-case")
    second = await session.send(text="TEST", request_id="timeout-case")
    assert first["ok"] is False
    assert first["status"] == "outcome_unknown"
    assert second["deduplicated"] is True
    assert service.controller.doc.sent == ["TEST\r"]


async def test_state_returns_receipt_copy_not_mutable_internal_data():
    session = CommandSession(FakeService())
    await session.send(text="TEST", request_id="copy-case")
    result = await session.state(request_id="copy-case")
    result["receipt"]["status"] = "tampered"
    assert session.receipts["copy-case"]["status"] == "submitted"


async def test_disconnect_during_post_submit_wait_keeps_outcome_unknown():
    service = FakeService()
    session = CommandSession(service)
    session.wait_idle = AsyncMock(side_effect=CadError(ErrorCode.COM_DISCONNECTED, "CAD disconnected"))
    result = await session.send(text="TEST", wait=True, request_id="disconnect-case")
    assert service.controller.doc.sent == ["TEST\r"]
    assert result["submitted"] is True
    assert result["ok"] is False
    assert result["status"] == "outcome_unknown"
    assert result["error"]["details"]["outcome_unknown"] is True


async def test_explicit_blank_response_finishes_selection_in_single_send():
    service = FakeService()
    session = CommandSession(service)
    result = await session.send(text="Y40", responses=["2.5", "(ssget)", ""], request_id="y40")
    assert service.controller.doc.sent == ["Y40\r2.5\r(ssget)\r\r"]
    assert result["wire_text"].endswith("\r\r")
    assert result["command_succeeded"] is None


async def test_cached_receipt_is_available_without_com_or_connection():
    service = FakeService()
    session = CommandSession(service)
    await session.send(text="TEST", request_id="cached")
    service._call = AsyncMock(side_effect=AssertionError("COM blocked"))
    service.connect = AsyncMock(side_effect=AssertionError("reconnect forbidden"))
    result = session.receipt("cached")
    assert result["receipt"]["request_id"] == "cached"
    assert result["live_state_queried"] is False
    assert [e["event"] for e in result["receipt"]["events"]][:3] == [
        "accepted",
        "send_started",
        "send_returned",
    ]


async def test_receipt_keeps_wire_and_timeout_evidence(tmp_path):
    service = FakeService()
    service.config = SimpleNamespace(output=SimpleNamespace(directory=tmp_path))
    session = CommandSession(service)

    async def timeout_after_send(fn, **kwargs):
        fn()
        raise CadError(ErrorCode.TIMEOUT, "timeout", details={"outcome_unknown": True})

    service._call = timeout_after_send
    await session.send(text="Y40", responses=["2.5", "selection", ""], request_id="evidence")
    result = session.receipt("evidence")["receipt"]
    assert result["status"] == "outcome_unknown"
    assert result["before"]["document_id"] == 1
    assert result["events"][-1]["event"] == "caller_finished"
    assert result["journal_path"]
    assert "send_started" in __import__("pathlib").Path(result["journal_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"text": "Y40\n", "responses": [""]},
        {"text": "Y40", "responses": ["bad\ninput"]},
        {"text": "Y40", "responses": [""], "append_enter": False},
        {"text": "Y40", "responses": [""], "mode": "input"},
        {"text": "Y40", "responses": ["x" * 65536]},
    ],
)
async def test_invalid_response_lists_never_touch_cad(kwargs):
    service = FakeService()
    session = CommandSession(service)
    with pytest.raises(CadError):
        await session.send(**kwargs)
    assert service.calls == []


async def test_status_falls_back_to_receipt_when_live_state_unavailable():
    service = FakeService()
    session = CommandSession(service)
    await session.send(text="TEST", request_id="busy")
    service._call = AsyncMock(side_effect=CadError(ErrorCode.TIMEOUT, "blocked"))
    result = await session.state(request_id="busy")
    assert result["idle"] is None
    assert result["live_state_available"] is False
    assert result["receipt"]["status"] == "submitted"


async def test_journal_failure_before_send_rejects_without_injection(tmp_path):
    service = FakeService()
    service.config = SimpleNamespace(output=SimpleNamespace(directory=tmp_path))
    (tmp_path / "command-journal").write_text("file, not directory", encoding="utf-8")
    session = CommandSession(service)
    result = await session.send(text="TEST", request_id="io-fail")
    assert result["status"] == "rejected"
    assert "journal_error" in result
    assert service.controller.doc.sent == []


async def test_late_send_return_is_recorded_without_upgrading_success():
    service = FakeService()
    session = CommandSession(service)
    callbacks = []

    def delayed(ctrl, text, **kwargs):
        callbacks.append(kwargs["on_event"])
        kwargs["on_event"]("send_started", before=command_state(ctrl))
        raise CadError(ErrorCode.TIMEOUT, "still blocked", details={"outcome_unknown": True})

    from unittest.mock import patch

    with patch.object(commands, "submit_text", delayed):
        await session.send(text="TEST", request_id="late")
    callbacks[0]("send_returned", submitted=True)
    result = session.receipt("late")["receipt"]
    assert result["status"] == "outcome_unknown"
    assert result["events"][-1]["event"] == "send_returned"
    assert result["command_succeeded"] is None


async def test_default_document_pin_catches_switch_during_submit_preflight():
    service = FakeService()
    service._binding = {"document_id": 1}

    def switch():
        service.controller._document_epoch = 2

    service.controller.sync_active_document = switch
    session = CommandSession(service)
    result = await session.send(text="Y40")
    assert result["status"] == "rejected"
    assert service.controller.doc.sent == []


async def test_real_blocked_worker_can_return_late_without_losing_receipt(tmp_path):
    import threading

    service = FakeService()
    service.config = SimpleNamespace(output=SimpleNamespace(directory=tmp_path))
    release = threading.Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    tasks = []

    def blocked_send(text):
        service.controller.doc.sent.append(text)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)

    service.controller.doc.SendCommand = blocked_send

    async def call(fn, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(fn))
        tasks.append(task)
        # Anchor the simulated timeout to entry into SendCommand, regardless of
        # how long the preceding journal I/O takes on a loaded machine.
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not task.done()
        raise CadError(ErrorCode.TIMEOUT, "caller timed out", details={"outcome_unknown": True})

    service._call = call
    session = CommandSession(service)
    try:
        result = await session.send(text="TEST", request_id="thread-late")
        assert result["status"] == "outcome_unknown"
        receipt = session.receipt("thread-late")["receipt"]
        assert receipt["events"][-1]["event"] == "caller_finished"
        assert any(e["event"] == "send_started" for e in receipt["events"])
        assert not any(e["event"] == "send_returned" for e in receipt["events"])
    finally:
        release.set()
        await asyncio.gather(*tasks)
    receipt = session.receipt("thread-late")["receipt"]
    assert receipt["events"][-1]["event"] == "send_returned"
    assert receipt["status"] == "outcome_unknown"
    assert receipt["command_succeeded"] is None
    assert service.controller.doc.sent == ["TEST\r"]


@pytest.mark.parametrize("active,names", [(0, ""), (8, ""), (9, "OPEN")])
def test_input_requires_an_active_non_dialog_command(active, names):
    ctrl = FakeController(FakeDocument(active=active, names=names), quiescent=False)
    with pytest.raises(CadError):
        _submit(ctrl, mode="input", text="\r")
    assert ctrl.doc.sent == []


async def test_receipt_cannot_be_reused_or_joined_to_a_different_document():
    service = FakeService()
    service._binding = {"session_id": "a", "document_id": 1, "process_id": 1, "hwnd": 10}
    session = CommandSession(service)
    await session.send(text="TEST", request_id="shared")
    service._binding = {**service._binding, "document_id": 2}
    service.controller._document_epoch = 2
    with pytest.raises(CadError, match="绑定"):
        await session.send(text="TEST", request_id="shared")
    result = await session.state(request_id="shared")
    assert result["live_state_available"] is False
    assert result["receipt"]["binding"]["document_id"] == 1
    assert service.controller.doc.sent == ["TEST\r"]


def test_cad_switch_during_journal_write_cancels_injection():
    ctrl = FakeController()

    def on_event(name, **kwargs):
        if name == "send_started":
            ctrl._document_epoch += 1

    with pytest.raises(CadError):
        _submit(ctrl, on_event=on_event)
    assert not ctrl.doc.sent


def test_expiry_while_the_command_journal_is_written_never_sends(clock):
    ctrl = FakeController()

    def on_event(name, **kwargs):
        if name == "send_started":
            clock.now += 10

    with pytest.raises(CadError) as caught:
        _submit(ctrl, on_event=on_event)
    assert caught.value.code == ErrorCode.TIMEOUT
    assert caught.value.details == {"submitted": False, "outcome_unknown": False}
    assert ctrl.doc.sent == []
