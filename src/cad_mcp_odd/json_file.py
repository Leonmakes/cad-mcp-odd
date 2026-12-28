"""从用户配置读取 UTF-8 对象。拒绝重复键，避免后一个值静默覆盖前一个。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"JSON 对象存在重复字段 {key}")
        obj[key] = value
    return obj


def load_json_object(path: Path) -> dict[str, Any]:
    result = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
    if not isinstance(result, dict):
        raise ValueError(f"{path.name} 的顶层必须是 JSON 对象")
    return result
