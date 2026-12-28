"""结构化错误，区分可重试的读取故障和可能已经生效的写入。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """错误分类。值会原样出现在返回给模型的 JSON 里。"""

    CAD_NOT_RUNNING = "CAD_NOT_RUNNING"
    NO_DOCUMENT = "NO_DOCUMENT"
    READ_ONLY = "READ_ONLY"
    COM_BUSY = "COM_BUSY"
    COM_DISCONNECTED = "COM_DISCONNECTED"
    COM_ERROR = "COM_ERROR"
    INVALID_ARGS = "INVALID_ARGS"
    ENTITY_NOT_FOUND = "ENTITY_NOT_FOUND"
    TIMEOUT = "TIMEOUT"
    CAPTURE_FAILED = "CAPTURE_FAILED"
    IO_ERROR = "IO_ERROR"
    BATCH_FAILED = "BATCH_FAILED"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    MODEL_GENERATION_FAILED = "MODEL_GENERATION_FAILED"
    MODEL_VALIDATION_FAILED = "MODEL_VALIDATION_FAILED"
    INTERNAL = "INTERNAL"


class CadError(Exception):
    """带结构化上下文的错误，可直接序列化给模型。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        hint: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload

    def __repr__(self) -> str:  # pragma: no cover - 仅用于调试
        return f"CadError({self.code.value}: {self.message})"


# --------------------------------------------------------------------------
# HRESULT 分类
# --------------------------------------------------------------------------
#
# 注意：参考实现的可重试集合里写着
#     -2147418111,  # RPC_E_SERVERCALL_RETRYLATER (0x8001010A)
# 但 -2147418111 实际是 0x80010001 = RPC_E_CALL_REJECTED。
# 真正的 RPC_E_SERVERCALL_RETRYLATER (0x8001010A) 对应 -2147417846，
# **不在**它的集合里——也就是说，它文档里反复抱怨的那个错误恰恰从不触发重试。
# 下面按 HRESULT 十六进制值列出，避免再次弄错符号。

RPC_E_CALL_REJECTED = 0x80010001  # 调用被拒（对方在处理别的调用）
RPC_E_CANTCALLOUT_ININPUTSYNCCALL = 0x80010003
RPC_E_CALL_CANCELED = 0x80010004
RPC_E_SERVERCALL_RETRYLATER = 0x8001010A  # CAD 正忙，稍后重试 —— 最高频
RPC_E_SERVERCALL_REJECTED = 0x8001010B
RPC_E_TIMEOUT = 0x8001011F
RPC_S_CALL_FAILED = 0x800706BE  # 远程过程调用失败，多见于 CAD 卡顿
RPC_S_SERVER_UNAVAILABLE = 0x800706BA  # CAD 已退出/崩溃
RPC_E_DISCONNECTED = 0x80010108  # 被调用方已断开
CO_E_OBJNOTCONNECTED = 0x800401FD
DISP_E_EXCEPTION = 0x80020009  # 外壳异常，真实错误码在 excepinfo 里

#: 瞬态错误——原样重试有意义
RETRYABLE_HRESULTS: frozenset[int] = frozenset(
    {
        RPC_E_CALL_REJECTED,
        RPC_E_CANTCALLOUT_ININPUTSYNCCALL,
        RPC_E_CALL_CANCELED,
        RPC_E_SERVERCALL_RETRYLATER,
        RPC_E_SERVERCALL_REJECTED,
        RPC_E_TIMEOUT,
        RPC_S_CALL_FAILED,
    }
)

#: 连接已死——重试无意义，必须重新连接 CAD
DISCONNECT_HRESULTS: frozenset[int] = frozenset(
    {
        RPC_S_SERVER_UNAVAILABLE,
        RPC_E_DISCONNECTED,
        CO_E_OBJNOTCONNECTED,
    }
)

_HRESULT_NAMES: dict[int, str] = {
    RPC_E_CALL_REJECTED: "RPC_E_CALL_REJECTED",
    RPC_E_CANTCALLOUT_ININPUTSYNCCALL: "RPC_E_CANTCALLOUT_ININPUTSYNCCALL",
    RPC_E_CALL_CANCELED: "RPC_E_CALL_CANCELED",
    RPC_E_SERVERCALL_RETRYLATER: "RPC_E_SERVERCALL_RETRYLATER",
    RPC_E_SERVERCALL_REJECTED: "RPC_E_SERVERCALL_REJECTED",
    RPC_E_TIMEOUT: "RPC_E_TIMEOUT",
    RPC_S_CALL_FAILED: "RPC_S_CALL_FAILED",
    RPC_S_SERVER_UNAVAILABLE: "RPC_S_SERVER_UNAVAILABLE",
    RPC_E_DISCONNECTED: "RPC_E_DISCONNECTED",
    CO_E_OBJNOTCONNECTED: "CO_E_OBJNOTCONNECTED",
    DISP_E_EXCEPTION: "DISP_E_EXCEPTION",
}


def to_unsigned(hresult: int) -> int:
    """把 pywin32 给的有符号 HRESULT 归一化成无符号形式。"""
    return hresult & 0xFFFFFFFF


def hresult_name(hresult: int) -> str:
    return _HRESULT_NAMES.get(to_unsigned(hresult), f"0x{to_unsigned(hresult):08X}")


def extract_hresults(exc: BaseException) -> list[int]:
    """从异常里挖出所有候选 HRESULT（无符号）。

    pywin32 的 com_error 形态不统一：可能有 .hresult 属性，也可能只有
    args=(hresult, strerror, excepinfo, argerr)。当外层是 DISP_E_EXCEPTION
    时，真正的错误码藏在 excepinfo[5]（scode）里，必须一并取出。
    """
    codes: list[int] = []

    hr = getattr(exc, "hresult", None)
    args: tuple[Any, ...] = exc.args or ()
    if hr is None and args and isinstance(args[0], int):
        hr = args[0]
    if isinstance(hr, int):
        codes.append(to_unsigned(hr))

    excepinfo = getattr(exc, "excepinfo", None)
    if excepinfo is None and len(args) >= 3:
        excepinfo = args[2]
    if isinstance(excepinfo, (tuple, list)) and len(excepinfo) >= 6:
        scode = excepinfo[5]
        if isinstance(scode, int):
            codes.append(to_unsigned(scode))

    return codes


def is_dispatch_hiccup(exc: BaseException) -> bool:
    """pywin32 晚绑定分发的瞬态失败。

    late-bound 的 CDispatch.__getattr__ 会先调 GetIDsOfNames 解析属性名；CAD 正忙
    （执行命令、切换文档、加载插件）时这一步可能失败，而 pywin32 的 dynamic.py 把它
    转成 AttributeError，**丢掉了 HRESULT**，于是看不出是"忙"还是"没这个属性"。

    实测：AutoCAD 仍在运行且响应正常，`app.Documents` 却抛
    `AttributeError: AutoCAD.Application.Documents`；稍后重试即成功。

    本项目访问的属性名全是硬编码的合法 CAD API，所以这里判定为"暂时取不到"而非
    "不存在"是安全的。真的写错了属性名，重试几次后仍会失败，且原始文本保留在
    message 里，照样能一眼看出来。
    """
    return isinstance(exc, AttributeError)


def is_retryable(exc: BaseException) -> bool:
    if is_dispatch_hiccup(exc):
        return True
    return any(code in RETRYABLE_HRESULTS for code in extract_hresults(exc))


def is_disconnect(exc: BaseException) -> bool:
    return any(code in DISCONNECT_HRESULTS for code in extract_hresults(exc))


def classify(exc: BaseException, *, context: str = "") -> CadError:
    """把任意异常翻译成带建议的 CadError。"""
    if isinstance(exc, CadError):
        return exc

    codes = extract_hresults(exc)
    names = [hresult_name(c) for c in codes]
    where = f"{context}: " if context else ""

    if is_disconnect(exc):
        return CadError(
            ErrorCode.COM_DISCONNECTED,
            f"{where}与 CAD 的连接已断开（{', '.join(names) or exc}）",
            retryable=False,
            hint="CAD 连接已断开。请重启 MCP 会话，再用 cad_connect 确认目标窗口与图纸。",
            details={"hresults": names},
        )

    if is_dispatch_hiccup(exc):
        return CadError(
            ErrorCode.COM_BUSY,
            f"{where}COM 属性暂时取不到（{exc}）",
            retryable=True,
            hint="CAD 正忙于其他事（执行命令、切换文档、加载插件），稍后重试即可。"
            "若反复失败，请确认该属性在当前 CAD 版本上确实存在。",
            details={"attribute_error": str(exc)},
        )

    if is_retryable(exc):
        return CadError(
            ErrorCode.COM_BUSY,
            f"{where}CAD 正忙，调用被拒（{', '.join(names) or exc}）",
            retryable=True,
            hint="CAD 端可能有未结束的命令或模态对话框。等待片刻后重试；"
            "若持续失败，请检查 CAD 窗口是否停在命令行提示或弹窗上。",
            details={"hresults": names},
        )

    return CadError(
        ErrorCode.COM_ERROR,
        f"{where}{exc}",
        retryable=False,
        hint="COM 调用被 CAD 拒绝，通常是参数不合法（如半径为 0、点重合、图层名非法）。",
        details={"hresults": names} if names else {},
    )
