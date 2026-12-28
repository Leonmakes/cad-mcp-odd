"""块定义、块参照、属性和炸开操作。删除原件前先核验替代结果。"""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from typing import Any

from .errors import CadError, ErrorCode

try:  # pragma: no cover - 非 Windows 环境导入失败是预期的
    import pythoncom
    import win32com.client
except ImportError:  # pragma: no cover
    pythoncom = None  # type: ignore[assignment]
    win32com = None  # type: ignore[assignment]


#: acAttributeMode 常量
ATTR_NORMAL = 0
ATTR_INVISIBLE = 1


def _object_array(objects: Sequence[Any]) -> Any:
    """把 COM 对象列表包成 VARIANT 数组（CopyObjects / AppendOuterLoop 都要）。"""
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, list(objects))


# ==========================================================================
# 块定义
# ==========================================================================
def create_block(
    ctrl: Any,
    name: str,
    base_point: Sequence[float],
    entity_handles: Sequence[str],
    *,
    replace_source: bool = True,
) -> dict[str, Any]:
    """把已有实体收进一个块定义。

    Args:
        replace_source: True 时把原实体删掉并在原位插入一个块参照——这才是
            用户按 BLOCK 命令时期望的行为。False 则只建定义，原图元原样保留。
    """
    doc = ctrl.require_doc()
    if not entity_handles:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "创建块至少需要一个实体",
            hint="先画出图元或用 query_entities 找到它们，再把 handle 传进来。",
        )

    if len({h.strip().casefold() for h in entity_handles}) != len(entity_handles):
        raise CadError(ErrorCode.INVALID_ARGS, "源图元句柄不能重复")
    if name.lower().endswith((".dwg", ".dxf")):
        raise CadError(ErrorCode.INVALID_ARGS, "新建块名称不能是外部图纸文件名")
    blocks = ctrl._retry(lambda: doc.Blocks, label="读取块表")
    if _find_block(ctrl, blocks, name) is not None:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"块 {name} 已存在",
            hint="换个名字，或先用 insert_block 直接插入这个已有的块。",
        )

    sources = [ctrl.resolve(h) for h in entity_handles]
    # 使用零原点的块定义。复制的世界坐标仅在定义内减一次基点。
    base = ctrl._point((0.0, 0.0, 0.0))
    block = ctrl._write(lambda: blocks.Add(base, name), label=f"创建块 {name}")

    # CopyObjects 把实体复制进块定义；块内坐标是相对基点的，所以复制后要整体平移
    ctrl._write(lambda: doc.CopyObjects(_object_array(sources), block), label="复制实体进块")
    if ctrl._retry(lambda: block.Count, label="复核块内图元数") != len(sources):
        raise CadError(
            ErrorCode.COM_ERROR,
            "复制前后图元数量不符，保留全部源图元",
            details={"block": name, "source_replaced": False, "outcome_unknown": True},
        )
    _shift_block_contents(ctrl, block, base_point)

    inserted_handle = None
    if replace_source:
        inserted_handle = insert_block(ctrl, name, base_point)["handle"]
        if not inserted_handle or inserted_handle.casefold() in {h.casefold() for h in entity_handles}:
            raise CadError(
                ErrorCode.COM_ERROR, "新块参照句柄无效，保留全部源图元", details={"outcome_unknown": True}
            )
        deleted: list[str] = []
        for handle, entity in zip(entity_handles, sources, strict=True):
            try:
                ctrl._write(entity.Delete, label=f"删除已替换的源图元 {handle}")
            except CadError as exc:
                exc.details.update(
                    replacement_handle=inserted_handle,
                    deleted=deleted,
                    failed_handle=handle,
                    source_replaced=False,
                    outcome_unknown=True,
                )
                raise
            deleted.append(handle)
            ctrl._entities.pop(handle.upper(), None)

    return {
        "block": name,
        "base_point": [float(v) for v in base_point],
        "entity_count": len(sources),
        "source_replaced": replace_source,
        "handle": inserted_handle,
    }


def _shift_block_contents(ctrl: Any, block: Any, base_point: Sequence[float]) -> None:
    """把块内实体整体平移 -base_point，使基点落在块坐标系原点。

    CopyObjects 保留的是世界坐标，不减去基点的话，插入时图形会偏离插入点
    一整个基点向量——这是自建块最容易出的错。
    """
    bx, by, bz = (list(base_point) + [0.0, 0.0])[:3]
    if bx == 0 and by == 0 and bz == 0:
        return
    origin = ctrl._variant((0.0, 0.0, 0.0))
    offset = ctrl._variant((-float(bx), -float(by), -float(bz)))
    count = ctrl._retry(lambda: block.Count, label="读取块内实体数")
    for i in range(count):
        item = ctrl._retry(lambda index=i: block.Item(index), label="读取块内实体")
        ctrl._write(lambda entity=item: entity.Move(origin, offset), label="块内坐标转为相对基点")


def _find_block(ctrl: Any, blocks: Any, name: str) -> Any:
    try:
        return ctrl._retry(lambda: blocks.Item(name), label="按名称查找块")
    except CadError as exc:
        if exc.code is not ErrorCode.COM_ERROR:
            raise
    # 读取失败不能直接理解为可以安全建块。
    for block in ctrl.collection(blocks, "块定义"):
        if ctrl._required(block, "Name", "复核块名").casefold() == name.casefold():
            return block
    return None


def list_blocks(ctrl: Any, *, include_special: bool = False) -> list[dict[str, Any]]:
    """列出块定义。默认过滤掉布局块和匿名块（*Model_Space、*U12 之类）。"""
    doc = ctrl.require_doc()
    blocks = ctrl._retry(lambda: doc.Blocks, label="读取块表")
    result: list[dict[str, Any]] = []
    for block in ctrl.collection(blocks, "块定义"):
        name = ctrl._required(block, "Name", "读取块名")
        is_layout = ctrl._required(block, "IsLayout", "判断布局块")
        if not include_special and (is_layout or name.startswith("*")):
            continue
        result.append(
            {
                "name": name,
                "entity_count": ctrl._required(block, "Count", "读取块内实体数量"),
                "is_xref": ctrl._get(block, "IsXRef"),
                "is_layout": is_layout,
                "attributes": _definition_attribute_tags(ctrl, block),
            }
        )
    return result


def _definition_attribute_tags(ctrl: Any, block: Any) -> list[str]:
    tags: list[str] = []
    for item in ctrl.collection(block, "块内实体"):
        if ctrl._required(item, "ObjectName", "读取块内实体类型") == "AcDbAttributeDefinition":
            tags.append(ctrl._required(item, "TagString", "读取属性标签"))
    return tags


# ==========================================================================
# 插入与属性
# ==========================================================================
def insert_block(
    ctrl: Any,
    name: str,
    position: Sequence[float],
    *,
    scale: float | Sequence[float] = 1.0,
    rotation: float = 0.0,
    attributes: dict[str, str] | None = None,
    layer: str | None = None,
    color: int | str | None = None,
    lineweight: int | None = None,
) -> dict[str, Any]:
    """插入块参照。name 也可以是一个 .dwg 文件路径（整张图作为块插入）。

    attributes 按标签填写属性值，标签不区分大小写。
    """
    ms = ctrl._model_space()
    if isinstance(scale, (int, float)):
        sx = sy = sz = float(scale)
    else:
        values = list(scale) + [1.0, 1.0]
        sx, sy, sz = float(values[0]), float(values[1]), float(values[2])
    if not all(math.isfinite(s) and s > 0 for s in (sx, sy, sz)):
        raise CadError(ErrorCode.INVALID_ARGS, "缩放系数必须为有限正数")

    source = name
    if name.lower().endswith((".dwg", ".dxf")):
        source = os.path.abspath(name)
        if not os.path.isfile(source):
            raise CadError(
                ErrorCode.IO_ERROR,
                f"作为块插入的文件不存在: {source}",
                hint="确认路径正确；也可以直接给已在图中的块名。",
            )

    point = ctrl._point(position)
    radians = math.radians(rotation)
    ref = ctrl._write(
        lambda: ms.InsertBlock(point, source, sx, sy, sz, radians),
        label=f"插入块 {name}",
    )
    written: dict[str, str] = {}

    def apply_attributes() -> None:
        if attributes:
            written.update(_write_attributes(ctrl, ref, attributes))

    handle = ctrl._finish(
        ref, "block", layer=layer, color=color, lineweight=lineweight, configure=apply_attributes
    )
    return {
        "handle": handle,
        "block": name,
        "position": [float(v) for v in position],
        "attributes_written": written,
    }


def get_block_attributes(ctrl: Any, handle: str) -> dict[str, Any]:
    """读取块参照上的属性值。"""
    ref = ctrl.resolve(handle)
    return {
        "handle": handle,
        "block": ctrl._get(ref, "Name", "?"),
        "attributes": _read_attributes(ctrl, ref),
    }


def set_block_attributes(ctrl: Any, handle: str, attributes: dict[str, str]) -> dict[str, Any]:
    """写入块参照上的属性值——填标题栏就靠它。"""
    if not attributes:
        raise CadError(ErrorCode.INVALID_ARGS, "没有要写入的属性")
    ref = ctrl.resolve(handle)
    written = _write_attributes(ctrl, ref, attributes)
    return {"handle": handle, "attributes_written": written}


def _attribute_refs(ctrl: Any, ref: Any) -> list[Any]:
    # 只有明确无属性才能把读取结果当作空集。COM 异常由控制器分类。
    if ctrl._retry(lambda: ref.HasAttributes, label="检查块属性") is False:
        return []
    attrs = ctrl._retry(lambda: ref.GetAttributes(), label="读取块属性")
    return list(attrs or ())


def _read_attributes(ctrl: Any, ref: Any) -> dict[str, str]:
    values = {}
    tags = set()
    for attribute in _attribute_refs(ctrl, ref):
        tag = ctrl._retry(lambda a=attribute: a.TagString, label="读取属性标签")
        if not tag or tag.casefold() in tags:
            raise CadError(ErrorCode.COM_ERROR, "块属性标签为空或重复，不能返回可靠的字典")
        tags.add(tag.casefold())
        values[tag] = ctrl._retry(lambda a=attribute: a.TextString, label="读取属性值")
    return values


def _write_attributes(ctrl: Any, ref: Any, values: dict[str, str]) -> dict[str, str]:
    """按标签写属性。标签不区分大小写；写不进去的标签会明确报错，不静默丢弃。"""
    refs = _attribute_refs(ctrl, ref)
    if not refs:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "该块参照没有任何属性",
            hint="只有属性块才能填值。用 list_blocks 看块定义的 attributes 字段。",
        )

    by_tag = {ctrl._retry(lambda attr=a: attr.TagString, label="读取块属性标签").upper(): a for a in refs}
    if len(by_tag) != len(refs) or len({k.upper() for k in values}) != len(values):
        raise CadError(ErrorCode.INVALID_ARGS, "存在重名属性标签，不能确定写入目标")
    unknown = [tag for tag in values if tag.upper() not in by_tag]
    if unknown:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"块上没有这些属性标签: {', '.join(unknown)}",
            hint=f"可用标签: {', '.join(sorted(by_tag)) or '（无）'}",
            details={"unknown_tags": unknown, "available_tags": sorted(by_tag)},
        )
    written: dict[str, str] = {}
    for tag, value in values.items():
        try:
            attr = by_tag[tag.upper()]
            ctrl._set(attr, "TextString", str(value))
            actual = ctrl._retry(lambda a=attr: a.TextString, label="回读属性值")
            if actual != str(value):
                raise CadError(ErrorCode.COM_ERROR, f"块属性 {tag} 回读不符")
        except CadError as exc:
            exc.retryable = False
            exc.details.update(written_tags=list(written), failed_tag=tag, outcome_unknown=True)
            raise
        written[tag] = str(value)
    return written


def add_attribute_definition(
    ctrl: Any,
    block_name: str,
    tag: str,
    position: Sequence[float],
    *,
    prompt: str = "",
    default: str = "",
    height: float = 2.5,
    invisible: bool = False,
) -> dict[str, Any]:
    """给块定义加一个属性字段——自建标题栏时需要。"""
    doc = ctrl.require_doc()
    blocks = ctrl._retry(lambda: doc.Blocks, label="读取块表")
    block = _find_block(ctrl, blocks, block_name)
    if block is None:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"块 {block_name} 不存在",
            hint="用 list_blocks 查看已有的块。",
        )

    if tag.casefold() in {existing.casefold() for existing in _definition_attribute_tags(ctrl, block)}:
        raise CadError(ErrorCode.INVALID_ARGS, f"块 {block_name} 已有属性标签 {tag}")
    style = ctrl.style_for(tag + prompt + default)
    mode = ATTR_INVISIBLE if invisible else ATTR_NORMAL
    point = ctrl._point(position)
    attr = ctrl._write(
        lambda: block.AddAttribute(float(height), mode, prompt or tag, point, tag, default),
        label=f"添加属性 {tag}",
    )
    if style is not None:
        ctrl.set_verified(attr, "StyleName", style)

    return {"block": block_name, "tag": tag, "default": default}


def explode_block(ctrl: Any, handle: str) -> dict[str, Any]:
    """炸开块参照，返回炸出来的实体 handle。"""
    ref = ctrl.resolve(handle)
    if ctrl._retry(lambda: ref.ObjectName, label="核对块参照类型") not in (
        "AcDbBlockReference",
        "AcDbMInsertBlock",
    ):
        raise CadError(ErrorCode.INVALID_ARGS, "指定句柄不是块参照")
    parts = ctrl._write(lambda: ref.Explode(), label="炸开块")
    handles = ctrl.register_parts(handle, parts, "exploded")
    try:
        ctrl._write(lambda: ref.Delete(), label="删除原块参照")
    except CadError as exc:
        exc.details.update(original_handle=handle, parts=handles, outcome_unknown=True)
        exc.retryable = False
        exc.hint = "核对原块和已生成的子实体，禁止自动重发。"
        raise
    ctrl._entities.pop(handle.upper(), None)
    return {"exploded": handle, "parts": handles, "part_count": len(handles)}
