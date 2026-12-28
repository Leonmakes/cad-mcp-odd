"""Single-document close/reopen; never close a Documents collection or auto-adopt its successor."""

from __future__ import annotations

import os
import threading
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import capture
from .errors import CadError, ErrorCode


class DocumentLifecycle:
    def __init__(self, service):
        self.service = service
        self.records: dict[str, dict[str, Any]] = {}
        self.signatures = {}
        self.blocked = False
        self.uncertain = False
        self.closed: dict[str, Any] | None = None
        self.lineages: dict[int, str] = {}
        self._lock = threading.RLock()

    def document_key(self, binding):
        return self.lineages.get(
            binding["document_id"],
            f"{binding['session_id']}:{binding['process_id']}:{binding['document_id']}",
        )

    def status(self, request_id):
        with self._lock:
            if request_id not in self.records:
                raise CadError(ErrorCode.INVALID_ARGS, "没有当前 MCP 会话中的文档操作记录")
            return {**deepcopy(self.records[request_id]), "live_state_queried": False}

    def _scan(self):
        ctrl = self.service.controller
        docs = ctrl.app.Documents
        count = int(docs.Count)
        items = []
        for index in range(count):
            doc = docs.Item(index)
            identity = ctrl._com_identity(doc)
            if identity is None:
                raise CadError(ErrorCode.COM_ERROR, "无法确认文档集合的完整身份")
            items.append((identity, str(doc.FullName or "")))
        if int(docs.Count) != count:
            raise CadError(ErrorCode.COM_ERROR, "文档集合在检查期间变化")
        return items

    @staticmethod
    def _check_file(expected, actual):
        for field in ("document", "path"):
            value = expected.get(field)
            if not isinstance(value, str) or os.path.normcase(value) != os.path.normcase(actual[field]):
                raise CadError(ErrorCode.INVALID_ARGS, "图名或路径缺失、已变化，请重新核对完整绑定")

    def _host(self, expected):
        svc = self.service
        svc._assert_target(expected, svc._binding or {})
        if svc.controller.app is None:
            raise CadError(ErrorCode.COM_DISCONNECTED, "原 CAD 进程已断开，不自动重连")
        hwnd, pid = capture.window_target(svc.controller)
        svc._assert_target(
            expected, dict(session_id=svc.session_id, hwnd=hwnd, process_id=pid), document=False
        )

    @staticmethod
    def _idle(doc):
        if int(doc.GetVariable("CMDACTIVE")) != 0 or str(doc.GetVariable("CMDNAMES") or "").strip():
            raise CadError(ErrorCode.COM_BUSY, "存在活动命令，拒绝关闭或重开文档")

    def _clear_document_proxy(self):
        ctrl = self.service.controller
        ctrl.doc = None
        ctrl._doc_identity = None
        ctrl._registry_doc = None
        ctrl._entities.clear()
        ctrl._last_handle = None
        ctrl._text_style_ready = False

    async def _run(self, request_id, signature, fn):
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise CadError(ErrorCode.INVALID_ARGS, "必须指定 1~128 字符的唯一 request_id")
        if request_id in self.records:
            if self.signatures[request_id] != signature:
                raise CadError(ErrorCode.INVALID_ARGS, "同一 request_id 不能用于不同的文档操作")
            return {**self.status(request_id), "deduplicated": True}
        if len(self.records) >= 1000:
            raise CadError(ErrorCode.INVALID_ARGS, "本会话文档操作记录已满，请建立新的测试会话")
        record = dict(
            ok=True,
            request_id=request_id,
            operation=signature[0],
            status="running",
            attempted=False,
            completion=None,
            deduplicated=False,
            target=None,
            requested_at_utc=datetime.now(UTC).isoformat(),
            completed_at_utc=None,
            caller_finished_at_utc=None,
            expected_binding=deepcopy(signature[1]),
        )
        if signature[0] == "close_document":
            record["save_policy"] = signature[2]
        else:
            record.update(close_request_id=signature[2], read_only=signature[3])
        self.records[request_id] = record
        self.signatures[request_id] = deepcopy(signature)
        cancelled = threading.Event()
        deadline = time.monotonic() + self.service.config.cad.call_timeout

        def gate():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise CadError(ErrorCode.TIMEOUT, "文档操作在提交前已过期，未执行")

        def work():
            gate()
            result = fn(record, gate)
            with self._lock:
                record["completion"] = deepcopy(result)
                record["completed_at_utc"] = datetime.now(UTC).isoformat()
            return result

        try:
            await self.service._call(work, label=signature[0], side_effects=True, verify_binding=False)
            with self._lock:
                record["status"] = "completed"
        except BaseException as exc:
            cancelled.set()
            unknown = (
                record["attempted"] or isinstance(exc, CadError) and exc.details.get("outcome_unknown", False)
            )
            with self._lock:
                record.update(
                    ok=False,
                    status="outcome_unknown" if unknown else "rejected",
                    error={
                        "message": str(exc),
                        "code": getattr(getattr(exc, "code", None), "value", "COM_ERROR"),
                        "retryable": False,
                        "details": {"outcome_unknown": bool(unknown)},
                        "hint": "查询 document_operation_status；结果未知时禁止自动重发。",
                    },
                )
            if not isinstance(exc, Exception):
                raise
        finally:
            with self._lock:
                record["caller_finished_at_utc"] = datetime.now(UTC).isoformat()
        return self.status(request_id)

    async def close(self, *, expected_binding, save_policy, request_id):
        if save_policy not in {"save", "discard"}:
            raise CadError(ErrorCode.INVALID_ARGS, "save_policy 必须显式指定 save 或 discard")

        def work(record, gate):
            if self.blocked:
                raise CadError(ErrorCode.NO_DOCUMENT, "已有关闭流程或未知操作，拒绝关闭其他图纸")
            svc = self.service
            self._host(expected_binding)
            before = svc._read_target()
            svc._assert_target(expected_binding, before)
            self._check_file(expected_binding, before)
            doc = svc.controller.require_doc()
            self._idle(doc)
            identity = svc.controller._com_identity(doc)
            if identity is None or not any(i == identity for i, _ in self._scan()):
                raise CadError(ErrorCode.COM_ERROR, "指定文档不在当前进程的完整文档集合中")
            path = before["path"]
            reopen_available = Path(path).is_absolute() and Path(path).is_file()
            # 枚举可能很慢。旧的 COM 身份仍然相同也可能已 SaveAs 或进入交互命令。
            current = svc._read_target()
            svc._assert_target(expected_binding, current)
            self._check_file(expected_binding, current)
            if save_policy == "save" and (not reopen_available or doc.ReadOnly is not False):
                raise CadError(
                    ErrorCode.INVALID_ARGS, "保存关闭仅支持已有可写文件；请先显式另存，再重新核对绑定"
                )
            self._idle(doc)
            gate()
            self.blocked = self.uncertain = True
            with self._lock:
                record["attempted"] = True
                record["target"] = deepcopy(before)
            try:
                doc.Close(save_policy == "save")  # One attempt, never Documents.Close, never retry.
                remaining = self._scan()  # Never read the destroyed doc proxy again.
                if any(i == identity for i, _ in remaining):
                    raise CadError(ErrorCode.COM_ERROR, "Close 返回后目标文档仍然存在")
                self._host(expected_binding)
            finally:
                self._clear_document_proxy()
            self.closed = dict(
                request_id=request_id,
                binding=deepcopy(before),
                path=path,
                document_key=self.document_key(before),
                reopen_available=reopen_available,
            )
            self.uncertain = False
            return dict(
                closed_verified=True,
                closed_binding=before,
                save_policy=save_policy,
                save_requested=save_policy == "save",
                persistence_verified=False,
                remaining_document_count=len(remaining),
                reopen_available=reopen_available,
                automatic_successor_adopted=False,
            )

        return await self._run(request_id, ("close_document", expected_binding, save_policy), work)

    async def reopen(self, *, expected_binding, close_request_id, request_id, read_only=True):
        def work(record, gate):
            if self.uncertain or self.closed is None or self.closed["request_id"] != close_request_id:
                raise CadError(ErrorCode.INVALID_ARGS, "只能重开本会话已确认关闭、且尚未重开的文档")
            svc = self.service
            self._host(expected_binding)
            svc._assert_target(expected_binding, self.closed["binding"])
            self._check_file(expected_binding, self.closed["binding"])
            path = self.closed["path"]
            if not self.closed["reopen_available"] or not Path(path).is_file():
                raise CadError(ErrorCode.IO_ERROR, "关闭的文档没有可重开的已保存文件")
            remaining = self._scan()
            if any(os.path.normcase(p) == os.path.normcase(path) for _, p in remaining):
                raise CadError(ErrorCode.INVALID_ARGS, "同路径文档已打开，拒绝把激活旧实例冒充从磁盘重开")
            if remaining:
                self._idle(svc.controller.app.ActiveDocument)
            gate()
            self.uncertain = True
            with self._lock:
                record["attempted"] = True
                record["target"] = deepcopy(self.closed["binding"])
            doc = svc.controller.app.Documents.Open(path, read_only)  # One attempt.
            identity = svc.controller._com_identity(doc)
            if identity is None:
                raise CadError(ErrorCode.COM_ERROR, "重开文档身份无法确认")
            if any(i == identity for i, _ in remaining):
                raise CadError(ErrorCode.COM_ERROR, "打开返回已存在的文档实例，无法确认重新加载")
            svc.controller._verify_open_mode(doc, read_only)
            svc.controller._bind_document(doc)
            after = svc._read_target()
            svc._assert_target(expected_binding, after, document=False)
            if svc.controller._doc_identity != identity or os.path.normcase(
                after["path"]
            ) != os.path.normcase(path):
                raise CadError(ErrorCode.COM_ERROR, "重开后的活动文档与目标不符")
            self.lineages[after["document_id"]] = self.closed["document_key"]
            svc._binding = deepcopy(after)
            self.closed = None
            self.blocked = self.uncertain = False
            return dict(
                reopened_verified=True,
                binding=after,
                read_only=read_only,
                persistence_verified=False,
                close_request_id=close_request_id,
            )

        return await self._run(
            request_id, ("reopen_document", expected_binding, close_request_id, read_only), work
        )
