"""STEP 到 DXF 的确定性正投影后端。

这一层只负责把已经存在的 STEP 几何投影成一个可被 AutoCAD 打开的 DXF。
它不从图片猜尺寸、不生成标注尺寸，也不替代工程师对视图方向、隐藏线和
曲线离散误差的复核。build123d 负责 STEP 导入和正投影，ezdxf 负责 DXF
实体写出；两者都是可选后端，因此没有安装几何内核时仍可审阅生成源码。
"""

from __future__ import annotations

import importlib.util
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .errors import CadError, ErrorCode
from .model_files import generate_files
from .outputs import output_path
from .step_backend import build123d_available

Projection = Literal["first_angle", "third_angle"]


@dataclass(frozen=True)
class StepProjectionRequest:
    step_path: Path
    output_dir: Path
    output_path: Path | None = None
    projection: Projection = "first_angle"
    scale: float = 1.0
    gap: float = 20.0
    include_hidden_lines: bool = True
    curve_samples: int = 24
    backend: str = "auto"
    write_dxf: bool = True
    overwrite: bool = False
    validate: bool = True
    reference_image_path: str | None = None


def ezdxf_available() -> bool:
    """返回当前解释器是否能导入 ezdxf。"""
    return importlib.util.find_spec("ezdxf") is not None


def dxf_backend_available() -> bool:
    """返回 STEP 投影所需的两个可选后端是否都可用。"""
    return build123d_available() and ezdxf_available()


def _validate_request(request: StepProjectionRequest) -> Path:
    step_path = request.step_path.expanduser().resolve()
    if step_path.suffix.lower() not in {".step", ".stp"}:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"STEP 输入文件扩展名不受支持: {step_path.name}",
            hint="step_path 必须是 .step 或 .stp 文件。",
        )
    if not step_path.is_file():
        raise CadError(
            ErrorCode.IO_ERROR,
            f"STEP 输入文件不存在: {step_path}",
            hint="先生成或导出 STEP，再调用 project_step_to_dxf。",
        )
    if request.projection not in {"first_angle", "third_angle"}:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"不支持的投影法: {request.projection}",
            hint="projection 可选 first_angle 或 third_angle。",
        )
    if not math.isfinite(request.scale) or request.scale <= 0:
        raise CadError(ErrorCode.INVALID_ARGS, "scale 必须是大于 0 的有限数")
    if not math.isfinite(request.gap) or request.gap <= 0:
        raise CadError(ErrorCode.INVALID_ARGS, "gap 必须是大于 0 的有限数")
    if not 4 <= request.curve_samples <= 512:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "curve_samples 必须在 4 到 512 之间",
            hint="曲线会被离散成 DXF 线段；复杂曲线可适当增加采样数。",
        )
    if request.backend not in {"auto", "build123d"}:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"不支持的 STEP 投影后端: {request.backend}",
            hint="当前可选 backend 为 auto 或 build123d。",
        )
    return step_path


def _source_text(request: StepProjectionRequest, step_path: Path, dxf_path: Path) -> str:
    program = Path(__file__).with_name("projection_program.py").read_text(encoding="utf-8")
    return (
        program
        + f"""

INPUT_STEP = {json.dumps(str(step_path), ensure_ascii=False)}
OUTPUT_DXF = {json.dumps(str(dxf_path), ensure_ascii=False)}
PROJECTION = {request.projection!r}
SCALE = {request.scale!r}
GAP = {request.gap!r}
INCLUDE_HIDDEN_LINES = {request.include_hidden_lines!r}
CURVE_SAMPLES = {request.curve_samples!r}

if __name__ == "__main__":
    project(INPUT_STEP, OUTPUT_DXF, PROJECTION, SCALE, GAP, INCLUDE_HIDDEN_LINES, CURVE_SAMPLES)
"""
    )


def _validate_dxf(path: Path) -> int:
    try:
        import ezdxf

        drawing = ezdxf.readfile(path)
        entity_count = len(drawing.modelspace())
    except Exception as exc:  # noqa: BLE001 - backend validation boundary
        raise CadError(
            ErrorCode.MODEL_VALIDATION_FAILED,
            "生成的 DXF 无法被 ezdxf 重新读取",
            hint="检查 build123d 投影输出和 DXF 文件是否完整。",
            details={"dxf_path": str(path), "exception": str(exc)},
        ) from exc
    if entity_count == 0:
        raise CadError(
            ErrorCode.MODEL_VALIDATION_FAILED,
            "生成的 DXF 不包含任何模型空间实体",
            hint="检查 STEP 是否包含可投影的实体，或调整视图方向。",
            details={"dxf_path": str(path)},
        )
    return entity_count


def generate_step_projection(request: StepProjectionRequest) -> dict[str, Any]:
    """生成 DXF source plan 或实际投影；不访问 CAD COM。"""
    step_path = _validate_request(request)
    target = output_path(request.output_dir, request.output_path or f"{step_path.stem}.dxf", ".dxf")
    missing = []
    if not build123d_available():
        missing.append("build123d")
    if not ezdxf_available():
        missing.append("ezdxf")
    payload: dict[str, Any] = {
        "result_type": "step_projection",
        "backend": "build123d_to_dxf",
        "step_path": str(step_path),
        "projection": request.projection,
        "views": ["front", "top", "right"],
        "units": "mm",
        "features": {
            "hidden_lines": request.include_hidden_lines,
            "curve_samples": request.curve_samples,
        },
        "reference_image_path": request.reference_image_path,
        "assumptions": [
            "STEP 内部坐标系和单位由输入文件定义，未从截图重新标定",
            "直线、圆、圆弧保留为原生实体，其他曲线以指定采样数离散为线段",
            "未生成尺寸标注、标题栏、GD&T、制造或合规结论",
        ],
        "compliance_verified": False,
    }
    payload.update(
        generate_files(
            target,
            lambda path: _source_text(request, step_path, path),
            write=request.write_dxf,
            overwrite=request.overwrite,
            validate=request.validate,
            missing=missing,
            count_dxf=_validate_dxf,
        )
    )
    return payload
