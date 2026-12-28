"""按图内文字位置匹配房间名称。"""

from collections.abc import Sequence

from ..geometry import Room

#: 房间名的最大字数。中文房间名基本在 2~6 字（"卧室""主卧""设备管井"），
#: 放到 10 已经很宽松；再长的几乎都是设计说明、做法标注一类的句子。
MAX_ROOM_NAME_LENGTH = 10

#: 出现这些字样的文字不是房间名——图纸上到处都是这类说明性文字
NON_ROOM_NAME_HINTS = (
    "详见",
    "说明",
    "做法",
    "本图",
    "施工",
    "标高",
    "标注",
    "图例",
    "注：",
    "备注",
    "见图",
    "按国标",
    "参见",
)


def looks_like_room_name(text: str) -> bool:
    """判断一段文字像不像房间名。

    宁可漏配也不要错配：错误的房间名会让规则引擎选错规范条款，
    比没有名字更危险（没名字时会退回按几何分类，那是安全的默认）。
    """
    clean = (text or "").strip()
    if not clean or len(clean) > MAX_ROOM_NAME_LENGTH:
        return False
    if any(hint in clean for hint in NON_ROOM_NAME_HINTS):
        return False
    # 纯数字/尺寸标注不是房间名
    if clean.replace(".", "").replace("-", "").replace("×", "").isdigit():
        return False
    return True


def assign_names_from_text(
    rooms: Sequence[Room],
    texts: Sequence[tuple[str, tuple[float, float]]],
    *,
    overwrite: bool = False,
) -> int:
    """把文字标注按"落在哪个多边形里"归属到房间。

    很多建筑图的房间名就是普通文字（天正标注或原生文字），只要位置在房间内
    就能配上。这比面积匹配更直接，能拿到"卧室/客厅"这类真正的功能名。

    注意：拿不到名字不是问题——布点主要靠几何分类（见 classify），
    名字只是让规则选择更精确。
    """
    assigned = 0
    for text, pos in texts:
        if not looks_like_room_name(text):
            continue
        clean = text.strip()
        for room in rooms:
            if len(room.polygon) < 3:
                continue
            if not overwrite and room.name and not room.name.startswith("区域"):
                continue
            if room.contains(pos):
                room.name = clean
                assigned += 1
                break
    return assigned
