"""Command-line automation for plugin tests; idle is not a success verdict.

Use complete command macros for the supported batch-testing path. Some hosts
block SendCommand or reject COM while waiting for input; mode=input/cancel are
compatibility hooks, not guaranteed recovery channels. No automatic retries.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import CadError, ErrorCode, classify


def normalize_text(text: str, *, mode: str, append_enter: bool, responses: list[str] | None = None) -> str:
    if responses is not None:
        if not isinstance(responses, list):
            raise CadError(ErrorCode.INVALID_ARGS, "responses 必须为字符串数组")
        if (
            mode != "command"
            or not append_enter
            or not isinstance(text, str)
            or any(c in text for c in "\r\n")
        ):
            raise CadError(
                ErrorCode.INVALID_ARGS, "responses 仅用于单行 command，且 append_enter 必须为 true"
            )
        if (
            not text.strip()
            or len(responses) > 1024
            or any(not isinstance(v, str) or "\r" in v or "\n" in v for v in responses)
        ):
            raise CadError(ErrorCode.INVALID_ARGS, "responses 每项必须为单行；空字符串明确表示一次空回车")
        text = "\r".join([text, *responses]) + "\r"
    if mode not in {"command", "input", "cancel"}:
        raise CadError(ErrorCode.INVALID_ARGS, "mode 必须为 command 或 input")
    if mode == "cancel":
        return "\x03\x03"
    if not isinstance(text, str) or len(text) > 65536:
        raise CadError(ErrorCode.INVALID_ARGS, "命令文本必须为不超过 65536 字符的字符串")
    if any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise CadError(ErrorCode.INVALID_ARGS, "文本不能含控制字符；取消请用 cancel_command")
    if mode == "command" and not text.strip():
        raise CadError(ErrorCode.INVALID_ARGS, "新命令不能为空；单独回车请用 mode=input")
    value = text.replace("\r\n", "\r").replace("\n", "\r")
    if append_enter and not value.endswith("\r"):
        value += "\r"
    if not value:
        raise CadError(ErrorCode.INVALID_ARGS, "没有可发送的输入")
    return value


def command_state(ctrl: Any) -> dict[str, Any]:
    """Required reads fail closed: an unreadable CAD must never be called idle."""
    ctrl._check_thread()
    ctrl.require_doc()
    ctrl.sync_active_document()
    doc = ctrl.require_doc()
    try:
        active = int(doc.GetVariable("CMDACTIVE"))
        names = str(doc.GetVariable("CMDNAMES") or "")
        name = str(doc.Name)
        path = str(doc.FullName or "")
    except Exception as exc:
        raise classify(exc, context="读取命令状态") from exc
    quiescent = None
    try:
        quiescent = bool(ctrl.app.GetAcadState().IsQuiescent)
    except Exception:
        pass  # Optional on compatible CADs; CMDACTIVE/CMDNAMES remain required.
    idle = active == 0 and not names.strip() and quiescent is not False
    return {
        "state": "idle" if idle else "dialog" if active & 8 else "active",
        "idle": idle,
        "cmdactive": active,
        "cmdnames": names,
        "is_quiescent": quiescent,
        "input_required": None,
        "document": name,
        "path": path,
        "document_id": ctrl._document_epoch,
        "command_succeeded": None,
    }


def submit_text(
    ctrl: Any,
    text: str,
    *,
    mode: str,
    document_id: int | None,
    expected_document: str | None,
    deadline: float,
    cancelled: threading.Event | None = None,
    on_event=None,
) -> dict[str, Any]:
    before = command_state(ctrl)
    if document_id is not None and document_id != before["document_id"]:
        raise CadError(ErrorCode.INVALID_ARGS, "活动图纸已变化，拒绝向其他图纸发送输入")
    if expected_document and expected_document.casefold() not in {
        before["document"].casefold(),
        before["path"].casefold(),
    }:
        raise CadError(ErrorCode.INVALID_ARGS, "活动图纸与 expected_document 不符")
    if mode == "command" and not before["idle"]:
        raise CadError(
            ErrorCode.COM_BUSY,
            "CAD 有活动命令，未发送新命令",
            hint="使用 mode=input 继续输入，或显式 cancel_command 后再开始。",
        )
    if mode == "input" and (
        before["cmdactive"] & 8 or not (before["cmdactive"] & 3 or before["cmdnames"].strip())
    ):
        raise CadError(ErrorCode.INVALID_ARGS, "没有明确可接收输入的活动命令，拒绝追加输入")
    if mode == "cancel" and before["idle"]:
        return {"status": "already_idle", "before": before, "submitted": False}
    # A queued write that has timed out must not execute minutes later.
    if time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set()):
        raise CadError(
            ErrorCode.TIMEOUT,
            "请求在发送前已过期，未发送命令",
            details={"submitted": False, "outcome_unknown": False},
        )
    if on_event:
        on_event("send_started", before=before)
        # 日志落盘时可能已切换图纸、进入弹窗或结束提示。只有相同状态才允许注入。
        current = command_state(ctrl)
        if any(
            before[k] != current[k]
            for k in ("document_id", "document", "path", "cmdactive", "cmdnames", "idle")
        ):
            raise CadError(
                ErrorCode.INVALID_ARGS,
                "记录期间图纸或命令状态已变化，未发送输入",
                details={"submitted": False, "outcome_unknown": False},
            )
    # Journaling may take time; recheck cancellation immediately before injection.
    if time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set()):
        raise CadError(
            ErrorCode.TIMEOUT,
            "记录提交证据后请求已过期，未发送命令",
            details={"submitted": False, "outcome_unknown": False},
        )
    try:
        ctrl.require_doc().SendCommand(text)  # Exactly one attempt, NO _retry.
    except Exception as exc:
        err = classify(exc, context="发送命令（不自动重试）")
        raise CadError(
            err.code,
            err.message,
            retryable=False,
            hint="提交结果未知，先检查状态和图纸，不要直接重发。",
            details={"outcome_unknown": True},
        ) from exc
    if on_event:
        try:
            on_event("send_returned", submitted=True)
        except Exception as exc:
            raise CadError(
                ErrorCode.IO_ERROR, "命令已发送，但无法保存返回证据", details={"outcome_unknown": True}
            ) from exc
    return {"status": "submitted", "before": before, "submitted": True}


class CommandSession:
    """Session-scoped receipts prevent duplicate submissions with a request_id."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.receipts: dict[str, dict[str, Any]] = {}
        self.signatures: dict[str, tuple[Any, ...]] = {}
        self._lock = threading.RLock()
        self.session_id = getattr(service, "session_id", uuid.uuid4().hex)
        config = getattr(service, "config", None)
        self.journal_path = (
            Path(config.output.directory) / "command-journal" / f"{self.session_id}.jsonl"
            if config is not None
            else None
        )

    def _event(self, token: str, event: str, **fields: Any) -> None:
        """Callable from STA, including AFTER the client timed out. No COM here."""
        with self._lock:
            item = {
                "event": event,
                "at_utc": datetime.now(UTC).isoformat(),
                "session_id": self.session_id,
                "request_id": token,
                **deepcopy(fields),
            }
            if self.journal_path is not None:
                try:
                    self.journal_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.journal_path.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(item, ensure_ascii=False) + "\n")
                        stream.flush()
                except OSError as exc:
                    self.receipts[token]["journal_error"] = str(exc)
                    raise CadError(
                        ErrorCode.IO_ERROR, "无法写入命令证据记录", details={"submitted": False}
                    ) from exc
            receipt = self.receipts[token]
            receipt["events"].append(item)
            if "before" in fields:
                receipt["before"] = deepcopy(fields["before"])
            if "submitted" in fields:
                receipt["submitted"] = fields["submitted"]

    def receipt(self, request_id: str) -> dict[str, Any]:
        """Always available even while SendCommand blocks the COM worker."""
        with self._lock:
            if request_id not in self.receipts:
                raise CadError(ErrorCode.INVALID_ARGS, "request_id 不在当前服务会话中")
            return {
                "receipt": deepcopy(self.receipts[request_id]),
                "live_state_queried": False,
                "command_succeeded": None,
            }

    def _target(self) -> dict[str, Any]:
        request = getattr(self.service, "_request_binding", None)
        pinned = request.get() if request is not None else None
        return deepcopy(pinned or getattr(self.service, "_binding", None) or {})

    def _check_receipt_target(self, receipt: dict[str, Any]) -> None:
        original = receipt.get("binding")
        current = self._target()
        if original and any(
            original.get(k) != current.get(k) for k in ("session_id", "process_id", "hwnd", "document_id")
        ):
            raise CadError(
                ErrorCode.INVALID_ARGS, "请求 ID 属于另一图纸绑定，请用 command_receipt 查询原回执"
            )

    async def _connected(self) -> None:
        if not self.service.controller.is_running():
            await self.service.connect(launch_if_absent=False)

    async def state(self, *, request_id: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
        try:
            if request_id is not None:
                self._check_receipt_target(self.receipt(request_id)["receipt"])
            await self._connected()
            state = await self.service._call(
                lambda: command_state(self.service.controller),
                label="读取命令状态",
                timeout=timeout,
            )
        except CadError as exc:
            if request_id is None:
                raise
            return {
                "state": "unavailable",
                "idle": None,
                "command_succeeded": None,
                "live_state_available": False,
                "last_read_error": exc.to_dict(),
                "receipt": self.receipt(request_id)["receipt"],
            }
        if request_id is not None:
            state["receipt"] = self.receipt(request_id)["receipt"]
        return state

    async def wait_idle(
        self,
        *,
        timeout_seconds: float = 30.0,
        poll_interval: float = 0.2,
        settle_seconds: float = 0.5,
        document_id: int | None = None,
    ) -> dict[str, Any]:
        if not (0 < timeout_seconds <= 300 and 0.05 <= poll_interval <= 5 and 0 <= settle_seconds <= 5):
            raise CadError(ErrorCode.INVALID_ARGS, "等待参数超出范围")
        await self._connected()
        started = time.monotonic()
        deadline = started + timeout_seconds
        idle_since = None
        last = None
        last_error = None
        while time.monotonic() < deadline:
            try:
                last = await self.state(timeout=min(5.0, max(0.01, deadline - time.monotonic())))
            except CadError as exc:
                idle_since = None
                last_error = exc.to_dict()
                if exc.code not in {ErrorCode.COM_BUSY, ErrorCode.TIMEOUT}:
                    raise
                if exc.code == ErrorCode.TIMEOUT:
                    break  # Do not flood a blocked STA with more queued polls.
            else:
                if document_id is None:
                    document_id = last["document_id"]
                if document_id != last["document_id"]:
                    return {
                        "ok": False,
                        "status": "document_changed",
                        "state": last,
                        "command_succeeded": None,
                        "error": {
                            "code": "INVALID_ARGS",
                            "message": "等待期间活动图纸已变化",
                            "retryable": False,
                        },
                    }
                if last["idle"]:
                    idle_since = idle_since if idle_since is not None else time.monotonic()
                    if time.monotonic() - idle_since >= settle_seconds:
                        return {
                            "ok": True,
                            "status": "idle_observed",
                            "state": last,
                            "elapsed_seconds": round(time.monotonic() - started, 3),
                            "command_succeeded": None,
                        }
                else:
                    idle_since = None
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
        return {
            "ok": False,
            "status": "timeout",
            "state": last,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "command_succeeded": None,
            "last_read_error": last_error,
            "error": {
                "code": "TIMEOUT",
                "message": "未观察到持续空闲；可能仍在运行、等待输入或弹窗",
                "retryable": False,
                "details": {"outcome_unknown": True},
                "hint": "检查 command_status 和截图；超时不会取消命令，不要自动重发。",
            },
        }

    async def send(
        self,
        *,
        text: str,
        mode: str = "command",
        append_enter: bool = True,
        wait: bool = False,
        timeout_seconds: float = 30.0,
        expected_document: str | None = None,
        document_id: int | None = None,
        request_id: str | None = None,
        responses: list[str] | None = None,
    ) -> dict[str, Any]:
        wire = normalize_text(text, mode=mode, append_enter=append_enter, responses=responses)
        if not 0 < timeout_seconds <= 300:
            raise CadError(ErrorCode.INVALID_ARGS, "timeout_seconds 必须在 (0,300] 内")
        token = request_id or uuid.uuid4().hex
        signature = (wire, mode, expected_document, document_id)
        if token in self.receipts:
            if self.signatures[token] != signature:
                raise CadError(ErrorCode.INVALID_ARGS, "同一个 request_id 不能用于不同的输入")
            receipt = self.receipt(token)["receipt"]
            self._check_receipt_target(receipt)
            return {**receipt, "deduplicated": True}
        # Never evict a receipt and silently permit a duplicate write later.
        if len(self.receipts) >= 10000:
            raise CadError(ErrorCode.INVALID_ARGS, "当前会话已有 10000 条命令记录，请重启测试会话")
        self.signatures[token] = signature
        result: dict[str, Any] = {
            "ok": True,
            "request_id": token,
            "status": "submitting",
            "command_succeeded": None,
            "deduplicated": False,
            "session_id": self.session_id,
            "wire_text": wire,
            "binding": self._target(),
            "wire_sha256": hashlib.sha256(wire.encode("utf-8")).hexdigest(),
            "trailing_enters": len(wire) - len(wire.rstrip("\r")),
            "events": [],
            "journal_path": str(self.journal_path) if self.journal_path else None,
        }
        self.receipts[token] = result
        cancelled = threading.Event()
        try:
            self._event(
                token,
                "accepted",
                wire_text=wire,
                mode=mode,
                expected_document=expected_document,
                document_id=document_id,
                wire_sha256=result["wire_sha256"],
            )
            await self._connected()
            deadline = time.monotonic() + timeout_seconds
            pinned = result["binding"] or self._target()
            result["binding"] = pinned
            effective_document_id = document_id if document_id is not None else pinned.get("document_id")

            def event(name, **fields):
                self._event(token, name, binding=pinned, **fields)

            submitted = await self.service._call(
                lambda: submit_text(
                    self.service.controller,
                    wire,
                    mode=mode,
                    document_id=effective_document_id,
                    expected_document=expected_document,
                    deadline=deadline,
                    cancelled=cancelled,
                    on_event=event,
                ),
                label="发送 CAD 命令",
                timeout=timeout_seconds,
                side_effects=True,
            )
            result.update(submitted)
            if wait:
                remaining = max(0.01, deadline - time.monotonic())
                result.update(
                    await self.wait_idle(
                        timeout_seconds=remaining, document_id=submitted["before"]["document_id"]
                    )
                )
        except CadError as exc:
            cancelled.set()
            unknown = bool(exc.details.get("outcome_unknown") or result.get("submitted"))
            error = exc.to_dict()
            if unknown:
                error.update(retryable=False)
                error["details"] = {**error.get("details", {}), "outcome_unknown": True}
            result.update(ok=False, status="outcome_unknown" if unknown else "rejected", error=error)
        except asyncio.CancelledError:
            cancelled.set()
            result.update(
                ok=False,
                status="outcome_unknown",
                error={
                    "code": "TIMEOUT",
                    "message": "调用被取消，发送结果未知",
                    "retryable": False,
                    "details": {"outcome_unknown": True},
                },
            )
            raise
        except Exception as exc:
            cancelled.set()
            result.update(
                ok=False,
                status="outcome_unknown",
                error={
                    "code": "INTERNAL",
                    "message": str(exc),
                    "retryable": False,
                    "details": {"outcome_unknown": True},
                },
            )
        finally:
            try:
                self._event(
                    token,
                    "caller_finished",
                    status=result["status"],
                    error=result.get("error"),
                    command_succeeded=None,
                )
            except CadError:
                pass  # journal_error is retained; never overwrite a known send outcome.
        return deepcopy(result)
