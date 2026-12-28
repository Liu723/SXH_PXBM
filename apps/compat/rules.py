"""兼容层判定常量与返回码口径（M3 契约层）。

老系统 `SgzData`（`http://ws2.web.wxg.com`）的返回体是一段 **转义后** 的 XML 字符串：
外层 SOAP 是正常 XML，内层是一段 GBK 编码的 XML 文档。历史调用方（迪联/单位端）
按这套约定解析，所以兼容层必须原样复刻，不能"顺手"改成 JSON 或直接内嵌 XML。
"""

# --- 6 条判定常量 ---------------------------------------------------------
# 1) 命名空间：老 WSDL 的 targetNamespace，不可改成项目域名
RULE_NAMESPACE = "ns.fixed://ws2.web.wxg.com"
# 2) 外层转义：内层 XML 必须以文本形式返回（&lt; 等），不能内嵌为子元素
RULE_OUTER_ESCAPE = "outer.escape://text"
# 3) 内层编码：转义还原后按 GBK 解码，非法字符用数字实体兜底
RULE_INNER_ENCODING = "inner.encoding://gbk"
# 4) 空结果：无数据也返回合法 XML（retCode=ok、rec=0、msg=没有数据返回），不返回 null/空串
RULE_EMPTY_RESULT = "empty.result://xml"
# 5) 返回码：沿用老系统四字段（code/retCode/err/error）语义，不新增字段
RULE_RETURN_CODE = "return.code://legacy"
# 6) 移动端兼容：老客户端对 HTTP 500 处理异常，错误也以 200 + 内层 XML 返回
RULE_MTEL_500 = "mtel.500://disabled-by-default"

RULES = (
    RULE_NAMESPACE,
    RULE_OUTER_ESCAPE,
    RULE_INNER_ENCODING,
    RULE_EMPTY_RESULT,
    RULE_RETURN_CODE,
    RULE_MTEL_500,
)

NAMESPACE = "http://ws2.web.wxg.com"
SERVICE_NAME = "SgzData"

# --- 四种返回码字段的口径 -------------------------------------------------
# 真实报文（golden G01/G03）里主判据是内层 `<code>`；另外三个字段是老调用方历史遗留。
RETURN_CODE_FIELDS = {
    # 主判据：ok 成功，err 失败（老生产代码 dict_to_xml 的第一个字段）
    "code": {
        "success": "ok",
        "failure": "err",
        "note": "内层 XML 首个字段，单位端按字符串比较",
    },
    # 兼容码：老版本返回 retCode=ok，保留同值避免双写冲突
    "retCode": {
        "success": "ok",
        "failure": "错误描述文本",
        "note": "兼容字段，语义与 code 对齐",
    },
    # 错误串：成功时为空串，失败时为可读错误信息
    "err": {
        "success": "",
        "failure": "错误信息",
        "note": "补充错误描述，不参与成功判定",
    },
    # 错误标记：成功为 false，失败为 true
    "error": {
        "success": "false",
        "failure": "true",
        "note": "布尔标记，部分老客户端只认这个字段",
    },
}

SUCCESS_CODE = RETURN_CODE_FIELDS["code"]["success"]
SUCCESS_RET_CODE = RETURN_CODE_FIELDS["retCode"]["success"]
EMPTY_RESULT_MESSAGE = "未查到该人员的合格证信息"
AUTH_FAILED_MESSAGE = "用户名或密码错误"
INNER_XML_DECLARATION = '<?xml version="1.0" encoding="GBK"?>'
INNER_XML_ROOT = "xml"

# 列表类接口（getMansByDwmWithXml / getMansPage / getMansByPageIndex）的根元素与文案
LIST_ROOT = "response"
UNIT_NOT_FOUND_MESSAGE = "库中无此单位！"
ISSUING_ORG = "浙江省建筑业管理局"  # 老报文 fzdw 固定值（golden G10）
MANS_PAGE_SIZE = 200  # 老接口无 pageSize 入参，固定页大小（待按老源码确认）
