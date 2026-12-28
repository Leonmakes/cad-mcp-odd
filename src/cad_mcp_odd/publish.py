"""布局、前台打印与图纸系统变量。通过 STA 访问宿主并回读关键设置。"""

from __future__ import annotations

import logging
import math
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from .errors import CadError, ErrorCode
from .outputs import output_path, staged_output

logger = logging.getLogger(__name__)

#: AcPlotType
PLOT_DISPLAY = 0
PLOT_EXTENTS = 1
PLOT_LIMITS = 2
PLOT_LAYOUT = 5

_PLOT_AREAS = {
    "display": PLOT_DISPLAY,
    "extents": PLOT_EXTENTS,
    "limits": PLOT_LIMITS,
    "layout": PLOT_LAYOUT,
}

#: AcPlotScale: 0 = 布满图纸
SCALE_TO_FIT = 0

#: 已知好用的 PDF 打印配置，优先精确匹配
KNOWN_PDF_CONFIGS = (
    "DWG To PDF.pc3",
    "AutoCAD PDF (General Documentation).pc3",
)


def list_plot_configs(ctrl: Any) -> dict[str, Any]:
    """列出 CAD 里所有可用的打印设备/配置。

    不要硬编码设备名：实测一台装了 T20天正 的机器上根本没有 `DWG To PDF.pc3`，
    却有 `输出PDF.pc3`、`Microsoft Print to PDF`、`导出为WPS PDF` 等 16 个设备。
    """
    doc = ctrl.require_doc()
    layout = ctrl._retry(lambda: doc.ActiveLayout, label="读取当前布局")
    try:
        devices = list(layout.GetPlotDeviceNames())
    except Exception as exc:  # noqa: BLE001
        raise CadError(
            ErrorCode.COM_ERROR,
            f"读取打印设备列表失败: {exc}",
            hint="确认 CAD 的打印配置正常（可在 CAD 里执行 PLOT 命令验证）。",
        ) from exc

    return {
        "current": ctrl._get(layout, "ConfigName", ""),
        "devices": devices,
        "pdf_candidates": _rank_pdf_devices(devices),
    }


def _rank_pdf_devices(devices: list[str]) -> list[str]:
    """从设备列表里挑出能出 PDF 的，按可靠性排序。

    `.pc3` 是 CAD 自己的打印配置文件，PlotToFile 走它最稳；系统打印机（如
    Microsoft Print to PDF）可能弹保存对话框，放最后。
    """
    known, pc3_pdf, other_pdf = [], [], []
    for name in devices:
        lowered = name.lower()
        if name in KNOWN_PDF_CONFIGS:
            known.append(name)
        elif "pdf" in lowered and lowered.endswith(".pc3"):
            pc3_pdf.append(name)
        elif "pdf" in lowered:
            other_pdf.append(name)
    return known + pc3_pdf + other_pdf


#: 图形单位 INSUNITS 取值
INSUNITS_NAMES = {
    0: "无单位",
    1: "英寸",
    2: "英尺",
    4: "毫米",
    5: "厘米",
    6: "米",
    9: "微米",
}

#: 长度单位格式 LUNITS
LUNITS_NAMES = {1: "科学", 2: "小数", 3: "工程", 4: "建筑", 5: "分数"}


# ==========================================================================
# 布局
# ==========================================================================
def list_layouts(ctrl: Any) -> list[dict[str, Any]]:
    """列出所有布局（图纸空间）。Model 也算一个布局。"""
    doc = ctrl.require_doc()
    layouts = ctrl._retry(lambda: doc.Layouts, label="读取布局集合")
    active = ctrl._retry(lambda: doc.ActiveLayout.Name, label="读取当前布局名")
    result = []
    for layout in ctrl.collection(layouts, "布局"):
        name = ctrl._required(layout, "Name", "读取布局名")
        result.append(
            {
                "name": name,
                "active": name == active,
                "is_model": ctrl._required(layout, "ModelType", "读取布局类型"),
                "plot_config": ctrl._get(layout, "ConfigName"),
                "paper_size": ctrl._get(layout, "CanonicalMediaName"),
                "tab_order": ctrl._get(layout, "TabOrder"),
            }
        )
    return result


def activate_layout(ctrl: Any, name: str) -> dict[str, Any]:
    doc = ctrl.require_doc()
    layouts = ctrl._retry(lambda: doc.Layouts, label="读取布局集合")
    available = {
        ctrl._required(item, "Name", "读取布局名"): item for item in ctrl.collection(layouts, "布局")
    }
    for layout_name, layout in available.items():
        if layout_name.casefold() == name.casefold():
            ctrl._set(doc, "ActiveLayout", layout)
            _verify(ctrl, ctrl._retry(lambda: doc.ActiveLayout, label="确认当前布局"), "Name", layout_name)
            return {"active_layout": layout_name}

    raise CadError(
        ErrorCode.INVALID_ARGS,
        f"没有名为 {name} 的布局",
        hint=f"可用布局: {', '.join(available)}",
        details={"available": list(available)},
    )


# ==========================================================================
# 打印
# ==========================================================================
@contextmanager
def _plot_copy(ctrl: Any, doc: Any, layout: Any):
    """保留完整的打印设置，包含自定义比例、偏移和设备关联的纸型。"""
    name = "CAD_MCP_" + uuid4().hex
    model = ctrl._retry(lambda: layout.ModelType, label="读取布局类型")
    copy = ctrl._write(lambda: doc.PlotConfigurations.Add(name, model), label="创建临时打印设置")
    try:
        ctrl._write(lambda: copy.CopyFrom(layout), label="备份打印设置")
        yield copy
    finally:
        ctrl._write(lambda: copy.Delete(), label=f"移除临时打印设置 {name}", cleanup=True)


def _verify(ctrl: Any, obj: Any, prop: str, requested: Any) -> None:
    actual = ctrl._retry(lambda: getattr(obj, prop), label=f"确认 {prop}")
    if actual != requested:
        raise CadError(
            ErrorCode.COM_ERROR,
            f"打印设置 {prop} 与请求不符",
            details={"expected": requested, "actual": actual},
        )


def _restore_layout(ctrl: Any, doc: Any, original: Any) -> None:
    ctrl._set(doc, "ActiveLayout", original, cleanup=True)
    name = ctrl._retry(lambda: original.Name, label="读取原布局名称")
    _verify(ctrl, ctrl._retry(lambda: doc.ActiveLayout, label="核对恢复后的布局"), "Name", name)


def _restore_background(ctrl: Any, doc: Any, value: int) -> None:
    ctrl._write(lambda: doc.SetVariable("BACKGROUNDPLOT", value), label="恢复后台打印设置", cleanup=True)
    if ctrl._retry(lambda: doc.GetVariable("BACKGROUNDPLOT"), label="确认后台打印设置") != value:
        raise CadError(ErrorCode.COM_ERROR, "未能恢复 BACKGROUNDPLOT", details={"expected": value})


def _plot_state(ctrl: Any, layout: Any) -> dict[str, Any]:
    names = (
        "ConfigName",
        "CanonicalMediaName",
        "PlotType",
        "CenterPlot",
        "PlotRotation",
        "UseStandardScale",
        "StandardScale",
    )
    return {key: ctrl._retry(lambda k=key: getattr(layout, k), label=f"备份 {key}") for key in names}


def _restore_settings(ctrl: Any, layout: Any, backup: Any, expected: dict[str, Any]) -> None:
    ctrl._write(lambda: layout.CopyFrom(backup), label="恢复原布局打印设置", cleanup=True)
    for prop, value in expected.items():
        _verify(ctrl, layout, prop, value)


def _select_device(ctrl: Any, layout: Any, name: str) -> None:
    if name.strip().casefold() in {"", "none", "无"}:
        raise CadError(ErrorCode.INVALID_ARGS, "打印设备名称无效")
    ctrl._write(lambda: layout.RefreshPlotDeviceInfo(), label="刷新可用打印设备")
    ctrl._set(layout, "ConfigName", name)
    actual = ctrl._retry(lambda: layout.ConfigName, label="核对打印设备")
    if actual.casefold() != name.casefold():
        raise CadError(ErrorCode.COM_ERROR, f"实际打印设备 {actual} 与请求的 {name} 不同")


def _validate_pdf(path: Path) -> int:
    if path.is_file():
        size = path.stat().st_size
        with path.open("rb") as stream:
            header = stream.read(5)
            stream.seek(max(0, size - 1024))
            if header == b"%PDF-" and b"%%EOF" in stream.read():
                return size
    raise CadError(ErrorCode.IO_ERROR, "本次打印没有生成带有效文件头和结束标记的 PDF")


def plot_to_pdf(
    ctrl: Any,
    file_path: str,
    *,
    layout: str | None = None,
    area: str = "extents",
    config_name: str | None = None,
    paper_size: str | None = None,
    center: bool = True,
    fit_to_paper: bool = True,
    landscape: bool | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """前台打印到唯一新文件。打印、文件校验和设置恢复都成功后再发布。"""
    if area not in _PLOT_AREAS:
        raise CadError(ErrorCode.INVALID_ARGS, f"未知的打印范围：{area}")
    path = output_path(Path.cwd(), file_path, ".pdf")
    doc = ctrl.require_doc()
    with staged_output(path, overwrite=overwrite) as stage, ExitStack() as restore:
        # ExitStack 后进先出。等恢复工作全部完成，最后检查能否发布文件。
        restore.callback(ctrl.check_write)
        original = ctrl._retry(lambda: doc.ActiveLayout, label="读取当前布局")
        if layout:
            restore.callback(_restore_layout, ctrl, doc, original)
            activate_layout(ctrl, layout)
        active = ctrl._retry(lambda: doc.ActiveLayout, label="读取打印布局")
        layout_name = ctrl._retry(lambda: active.Name, label="核对打印布局")
        if layout and layout.casefold() != layout_name.casefold():
            raise CadError(ErrorCode.COM_ERROR, "打印布局与指定布局不符")
        if config_name is None:
            candidates = list_plot_configs(ctrl)["pdf_candidates"]
            if not candidates:
                raise CadError(ErrorCode.INVALID_ARGS, "未找到可用的 PDF 打印设备，请检查 list_plot_configs")
            config_name = candidates[0]

        previous_bg = ctrl._retry(lambda: doc.GetVariable("BACKGROUNDPLOT"), label="读取后台打印设置")
        if previous_bg != 0:
            restore.callback(_restore_background, ctrl, doc, previous_bg)
            ctrl._write(lambda: doc.SetVariable("BACKGROUNDPLOT", 0), label="开启前台打印")
            if ctrl._retry(lambda: doc.GetVariable("BACKGROUNDPLOT"), label="确认前台打印") != 0:
                raise CadError(ErrorCode.COM_ERROR, "无法确保前台打印")
        previous = _plot_state(ctrl, active)
        backup = restore.enter_context(_plot_copy(ctrl, doc, active))
        for prop, value in previous.items():
            _verify(ctrl, backup, prop, value)
        restore.callback(_restore_settings, ctrl, active, backup, previous)
        _select_device(ctrl, active, config_name)
        requested: dict[str, Any] = {}
        if paper_size:
            requested["CanonicalMediaName"] = paper_size
        requested["PlotType"] = _PLOT_AREAS[area]
        if area != "layout":
            if fit_to_paper:
                requested.update(UseStandardScale=True, StandardScale=SCALE_TO_FIT)
            requested["CenterPlot"] = center
        if landscape is not None:
            requested["PlotRotation"] = 1 if landscape else 0
        for prop, value in requested.items():
            ctrl._set(active, prop, value)
        for prop, value in requested.items():
            _verify(ctrl, active, prop, value)
        _verify(ctrl, ctrl._retry(lambda: doc.ActiveLayout, label="确认当前布局"), "Name", layout_name)
        plot = ctrl._retry(lambda: doc.Plot, label="读取打印对象")
        if not ctrl._write(lambda: plot.PlotToFile(str(stage)), label="打印到 PDF"):
            raise CadError(ErrorCode.IO_ERROR, "CAD 报告打印失败或已取消，保留原文件")
        size = _validate_pdf(stage)

    return {"path": str(path), "size_bytes": size, "layout": layout_name, "config": config_name, "area": area}


def list_paper_sizes(ctrl: Any, config_name: str | None = None) -> dict[str, Any]:
    """指定其他设备时只更改临时打印设置。"""
    doc = ctrl.require_doc()
    layout = ctrl._retry(lambda: doc.ActiveLayout, label="读取当前布局")
    with ExitStack() as stack:
        target = layout
        if config_name:
            target = stack.enter_context(_plot_copy(ctrl, doc, layout))
            _select_device(ctrl, target, config_name)
        names = ctrl._retry(lambda: target.GetCanonicalMediaNames(), label="读取图纸尺寸列表")
        return {"config": target.ConfigName, "current": target.CanonicalMediaName, "sizes": list(names or ())}


# ==========================================================================
# 单位与比例
# ==========================================================================
_SETTINGS_VARS = {
    "insunits": ("INSUNITS", int),
    "length_format": ("LUNITS", int),
    "length_precision": ("LUPREC", int),
    "angle_precision": ("AUPREC", int),
    "dim_scale": ("DIMSCALE", float),
    "linetype_scale": ("LTSCALE", float),
    "text_size": ("TEXTSIZE", float),
    "point_display": ("PDMODE", int),
}


def _get_var(ctrl: Any, doc: Any, name: str) -> Any:
    try:
        return doc.GetVariable(name)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取系统变量 %s 失败: %s", name, exc)
        return None


def get_drawing_settings(ctrl: Any) -> dict[str, Any]:
    """读取单位与比例设置。

    工程图上这些值直接决定图面是否可读：DIMSCALE 不对，标注文字要么小成
    一条线要么盖满全图；INSUNITS 不对，插入的块尺寸会差几个数量级。
    """
    doc = ctrl.require_doc()
    settings: dict[str, Any] = {}
    for key, (var, caster) in _SETTINGS_VARS.items():
        raw = _get_var(ctrl, doc, var)
        if raw is None:
            continue
        try:
            settings[key] = caster(raw)
        except (TypeError, ValueError):  # pragma: no cover
            settings[key] = raw

    if "insunits" in settings:
        settings["insunits_name"] = INSUNITS_NAMES.get(settings["insunits"], "未知")
    if "length_format" in settings:
        settings["length_format_name"] = LUNITS_NAMES.get(settings["length_format"], "未知")
    return settings


def set_drawing_settings(ctrl: Any, **values: Any) -> dict[str, Any]:
    """设置单位与比例。只写传进来的项。"""
    doc = ctrl.require_doc()
    provided = {k: v for k, v in values.items() if v is not None}
    if not provided:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "没有要设置的项",
            hint=f"可设置: {', '.join(_SETTINGS_VARS)}",
        )

    normalized: dict[str, float | int] = {}
    for key, value in provided.items():
        if key not in _SETTINGS_VARS:
            raise CadError(
                ErrorCode.INVALID_ARGS, f"未知设置项：{key}", hint=f"可设置：{', '.join(_SETTINGS_VARS)}"
            )
        _, caster = _SETTINGS_VARS[key]
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or (caster is int and not float(value).is_integer())
        ):
            raise CadError(ErrorCode.INVALID_ARGS, f"{key} 需要有限的{'整数' if caster is int else '数字'}")
        normalized[key] = caster(value)

    # 预检完成后才触碰宿主。某项写入结果未知时不得继续提交剩余修改。
    applied: dict[str, Any] = {}
    for key, value in normalized.items():
        var = _SETTINGS_VARS[key][0]
        try:
            ctrl._write(lambda v=var, n=value: doc.SetVariable(v, n), label=f"设置 {var}")
            actual = ctrl._retry(lambda v=var: doc.GetVariable(v), label=f"核对 {var}")
            if type(actual) not in (int, float) or not math.isclose(actual, value, rel_tol=1e-12):
                raise CadError(
                    ErrorCode.COM_ERROR,
                    f"系统变量 {var} 写入后与请求不符",
                    details={"expected": value, "actual": actual},
                )
        except CadError as exc:
            exc.details.update(applied=applied, failed=[key])
            raise
        applied[key] = value
    return {"applied": applied}
