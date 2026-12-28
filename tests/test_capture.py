"""截图编码测试 —— 用合成图像，不需要 CAD。"""

from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cad_mcp_odd import capture as capture_mod
from cad_mcp_odd.capture import _encode, _looks_blank
from cad_mcp_odd.config import CaptureConfig
from cad_mcp_odd.errors import CadError, ErrorCode

Image = pytest.importorskip("PIL.Image", reason="需要 Pillow")


def _png(size, color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _with_content(size) -> bytes:
    img = Image.new("RGB", size, (10, 10, 10))
    for x in range(0, size[0], 7):  # 画点东西，避免被判为空白
        for y in range(0, size[1], 7):
            img.putpixel((x, y), (250, 250, 250))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_oversized_capture_is_downscaled():
    """图片直接进模型上下文，必须按长边上限压下来。"""
    cfg = CaptureConfig(max_pixels=800)
    out = _encode(_with_content((3200, 1600)), cfg, "window")

    assert max(out["width"], out["height"]) == 800
    assert out["width"] / out["height"] == pytest.approx(2.0, rel=0.01)
    assert out["mime_type"] == "image/png"


def test_small_capture_is_not_upscaled():
    out = _encode(_with_content((640, 480)), CaptureConfig(max_pixels=1400), "window")
    assert (out["width"], out["height"]) == (640, 480)


def test_output_is_valid_base64_png():
    out = _encode(_with_content((200, 100)), CaptureConfig(), "window")
    decoded = base64.b64decode(out["data"])
    assert decoded[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(io.BytesIO(decoded)).size == (200, 100)


def test_bmp_input_is_converted_to_png():
    """即使底层截图源给出 BMP，返回模型前也必须统一成 PNG。"""
    buf = io.BytesIO()
    Image.new("RGB", (120, 90), (30, 60, 90)).save(buf, format="BMP")
    out = _encode(buf.getvalue(), CaptureConfig(), "export")

    assert out["mime_type"] == "image/png"
    assert base64.b64decode(out["data"])[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("color", [(0, 0, 0), (255, 255, 255), (33, 40, 48)])
def test_uniform_frame_detected_as_blank(color):
    """PrintWindow 在某些显卡设置下会返回全黑帧，必须识别并明确报错。"""
    assert _looks_blank(Image.open(io.BytesIO(_png((300, 200), color))))


def test_frame_with_geometry_is_not_blank():
    assert not _looks_blank(Image.open(io.BytesIO(_with_content((300, 200)))))


def test_blank_flag_is_stripped_from_the_payload():
    """_blank 是内部回退信号，不能泄漏到返回给模型的结果里。"""
    out = _encode(_png((100, 100), (0, 0, 0)), CaptureConfig(), "window")
    assert out.pop("_blank") is True
    assert set(out) == {"data", "mime_type", "width", "height", "method", "scope"}
    assert out["scope"] == "drawing"


def test_unsafe_document_export_method_is_rejected_by_config():
    """已知可能永久挂起的 Document.Export 不得再成为可配置截图路径。"""
    with pytest.raises(ValidationError):
        CaptureConfig(method="export")


def test_blank_window_capture_fails_without_falling_back_to_export(monkeypatch):
    class FakeController:
        def require_doc(self):
            return object()

        def zoom_extents(self):
            return None

    monkeypatch.setattr(capture_mod, "_grab_window", lambda controller, **kwargs: _png((200, 100), (0, 0, 0)))

    with pytest.raises(CadError) as exc:
        capture_mod.capture(FakeController(), CaptureConfig())

    assert exc.value.code is ErrorCode.CAPTURE_FAILED
    assert "Document.Export" in exc.value.hint


@pytest.mark.parametrize("scope, expected_size", [("drawing", (300, 200)), ("window", (800, 600))])
def test_capture_scope_controls_cropping_and_reports_metadata(monkeypatch, scope, expected_size):
    """Full-window tests keep command-line chrome; drawing tests retain legacy cropping."""
    fake_gui = SimpleNamespace(
        IsIconic=lambda hwnd: False,
        GetWindowRect=lambda hwnd: (10, 20, 810, 620),
    )
    crop_calls = []

    def drawing_area(hwnd, rect):
        crop_calls.append((hwnd, rect))
        return (100, 150, 400, 350)

    controller = SimpleNamespace(
        app=SimpleNamespace(HWND=123),
        _get=lambda obj, prop: getattr(obj, prop),
        require_doc=lambda: object(),
        zoom_extents=lambda: pytest.fail("zoom_extents=False must preserve test view"),
    )
    monkeypatch.setattr(capture_mod, "win32gui", fake_gui)
    monkeypatch.setattr(capture_mod, "_drawing_area_box", drawing_area)
    monkeypatch.setattr(
        capture_mod,
        "_print_window",
        lambda hwnd, width, height: Image.open(io.BytesIO(_with_content((width, height)))),
    )

    result = capture_mod.capture(controller, CaptureConfig(scope=scope, zoom_extents_first=False))

    assert result["scope"] == scope
    assert (result["width"], result["height"]) == expected_size
    assert Image.open(io.BytesIO(base64.b64decode(result["data"]))).size == expected_size
    assert len(crop_calls) == (1 if scope == "drawing" else 0)


def test_capture_scope_rejects_unsupported_values():
    with pytest.raises(ValidationError):
        CaptureConfig(scope="desktop")


def test_cached_window_capture_uses_only_native_target_and_marks_document_unverified(monkeypatch):
    """A busy COM apartment must not prevent native-window evidence capture."""
    monkeypatch.setattr(capture_mod, "win32gui", SimpleNamespace(IsWindow=lambda hwnd: hwnd == 123))
    monkeypatch.setattr(
        capture_mod, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (9, 456))
    )
    calls = []

    def grab(hwnd, *, scope):
        calls.append((hwnd, scope))
        return _with_content((640, 480))

    monkeypatch.setattr(capture_mod, "_grab_hwnd", grab)
    monkeypatch.setattr(capture_mod, "_grab_window", lambda *args, **kwargs: pytest.fail("COM path used"))
    result = capture_mod.capture_window_target(
        (123, 456), CaptureConfig(scope="window", zoom_extents_first=False)
    )

    assert calls == [(123, "window")]
    assert result["document_verified"] is False
    assert result["com_independent"] is True
    assert result["hwnd"] == 123
    assert result["process_id"] == 456
    assert result["scope"] == "window"
    assert "_blank" not in result


@pytest.mark.parametrize("exists, actual_pid", [(False, 456), (True, 999)])
def test_cached_window_capture_rejects_destroyed_or_reused_window(monkeypatch, exists, actual_pid):
    monkeypatch.setattr(capture_mod, "win32gui", SimpleNamespace(IsWindow=lambda hwnd: exists))
    monkeypatch.setattr(
        capture_mod, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (9, actual_pid))
    )
    monkeypatch.setattr(
        capture_mod, "_grab_hwnd", lambda *args, **kwargs: pytest.fail("Stale window captured")
    )

    with pytest.raises(CadError) as exc:
        capture_mod.capture_window_target((123, 456), CaptureConfig(scope="window"))

    assert exc.value.code is ErrorCode.CAPTURE_FAILED
    assert "失效" in exc.value.message


def test_cached_window_capture_rejects_blank_frame(monkeypatch):
    monkeypatch.setattr(capture_mod, "win32gui", SimpleNamespace(IsWindow=lambda hwnd: True))
    monkeypatch.setattr(
        capture_mod, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (9, 456))
    )
    monkeypatch.setattr(capture_mod, "_grab_hwnd", lambda *args, **kwargs: _png((200, 100), (0, 0, 0)))

    with pytest.raises(CadError) as exc:
        capture_mod.capture_window_target((123, 456), CaptureConfig(scope="window"))

    assert exc.value.code is ErrorCode.CAPTURE_FAILED
    assert "空白帧" in exc.value.message


def test_missing_drawing_crop_never_leaks_a_full_window(monkeypatch):
    gui = SimpleNamespace(IsIconic=lambda hwnd: False, GetWindowRect=lambda hwnd: (0, 0, 500, 500))
    ctrl = SimpleNamespace(app=SimpleNamespace(HWND=123), _get=getattr, require_doc=lambda: True)
    monkeypatch.setattr(capture_mod, "win32gui", gui)
    monkeypatch.setattr(capture_mod, "_drawing_area_box", lambda *args: None)
    monkeypatch.setattr(
        capture_mod, "_print_window", lambda *args: Image.open(io.BytesIO(_with_content((500, 500))))
    )
    with pytest.raises(CadError) as exc:
        capture_mod.capture(ctrl, CaptureConfig(scope="drawing", zoom_extents_first=False))
    assert exc.value.code == ErrorCode.CAPTURE_FAILED


@pytest.mark.parametrize("failure", [None, "allocate", "print", "read"])
def test_gdi_handles_are_released_in_reverse_order_even_after_failure(monkeypatch, failure):
    events = []

    def draw(*args):
        events.append("print")
        if failure == "print":
            raise RuntimeError(failure)

    def read(*args):
        events.append("read")
        if failure == "read":
            raise RuntimeError(failure)
        return Image.new("RGB", (110, 100))

    def allocate(*args):
        if failure == "allocate":
            raise RuntimeError(failure)
        return 100

    def select(dc, obj):
        assert dc == 2
        events.append(f"select-{obj}")
        return 99 if obj == 100 else 100

    gui = SimpleNamespace(
        GetWindowDC=lambda hwnd: 1,
        CreateCompatibleDC=lambda dc: 2,
        CreateCompatibleBitmap=allocate,
        SelectObject=select,
        DeleteObject=lambda obj: events.append(f"delete-{obj}"),
        DeleteDC=lambda dc: events.append(f"dc-{dc}"),
        ReleaseDC=lambda hwnd, dc: events.append(f"release-{hwnd}-{dc}"),
    )
    monkeypatch.setattr(capture_mod, "win32gui", gui)
    monkeypatch.setattr(capture_mod, "_render_window", draw, raising=False)
    monkeypatch.setattr(capture_mod, "_read_bitmap", read, raising=False)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            capture_mod._print_window(7, 110, 100)
    else:
        assert capture_mod._print_window(7, 110, 100).size == (110, 100)
    expected = ["dc-2", "release-7-1"]
    if failure != "allocate":
        expected = (
            ["select-100", "print", "select-99"]
            + ([] if failure == "print" else ["read"])
            + ["delete-100"]
            + expected
        )
    assert events == expected


def test_native_bitmap_uses_top_down_bgr_and_handles_wider_than_32_bits(monkeypatch):
    import ctypes
    import struct
    from unittest.mock import Mock

    def get(dc, bmp, start, count, dest, header, mode):
        assert struct.unpack("<IiiHH", header.raw[:16]) == (40, 1, -2, 1, 32)
        dest.raw = bytes([0, 0, 255, 0, 255, 0, 0, 0])
        return count

    api = SimpleNamespace(GetDIBits=Mock(side_effect=get), PrintWindow=Mock(return_value=1))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: api, raising=False)
    capture_mod._render_window(1, 2)
    image = capture_mod._read_bitmap(1, 2, 1, 2)
    assert image.getpixel((0, 0)) == (255, 0, 0)
    assert image.getpixel((0, 1)) == (0, 0, 255)
    assert ctypes.sizeof(api.PrintWindow.argtypes[0]) == ctypes.sizeof(ctypes.c_void_p)
