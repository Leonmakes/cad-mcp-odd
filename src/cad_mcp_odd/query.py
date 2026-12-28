"""模型空间的单次扫描。索引游标仅对未编辑、未切换的文档有效。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from .describe import describe, friendly_type
from .errors import CadError, ErrorCode


class ModelScan:
    """在 STA 内消费一个有界窗口。无法访问的索引也消耗扫描预算。"""

    def __init__(self, model: Any, read: Callable[..., Any]) -> None:
        self.model = model
        self.read = read
        self.total = self._count()
        self.scanned = 0
        self.failures = 0
        self.errors: list[dict[str, Any]] = []

    def _count(self) -> int:
        return int(self.read(lambda: self.model.Count, label="读取模型空间实体数"))

    def _gap(self, index: int, reason: str) -> None:
        self.failures += 1
        if len(self.errors) < 10:
            self.errors.append({"index": index, "reason": reason[:250]})

    def _row(self, index: int) -> tuple[Any, str, str]:
        entity = self.model.Item(index)
        return entity, entity.ObjectName, entity.Layer

    def _rows(self, start: int, stop: int) -> Iterator[tuple[int, Any, str, str]]:
        for index in range(start, stop):
            self.scanned += 1
            try:
                entity, name, layer = self.read(
                    lambda i=index: self._row(i),
                    label=f"读取模型空间第 {index} 项",
                )
            except CadError as exc:
                if exc.code != ErrorCode.COM_ERROR:
                    raise
                self._gap(index, exc.message)
                continue
            if not isinstance(name, str) or not name or not isinstance(layer, str) or not layer:
                self._gap(index, "缺少 ObjectName 或 Layer")
                continue
            yield index, entity, name, layer

    def _report(self, reached_end: bool) -> dict[str, Any]:
        changed = self._count() != self.total
        return {
            "scanned": self.scanned,
            "read_error_count": self.failures,
            "read_errors": self.errors,
            "modelspace_changed": changed,
            "scan_complete": reached_end and not (changed or self.failures),
        }

    def summary(self) -> dict[str, Any]:
        kinds: Counter[str] = Counter()
        layers: Counter[str] = Counter()
        for _, _, name, layer in self._rows(0, self.total):
            kinds[friendly_type(name)] += 1
            layers[layer] += 1
        return {
            "entity_count": self.total,
            "by_type": dict(kinds.most_common()),
            "by_layer": dict(layers.most_common()),
            **self._report(True),
        }

    def query(
        self,
        *,
        layer: str | None = None,
        types: Sequence[str] | None = None,
        limit: int = 100,
        offset: int = 0,
        geometry: bool = True,
        bbox: bool = False,
        max_scan: int = 20000,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        """兼容 offset 的窗口内计数。cursor 模式拿满一页即停，下一页从未读索引开始。"""
        start = cursor or 0
        if not 0 <= start <= self.total or (cursor is not None and offset):
            raise CadError(ErrorCode.INVALID_ARGS, "模型空间游标越界，或与 offset 同时使用")
        wanted = {t.casefold() for t in types or ()}
        wanted_layer = layer.casefold() if layer is not None else None
        items: list[dict[str, Any]] = []
        matched = 0
        remaining = None
        stop = min(self.total, start + max_scan)
        for index, entity, name, current_layer in self._rows(start, stop):
            if wanted_layer is not None and current_layer.casefold() != wanted_layer:
                continue
            if wanted and name.casefold() not in wanted and friendly_type(name) not in wanted:
                continue
            matched += 1
            if matched <= offset:
                continue
            if len(items) == limit:
                if remaining is None:
                    remaining = index
                continue
            item = describe(entity, geometry=geometry, bbox=bbox, object_name=name, layer=current_layer)
            if not item.get("handle"):
                self._gap(index, "缺少 Handle")
            items.append(item)
            if cursor is not None and len(items) >= limit:
                break

        end = start + self.scanned
        if remaining is None and end < self.total:
            remaining = end
        return {
            "total_in_modelspace": self.total,
            "matched": matched,
            "returned": len(items),
            "offset": offset,
            "limit": limit,
            "cursor": cursor,
            "next_cursor": remaining,
            "scan_truncated": end < self.total and self.scanned >= max_scan,
            "has_more": remaining is not None,
            "entities": items,
            **self._report(end == self.total),
        }
