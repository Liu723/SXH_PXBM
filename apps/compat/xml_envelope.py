"""内层 XML 的构造与编码（外层由 spyne 负责转义）。

契约以 `apps/compat/tests/golden/g01..g10` 为准：
- 内层是完整 XML 文档，根元素 `<xml>`（不是 `<response>`），带 `encoding="GBK"` 声明；
- 以**字符串**返回，由 SOAP 层转义成文本（escape，不用 CDATA）；
- 字段按传入顺序输出；缺值为字面量 `None`；空列表整段不输出（不能渲染成 `<kms/>`）；
- 空结果 → `code=err` + `msg`。
"""

from __future__ import annotations

from typing import Iterable

from django.conf import settings
from xml.sax.saxutils import escape as _xml_escape

from apps.compat.rules import (
    EMPTY_RESULT_MESSAGE,
    INNER_XML_DECLARATION,
    INNER_XML_ROOT,
    LIST_ROOT,
    SUCCESS_CODE,
    SUCCESS_RET_CODE,
)


def inner_encoding() -> str:
    return getattr(settings, "INNER_XML_ENCODING", "GBK")


def inner_xml_mode() -> str:
    return getattr(settings, "INNER_XML_MODE", "escape")


def build_inner_xml(
    *,
    root: str = INNER_XML_ROOT,
    code: str = SUCCESS_CODE,
    fields: Iterable[tuple[str, object]] | None = None,
    declaration: bool = True,
) -> str:
    """拼内层 XML 文本（未转义）。`fields` 保序输出，规则见模块 docstring。"""
    parts = [INNER_XML_DECLARATION] if declaration else []
    parts.append(f"<{root}>")
    parts.append(f"<code>{_xml_escape(code)}</code>")
    for name, value in fields or ():
        if isinstance(value, (list, tuple)):
            continue  # 空/列表字段由调用方自行展开，这里不渲染空标签
        if value is None:
            parts.append(f"<{name}>None</{name}>")
        else:
            parts.append(f"<{name}>{_xml_escape(str(value))}</{name}>")
    parts.append(f"</{root}>")
    return "".join(parts)


def build_empty_inner_xml(message: str = EMPTY_RESULT_MESSAGE) -> str:
    """占位空结果：`code=err` + `msg`（与 golden G03 同形）。"""
    return build_inner_xml(code="err", fields=[("msg", message)])


MAN_FIELDS = ["xm", "xb", "age", "sgzBh", "sfzhm", "kms"]
MAN_UNIT_FIELDS = ["dw", "fz"]


def build_pxz_xml(*, code: str = SUCCESS_CODE, fields: Iterable[tuple[str, object]] = ()) -> str:
    """`manPxzAndKmsInfo` 内层报文：`kms` 是重复元素，其余字段保序输出。

    `kms` 为空时不生成任何 `<kms>`（老报文不能出现 `<kms/>`）；某个科目字段缺值写 `None`。
    """
    from apps.compat.kms import KMS_FIELDS

    parts = [INNER_XML_DECLARATION, f"<{INNER_XML_ROOT}>", f"<code>{_xml_escape(code)}</code>"]
    for name, value in fields:
        if name == "kms":
            for km in value or []:
                parts.append("<kms>")
                for key in KMS_FIELDS:
                    parts.append(f"<{key}>{_xml_escape(str(km.get(key)))}</{key}>")
                parts.append("</kms>")
            continue
        if value is None:
            parts.append(f"<{name}>None</{name}>")
        else:
            parts.append(f"<{name}>{_xml_escape(str(value))}</{name}>")
    parts.append(f"</{INNER_XML_ROOT}>")
    return "".join(parts)


def build_man_list_xml(*, mans: Iterable[dict], fzdw: str = "") -> str:
    """列表类接口报文（golden G09/G10 同形）：

    <response><retCode>ok</retCode><rec>N</rec>[<fzdw>..</fzdw>]<man>…</man></response>

    `man` 内字段顺序固定：xm/xb/age/sgzBh/sfzhm/kms，按单位查询时止于此；
    分页接口额外带 dw/fz（`man` 里带单位名与最近发证日期）。
    """
    mans = list(mans)
    parts = [INNER_XML_DECLARATION, f"<{LIST_ROOT}>"]
    parts.append(f"<retCode>{SUCCESS_RET_CODE}</retCode>")
    parts.append(f"<rec>{len(mans)}</rec>")
    if fzdw:
        parts.append(f"<fzdw>{_xml_escape(fzdw)}</fzdw>")
    for man in mans:
        parts.append("<man>")
        for name in MAN_FIELDS:
            # 缺值按老报文输出空元素（golden G09 第二人 kms 为空）
            parts.append(f"<{name}>{_xml_escape(str(man.get(name) or ''))}</{name}>")
        for name in MAN_UNIT_FIELDS:
            if name in man:
                parts.append(f"<{name}>{_xml_escape(str(man.get(name) or ''))}</{name}>")
        parts.append("</man>")
    parts.append(f"</{LIST_ROOT}>")
    return "".join(parts)


def build_list_error_xml(message: str) -> str:
    """列表类接口失败报文（golden G08 同形）：retCode=error + rec=0 + msg。"""
    return (
        f"{INNER_XML_DECLARATION}<{LIST_ROOT}>"
        f"<retCode>error</retCode><rec>0</rec>"
        f"<msg>{_xml_escape(message)}</msg>"
        f"</{LIST_ROOT}>"
    )


def encode_inner_bytes(text: str) -> bytes:
    """按 GBK 编码内层 XML；不可编码字符退化为数字字符引用。"""
    return text.encode(inner_encoding(), errors="xmlcharrefreplace")


def decode_inner_bytes(raw: bytes) -> str:
    return raw.decode(inner_encoding())
