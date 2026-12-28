"""M3 golden 回归测试：只读契约，不碰数据库、不接生产。

golden 来源：`apps/compat/tests/golden/g01..g10`（10 组，由分析会话自老生产源码
`/root/zjgcjsserver_production/soap_service/views.py` 的 `dict_to_xml` 与现网 WSDL 抽样而成）。

本阶段（骨架期）断言"外层 escape + 内层 GBK XML"这两条硬契约；
`expected_inner_xml` 的逐字比对要等数据适配器接入后启用（见 test_inner_xml_verbatim_pending）。
"""

from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse
from lxml import etree

from apps.compat import rules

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
    "getMansByDwmWithXml": {"dwm": "测试单位"},
    "getMansPage": {"userid": "compat_test", "password": "compat_test"},
    "getMansByPageIndex": {"userid": "compat_test", "password": "compat_test", "pageIndex": "1"},
}


def load_cases() -> list[dict]:
    cases = []
    for path in sorted(GOLDEN_DIR.glob("g*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        if case.get("case_id"):
            cases.append(case)
    return cases


class SoapContractGoldenTest(SimpleTestCase):
    """逐组回放 golden，校验 escape / GBK / result 元素。"""

    def test_golden_set_present(self):
        cases = load_cases()
        self.assertEqual(len(cases), 10, "golden 应为 10 组（g01..g10）")
        self.assertEqual({case["method"] for case in cases} >= {"manPxzAndKmsInfo"}, True)

    def test_outer_escape_and_inner_gbk(self):
        url = reverse("compat:soap")
        for case in load_cases():
            with self.subTest(case=case["case_id"]):
                method = case["method"]
                arguments = "".join(
                    f"<tns:{key}>{xml_escape(str(value))}</tns:{key}>"
                    for key, value in METHOD_ARGS[method].items()
                )
                payload = SOAP_ENVELOPE.format(
                    namespace=rules.NAMESPACE, method=method, arguments=arguments
                )
                response = self.client.post(
                    url,
                    data=payload.encode("utf-8"),
                    content_type="text/xml; charset=utf-8",
                    HTTP_SOAPACTION=f'"{case["soap_action"]}"',
                )
                self.assertEqual(response.status_code, 200, response.content[:300])
                content = response.content

                # 1) 外层必须是 escape：内层声明以转义文本出现，且没有 CDATA / 真实子元素
                declaration = case["inner_xml_declaration"]
                escaped_declaration = (
                    declaration.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                    .encode("utf-8")
                )
                self.assertIn(escaped_declaration, content, "缺少转义后的内层 XML 声明")
                self.assertNotIn(b"<![CDATA[", content, "老客户端不接受 CDATA")
                self.assertNotIn(b"<xml>", content, "内层 XML 不能作为真实子元素内嵌")

                # 2) 内层按 GBK 解码后仍是合法 XML，根元素为 <xml>，code 取 ok/err
                outer = etree.fromstring(content)
                nodes = outer.xpath(
                    f"//*[local-name()='{case['outer_result_element']}']"
                )
                self.assertEqual(len(nodes), 1, f"缺少结果元素 {case['outer_result_element']}")
                inner_text = nodes[0].text or ""
                inner_bytes = inner_text.encode(case["inner_encoding"])  # 不可编码会抛错
                inner = etree.fromstring(inner_bytes)
                self.assertEqual(inner.tag, rules.INNER_XML_ROOT)
                code = (inner.findtext("code") or "").strip()
                self.assertIn(code, {"ok", "err"})

    def test_inner_xml_verbatim_pending(self):
        """逐字比对（含元素顺序、None 字面量、空 list 不渲染）留待适配器接入。"""
        self.skipTest("骨架期未接数据：expected_inner_xml 逐字比对在数据适配器落地后启用")

    def test_wsdl_available_without_trailing_slash(self):
        response = self.client.get(reverse("compat:soap"), {"wsdl": ""})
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
        built.encode("GBK")  # 内层必须可按 GBK 编码
