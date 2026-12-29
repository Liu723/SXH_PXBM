"""培训证 10 个科目 → 最新合格证科目（2026-12-29 业务方给定，权威口径）。

| 培训证代码 | 培训证科目 | 合格证科目 |
|---|---|---|
| 01 | 见证取样检测（房建） | 建筑材料及构配件 |
| 02 | 见证取样检测（通用） | 建筑材料及构配件 / 道路工程 / 市政工程材料（一对三，报名时自选） |
| 03 | 地基基础工程检测 | 地基基础 |
| 04 | 室内环境质量检测 | 主体结构及装饰装修（室内环境） |
| 05 | 建筑智能化系统工程质量检测 | 已取消（新证无此科目，换证跳过并标记） |
| 06 | 建筑节能检测 | 建筑节能 |
| 07 | 钢结构工程检测 | 钢结构 |
| 08 | 主体结构工程现场检测 | 主体结构及装饰装修（主体结构） |
| 09 | 建筑幕墙工程检测 | 建筑幕墙 |
| 10 | 市政桥梁检测 | 桥梁及地下工程 |

口径要点：
- 只有**培训证这一代**参与继续教育换证；更早的合格证（2007–2017）和上岗证不进候选；
- 早期换证遗留写法多出「检测」两字（如「建筑材料及构配件检测」），比对做后缀容错；
- 05 已取消：换证直接跳过，行上打「已取消」标记，不参与候选；
- 换证出来的科目**不分 A/B 类**，只有新培训发证的科目才有专业类别。

之前 M9 第一轮按宜搭 `subject_alias` 推断的 20 条写法已作废，以此表为准。
"""

from __future__ import annotations

import re

MATCH_EXACT = "exact"
MATCH_MULTI_OR = "multi_or"
MATCH_DEPRECATED = "deprecated"

# (代码, 培训证科目, 合格证科目列表, 匹配类型)
TRAINING_MAJORS: list[tuple[str, str, list[str], str]] = [
    ("01", "见证取样检测（房建）", ["建筑材料及构配件"], MATCH_EXACT),
    ("02", "见证取样检测（通用）", ["建筑材料及构配件", "道路工程", "市政工程材料"], MATCH_MULTI_OR),
    ("03", "地基基础工程检测", ["地基基础"], MATCH_EXACT),
    ("04", "室内环境质量检测", ["主体结构及装饰装修（室内环境）"], MATCH_EXACT),
    ("05", "建筑智能化系统工程质量检测", [], MATCH_DEPRECATED),
    ("06", "建筑节能检测", ["建筑节能"], MATCH_EXACT),
    ("07", "钢结构工程检测", ["钢结构"], MATCH_EXACT),
    ("08", "主体结构工程现场检测", ["主体结构及装饰装修（主体结构）"], MATCH_EXACT),
    ("09", "建筑幕墙工程检测", ["建筑幕墙"], MATCH_EXACT),
    ("10", "市政桥梁检测", ["桥梁及地下工程"], MATCH_EXACT),
]

# 培训证科目 → 合格证科目（一对多为多个）
ALIAS: dict[str, list[str]] = {}
# 培训证科目 → 培训证代码
MAJOR_CODE: dict[str, str] = {}
MATCH_TYPE: dict[str, str] = {}
for _code, _old, _news, _kind in TRAINING_MAJORS:
    MAJOR_CODE[_old] = _code
    MATCH_TYPE[_old] = _kind
    ALIAS[_old] = list(_news)

# 新标准已取消的科目：不换证，只打标记
DEPRECATED = {old for _code, old, _news, kind in TRAINING_MAJORS if kind == MATCH_DEPRECATED}

# 一个单元格可能塞多个科目，分隔符不止一种
_SPLIT = re.compile(r"[、,，;；/\|\s]+")
# 「（通用）」这类括号里的顿号不是分隔符，先保护
_BRACKET = re.compile(r"[（(][^）)]*[）)]")

# 早期换证遗留写法多出的「检测」后缀（只容忍末尾这一处）
_SUFFIX = "检测"


def split_majors(raw: str) -> list[str]:
    """把「见证取样检测（通用）、主体结构工程现场检测」拆成科目列表。"""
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


def canonical_major(name: str) -> str:
    """把写法归一到培训证科目：`钢结构工程检测检测` / `钢结构` 之类先试原值，再容错。"""
    key = (name or "").strip()
    if not key:
        return ""
    if key in ALIAS:
        return key
    # 早期遗留写法：合格证/换证名 + 「检测」
    if key.endswith(_SUFFIX) and key[: -len(_SUFFIX)] in ALIAS:
        return key[: -len(_SUFFIX)]
    # 反向容错：少写「检测」的老写法
    if f"{key}{_SUFFIX}" in ALIAS:
        return f"{key}{_SUFFIX}"
    return ""


def normalize_major(name: str) -> list[str]:
    """培训证科目 → 合格证科目列表；已取消或识别不了返回空列表。"""
    canonical = canonical_major(name)
    if not canonical:
        return []
    return list(ALIAS[canonical])


def normalize_majors(raw: str) -> list[str]:
    """整格文本 → 去重后的合格证科目列表（顺序按出现先后）。"""
    names: list[str] = []
    for major in split_majors(raw):
        for new_name in normalize_major(major):
            if new_name not in names:
                names.append(new_name)
    return names


def is_deprecated(name: str) -> bool:
    return canonical_major(name) in DEPRECATED


def code_of(name: str) -> str:
    """培训证代码（01–10），识别不了返回空串。"""
    return MAJOR_CODE.get(canonical_major(name), "")


def strip_suffix(name: str) -> str:
    """去掉早期换证遗留的「检测」后缀，用于合格证科目名的容错比对。"""
    key = (name or "").strip()
    if key.endswith(_SUFFIX) and len(key) > len(_SUFFIX):
        return key[: -len(_SUFFIX)]
    return key


def same_major(left: str, right: str) -> bool:
    """两个合格证科目名是否同一个：`建筑材料及构配件检测` == `建筑材料及构配件`。"""
    return strip_suffix(left) == strip_suffix(right)

