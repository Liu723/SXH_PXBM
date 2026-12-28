"""复刻老系统 SgzData SOAP 服务（契约层，暂不接真实数据）。

老 WSDL：`_legacy_tmp/wsdl_live.xml`（targetNamespace `http://ws2.web.wxg.com`，portType `SgzData`），
四个方法签名：

- `manPxzAndKmsInfo(userid, password, sfzhm)`
- `getMansByDwmWithXml(dwm)`
- `getMansPage(userid, password)`
- `getMansByPageIndex(userid, password, pageIndex)`

返回值都是"转义后的内层 XML 字符串"（见 rules.py / xml_envelope.py）。
本阶段统一返回空结果占位，数据适配器在下一步接入。
"""

from spyne import Application, ServiceBase, Unicode, rpc
from spyne.protocol.soap import Soap11
from spyne.server.wsgi import WsgiApplication

from apps.compat import rules
from apps.compat.xml_envelope import build_empty_inner_xml


def _empty_payload() -> str:
    """占位空结果：`<xml><code>err</code><msg>未查到…</msg></xml>`（同 golden G03）。"""
    return build_empty_inner_xml()


class SgzData(ServiceBase):
    """老系统 SgzData 契约（仅签名与返回约定，不含业务查询）。"""

    __namespace__ = rules.NAMESPACE
    __service_name__ = rules.SERVICE_NAME

    @rpc(Unicode, Unicode, Unicode, _returns=Unicode)
    def manPxzAndKmsInfo(ctx, userid, password, sfzhm):  # noqa: N802 - 保留老方法名
        """按身份证取人员培训证与科目信息（占位）。"""
        return _empty_payload()

    @rpc(Unicode, _returns=Unicode)
    def getMansByDwmWithXml(ctx, dwm):  # noqa: N802
        """按单位名取人员（XML 返回，占位）。"""
        return _empty_payload()

    @rpc(Unicode, Unicode, _returns=Unicode)
    def getMansPage(ctx, userid, password):  # noqa: N802
        """取人员分页（首页，占位）。"""
        return _empty_payload()

    @rpc(Unicode, Unicode, Unicode, _returns=Unicode)
    def getMansByPageIndex(ctx, userid, password, pageIndex):  # noqa: N802
        """按页号取人员（占位）。"""
        return _empty_payload()


application = Application(
    [SgzData],
    tns=rules.NAMESPACE,
    name=rules.SERVICE_NAME,
    in_protocol=Soap11(validator="lxml"),
    out_protocol=Soap11(),
)

wsgi_application = WsgiApplication(application)
