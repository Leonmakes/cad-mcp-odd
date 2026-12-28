"""批量执行与事务语义测试 —— 用假控制器，不需要 CAD。"""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.ops import AnyOp, CircleOp, LineOp, TextOp, execute_ops

ADAPTER = TypeAdapter(list[AnyOp])


class FakeController:
    """记录调用顺序的假控制器。"""

    def __init__(self, fail_at: int | None = None, undo_works: bool = True):
        self.calls: list[str] = []
        self.fail_at = fail_at
        self.undo_works = undo_works
        self._n = 0

    def _draw(self, kind: str) -> str:
        idx = self._n
        self._n += 1
        if self.fail_at is not None and idx == self.fail_at:
            raise CadError(ErrorCode.COM_ERROR, f"第 {idx} 个图元故意失败")
        self.calls.append(kind)
        return f"H{idx:03X}"

    def draw_line(self, *a, **k):
        return self._draw("line")

    def draw_circle(self, *a, **k):
        return self._draw("circle")

    def draw_text(self, *a, **k):
        return self._draw("text")

    # --- 修改类：作用于已有实体 ---
    def move_entity(self, handle, displacement):
        self.calls.append(f"move:{handle}")
        return handle

    def erase_entity(self, handle):
        self.calls.append(f"erase:{handle}")
        return handle

    def copy_entity(self, handle, displacement):
        self.calls.append(f"copy:{handle}")
        return self._draw("copy")

    def offset_entity(self, handle, distance):
        self.calls.append(f"offset:{handle}")
        return [self._draw("offset")]

    # --- 标注 ---
    def dim_rotated(self, *a, **k):
        return self._draw("dim_rotated")

    def start_undo_mark(self):
        self.calls.append("START_UNDO")

    def end_undo_mark(self):
        self.calls.append("END_UNDO")

    def undo_last_group(self):
        self.calls.append("UNDO")
        return self.undo_works

    def regen(self):
        self.calls.append("REGEN")

    def zoom_extents(self):
        self.calls.append("ZOOM")


def _ops(n: int = 3):
    return [LineOp(start=[0, 0], end=[float(i), 1.0]) for i in range(n)]


def test_batch_wraps_everything_in_one_undo_group():
    ctrl = FakeController()
    result = execute_ops(ctrl, _ops(3))

    assert result["ok"] is True
    assert result["succeeded"] == 3
    assert len(result["handles"]) == 3
    # 撤销组必须包住全部绘图操作
    assert ctrl.calls[0] == "START_UNDO"
    assert ctrl.calls.count("END_UNDO") == 1
    assert ctrl.calls.index("END_UNDO") > ctrl.calls.index("line")


def test_atomic_failure_rolls_the_whole_batch_back():
    ctrl = FakeController(fail_at=2)
    result = execute_ops(ctrl, _ops(5), atomic=True, stop_on_error=True)

    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert result["succeeded"] == 0  # 回滚后不该再报成功数
    assert result["handles"] == []  # 也不该留下 handle
    assert result["skipped"] == 2  # 第 3、4 项未执行
    assert "UNDO" in ctrl.calls
    assert "REGEN" not in ctrl.calls  # 回滚路径不需要 Regen


def test_non_atomic_keeps_successful_entities():
    ctrl = FakeController(fail_at=1)
    result = execute_ops(ctrl, _ops(4), atomic=False, stop_on_error=False)

    assert result["ok"] is False
    assert result["rolled_back"] is False
    assert result["succeeded"] == 3  # 只有第 1 项失败，其余保留
    assert result["failed"] == 1
    assert len(result["handles"]) == 3
    assert "UNDO" not in ctrl.calls


def test_rollback_failure_is_reported_not_swallowed():
    ctrl = FakeController(fail_at=0, undo_works=False)
    result = execute_ops(ctrl, _ops(2), atomic=True)
    assert result["rolled_back"] is False  # CAD 拒绝回滚时必须如实上报


def test_error_detail_identifies_the_failing_op():
    """定位信息走结构化字段（index/op），错误原文原样保留，不被包装吞掉。"""
    ctrl = FakeController(fail_at=1)
    result = execute_ops(ctrl, _ops(3))
    failure = next(r for r in result["results"] if not r["ok"])
    assert failure["index"] == 1
    assert failure["op"] == "line"
    assert failure["error"]["code"] == "COM_ERROR"
    assert "图元故意失败" in failure["error"]["message"]


def test_com_exception_gets_context_prefixed():
    """非 CadError 的原始异常会被 classify 补上"第 N 个操作"上下文。"""

    class Boom(FakeController):
        def draw_line(self, *a, **k):
            raise RuntimeError("COM 拒绝")

    result = execute_ops(Boom(), _ops(2))
    failure = next(r for r in result["results"] if not r["ok"])
    assert "第 0 个操作（line）" in failure["error"]["message"]
    assert "COM 拒绝" in failure["error"]["message"]


def test_zoom_only_on_success_path():
    ctrl = FakeController()
    execute_ops(ctrl, _ops(1), zoom_extents=True)
    assert "ZOOM" in ctrl.calls


def test_empty_batch_rejected():
    with pytest.raises(CadError) as exc:
        execute_ops(FakeController(), [])
    assert exc.value.code is ErrorCode.INVALID_ARGS


# ------------------------------------------------------------------ schema 校验
def test_discriminated_union_parses_by_op_tag():
    adapter = TypeAdapter(list[AnyOp])
    parsed = adapter.validate_python(
        [
            {"op": "line", "start": [0, 0], "end": [10, 0]},
            {"op": "circle", "center": [5, 5], "radius": 2.5, "color": "红色"},
            {"op": "text", "position": [0, 20], "text": "标题", "height": 5},
        ]
    )
    assert [type(p) for p in parsed] == [LineOp, CircleOp, TextOp]
    assert parsed[1].color == "红色"


def test_invalid_geometry_rejected_before_touching_cad():
    with pytest.raises(ValidationError):
        CircleOp(center=[0, 0], radius=0)  # 半径必须 > 0
    with pytest.raises(ValidationError):
        LineOp(start=[0, 0, 0, 0], end=[1, 1])  # 坐标最多 3 个分量
    with pytest.raises(ValidationError):
        TextOp(position=[0, 0], text="")  # 空文字


def test_unknown_field_is_rejected():
    """extra='forbid'：拼错字段名要立刻报错，而不是被静默忽略。"""
    with pytest.raises(ValidationError):
        CircleOp(center=[0, 0], radius=1, colour="red")


# ------------------------------------------------------------------ 修改与标注
def test_draw_edit_and_dim_mix_in_one_transaction():
    """绘制/修改/标注共用同一套批量事务机制——一次往返、一个撤销组。"""
    ctrl = FakeController()
    ops = ADAPTER.validate_python(
        [
            {"op": "circle", "center": [0, 0], "radius": 10},
            {"op": "move", "handle": "H1", "displacement": [5, 0]},
            {"op": "dim_rotated", "point1": [0, 0], "point2": [100, 0], "dim_line_point": [50, -20]},
            {"op": "erase", "handle": "H2"},
        ]
    )
    result = execute_ops(ctrl, ops)

    assert result["ok"] is True
    assert result["succeeded"] == 4
    assert ctrl.calls[0] == "START_UNDO"
    assert "move:H1" in ctrl.calls and "erase:H2" in ctrl.calls
    assert ctrl.calls.count("START_UNDO") == 1, "整批只能有一个撤销组"


def test_failed_edit_rolls_back_alongside_draws():
    ctrl = FakeController(fail_at=1)
    ops = ADAPTER.validate_python(
        [
            {"op": "circle", "center": [0, 0], "radius": 10},
            {"op": "copy", "handle": "H1", "displacement": [5, 0]},
            {"op": "line", "start": [0, 0], "end": [1, 1]},
        ]
    )
    result = execute_ops(ctrl, ops, atomic=True)
    assert result["rolled_back"] is True
    assert result["handles"] == []


def test_edit_ops_require_a_handle():
    with pytest.raises(ValidationError):
        ADAPTER.validate_python([{"op": "move", "displacement": [1, 1]}])
    with pytest.raises(ValidationError):
        ADAPTER.validate_python([{"op": "erase", "handle": ""}])


def test_edit_ops_reject_appearance_fields():
    """修改已有实体时不该顺带改图层/颜色——那是另一回事，混在一起容易误操作。"""
    with pytest.raises(ValidationError):
        ADAPTER.validate_python([{"op": "move", "handle": "H1", "displacement": [1, 1], "layer": "新图层"}])


def test_scale_rejects_negative_factor():
    """负缩放系数在 CAD 里等价于镜像，容易误用，直接拒掉并引导用 mirror。"""
    with pytest.raises(ValidationError):
        ADAPTER.validate_python([{"op": "scale", "handle": "H1", "base_point": [0, 0], "factor": -2}])


def test_offset_returns_the_new_handle_not_the_source():
    ctrl = FakeController()
    ops = ADAPTER.validate_python([{"op": "offset", "handle": "H1", "distance": 5}])
    result = execute_ops(ctrl, ops)
    assert result["handles"][0] != "H1"
    assert "offset:H1" in ctrl.calls


def test_first_failure_cannot_undo_a_previous_user_edit():
    ctrl = FakeController(fail_at=0)
    result = execute_ops(ctrl, _ops(3))
    assert "UNDO" not in ctrl.calls
    assert result["rolled_back"] is False
    assert result["rollback_submitted"] is False
    assert result["error"]["retryable"] is False


def test_uncertain_write_stops_even_continue_on_error_and_never_injects_undo():
    class Unknown(FakeController):
        def draw_circle(self, *args, **kwargs):
            raise CadError(ErrorCode.COM_ERROR, "RPC timeout", details={"outcome_unknown": True})

    ctrl = Unknown()
    batch = [*_ops(1), CircleOp(center=[1, 1], radius=1), *_ops(1)]
    result = execute_ops(ctrl, batch, stop_on_error=False)
    assert ctrl.calls == ["START_UNDO", "line", "END_UNDO"]
    assert result["skipped"] == 1 and result["outcome_unknown"]
    assert result["error"]["details"]["outcome_unknown"] is True


def test_submission_alone_never_certifies_rollback():
    ctrl = FakeController(fail_at=1, undo_works=None)
    result = execute_ops(ctrl, _ops(2))
    assert result["rolled_back"] is None
    assert result["rollback_submitted"] and result["outcome_unknown"]
    assert result["handles"] == []
    assert result["results"][0]["handle"] == "H000"


def test_offset_keeps_every_handle_but_counts_only_one_successful_operation():
    ctrl = FakeController()
    ctrl.offset_entity = lambda source, distance: ["A1", "B1", "C1"]
    ops = ADAPTER.validate_python([{"op": "offset", "handle": "A0", "distance": 5}])
    result = execute_ops(ctrl, ops)
    assert result["succeeded"] == 1 and result["failed"] == 0
    assert result["handles"] == ["A1", "B1", "C1"]
    assert result["results"][0]["handle"] == "A1"
    assert result["results"][0]["handles"] == result["handles"]


def test_end_group_error_preserves_already_written_handles_and_stops():
    ctrl = FakeController()

    def fail():
        raise CadError(ErrorCode.COM_ERROR, "lost group", details={"outcome_unknown": True})

    ctrl.end_undo_mark = fail
    result = execute_ops(ctrl, ADAPTER.validate_python([{"op": "line", "start": [0, 0], "end": [1, 0]}]))
    assert not result["ok"] and result["outcome_unknown"]
    assert len(result["handles"]) == 1 and not result["rollback_submitted"]
    assert result["error"]["details"]["stage"] == "end_undo_mark"


@pytest.mark.parametrize("explicitly_blocked", [True, False])
def test_undo_delivery_distinguishes_rejection_from_unknown_submission(explicitly_blocked):
    ctrl = FakeController(fail_at=1)

    def refuse_or_lose_reply():
        details = {"submitted": False} if explicitly_blocked else {"outcome_unknown": True}
        raise CadError(ErrorCode.TIMEOUT, "undo failed", details=details)

    ctrl.undo_last_group = refuse_or_lose_reply
    result = execute_ops(ctrl, _ops(2))
    assert not result["ok"]
    assert result["rollback_submitted"] is (False if explicitly_blocked else None)
    assert result["rolled_back"] is (False if explicitly_blocked else None)
    assert result["handles"] == (["H000"] if explicitly_blocked else [])
    assert result["error"]["details"]["stage"] == "rollback"
    assert result["error"]["details"]["rollback_submitted"] is result["rollback_submitted"]
