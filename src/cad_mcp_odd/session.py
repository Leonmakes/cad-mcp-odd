"""一次 MCP 会话中的 CAD 身份、访问策略和 STA 调度。"""

from __future__ import annotations

import os
import threading
import time
import uuid
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from typing import Any

from . import capture as capture_mod
from .com_worker import ComWorker
from .config import AppConfig
from .controller import CadController
from .document_lifecycle import DocumentLifecycle
from .errors import CadError, ErrorCode


def pinned(operation):
    """在第一次 await 前固定绑定，自动附着只允许填充一次空绑定。"""

    @wraps(operation)
    async def run(self, *args, **kwargs):
        if self._request_binding.get() is not None:
            return await operation(self, *args, **kwargs)
        token = self._request_binding.set(deepcopy(self._binding) or {})
        try:
            return await operation(self, *args, **kwargs)
        finally:
            self._request_binding.reset(token)

    return run


class CadSession:
    """所有读写通过同一个 STA 入口，调用前后均校验原进程和文档。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.controller = CadController(config.cad)
        self.worker = ComWorker(default_timeout=config.cad.call_timeout, teardown=self.controller.disconnect)
        self.session_id = uuid.uuid4().hex
        self._binding: dict[str, Any] | None = None
        self._request_binding: ContextVar[dict[str, Any] | None] = ContextVar(
            "cad_request_binding", default=None
        )
        self.documents = DocumentLifecycle(self)
        self._window_target: tuple[int, int] | None = None

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        self.worker.start()

    def close(self) -> None:
        self.worker.close()

    async def _call(
        self,
        fn,
        *,
        label: str,
        timeout: float | None = None,
        side_effects: bool = False,
        verify_binding: bool = True,
        document_transition: bool = False,
        allow_rename: bool = False,
    ) -> Any:
        if side_effects:
            self._require_writable(label)
        # Capture the pin BEFORE queueing. A later explicit rebind cannot redirect
        # already queued work. All checks and the operation run on the same STA.
        expected = deepcopy(self._request_binding.get() or self._binding)
        cancelled = threading.Event()
        deadline = time.monotonic() + (self.config.cad.call_timeout if timeout is None else timeout)

        def not_expired():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise CadError(
                    ErrorCode.TIMEOUT,
                    "请求在执行前已过期，未执行操作",
                    details={"submitted": False, "outcome_unknown": False},
                )

        def before_write():
            if not side_effects:
                raise CadError(
                    ErrorCode.READ_ONLY,
                    "读取作业不能提交写入",
                    details={"submitted": False, "outcome_unknown": False},
                )
            not_expired()

        def guarded():
            not_expired()
            if not verify_binding:
                return fn()
            if self.documents.blocked:
                raise CadError(
                    ErrorCode.NO_DOCUMENT,
                    "文档已关闭或关闭/重开结果未知；拒绝操作自动激活的其他图纸",
                    hint="查询 document_operation_status；已确认关闭时使用 reopen_document。",
                )
            if expected is None:
                raise CadError(ErrorCode.NO_DOCUMENT, "尚未建立安全会话绑定，请先 cad_connect")
            before = self._read_target()
            self._assert_target(expected, before)
            self._assert_target(expected, self._binding or {})
            not_expired()
            result = fn()
            # Open/Add/Activate 已经绑定其返回的具体实例。必须在同步活动图纸前保留该身份。
            intended = before
            if document_transition or allow_rename:
                intended = {k: v for k, v in before.items() if k not in {"document", "path"}}
                if document_transition:
                    intended["document_id"] = self.controller._document_epoch
            try:
                after = self._read_target()
                self._assert_target(intended, after)
            except Exception as exc:
                raise CadError(
                    ErrorCode.COM_ERROR,
                    "操作后无法确认原会话/文档，结果不可作为验收证据",
                    details={"outcome_unknown": side_effects, "before": before, "cause": str(exc)},
                ) from exc
            if document_transition or allow_rename:
                self._binding = deepcopy(after)
            if isinstance(result, dict):
                result = {**result, "binding": after}
            return result

        try:
            return await self.worker.call(
                lambda: self.controller.guarded_job(guarded, before_write),
                label=label,
                timeout=timeout,
                side_effects=side_effects,
            )
        except BaseException:
            cancelled.set()
            raise

    def _require_writable(self, label: str) -> None:
        if self.config.read_only:
            raise CadError(
                ErrorCode.READ_ONLY,
                f"只读模式禁止执行 {label}",
                details={"submitted": False, "outcome_unknown": False},
            )

    def _read_target(self) -> dict[str, Any]:
        """Required identity reads; never infer identity from a drawing name."""
        self.controller.require_doc()
        self.controller.sync_active_document()
        try:
            hwnd, pid = capture_mod.window_target(self.controller)
            if hwnd <= 0 or pid <= 0:
                raise RuntimeError("CAD 窗口标识无效")
        except CadError:
            raise
        except Exception as exc:
            raise CadError(
                ErrorCode.COM_DISCONNECTED, "无法确认原 CAD 窗口和进程", details={"cause": str(exc)}
            ) from exc
        doc = self.controller.require_doc()
        return dict(
            session_id=self.session_id,
            process_id=pid,
            hwnd=hwnd,
            document_id=self.controller._document_epoch,
            document=str(self.controller._retry(lambda: doc.Name, label="读取图名")),
            path=str(self.controller._retry(lambda: doc.FullName, label="读取路径") or ""),
        )

    @staticmethod
    def _assert_target(expected: dict[str, Any], actual: dict[str, Any], *, document: bool = True) -> None:
        keys = ["session_id", "process_id", "hwnd"]
        if document:
            keys.append("document_id")
        changed_file = document and any(
            expected.get(k) is not None
            and (
                not isinstance(actual.get(k), str)
                or os.path.normcase(expected[k]) != os.path.normcase(actual[k])
            )
            for k in ("document", "path")
        )
        if changed_file or any(expected.get(k) != actual.get(k) for k in keys):
            raise CadError(
                ErrorCode.INVALID_ARGS,
                "CAD 会话或活动图纸已变化，拒绝继续操作",
                hint="先 cad_status 核对 current_target；确认后显式 cad_bind_session。断连须重启 MCP 会话。",
                details={
                    "reason": "binding_changed",
                    "expected": expected,
                    "actual": actual,
                    "submitted": False,
                    "outcome_unknown": False,
                },
            )

    async def bind_session(self, *, session_id: str, process_id: int, document_id: int) -> dict[str, Any]:
        """Explicitly acknowledge the observed document, never attach another host."""

        def work():
            if self._binding is None:
                raise CadError(ErrorCode.NO_DOCUMENT, "请先 cad_connect 建立连接")
            target = self._read_target()
            self._assert_target(self._binding, target, document=False)
            expected = dict(
                session_id=session_id, process_id=process_id, document_id=document_id, hwnd=target["hwnd"]
            )
            self._assert_target(expected, target)
            self._binding = deepcopy(target)
            return {"binding": target}

        return await self._call(work, label="确认会话绑定", verify_binding=False)

    # ---------------------------------------------------------------- 连接
    async def connect(self, *, launch_if_absent: bool = True) -> dict[str, Any]:
        # 冷启动要等 CAD 起来，超时放宽到启动等待时间之上
        timeout = self.config.cad.call_timeout + self.config.cad.startup_wait_time + 30
        request_binding = self._request_binding.get()

        def _work() -> dict[str, Any]:
            self.controller.bind_thread()
            if self._binding is not None:
                if not self.controller.is_running():
                    raise CadError(
                        ErrorCode.COM_DISCONNECTED, "原会话已断开；拒绝自动附着其他 CAD，请重启 MCP 会话"
                    )
                target = self._read_target()
                self._assert_target(self._binding, target)
                if request_binding is not None and not request_binding:
                    request_binding.update(target)
                return {**self.controller.status(), "binding": target}
            info = self.controller.connect(launch_if_absent=launch_if_absent)
            target = self._read_target()
            self._binding = deepcopy(target)
            self._window_target = (target["hwnd"], target["process_id"])
            if request_binding is not None and not request_binding:
                request_binding.update(target)
            return {**info, "binding": target}

        return await self._call(
            _work,
            label="连接 CAD",
            timeout=timeout,
            side_effects=launch_if_absent,
            verify_binding=False,
        )

    async def status(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            info = self.controller.status()
            info["worker"] = self.worker.stats()
            info["com_available"] = self.worker.available
            info["session_id"] = self.session_id
            info["api_revision"] = "2026-12-28-modular-v4"
            info["read_only"] = self.config.read_only
            info["modules"] = list(self.config.modules)
            info["tool_language"] = self.config.tool_language
            info["binding"] = deepcopy(self._binding)
            info["document_lifecycle_blocked"] = self.documents.blocked
            info["closed_document"] = deepcopy(self.documents.closed)
            if self.controller.is_running():
                info["current_target"] = self._read_target()
                # Re-read display fields after syncing the active document.
                info.update(self.controller.status())
            return info

        # 尚未连接时只报告本地能力，不为了查询版本、模块或宿主可用性去初始化 COM。
        if self._binding is None and not self.worker.stats()["alive"] and not self.controller.is_running():
            return _work()
        return await self._call(_work, label="查询状态", timeout=30, verify_binding=False)

    async def ensure_connected(self) -> None:
        """First connection pins the target; later switches fail closed."""
        if not self.controller.is_running():
            if self._binding is not None:
                raise CadError(ErrorCode.COM_DISCONNECTED, "原 CAD 会话已断开，禁止自动重连其他实例")
            await self.connect(launch_if_absent=False)
            return

    @pinned
    async def _on_document(self, fn, **options: Any) -> Any:
        """已有连接只排队一次。在 STA 内验证身份，避免检查与实际操作分两次提交。"""
        if options.get("side_effects"):
            self._require_writable(options["label"])
        await self.ensure_connected()
        return await self._call(fn, **options)
