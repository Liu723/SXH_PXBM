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

from apps.compat.rules import EMPTY_RESULT_MESSAGE, INNER_XML_DECLARATION, SUCCESS_CODE


def inner_encoding() -> str:
    return getattr(settings, "INNER_XML_ENCODING", "GBK")


def inner_xml_mode() -> str:
    return getattr(settings, "INNER_XML_MODE", "escape")


def build_inner_xml(
    *,
    code: str = SUCCESS_CODE,
    fields: Iterable[tuple[str, object]] | None = None,
    declaration: bool = True,
) -> str:
    """拼内层 XML 文本（未转义）。`fields` 保序输出，规则见模块 docstring。"""
    parts = [INNER_XML_DECLARATION] if declaration else []
    parts.append("<xml>")
    parts.append(f"<code>{_xml_escape(code)}</code>")
    for name, value in fields or ():
        if isinstance(value, (list, tuple)):
            continue  # 空/列表字段由调用方自行展开，这里不渲染空标签
        if value is None:
            parts.append(f"<{name}>None</{name}>")
        else:
            parts.append(f"<{name}>{_xml_escape(str(value))}</{name}>")
    parts.append("</xml>")
    return "".join(parts)


def build_empty_inner_xml(message: str = EMPTY_RESULT_MESSAGE) -> str:
    """占位空结果：`code=err` + `msg`（与 golden G03 同形）。"""
    return build_inner_xml(code="err", fields=[("msg", message)])


def encode_inner_bytes(text: str) -> bytes:
    """按 GBK 编码内层 XML；不可编码字符退化为数字字符引用。"""
    return text.encode(inner_encoding(), errors="xmlcharrefreplace")


def decode_inner_bytes(raw: bytes) -> str:
    return raw.decode(inner_encoding())
