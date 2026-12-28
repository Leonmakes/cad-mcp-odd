"""显式加载配置，按内置值、JSON 文件、环境变量、调用方覆盖的顺序合并。"""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .json_file import load_json_object
from .version import __version__

#: 环境变量：指向 JSON 配置文件
ENV_CONFIG_PATH = "CAD_MCP_ODD_CONFIG"
#: 环境变量：覆盖 CAD 类型（autocad / gcad / gstarcad / zwcad）
ENV_CAD_TYPE = "CAD_MCP_ODD_CAD_TYPE"
#: 环境变量：覆盖输出目录
ENV_OUTPUT_DIR = "CAD_MCP_ODD_OUTPUT_DIR"
#: 环境变量：覆盖日志级别
ENV_LOG_LEVEL = "CAD_MCP_ODD_LOG_LEVEL"
ENV_READ_ONLY = "CAD_MCP_ODD_READ_ONLY"
ENV_MODULES = "CAD_MCP_ODD_MODULES"
ENV_TOOL_LANGUAGE = "CAD_MCP_ODD_TOOL_LANGUAGE"
MODULES = ("tianzheng", "fire")


def normalize_modules(value: Any) -> tuple[str, ...]:
    """只选择打包时已知的功能。core 明确覆盖环境或配置文件中已有的选择。"""
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw == "all":
            return MODULES
        if raw == "core":
            return ()
        value = [item.strip() for item in raw.split(",")]
    if not isinstance(value, (list, tuple)) or any(item not in MODULES for item in value):
        raise ValueError("modules 只能包含 tianzheng、fire。命令行也可用 core 或 all")
    if len(set(value)) != len(value):
        raise ValueError("modules 中的模块名不能重复")
    return tuple(item for item in MODULES if item in value)


CadType = Literal["autocad", "gcad", "gstarcad", "zwcad"]

#: CAD 类型 -> (通用 COM ProgID, 显示名)
CAD_PROGIDS: dict[str, tuple[str, str]] = {
    "autocad": ("AutoCAD.Application", "AutoCAD"),
    "gcad": ("GCAD.Application", "浩辰CAD"),
    "gstarcad": ("GCAD.Application", "浩辰CAD"),
    "zwcad": ("ZWCAD.Application", "中望CAD"),
}


def discover_progids(base: str) -> list[str]:
    """列出可用的 ProgID 候选：通用的排第一，其余按版本号从新到旧。

    为什么需要：装了多个 CAD 版本时，通用 ProgID（如 `AutoCAD.Application`）
    只指向其中一个版本的 CLSID。`GetActiveObject` 是按 CLSID 查运行对象表的，
    所以正在运行的若是另一个版本（例如 T20天正 宿主的 AutoCAD 2020 = 23.1，
    而通用 ProgID 指向 24.x），就会得到"未找到运行中的实例"——即便它明明开着。

    实测某台机器上同时注册了 AutoCAD.Application 的 19 / 19.1 / 23 / 23.1 /
    24 / 24.1 / 24.2 / 24.3 八个版本化 ProgID，且通用 ProgID 的 CLSID 与
    运行中的 23.1 不同。参考实现硬编码单个 ProgID，这种机器上必然连不上。
    """
    candidates = [base]
    try:
        import winreg
    except ImportError:  # pragma: no cover - 非 Windows
        return candidates

    versions: list[tuple[tuple[int, ...], str]] = []
    prefix = base + "."
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as root:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                if not name.startswith(prefix):
                    continue
                suffix = name[len(prefix) :]
                parts = suffix.split(".")
                if all(p.isdigit() for p in parts) and parts != [""]:
                    versions.append((tuple(int(p) for p in parts), name))
    except OSError:  # pragma: no cover - 注册表不可读
        return candidates

    # 版本号从新到旧：新版本更可能是当前在用的
    candidates.extend(name for _, name in sorted(versions, reverse=True))
    return candidates


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TextStyleConfig(_ConfigModel):
    """中文文字样式。保留已有宿主测试使用的 charset=136（CHINESEBIG5_CHARSET）。"""

    mode: Literal["auto", "drawing", "always"] = "auto"
    name: str = Field(default="CAD_MCP_ODD_CN", min_length=1)
    font_name: str = Field(default="宋体", min_length=1)
    charset: int = Field(default=136, ge=0, le=255)


class CadConfig(_ConfigModel):
    type: CadType = "autocad"
    #: 冷启动 CAD 后的等待秒数。在 STA 工作线程里 sleep，不会阻塞事件循环。
    startup_wait_time: float = Field(default=20.0, ge=0)
    #: 每个绘图操作后的额外延迟。默认 0：批量执行时不需要，逐个调用才可能需要。
    command_delay: float = Field(default=0.0, ge=0)
    retry_max_attempts: int = Field(default=5, ge=1)
    retry_base_delay: float = Field(default=0.3, ge=0)
    retry_backoff_factor: float = Field(default=2.0, ge=1.0)
    #: 单次 COM 调用在事件循环侧的等待上限（秒）
    call_timeout: float = Field(default=120.0, gt=0)

    @model_validator(mode="before")
    @classmethod
    def retired_regen_switch(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("regen_after_each_op"), bool):
            warnings.warn(
                "cad.regen_after_each_op 已废弃，批量绘图只在结束时重生成", DeprecationWarning, stacklevel=2
            )
            return {k: v for k, v in data.items() if k != "regen_after_each_op"}
        return data

    text_style: TextStyleConfig = Field(default_factory=TextStyleConfig)

    @property
    def progid(self) -> str:
        return CAD_PROGIDS.get(self.type, CAD_PROGIDS["autocad"])[0]

    @property
    def display_name(self) -> str:
        return CAD_PROGIDS.get(self.type, CAD_PROGIDS["autocad"])[1]


class CaptureConfig(_ConfigModel):
    """视图截图设置。"""

    #: 长边像素上限。图片直接进模型上下文，越大越贵，1400 足够看清结构。
    max_pixels: int = Field(default=1400, ge=256, le=4096)

    @model_validator(mode="before")
    @classmethod
    def retired_capture_method(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("method") in ("auto", "window"):
            warnings.warn("capture.method 已废弃，截图统一使用 PrintWindow", DeprecationWarning, stacklevel=2)
            return {k: v for k, v in data.items() if k != "method"}
        return data

    #: drawing 裁到绘图区；window 保留 CAD 主窗口（不保证包含独立弹窗）。
    scope: Literal["drawing", "window"] = "drawing"
    #: 截图前是否自动 ZoomExtents
    zoom_extents_first: bool = True


class OutputConfig(_ConfigModel):
    directory: Path = Path("./output")
    default_filename: str = "drawing.dwg"


class AppConfig(_ConfigModel):
    modules: tuple[str, ...] = ()
    tool_language: Literal["zh", "en"] = "zh"

    @field_validator("modules", mode="before")
    @classmethod
    def selected_modules(cls, value: Any) -> tuple[str, ...]:
        return normalize_modules(value)

    read_only: bool = False
    server_name: str = "cad-mcp-odd"
    server_version: str = __version__
    log_level: str = "INFO"
    log_file: Path | None = None
    cad: CadConfig = Field(default_factory=CadConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    overrides: dict[str, Any] | None = None,
    use_env: bool = True,
) -> AppConfig:
    """构造配置。所有参数可选——无配置文件时用默认值即可跑通。"""
    data: dict[str, Any] = {}

    config_path = path or (os.environ.get(ENV_CONFIG_PATH) if use_env else None)
    if config_path:
        p = Path(config_path)
        if not p.is_file():
            raise FileNotFoundError(f"配置文件不存在: {p}")
        data = load_json_object(p)

    if use_env:
        env_patch: dict[str, Any] = {}
        if cad_type := os.environ.get(ENV_CAD_TYPE):
            env_patch.setdefault("cad", {})["type"] = cad_type.strip().lower()
        if out_dir := os.environ.get(ENV_OUTPUT_DIR):
            env_patch.setdefault("output", {})["directory"] = out_dir
        if log_level := os.environ.get(ENV_LOG_LEVEL):
            env_patch["log_level"] = log_level.strip().upper()
        if ENV_MODULES in os.environ:
            env_patch["modules"] = os.environ[ENV_MODULES]
        if ENV_TOOL_LANGUAGE in os.environ:
            env_patch["tool_language"] = os.environ[ENV_TOOL_LANGUAGE].strip().lower()
        if ENV_READ_ONLY in os.environ:
            env_patch["read_only"] = os.environ[ENV_READ_ONLY].strip()
        data = _deep_merge(data, env_patch)

    if overrides:
        data = _deep_merge(data, overrides)

    return AppConfig.model_validate(data)
