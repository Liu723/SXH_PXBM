"""M3 golden 回归测试：契约层 + 逐字比对。

golden 来源：`apps/compat/tests/golden/g01..g11`。其中 G01/G02/G04/G05/G06/G07/G09/G11 已于
2026-12-29 从**线上老服务**实采真实回包重建（人名/身份证/手机号为真实值，仅本地保存，
禁止入库）；G03/G08/G10 为口径样例。

- 全部用例校验「外层 escape + 内层可 GBK 解码 + 根元素/结果码合法」；
- 逐字比对跑全部 11 组：manPxz 用 golden 里的 `adapter_stub`（真实宜搭子表行）
  回放数据源；列表类用适配器回放 golden 里的 man 行，不连库、不联网。
"""

from __future__ import annotations

import json
import re
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from lxml import etree

from apps.compat import rules
from apps.compat.adapters import legacy as legacy_adapter
from apps.compat.adapters import yida as yida_adapter

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

SOAP_ENVELOPE = """<?xml version="1.0" encoding="utf-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
                  xmlns:tns="{namespace}">
  <soapenv:Body>
    <tns:{method}>{arguments}</tns:{method}>
  </soapenv:Body>
</soapenv:Envelope>"""

# 测试口令：真实口令只在环境变量里，golden 与测试代码都不出现
TEST_USER = "compat_test"
TEST_PASSWORD = "compat_test"

# 各方法的最小入参（真实口令/身份证禁止入库，这里用占位值）
METHOD_ARGS = {
    "manPxzAndKmsInfo": {"userid": TEST_USER, "password": TEST_PASSWORD, "sfzhm": "330106199001011234"},
    "getMansByDwmWithXml": {"dwm": "浙江省××建设工程检测有限公司"},
    "getMansPage": {"userid": TEST_USER, "password": TEST_PASSWORD},
    "getMansByPageIndex": {"userid": TEST_USER, "password": TEST_PASSWORD, "pageIndex": "1"},
}

# 已用真实数据回放、可做逐字比对的用例（11/11）
WIRED_CASES = {"G01", "G02", "G03", "G04", "G05", "G06", "G07", "G08", "G09", "G10", "G11"}
# 无缺口：G04 已用线上真实样本（三科目 A/B 全部撤证 → kms 整段不输出）替换占位
PENDING_CASES: set[str] = set()

AUTH_OVERRIDE = dict(COMPAT_SOAP_USER=TEST_USER, COMPAT_SOAP_PASSWORD_HASH=TEST_PASSWORD)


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
    """一次性屏蔽所有外部数据源：SimpleTestCase 不许连库/联网，契约测试用回放数据。"""
    page = page or {"fzdw": rules.ISSUING_ORG, "rec": 0, "total": 0,
                    "page_index": 1, "page_size": rules.MANS_PAGE_SIZE, "mans": []}
    return [
        mock.patch.object(legacy_adapter, "list_mans_by_dwm", return_value=list_mans or []),
        mock.patch.object(legacy_adapter, "get_mans_page", return_value=page),
        mock.patch.object(legacy_adapter, "get_mans_by_page_index", return_value=page),
        mock.patch.object(yida_adapter, "fetch_cert", return_value=None),
        mock.patch.object(yida_adapter, "fetch_person", return_value=None),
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


@override_settings(**AUTH_OVERRIDE)
class SoapContractGoldenTest(SimpleTestCase):
    """逐组回放 golden，校验 escape / GBK / 根元素 / 结果码。"""

    def test_golden_set_present(self):
        cases = load_cases()
        self.assertEqual(len(cases), 11, "golden 应为 11 组（g01..g11）")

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
        """9 组逐字比对：manPxz 回放宜搭原始行，列表类回放 golden 里的 man 行。"""
        cases = {case["case_id"]: case for case in load_cases()}
        self.assertTrue(WIRED_CASES <= set(cases))
        self.assertEqual(PENDING_CASES, set(cases) - WIRED_CASES)

        def run(case_id: str, *patchers):
            case = cases[case_id]
            with ExitStack() as stack:
                for patcher in patchers:
                    stack.enter_context(patcher)
                args = dict(METHOD_ARGS[case["method"]])
                args.update(case.get("request_args") or {})
                response = post_soap(self.client, case["method"], case["soap_action"], args)
            self.assertEqual(response.status_code, 200)
            actual = result_text(response.content, case["outer_result_element"])
            self.assertEqual(
                normalize(actual),
                normalize(case["expected_inner_xml"]),
                f"{case_id} 内层报文与 golden 不一致",
            )

        def yida_stub(case_id: str):
            """按 golden 的 adapter_stub 回放宜搭两表结果（cert 为 None 表示查无此人）。"""
            stub = cases[case_id].get("adapter_stub") or {}
            return [
                mock.patch.object(yida_adapter, "fetch_cert", return_value=stub.get("cert")),
                mock.patch.object(
                    yida_adapter,
                    "fetch_person",
                    return_value={"mtel": stub["mtel"]} if "mtel" in stub else None,
                ),
            ]

        for case_id in ("G01", "G02", "G03", "G04", "G05", "G06", "G07", "G11"):
            run(case_id, *yida_stub(case_id))
        # G08：单位不存在
        run("G08", mock.patch.object(legacy_adapter, "list_mans_by_dwm", return_value=[]))
        # G09：按单位列人员（数据回放，字段顺序含空 kms / 空 sgzBh）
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
        """10 组全部可逐字比对，没有占位缺口。"""
        self.assertEqual(WIRED_CASES, {case["case_id"] for case in load_cases()})
        self.assertEqual(PENDING_CASES, set())

    def test_man_pxz_rejects_bad_credentials(self):
        """口令只从环境变量注入：未配置/不匹配时按老口径返回「用户名或密码错误」。"""
        with self.settings(COMPAT_SOAP_PASSWORD_HASH=""), (
            mock.patch.object(yida_adapter, "fetch_cert", return_value=None)
        ), mock.patch.object(yida_adapter, "fetch_person", return_value=None):
            response = post_soap(self.client, "manPxzAndKmsInfo", "manPxzAndKmsInfo")
        inner = result_text(response.content, "manPxzAndKmsInfoResult")
        self.assertIn("<code>err</code>", inner)
        self.assertIn(rules.AUTH_FAILED_MESSAGE, inner)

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

    def test_kms_judgement_branches(self):
        """六个判定分支：承诺制/非承诺制、已考核/未考核、`-`、撤证与补考不合格整段跳过。"""
        from apps.compat.kms import build_kms

        def row(name, **kwargs):
            data = {"selectField_lolhb68x": name}
            data.update(kwargs)
            return data

        rows = [
            # 承诺制 + 首考合格 → 已考核
            row("地基基础", selectField_lzqgth0l="承诺制", selectField_lzqkbb35="首考合格"),
            # 承诺制 + 实操待考核 + 未考核 → 未考核
            row("钢结构", selectField_lzqgth0m="承诺制", selectField_lzqrty1l="未考核",
                selectField_lzqrty1o="实操待考核"),
            # 非承诺制 + 两侧日期都空 → 半角减号
            row("道路工程"),
            # 双撤证 → 整段不输出
            row("建筑幕墙", selectField_lzqgth0l="承诺制",
                selectField_lzqrty1n="已撤证", selectField_lzqrty1o="已撤证"),
            # 补考不合格（双无效）→ 整段不输出
            row("桥梁及地下工程", selectField_lzqgth0l="承诺制",
                selectField_lzqkbb35="补考不合格", selectField_lzqrty1l="补考不合格"),
            # 一侧补考不合格、另一侧为空 → 整段不输出
            row("市政工程材料", selectField_lzqgth0l="承诺制", selectField_lzqkbb35="补考不合格"),
            # 主体结构（主体结构）统一成大类名
            row("主体结构及装饰装修（主体结构）", selectField_lzqgth0l="承诺制",
                selectField_lzqkbb35="补考合格"),
        ]
        kms = build_kms(rows)
        self.assertEqual(
            [(item["km_type"], item["km_status"], item["km_name"]) for item in kms],
            [
                ("承诺制", "已考核", "地基基础"),
                ("承诺制", "未考核", "钢结构"),
                ("非承诺制", "-", "道路工程"),
                ("承诺制", "已考核", "主体结构及装饰装修"),
            ],
        )

    def test_kms_keeps_indoor_env_and_renames_parent_structure(self):
        """回包口径（以实采 golden 为准）：室内环境原样输出；主体结构调整为大类名；不是截断。"""
        from apps.compat.kms import build_kms

        def row(name, **kwargs):
            data = {"selectField_lolhb68x": name}
            data.update(kwargs)
            return data

        ok = {"selectField_lzqgth0l": "承诺制", "selectField_lzqkbb35": "首考合格"}
        kms = build_kms(
            [
                row("主体结构及装饰装修（室内环境）", **ok),
                row("主体结构及装饰装修（主体结构）", **ok),
                # 早期遗留写法多一个「检测」：仍是同一科目，改名成大类名
                row("主体结构及装饰装修（主体结构）检测", **ok),
                # 名字只是前缀相同、不是同一科目：必须原样输出（不能截断）
                row("主体结构及装饰装修（主体结构）改造", **ok),
                row("建筑材料及构配件", **ok),
            ]
        )
        self.assertEqual(
            [(item["km_status"], item["km_name"]) for item in kms],
            [
                ("已考核", "主体结构及装饰装修（室内环境）"),
                ("已考核", "主体结构及装饰装修"),
                ("已考核", "主体结构及装饰装修"),
                ("已考核", "主体结构及装饰装修（主体结构）改造"),
                ("已考核", "建筑材料及构配件"),
            ],
        )

    def test_pxz_builder_rules(self):
        """kms 为空不生成标签；缺值字面量 None；字段顺序与老报文一致。"""
        from apps.compat.xml_envelope import build_pxz_xml

        xml_text = build_pxz_xml(
            fields=[
                ("dwm", None),
                ("pxzbh", "浙质检000001"),
                ("kms", [{"km_type": "承诺制", "km_status": "已考核", "km_name": "地基基础"}]),
                ("fzrq", None),
                ("xm", "张××"),
                ("sfzhm", "330106********1234"),
                ("mtel", "-"),
            ]
        )
        self.assertTrue(xml_text.startswith(rules.INNER_XML_DECLARATION))
        self.assertIn("<dwm>None</dwm>", xml_text)
        self.assertIn("<fzrq>None</fzrq>", xml_text)
        order = ["<dwm>", "<pxzbh>", "<kms>", "<km_type>", "<km_status>", "<km_name>", "<fzrq>", "<xm>", "<sfzhm>", "<mtel>"]
        positions = [xml_text.index(tag) for tag in order]
        self.assertEqual(positions, sorted(positions), "manPxz 字段顺序必须与 golden 一致")

        # 空 mtel 必须是空元素（G11 实采：`<mtel></mtel>`），不能渲染成 None
        empty_mtel = build_pxz_xml(
            fields=[("dwm", "某单位"), ("pxzbh", "浙质检000002"), ("kms", []),
                    ("fzrq", "2023-02-13"), ("xm", "张××"), ("sfzhm", "330106********1234"),
                    ("mtel", "")]
        )
        self.assertIn("<mtel></mtel>", empty_mtel)
        self.assertNotIn("<mtel>None</mtel>", empty_mtel)

        empty_kms = build_pxz_xml(fields=[("kms", [])])
        self.assertNotIn("<kms", empty_kms)
        xml_text.encode("GBK")

    def test_yida_search_parses_raw_response(self):
        """钉钉原始响应是顶层 data/totalCount（不是 result.data），解析错了会静默空结果。"""
        from apps.compat.adapters import yida

        raw = {"data": [{"formData": {"textField_loghhv50": "张××"}}], "totalCount": 1}
        with self.settings(
            COMPAT_YIDA_APP_KEY="k",
            COMPAT_YIDA_APP_SECRET="s",
            COMPAT_YIDA_SYSTEM_TOKEN="t",
            COMPAT_YIDA_APP_TYPE="a",
        ), mock.patch.object(yida, "_post", return_value=raw), mock.patch.object(
            yida, "access_token", return_value="token"
        ):
            rows = yida.search_instances("FORM-TEST", "textField_x", "value")
        self.assertEqual(rows, [{"textField_loghhv50": "张××"}])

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
