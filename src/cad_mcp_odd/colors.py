"""中文及英文颜色名、ACI 颜色索引和 CAD 标准线宽。"""

from __future__ import annotations

#: 颜色名 -> AutoCAD 颜色索引 (ACI)
COLOR_NAMES: dict[str, int] = {
    # 中文
    "红": 1,
    "红色": 1,
    "黄": 2,
    "黄色": 2,
    "绿": 3,
    "绿色": 3,
    "青": 4,
    "青色": 4,
    "蓝": 5,
    "蓝色": 5,
    "洋红": 6,
    "洋红色": 6,
    "品红": 6,
    "品红色": 6,
    "白": 7,
    "白色": 7,
    "灰": 8,
    "灰色": 8,
    "浅灰": 9,
    "浅灰色": 9,
    "深灰": 251,
    "深灰色": 251,
    "黑": 250,
    "黑色": 250,
    "棕": 251,
    "棕色": 251,
    "橙": 30,
    "橙色": 30,
    "紫": 200,
    "紫色": 200,
    "粉": 221,
    "粉色": 221,
    "随层": 256,
    "跟随图层": 256,
    # 英文
    "red": 1,
    "yellow": 2,
    "green": 3,
    "cyan": 4,
    "blue": 5,
    "magenta": 6,
    "white": 7,
    "gray": 8,
    "grey": 8,
    "lightgray": 9,
    "light gray": 9,
    "lightgrey": 9,
    "darkgray": 251,
    "dark gray": 251,
    "black": 250,
    "brown": 251,
    "orange": 30,
    "purple": 200,
    "pink": 221,
    "bylayer": 256,
    "byblock": 0,
}

#: ACI 索引合法范围。0=随块, 256=随层
MIN_ACI = 0
MAX_ACI = 256


def resolve_color(value: int | str | None) -> int | None:
    """把颜色名或索引统一解析为 ACI 索引。

    返回 None 表示"不设置颜色"（沿用图层默认）。无法识别的输入返回 None，
    而不是猜一个颜色——猜错的颜色比不设色更难排查。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 的子类，挡一下
        return None
    if isinstance(value, int):
        return value if MIN_ACI <= value <= MAX_ACI else None

    key = str(value).strip()
    if not key:
        return None
    if key.isdigit():
        idx = int(key)
        return idx if MIN_ACI <= idx <= MAX_ACI else None
    return COLOR_NAMES.get(key) or COLOR_NAMES.get(key.lower())


#: CAD 支持的标准线宽（百分之一毫米）。-1=随层, -2=随块, -3=默认
VALID_LINEWEIGHTS: tuple[int, ...] = (
    -3,
    -2,
    -1,
    0,
    5,
    9,
    13,
    15,
    18,
    20,
    25,
    30,
    35,
    40,
    50,
    53,
    60,
    70,
    80,
    90,
    100,
    106,
    120,
    140,
    158,
    200,
    211,
)


def resolve_lineweight(value: int | None) -> int | None:
    """校验线宽。非法值返回 None（不设置），而不是静默改成 0。"""
    if value is None:
        return None
    return value if value in VALID_LINEWEIGHTS else None
