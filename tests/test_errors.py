"""错误分类测试 —— 不需要安装 CAD。"""

from __future__ import annotations

import pytest

from cad_mcp_odd.errors import (
    CO_E_OBJNOTCONNECTED,
    DISP_E_EXCEPTION,
    RETRYABLE_HRESULTS,
    RPC_E_CALL_REJECTED,
    RPC_E_SERVERCALL_RETRYLATER,
    RPC_S_SERVER_UNAVAILABLE,
    CadError,
    ErrorCode,
    classify,
    extract_hresults,
    hresult_name,
    is_disconnect,
    is_retryable,
    to_unsigned,
)


class FakeComError(Exception):
    """模拟 pywin32 的 com_error：args=(hresult, strerror, excepinfo, argerr)。"""

    def __init__(self, hresult: int, excepinfo=None):
        super().__init__(hresult, "COM 错误", excepinfo, None)
        self.hresult = hresult
        self.excepinfo = excepinfo


def _signed(unsigned: int) -> int:
    """转成 pywin32 实际给出的有符号形式。"""
    return unsigned - 0x100000000 if unsigned > 0x7FFFFFFF else unsigned


def test_signed_hresult_roundtrip():
    assert to_unsigned(_signed(RPC_E_SERVERCALL_RETRYLATER)) == RPC_E_SERVERCALL_RETRYLATER
    assert to_unsigned(-2147418111) == RPC_E_CALL_REJECTED


def test_reference_implementation_missed_retrylater():
    """回归：参考实现把 -2147418111 注释成 RPC_E_SERVERCALL_RETRYLATER，实际是
    RPC_E_CALL_REJECTED；真正的 0x8001010A 是 -2147417846，不在它的重试集合里。
    两个都必须可重试。"""
    assert _signed(RPC_E_SERVERCALL_RETRYLATER) == -2147417846
    assert RPC_E_SERVERCALL_RETRYLATER in RETRYABLE_HRESULTS
    assert RPC_E_CALL_REJECTED in RETRYABLE_HRESULTS
    assert is_retryable(FakeComError(_signed(RPC_E_SERVERCALL_RETRYLATER)))


def test_retryable_detection():
    assert is_retryable(FakeComError(_signed(RPC_E_CALL_REJECTED)))
    assert not is_retryable(FakeComError(_signed(0x80070057)))  # E_INVALIDARG
    assert not is_retryable(ValueError("普通异常"))


def test_disconnect_detection():
    assert is_disconnect(FakeComError(_signed(RPC_S_SERVER_UNAVAILABLE)))
    assert is_disconnect(FakeComError(_signed(CO_E_OBJNOTCONNECTED)))
    assert not is_disconnect(FakeComError(_signed(RPC_E_SERVERCALL_RETRYLATER)))


def test_extract_scode_from_excepinfo():
    """DISP_E_EXCEPTION 只是外壳，真实错误码藏在 excepinfo[5]。"""
    excepinfo = (0, "AutoCAD", "描述", "", 0, _signed(RPC_E_SERVERCALL_RETRYLATER))
    exc = FakeComError(_signed(DISP_E_EXCEPTION), excepinfo)
    codes = extract_hresults(exc)
    assert DISP_E_EXCEPTION in codes
    assert RPC_E_SERVERCALL_RETRYLATER in codes
    assert is_retryable(exc)


def test_classify_produces_actionable_error():
    err = classify(FakeComError(_signed(RPC_E_SERVERCALL_RETRYLATER)), context="绘制圆")
    assert err.code is ErrorCode.COM_BUSY
    assert err.retryable is True
    assert err.hint  # 必须给模型下一步建议
    assert "绘制圆" in err.message

    dead = classify(FakeComError(_signed(RPC_S_SERVER_UNAVAILABLE)))
    assert dead.code is ErrorCode.COM_DISCONNECTED
    assert dead.retryable is False


def test_dispatch_attribute_error_is_treated_as_transient():
    """回归：AutoCAD 仍在运行且响应正常时，app.Documents 抛出
    `AttributeError: AutoCAD.Application.Documents`——pywin32 晚绑定分发把
    GetIDsOfNames 的失败转成了 AttributeError 并丢掉了 HRESULT。稍后重试即成功，
    所以必须判成可重试，而不是永久失败。"""
    exc = AttributeError("AutoCAD.Application.Documents")
    assert is_retryable(exc)

    err = classify(exc, context="读取文档集合")
    assert err.code is ErrorCode.COM_BUSY
    assert err.retryable is True
    # 原始文本要保留，属性名真写错了也能一眼看出来
    assert "AutoCAD.Application.Documents" in err.message


def test_ordinary_exceptions_stay_non_retryable():
    assert not is_retryable(ValueError("参数不对"))
    assert not is_retryable(TypeError("类型不对"))


def test_classify_passes_through_cad_error():
    original = CadError(ErrorCode.INVALID_ARGS, "半径必须大于 0")
    assert classify(original) is original


def test_error_serialisation_shape():
    payload = CadError(ErrorCode.COM_BUSY, "忙", retryable=True, hint="稍后重试", details={"a": 1}).to_dict()
    assert payload == {
        "code": "COM_BUSY",
        "message": "忙",
        "retryable": True,
        "hint": "稍后重试",
        "details": {"a": 1},
    }


def test_hresult_name_lookup():
    assert hresult_name(_signed(RPC_E_SERVERCALL_RETRYLATER)) == "RPC_E_SERVERCALL_RETRYLATER"
    assert hresult_name(0x12345678) == "0x12345678"


@pytest.mark.parametrize("bad", [None, "字符串", 3.14])
def test_extract_survives_junk(bad):
    exc = Exception(bad)
    assert extract_hresults(exc) == []
