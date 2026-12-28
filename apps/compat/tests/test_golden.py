"""M3 golden 回归测试：契约层 + 已接数据源的逐字比对。

golden 来源：`apps/compat/tests/golden/g01..g10`（分析会话自老生产 `views.py` 的 `dict_to_xml`
与现网 WSDL 抽样，人名/单位/证件已脱敏）。

- 10 组全部校验「外层 escape + 内层可 GBK 解码 + 根元素/结果码合法」；
- 逐字比对只对**已接数据源**的用例打开：G03（manPxz 空结果分支）、G08/G09/G10（老库列表类，
  适配器在测试里回放 golden 行，不连库）；G01/G02/G04–G07 需宜搭数据，保持 skip 并列出缺口。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse
from lxml import etree

from apps.compat import rules
from apps.compat.adapters import legacy as legacy_adapter

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

SOAP_ENVELOPE = """<?xml version="1.0" encoding="utf-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
                  xmlns:tns="{namespace}">
  <soapenv:Body>
    <tns:{method}>{arguments}</tns:{method}>
  </soapenv:Body>
</soapenv:Envelope>"""

# 各方法的最小入参（真实口令/身份证禁止入库，这里用占位值）
METHOD_ARGS = {
    "manPxzAndKmsInfo": {"userid": "compat_test", "password": "compat_test", "sfzhm": "330106199001011234"},
    "getMansByDwmWithXml": {"dwm": "浙江省××建设工程检测有限公司"},
    "getMansPage": {"userid": "compat_test", "password": "compat_test"},
    "getMansByPageIndex": {"userid": "compat_test", "password": "compat_test", "pageIndex": "1"},
}

# 已接数据源、可做逐字比对的用例
WIRED_CASES = {"G03", "G08", "G09", "G10"}
# 缺口：manPxzAndKmsInfo 的成功报文需要宜搭字段（承诺制/已考核、科目 A/B、手机号）
PENDING_CASES = {"G01", "G02", "G04", "G05", "G06", "G07"}


def load_cases() -> list[dict]:
    cases = []
    for path in sorted(GOLDEN_DIR.glob("g*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        if case.get("case_id"):
            cases.append(case)
    return cases


def normalize(xml_text: str) -> str:
    """golden 明确「缩进不参与比较」；内层声明单独记在 inner_xml_declaration，比对时剥掉。"""
    text = xml_text.strip()
    if text.startswith("<?xml"):
        text = text.split("?>", 1)[1].lstrip()
    return re.sub(r">\s+<", "><", text)


def mock_adapters(list_mans=None, page=None):
    """一次性屏蔽三个适配器：SimpleTestCase 不许连库，契约测试用回放数据。"""
    page = page or {"fzdw": rules.ISSUING_ORG, "rec": 0, "total": 0,
                    "page_index": 1, "page_size": rules.MANS_PAGE_SIZE, "mans": []}
    return [
        mock.patch.object(legacy_adapter, "list_mans_by_dwm", return_value=list_mans or []),
        mock.patch.object(legacy_adapter, "get_mans_page", return_value=page),
        mock.patch.object(legacy_adapter, "get_mans_by_page_index", return_value=page),
    ]


def post_soap(client, method: str, soap_action: str, arguments: dict | None = None):
    arguments = METHOD_ARGS[method] if arguments is None else arguments
    body = "".join(
        f"<tns:{key}>{xml_escape(str(value))}</tns:{key}>" for key, value in arguments.items()
    )
    payload = SOAP_ENVELOPE.format(
        namespace=rules.NAMESPACE, method=method, arguments=body
    )
    return client.post(
        reverse("compat:soap"),
        data=payload.encode("utf-8"),
        content_type="text/xml; charset=utf-8",
        HTTP_SOAPACTION=f'"{soap_action}"',
    )


def result_text(content: bytes, element: str) -> str:
    outer = etree.fromstring(content)
    nodes = outer.xpath(f"//*[local-name()='{element}']")
    assert len(nodes) == 1, f"缺少结果元素 {element}"
    return nodes[0].text or ""


def mans_from_golden(case: dict) -> list[dict]:
    """把 golden 里的 <man> 还原成适配器行，用于校验序列化顺序（数据回放，不连库）。"""
    inner = etree.fromstring(case["expected_inner_xml"].encode("utf-8"))
    rows = []
    for man in inner.findall("man"):
        rows.append({child.tag: (child.text or "") for child in man})
    return rows


class SoapContractGoldenTest(SimpleTestCase):
    """逐组回放 golden，校验 escape / GBK / 根元素 / 结果码。"""

    def test_golden_set_present(self):
        cases = load_cases()
        self.assertEqual(len(cases), 10, "golden 应为 10 组（g01..g10）")

    def test_outer_escape_and_inner_gbk(self):
        patchers = mock_adapters()
        for patcher in patchers:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        for case in load_cases():
            with self.subTest(case=case["case_id"]):
                response = post_soap(self.client, case["method"], case["soap_action"])
                self.assertEqual(response.status_code, 200, response.content[:300])
                content = response.content

                # 1) 外层必须是 escape：内层声明以转义文本出现，且没有 CDATA / 真实子元素
                declaration = case["inner_xml_declaration"]
                escaped = (
                    declaration.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                ).encode("utf-8")
                self.assertIn(escaped, content, "缺少转义后的内层 XML 声明")
                self.assertNotIn(b"<![CDATA[", content, "老客户端不接受 CDATA")
                self.assertNotIn(b"<xml>", content, "内层 XML 不能作为真实子元素内嵌")

                # 2) 内层按 GBK 解码后仍是合法 XML，根元素与结果码合法
                inner_text = result_text(content, case["outer_result_element"])
                inner = etree.fromstring(inner_text.encode(case["inner_encoding"]))
                if inner.tag == rules.INNER_XML_ROOT:
                    self.assertIn((inner.findtext("code") or "").strip(), {"ok", "err"})
                else:
                    self.assertEqual(inner.tag, rules.LIST_ROOT)
                    self.assertIn((inner.findtext("retCode") or "").strip(), {"ok", "error"})

    def test_verbatim_for_wired_cases(self):
        """已接数据源的 4 组逐字比对（含 man 字段顺序）。"""
        cases = {case["case_id"]: case for case in load_cases()}
        self.assertTrue(WIRED_CASES <= set(cases))

        def run(case_id: str, patcher=None):
            case = cases[case_id]
            patches = [patcher] if patcher else mock_adapters()
            for p in patches:
                p.start()
            try:
                response = post_soap(self.client, case["method"], case["soap_action"], {})
            finally:
                for p in patches:
                    p.stop()
            self.assertEqual(response.status_code, 200)
            actual = result_text(response.content, case["outer_result_element"])
            self.assertEqual(
                normalize(actual),
                normalize(case["expected_inner_xml"]),
                f"{case_id} 内层报文与 golden 不一致",
            )

        # G03：manPxz 未接数据源 → 空结果分支（已实现），直接比
        run("G03")
        # G08：单位不存在
        run("G08")
        # G09：按单位列人员（数据回放）
        run(
            "G09",
            mock.patch.object(
                legacy_adapter, "list_mans_by_dwm", return_value=mans_from_golden(cases["G09"])
            ),
        )
        # G10：分页（带 fzdw 与 dw/fz）
        page = {
            "fzdw": rules.ISSUING_ORG,
            "rec": len(mans_from_golden(cases["G10"])),
            "total": 2,
            "page_index": 1,
            "page_size": rules.MANS_PAGE_SIZE,
            "mans": mans_from_golden(cases["G10"]),
        }
        run("G10", mock.patch.object(legacy_adapter, "get_mans_by_page_index", return_value=page))

    def test_pending_cases_documented(self):
        """未接宜搭的 6 组显式 skip，避免用占位数据假绿。"""
        cases = {case["case_id"] for case in load_cases()}
        self.assertEqual(PENDING_CASES, cases - WIRED_CASES)
        self.skipTest("G01/G02/G04–G07 需宜搭（D943D3FF/8D65B1A0）的承诺制、科目 A/B、手机号")

    def test_wsdl_available_without_trailing_slash(self):
        url = reverse("compat:soap")
        self.assertEqual(url, "/api/v1/association/soap")
        response = self.client.get(url, {"wsdl": ""})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8", "replace")
        self.assertIn(f'targetNamespace="{rules.NAMESPACE}"', body)
        self.assertIn('name="SgzData"', body)
        for method in ("manPxzAndKmsInfo", "getMansByDwmWithXml", "getMansPage", "getMansByPageIndex"):
            self.assertIn(f'operation name="{method}"', body)


class CompatRulesTest(SimpleTestCase):
    """settings 开关与 rules 口径的最小校验。"""

    def test_settings_flags(self):
        self.assertEqual(settings.INNER_XML_MODE, "escape")
        self.assertEqual(settings.INNER_XML_ENCODING, "GBK")
        self.assertIs(settings.COMPAT_FIX_MTEL_500, False)

    def test_six_rules_declared(self):
        self.assertEqual(len(rules.RULES), 6)
        self.assertEqual(len(set(rules.RULES)), 6)

    def test_four_return_code_fields(self):
        self.assertEqual(set(rules.RETURN_CODE_FIELDS), {"code", "retCode", "err", "error"})
        self.assertEqual(rules.RETURN_CODE_FIELDS["code"]["success"], "ok")
        self.assertEqual(rules.RETURN_CODE_FIELDS["code"]["failure"], "err")

    def test_inner_xml_builder_rules(self):
        """空列表不渲染、None 输出字面量、声明与根元素符合老口径。"""
        from apps.compat.xml_envelope import build_empty_inner_xml, build_inner_xml

        empty = build_empty_inner_xml()
        self.assertTrue(empty.startswith(rules.INNER_XML_DECLARATION))
        self.assertIn("<code>err</code>", empty)

        built = build_inner_xml(fields=[("dwm", None), ("kms", []), ("fzrq", "2024-05-20")])
        self.assertIn("<dwm>None</dwm>", built)
        self.assertNotIn("<kms", built)
        self.assertIn("<fzrq>2024-05-20</fzrq>", built)
        built.encode("GBK")

    def test_man_list_builder_matches_golden_shape(self):
        xml_text = rules  # noqa: F841 - 仅为可读性，实际断言在下
        from apps.compat.xml_envelope import build_list_error_xml, build_man_list_xml

        error = build_list_error_xml(rules.UNIT_NOT_FOUND_MESSAGE)
        self.assertIn("<retCode>error</retCode><rec>0</rec>", error)
        self.assertIn(f"<msg>{rules.UNIT_NOT_FOUND_MESSAGE}</msg>", error)

        success = build_man_list_xml(
            mans=[{"xm": "张××", "xb": "男", "age": "36", "sgzBh": "浙质检031423",
                   "sfzhm": "330106********1234", "kms": "地基基础A,钢结构B"}],
        )
        self.assertIn("<retCode>ok</retCode><rec>1</rec>", success)
        order = ["<xm>", "<xb>", "<age>", "<sgzBh>", "<sfzhm>", "<kms>"]
        positions = [success.index(tag) for tag in order]
        self.assertEqual(positions, sorted(positions), "man 字段顺序必须与 golden 一致")
