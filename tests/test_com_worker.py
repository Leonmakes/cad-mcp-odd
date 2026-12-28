"""STA 工作线程测试 —— 验证"不阻塞事件循环"这条 P0 承诺。"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from cad_mcp_odd.com_worker import ComWorker
from cad_mcp_odd.errors import CadError, ErrorCode

pytest.importorskip("pythoncom", reason="需要 Windows + pywin32")


@pytest.fixture
def worker():
    w = ComWorker(default_timeout=5.0)
    w.start()
    yield w
    w.close()


async def test_runs_on_a_dedicated_thread(worker):
    loop_thread = threading.get_ident()
    worker_thread = await worker.call(threading.get_ident, label="取线程 id")
    assert worker_thread != loop_thread


async def test_all_calls_share_one_thread(worker):
    """STA 要求同一个 COM 对象只在同一线程上访问——所有调用必须落在同一线程。"""
    ids = await asyncio.gather(*(worker.call(threading.get_ident, label=f"c{i}") for i in range(8)))
    assert len(set(ids)) == 1


async def test_blocking_work_does_not_freeze_the_event_loop(worker):
    """参考实现在事件循环上 time.sleep(20)，整个 server 冻死。这里必须不会。"""
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        await worker.call(lambda: time.sleep(0.4), label="阻塞 0.4 秒")
    finally:
        beat.cancel()

    assert ticks > 10, f"事件循环在 COM 调用期间被阻塞了（只跳动 {ticks} 次）"


async def test_exception_propagates_to_caller(worker):
    def boom():
        raise ValueError("worker 内部炸了")

    with pytest.raises(ValueError, match="worker 内部炸了"):
        await worker.call(boom, label="故意失败")


async def test_timeout_yields_structured_error(worker):
    with pytest.raises(CadError) as exc:
        await worker.call(lambda: time.sleep(1.0), label="慢操作", timeout=0.1)

    err = exc.value
    assert err.code is ErrorCode.TIMEOUT
    assert err.retryable is True
    assert "慢操作" in err.message
    # 超时只中止等待，任务仍在跑完 —— 这一点必须写进 hint
    assert "仍会在 CAD 中继续执行" in err.hint
    assert err.details["outcome_unknown"] is False


async def test_mutating_timeout_has_unknown_outcome_and_must_not_be_retried(worker):
    """写操作超时后仍可能落图，绝不能告诉模型“可重试”。"""
    with pytest.raises(CadError) as exc:
        await worker.call(
            lambda: time.sleep(0.3),
            label="批量绘图",
            timeout=0.05,
            side_effects=True,
        )

    err = exc.value
    assert err.code is ErrorCode.TIMEOUT
    assert err.retryable is False
    assert err.details["outcome_unknown"] is True
    assert err.details["side_effects"] is True
    assert "不要自动重试" in err.hint


async def test_worker_survives_a_timed_out_job(worker):
    """超时任务跑完后，工作线程必须还能继续服务。"""
    with pytest.raises(CadError):
        await worker.call(lambda: time.sleep(0.3), label="超时任务", timeout=0.05)
    assert await worker.call(lambda: "还活着", label="后续调用") == "还活着"


async def test_calls_execute_in_submission_order(worker):
    order: list[int] = []
    await asyncio.gather(*(worker.call(lambda i=i: order.append(i), label=f"seq{i}") for i in range(6)))
    assert order == list(range(6))


async def test_stats_reports_liveness(worker):
    await worker.call(lambda: None, label="预热")
    stats = worker.stats()
    assert stats["alive"] is True
    assert stats["completed"] >= 1
    assert stats["running"] is None


async def test_expired_queue_entry_is_never_executed(worker):
    entered, release = threading.Event(), threading.Event()
    touched = []

    def occupied():
        entered.set()
        release.wait(2)

    running = asyncio.create_task(worker.call(occupied))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        with pytest.raises(CadError) as exc:
            await worker.call(lambda: touched.append(1), timeout=0.02, side_effects=True)
        assert exc.value.details["submitted"] is False
        assert exc.value.details["outcome_unknown"] is False
    finally:
        release.set()
        await running
        await worker.call(lambda: None)
    assert touched == []


async def test_controller_is_released_before_com_uninitializes_on_its_sta(monkeypatch):
    from types import SimpleNamespace

    from cad_mcp_odd import com_worker
    from cad_mcp_odd.config import AppConfig
    from cad_mcp_odd.controller import CadController
    from cad_mcp_odd.service import CadService

    events = []

    def record(name):
        events.append((name, threading.get_ident()))

    monkeypatch.setattr(
        com_worker,
        "pythoncom",
        SimpleNamespace(
            COINIT_APARTMENTTHREADED=2,
            CoInitializeEx=lambda flag: record("init"),
            CoUninitialize=lambda: record("uninit"),
        ),
    )
    monkeypatch.setattr(CadController, "disconnect", lambda self: record("release"))
    service = CadService(AppConfig())
    try:
        await service.worker.call(lambda: record("work"))
    finally:
        service.close()
        service.close()
    assert [name for name, _ in events] == ["init", "work", "release", "uninit"]
    assert len({ident for _, ident in events}) == 1
