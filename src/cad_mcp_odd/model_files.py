"""几何后端共用的源码、子进程、回读及发布约定。"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .errors import CadError, ErrorCode
from .outputs import check_output, staged_output

# 与生成器在同一隔离进程中回读，避免在 MCP 进程加载 OCCT。
_STEP_CHECK = """
import json
from build123d import import_step

readback = import_step(OUTPUT_STEP)
print(json.dumps({"solid_count": len(readback.solids()), "volume": float(readback.volume)}))
"""


def _execute(source: str, target: Path, timeout: int) -> str:
    script = target.parent / "generate.py"
    script.write_text(source, encoding="utf-8")
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", str(script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            cwd=target.parent,
        )
    except subprocess.TimeoutExpired as exc:
        raise CadError(
            ErrorCode.MODEL_GENERATION_FAILED,
            f"几何后端超过 {timeout} 秒，已停止等待并终止子进程",
            details={"timeout_seconds": timeout},
        ) from exc
    if completed.returncode != 0:
        raise CadError(
            ErrorCode.MODEL_GENERATION_FAILED,
            "几何后端执行失败，未发布本次模型",
            details={
                "returncode": completed.returncode,
                "stdout": completed.stdout[-4000:],
                "stderr": completed.stderr[-4000:],
            },
        )
    if not target.is_file() or target.stat().st_size < 100:
        raise CadError(ErrorCode.MODEL_VALIDATION_FAILED, "后端未生成有效的新文件")
    return completed.stdout[-2000:]


def _step_metrics(
    path: Path, stdout: str, expected_solids: int, expected_volume: float | None
) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            if not stream.read(64).lstrip().startswith(b"ISO-10303-21;"):
                raise ValueError("缺少 STEP 文件头")
            stream.seek(max(0, path.stat().st_size - 1024))
            if b"END-ISO-10303-21;" not in stream.read():
                raise ValueError("缺少 STEP 文件尾")
        result = json.loads(stdout.strip().splitlines()[-1])
        count, volume = result["solid_count"], float(result["volume"])
        if count != expected_solids or not math.isfinite(volume) or volume <= 0:
            raise ValueError(f"预期 {expected_solids} 个实体，实际 {count} 个，体积 {volume}")
        if expected_volume is not None and not math.isclose(
            volume, expected_volume, rel_tol=1e-6, abs_tol=1e-6
        ):
            raise ValueError(f"预期体积 {expected_volume}，回读体积 {volume}")
        return {"solid_count": count, "volume": volume, "expected_volume": expected_volume}
    except (IndexError, KeyError, ValueError, TypeError) as exc:
        raise CadError(ErrorCode.MODEL_VALIDATION_FAILED, f"STEP 回读校验失败：{exc}") from exc


def generate_files(
    target: Path,
    render: Callable[[Path], str],
    *,
    write: bool,
    overwrite: bool,
    validate: bool,
    missing: list[str],
    timeout: int = 180,
    expected_solids: int = 1,
    expected_volume: float | None = None,
    count_dxf: Callable[[Path], int] | None = None,
) -> dict[str, Any]:
    """只执行隔离目录中本次渲染的代码，供审阅的源码始终指向正式文件。"""
    kind = "dxf" if count_dxf is not None else "step"
    source_path = target.with_suffix(f".{kind}.py")
    check_output(target, overwrite=overwrite)
    check_output(source_path, overwrite=overwrite)
    validation: dict[str, Any] = {"requested": validate, "performed": False, f"{kind}_exists": False}
    result = {
        "status": "source_plan",
        f"{kind}_path": str(target),
        "source_path": str(source_path),
        "validation": validation,
    }
    source = render(target)

    if not write or missing:
        # 缺少依赖时仍允许首次导出源码，但不覆盖已有可用模型的配套脚本。
        published = not write or not source_path.exists()
        if published:
            with staged_output(source_path, overwrite=overwrite and not write) as stage:
                stage.write_text(source, encoding="utf-8")
        if not write:
            return result
        raise CadError(
            ErrorCode.BACKEND_UNAVAILABLE,
            f"缺少可选建模依赖：{', '.join(missing)}",
            hint='在项目根目录运行 python -m pip install -e ".[cad]"。已有的同名源码保持不变。',
            details={
                "source_path": str(source_path),
                "source_published": published,
                "missing_backends": missing,
            },
        )

    with staged_output(target, overwrite=overwrite, companion=source_path) as stage:
        stage.with_name(source_path.name).write_text(source, encoding="utf-8")
        program = render(stage)
        if validate and kind == "step":
            program += _STEP_CHECK
        stdout = _execute(program, stage, timeout)
        if count_dxf is not None:
            validation["entity_count"] = count_dxf(stage) if validate else None
        elif validate:
            validation.update(_step_metrics(stage, stdout, expected_solids, expected_volume))
        validation.update(
            {
                "performed": validate,
                f"{kind}_exists": True,
                f"{kind}_bytes": stage.stat().st_size,
                "generator_stdout": stdout,
            }
        )
    result["status"] = "generated"
    return result
