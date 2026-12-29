"""上一版培训证「老专业」→ 现行专业名称映射（M9）。

来源：宜搭 2026-12-28 版 `subject_alias`（`_legacy_tmp/yida/subject_alias.json`），
三处证据合成：

1. 宜搭页 `FORM-E0BDC36AA67B4B46A11588226DD367E1YO8G` 动作面板 JS 的常量 `major_map`；
2. 宜搭表单 `FORM-2C8D3F0E1569478ABD1E511BDC6580B6PBMK`（专业类别（资质）映射表）10 行；
3. 宜搭科目表 `FORM-D943…` 600 条抽样里 26 种写法 + 老库 `PXZ_INFO.KMM1~11` 去重 10 类。

语义（与 json 里 `meta.semantics` 一致）：
- `exact` 精确等值，一老专业对一新专业；
- `multi_or` 同一老专业**多值参与**（`见证取样检测（通用）` 对三个新专业），不做唯一归属；
- `name_variant` 同一专业的写法差异（多为「新名 + 检测」），归并到规范名；
- `deprecated` 新标准已取消，**不再换证**，老证保留可查。

换证口径：只转能映射到现行专业的科目；映射不到（已取消 / 未识别）的科目
不进候选名单，也不会被换掉——留在培训证侧。
"""

from __future__ import annotations

import re

MATCH_EXACT = "exact"
MATCH_MULTI_OR = "multi_or"
MATCH_NAME_VARIANT = "name_variant"
MATCH_DEPRECATED = "deprecated"

# (老专业, 新专业 或 None, 匹配类型)
ALIAS_ROWS: list[tuple[str, str | None, str]] = [
    ("见证取样检测（房建）", "建筑材料及构配件", MATCH_EXACT),
    ("见证取样检测（通用）", "建筑材料及构配件", MATCH_MULTI_OR),
    ("见证取样检测（通用）", "市政工程材料", MATCH_MULTI_OR),
    ("见证取样检测（通用）", "道路工程", MATCH_MULTI_OR),
    ("主体结构工程现场检测", "主体结构及装饰装修（主体结构）", MATCH_EXACT),
    ("室内环境质量检测", "主体结构及装饰装修（室内环境）", MATCH_EXACT),
    ("钢结构工程检测", "钢结构", MATCH_EXACT),
    ("地基基础工程检测", "地基基础", MATCH_EXACT),
    ("建筑节能检测", "建筑节能", MATCH_EXACT),
    ("建筑幕墙工程检测", "建筑幕墙", MATCH_EXACT),
    ("市政桥梁检测", "桥梁及地下工程", MATCH_EXACT),
    ("建筑材料及构配件检测", "建筑材料及构配件", MATCH_NAME_VARIANT),
    ("主体结构及装饰装修（主体结构）检测", "主体结构及装饰装修（主体结构）", MATCH_NAME_VARIANT),
    ("主体结构及装饰装修（室内环境）检测", "主体结构及装饰装修（室内环境）", MATCH_NAME_VARIANT),
    ("钢结构检测", "钢结构", MATCH_NAME_VARIANT),
    ("地基基础检测", "地基基础", MATCH_NAME_VARIANT),
    ("市政工程材料检测", "市政工程材料", MATCH_NAME_VARIANT),
    ("道路工程检测", "道路工程", MATCH_NAME_VARIANT),
    ("桥梁及地下工程检测", "桥梁及地下工程", MATCH_NAME_VARIANT),
    ("建筑智能化系统工程质量检测", None, MATCH_DEPRECATED),
]

# 老专业 → 现行专业列表（multi_or 一行对多个新专业，故值是列表）
ALIAS: dict[str, list[str]] = {}
MATCH_TYPE: dict[str, str] = {}
for _old, _new, _kind in ALIAS_ROWS:
    MATCH_TYPE[_old] = _kind
    if _new:
        names = ALIAS.setdefault(_old, [])
        if _new not in names:
            names.append(_new)

# 新标准已取消的科目：不换证，老证保留可查
DEPRECATED = {old for old, new, kind in ALIAS_ROWS if kind == MATCH_DEPRECATED}

# 老表 / 宜搭里一个单元格可能塞多个专业，分隔符不止一种
_SPLIT = re.compile(r"[、,，;；/\|\s]+")
# 「（通用）」这类括号里的顿号不是分隔符，先保护
_BRACKET = re.compile(r"[（(][^）)]*[）)]")


def split_majors(raw: str) -> list[str]:
    """把「见证取样检测（通用）、主体结构工程现场检测」拆成专业列表。"""
    text = (raw or "").strip()
    if not text:
        return []
    protected: list[str] = []

    def _keep(match: re.Match) -> str:
        protected.append(match.group(0))
        return f"\x00{len(protected) - 1}\x00"

    shielded = _BRACKET.sub(_keep, text)
    parts = [part.strip() for part in _SPLIT.split(shielded) if part.strip()]
    restored: list[str] = []
    for part in parts:
        for index, value in enumerate(protected):
            part = part.replace(f"\x00{index}\x00", value)
        if part:
            restored.append(part)
    return restored


def normalize_major(name: str) -> list[str]:
    """老专业名 → 现行专业列表；已取消或识别不了返回空列表。"""
    key = (name or "").strip()
    if not key:
        return []
    if key in ALIAS:
        return list(ALIAS[key])
    # 写法兜底：末尾多一个「检测」的写法统一归并
    if key.endswith("检测") and key[:-2] in ALIAS:
        return list(ALIAS[key[:-2]])
    return []


def is_deprecated(name: str) -> bool:
    key = (name or "").strip()
    return key in DEPRECATED


def normalize_majors(raw: str) -> list[str]:
    """整格文本 → 去重后的现行专业列表（顺序按出现先后）。"""
    names: list[str] = []
    for major in split_majors(raw):
        for new_name in normalize_major(major):
            if new_name not in names:
                names.append(new_name)
    return names
