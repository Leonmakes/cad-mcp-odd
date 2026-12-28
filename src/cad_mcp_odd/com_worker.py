"""同步 COM 调用由唯一 STA 串行执行。排队超时可撤回，开始执行后不可强制中断。"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .errors import CadError, ErrorCode

try:
    import pythoncom
except ImportError:  # pragma: no cover
    pythoncom = None

logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class _Job:
    label: str
    fn: Callable[[], Any]
    deadline: float
    future: Future[Any] = field(default_factory=Future)


class ComWorker:
    def __init__(
        self,
        *,
        default_timeout: float = 120.0,
        name: str = "cad-com-sta",
        teardown: Callable[[], None] | None = None,
    ) -> None:
        self._queue: queue.Queue[_Job | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._lock = threading.RLock()
        self._startup_error: Exception | None = None
        self._teardown = teardown
        self._name = name
        self._default_timeout = default_timeout
        self._closed = False
        self._current_label: str | None = None
        self._completed = 0

    def start(self, *, timeout: float = 10.0) -> None:
        with self._lock:
            if self._closed:
                raise CadError(ErrorCode.INTERNAL, "COM 工作线程已关闭")
            if pythoncom is None:
                raise CadError(ErrorCode.BACKEND_UNAVAILABLE, "COM 需要 Windows 和 pywin32")
            if self._thread is None:
                self._thread = threading.Thread(target=self._pump, name=self._name, daemon=True)
                self._thread.start()
            if not self._ready.wait(timeout):
                raise CadError(ErrorCode.INTERNAL, "COM 工作线程启动超时")
            if self._startup_error is not None:
                raise CadError(
                    ErrorCode.INTERNAL, f"COM 初始化失败：{self._startup_error}"
                ) from self._startup_error

    def close(self, *, timeout: float = 5.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._thread is None:
                return
            self._queue.put(None)
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("STA 仍在处理 %s，COM 对象将在其退出时释放", self._current_label)

    def _pump(self) -> None:
        assert pythoncom is not None
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        except Exception as exc:
            self._startup_error = exc
            return
        finally:
            self._ready.set()
        try:
            while (job := self._queue.get()) is not None:
                try:
                    # 与调用方 cancel() 原子竞争。已撤回的写入不能在 CAD 解卡后补发。
                    if not job.future.set_running_or_notify_cancel():
                        continue
                    if self._closed or time.monotonic() >= job.deadline:
                        job.future.set_exception(
                            CadError(
                                ErrorCode.TIMEOUT,
                                f"任务 {job.label} 在执行前已撤回",
                                details={"submitted": False, "outcome_unknown": False},
                            )
                        )
                        continue
                    self._current_label = job.label
                    try:
                        result = job.fn()
                    except BaseException as exc:
                        self._current_label = None
                        self._completed += 1
                        job.future.set_exception(exc)
                    else:
                        self._current_label = None
                        self._completed += 1
                        job.future.set_result(result)
                finally:
                    self._queue.task_done()
                    del job
        finally:
            try:
                if self._teardown is not None:
                    self._teardown()
            finally:
                pythoncom.CoUninitialize()

    async def call(
        self,
        fn: Callable[[], T],
        *,
        label: str = "com-call",
        timeout: float | None = None,
        side_effects: bool = False,
    ) -> T:
        wait = self._default_timeout if timeout is None else timeout
        with self._lock:
            self.start()
            job = _Job(label, fn, time.monotonic() + wait)
            self._queue.put(job)
        timer = asyncio.timeout(wait)
        try:
            async with timer:
                return await asyncio.wrap_future(job.future)
        except asyncio.CancelledError:
            job.future.cancel()
            raise
        except TimeoutError as exc:
            if not timer.expired():  # 调用本身抛出的 TimeoutError
                raise
            started = not job.future.cancel()
            unknown = started and side_effects
            if not started:
                hint = "请求在排队时已撤回，未执行。"
            elif side_effects:
                hint = "该写操作可能仍在 CAD 中继续执行。不要自动重试，请核对原图和输出文件。"
            else:
                hint = "该读取仍会在 CAD 中继续执行，请等待 CAD 恢复空闲。"
            raise CadError(
                ErrorCode.TIMEOUT,
                f"操作 '{label}' 超过 {wait:g} 秒未完成",
                retryable=not unknown,
                hint=hint,
                details={
                    "label": label,
                    "timeout_seconds": wait,
                    "submitted": started,
                    "side_effects": side_effects,
                    "outcome_unknown": unknown,
                },
            ) from exc

    @property
    def available(self) -> bool:
        return pythoncom is not None

    def stats(self) -> dict[str, Any]:
        return {
            "alive": self._thread is not None and self._thread.is_alive(),
            "pending": self._queue.qsize(),
            "completed": self._completed,
            "running": self._current_label,
        }
