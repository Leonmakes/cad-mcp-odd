"""通过 PrintWindow 获取绘图区或整个 CAD 主窗口的 PNG。

独立弹窗可能不在截图内。整窗采集允许命令阻塞时检查窗口，此时无法核实当前图纸。
"""

from __future__ import annotations

import base64
import ctypes
import io
import logging
import struct
from contextlib import ExitStack
from ctypes import wintypes
from typing import Any, Literal

from PIL import Image

from .config import CaptureConfig
from .errors import CadError, ErrorCode

try:  # pragma: no cover
    import win32gui
    import win32process
except ImportError:  # pragma: no cover
    win32gui = win32process = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: MFC MDI 应用里承载文档视图的子窗口类名。AutoCAD / 浩辰 / 中望 都用这个。
_DRAWING_AREA_CLASS = "MDIClient"

#: PW_RENDERFULLCONTENT —— 对 GPU 合成的窗口也能抓到内容
_PW_RENDERFULLCONTENT = 2

#: 灰度极差小于这个值就认为是空白帧（抓到了纯色/黑屏）
_BLANK_THRESHOLD = 8


def window_target(controller: Any) -> tuple[int, int]:
    """Resolve on the COM worker while idle; keep only native integers."""
    hwnd = int(controller.app.HWND)
    if not win32gui.IsWindow(hwnd):
        raise RuntimeError("CAD 窗口不存在")
    return hwnd, int(win32process.GetWindowThreadProcessId(hwnd)[1])


def capture_window_target(target: tuple[int, int], config: CaptureConfig) -> dict[str, Any]:
    """Read-only full-window evidence, independent of a blocked COM worker.

    This verifies the window/process, not the active document. It never zooms.
    """
    hwnd, pid = target
    try:
        if not win32gui.IsWindow(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            raise RuntimeError("已连接的 CAD 窗口已失效，请重新连接")
        raw = _grab_hwnd(hwnd, scope="window")
        result = _encode(raw, config, "window")
        if result.pop("_blank", False):
            raise RuntimeError("抓到空白帧")
        result.update(hwnd=hwnd, process_id=pid, document_verified=False, com_independent=True)
        return result
    except Exception as exc:
        raise CadError(
            ErrorCode.CAPTURE_FAILED,
            f"无法截取 CAD 主窗口: {exc}",
            hint="确认原 CAD 窗口仍存在且未最小化；截图不保证包含独立弹窗。",
        ) from exc


def capture(controller: Any, config: CaptureConfig) -> dict[str, Any]:
    """截取视图或 CAD 主窗口，返回图片及 method、scope 等元数据。"""
    controller.require_doc()

    if config.zoom_extents_first:
        try:
            controller.zoom_extents()
        except CadError as exc:
            logger.debug("截图前 ZoomExtents 失败，继续: %s", exc.message)

    errors: list[str] = []
    try:
        raw = _grab_window(controller, scope=config.scope)
    except Exception as exc:  # noqa: BLE001 - 统一转成结构化截图错误
        logger.debug("窗口截图失败: %s", exc)
        errors.append(f"window: {exc}")
    else:
        if not raw:
            errors.append("window: 未产生图像数据")
        else:
            encoded = _encode(raw, config, "window")
            if encoded.pop("_blank", False):
                errors.append("window: 抓到空白帧")
            else:
                return encoded

    raise CadError(
        ErrorCode.CAPTURE_FAILED,
        "无法截取 CAD 视图",
        hint=(
            "确认 CAD 窗口未最小化且当前有活动文档；可尝试恢复窗口、切换视图或调整"
            "硬件加速后重试。为避免占死 COM 工作线程，Document.Export 截图已禁用。"
        ),
        details={"attempts": errors},
    )


# --------------------------------------------------------------------------
# 抓取窗口像素
# --------------------------------------------------------------------------
def _grab_window(controller: Any, *, scope: Literal["drawing", "window"] = "drawing") -> Image.Image:
    if win32gui is None:  # pragma: no cover
        raise RuntimeError("pywin32 的 GUI 模块不可用")

    hwnd = controller._get(controller.app, "HWND")
    if not hwnd:
        raise RuntimeError("无法取得 CAD 窗口句柄 (HWND)")
    hwnd = int(hwnd)

    return _grab_hwnd(hwnd, scope=scope)


def _grab_hwnd(hwnd: int, *, scope: Literal["drawing", "window"]) -> Image.Image:

    if win32gui.IsIconic(hwnd):
        raise RuntimeError("CAD 窗口已最小化，抓不到内容")

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError(f"CAD 窗口尺寸无效: {width}x{height}")

    crop = None
    if scope == "drawing":
        crop = _drawing_area_box(hwnd, (left, top, right, bottom))
        if not crop:
            raise RuntimeError("无法定位绘图区，未截取整窗。如需整个 CAD 窗口请显式设置 scope=window")
    img = _print_window(hwnd, width, height)
    return img.crop(crop) if crop else img


def _render_window(hwnd: int, dc: int) -> None:
    print_window = ctypes.WinDLL("user32").PrintWindow
    print_window.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    print_window.restype = wintypes.BOOL
    if not print_window(hwnd, dc, _PW_RENDERFULLCONTENT):
        raise RuntimeError("PrintWindow 调用失败")


def _read_bitmap(dc: int, bitmap: int, width: int, height: int) -> Image.Image:
    # BITMAPINFOHEADER，负高度指定自上而下的 32 位 BI_RGB，禁用调色板。
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    info = ctypes.create_string_buffer(header, 44)
    bits = ctypes.create_string_buffer(width * height * 4)
    get_dibits = ctypes.WinDLL("gdi32").GetDIBits
    get_dibits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    get_dibits.restype = ctypes.c_int
    if get_dibits(dc, bitmap, 0, height, bits, info, 0) != height:
        raise RuntimeError("GetDIBits 未返回完整图像")
    return Image.frombytes("RGB", (width, height), bits.raw, "raw", "BGRX", 0, 1)


def _print_window(hwnd: int, width: int, height: int) -> Image.Image:
    # 窗口 DC 属于宿主，仅 ReleaseDC。自己创建的内存 DC 才能 DeleteDC。
    with ExitStack() as cleanup:
        win_dc = win32gui.GetWindowDC(hwnd)
        cleanup.callback(win32gui.ReleaseDC, hwnd, win_dc)
        mem_dc = win32gui.CreateCompatibleDC(win_dc)
        cleanup.callback(win32gui.DeleteDC, mem_dc)
        bitmap = win32gui.CreateCompatibleBitmap(win_dc, width, height)
        cleanup.callback(win32gui.DeleteObject, bitmap)
        previous = win32gui.SelectObject(mem_dc, bitmap)
        try:
            _render_window(hwnd, mem_dc)
        finally:
            # 读取位图和释放它之前都必须取消选中。
            win32gui.SelectObject(mem_dc, previous)
        return _read_bitmap(win_dc, bitmap, width, height)


def _drawing_area_box(hwnd: int, window_rect: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """找到绘图区子窗口，换算成主窗口截图内的裁剪框。

    去掉功能区/选项板/命令行后，同样的像素预算能看清更多图形细节。
    找不到就返回 None，由调用方报告绘图区不可用。
    """
    found: list[tuple[int, int, int, int]] = []

    def _visit(child: int, _: Any) -> bool:
        try:
            if win32gui.GetClassName(child) == _DRAWING_AREA_CLASS:
                found.append(win32gui.GetWindowRect(child))
        except Exception:  # noqa: BLE001 - 枚举中的单个窗口失败可忽略
            pass
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _visit, None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("枚举子窗口失败: %s", exc)
        return None

    if not found:
        return None

    # 多文档时取面积最大的那个
    left, top, right, bottom = max(found, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
    win_left, win_top, win_right, win_bottom = window_rect
    box = (
        max(0, left - win_left),
        max(0, top - win_top),
        min(win_right - win_left, right - win_left),
        min(win_bottom - win_top, bottom - win_top),
    )
    if box[2] - box[0] < 100 or box[3] - box[1] < 100:
        return None
    return box


# --------------------------------------------------------------------------
# 编码
# --------------------------------------------------------------------------
def _encode(raw: bytes | Image.Image, config: CaptureConfig, method: str) -> dict[str, Any]:
    """统一转 PNG 并按长边上限缩放——图片直接进模型上下文，越小越省。"""
    img: Image.Image = Image.open(io.BytesIO(raw)) if isinstance(raw, bytes) else raw
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    blank = _looks_blank(img)

    longest = max(img.size)
    if longest > config.max_pixels:
        scale = config.max_pixels / longest
        img = img.resize(
            (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
            Image.Resampling.LANCZOS,
        )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return {
        "data": base64.b64encode(buf.getvalue()).decode("ascii"),
        "mime_type": "image/png",
        "width": img.width,
        "height": img.height,
        "method": method,
        "scope": config.scope,
        "_blank": blank,
    }


def _looks_blank(img: Image.Image) -> bool:
    """纯色帧判定。PrintWindow 在部分显卡设置下会返回全黑，必须能识别出来。"""
    try:
        low, high = img.convert("L").getextrema()
        if not (isinstance(low, (int, float)) and isinstance(high, (int, float))):
            return True
        return (high - low) < _BLANK_THRESHOLD
    except Exception:  # noqa: BLE001
        return False
