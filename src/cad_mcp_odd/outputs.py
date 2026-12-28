"""输出路径与文件发布。相对路径限制在配置目录，显式绝对路径供交付工作流使用。"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .errors import CadError, ErrorCode


def output_path(root: Path, name: str | Path, *suffixes: str) -> Path:
    """禁止意外跨出输出目录或经符号链接替换其他文件。"""
    raw = Path(name).expanduser()
    if not raw.name or raw.name in {".", ".."} or ":" in raw.name:
        raise CadError(ErrorCode.INVALID_ARGS, "需要有效的输出文件名")
    if not raw.suffix:
        raw = raw.with_suffix(suffixes[0])
    if raw.suffix.lower() not in suffixes:
        raise CadError(ErrorCode.INVALID_ARGS, f"输出文件扩展名应为 {' 或 '.join(suffixes)}")
    base = root.expanduser().resolve()
    if not raw.is_absolute() and raw.anchor:
        raise CadError(ErrorCode.INVALID_ARGS, "请使用完整绝对路径或相对于输出目录的文件名")
    target = raw if raw.is_absolute() else base / raw
    if target.is_symlink():
        raise CadError(ErrorCode.INVALID_ARGS, "输出目标不能是文件符号链接")
    target = target.resolve()
    if not raw.is_absolute() and not target.is_relative_to(base):
        raise CadError(ErrorCode.INVALID_ARGS, "相对路径不得越出输出目录")
    return target


def check_output(target: Path, *, overwrite: bool) -> None:
    if target.is_symlink() or (target.exists() and (not overwrite or not target.is_file())):
        raise CadError(
            ErrorCode.IO_ERROR,
            f"输出路径已存在或不可覆盖：{target}",
            hint="换一个文件名，或确认目标是可替换的普通文件后指定 overwrite=true。",
            details={"existing_paths": [str(target)]},
        )


_PUBLISH_LOCK = threading.Lock()


def _publish(staged: Path, target: Path, overwrite: bool) -> None:
    if overwrite:
        staged.replace(target)
    elif os.name == "nt":
        staged.rename(target)  # Win32 不替换已有目标。
    else:
        os.link(staged, target)  # POSIX rename 会替换已有目标。


def _publish_pair(staged: Path, target: Path, companion: Path, overwrite: bool) -> None:
    """先发布小的配套脚本，最后发布模型。模型被占用时恢复脚本。"""
    script = staged.with_name(companion.name)
    backup = None
    keep_backup = False
    try:
        if companion.exists():
            with NamedTemporaryFile(dir=companion.parent, prefix=".cad-mcp-recovery-", delete=False) as f:
                backup = Path(f.name)
            shutil.copy2(companion, backup)
        stat = script.stat()
        _publish(script, companion, overwrite)
        try:
            _publish(staged, target, overwrite)
        except OSError as original:
            try:
                current = companion.stat()
                if (
                    not os.path.samestat(current, stat)
                    or current.st_mtime_ns != stat.st_mtime_ns
                    or current.st_size != stat.st_size
                ):
                    raise OSError("脚本已被其他程序修改，保留当前文件")
                if backup is None:
                    companion.unlink()
                else:
                    backup.replace(companion)
            except OSError as cleanup:
                keep_backup = True
                raise CadError(
                    ErrorCode.IO_ERROR,
                    "模型未发布，配套脚本无法自动恢复",
                    details={
                        "source_path": str(companion),
                        "backup": str(backup) if backup else None,
                        "cause": str(original),
                        "restore_error": str(cleanup),
                    },
                ) from original
            raise
    finally:
        if backup is not None and not keep_backup:
            backup.unlink(missing_ok=True)


@contextmanager
def staged_output(target: Path, *, overwrite: bool, companion: Path | None = None) -> Iterator[Path]:
    """同目录暂存，通过生成与校验后才改动正式文件。"""
    if companion and (target.parent != companion.parent or target == companion):
        raise CadError(ErrorCode.INVALID_ARGS, "配套文件必须同目录且不同名")
    targets = (target, companion) if companion is not None else (target,)
    for item in targets:
        check_output(item, overwrite=overwrite)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".cad-mcp-", dir=target.parent) as directory:
            staged = Path(directory) / target.name
            yield staged
            with _PUBLISH_LOCK:
                for item in targets:
                    check_output(item, overwrite=overwrite)
                    fresh = staged.with_name(item.name)
                    if not fresh.is_file() or fresh.is_symlink():
                        raise CadError(ErrorCode.IO_ERROR, f"本次没有生成文件：{item.name}")
                if companion is None:
                    _publish(staged, target, overwrite)
                else:
                    _publish_pair(staged, target, companion, overwrite)
    except OSError as exc:
        raise CadError(ErrorCode.IO_ERROR, f"输出文件失败：{target}，{exc}") from exc
