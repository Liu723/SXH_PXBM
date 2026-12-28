"""SgzData 兼容服务：方法签名按老 WSDL 复刻，数据走 `adapters`。

状态（M3 第二步）：
- `getMansByDwmWithXml` / `getMansPage` / `getMansByPageIndex` → 已接老库 staging（只读）
- `manPxzAndKmsInfo` → **未接数据源**：承诺制/已考核、科目 A/B 类别、手机号只在宜搭，
  老库无对应字段；当前返回空结果占位（与 golden G03 同形），标注"未接生产"。
"""

from __future__ import annotations

import logging

from spyne import Application, ServiceBase, Unicode, rpc
from spyne.protocol.soap import Soap11
from spyne.server.wsgi import WsgiApplication

from apps.compat import rules
from apps.compat.adapters import legacy as legacy_adapter
from apps.compat.xml_envelope import (
    build_empty_inner_xml,
    build_list_error_xml,
    build_man_list_xml,
)

logger = logging.getLogger(__name__)


def _safe(callable_, *args, **kwargs) -> str | None:
    """适配器异常不能把 SOAP 打成 500：降级成老口径的错误报文。"""
    try:
        return callable_(*args, **kwargs)
    except Exception:  # noqa: BLE001 - 老客户端只认报文，不认 HTTP 500
        logger.exception("compat 适配器调用失败：%s", getattr(callable_, "__name__", callable_))
        return None


class SgzData(ServiceBase):
    """老系统 `SgzData`，仅保留四个单位端在用的方法。"""

    @rpc(Unicode, Unicode, Unicode, _returns=Unicode)
    def manPxzAndKmsInfo(ctx, userid, password, sfzhm):
        # 未接宜搭：先返回空结果占位，保持报文契约不变（标注未接生产）
        return build_empty_inner_xml()

    @rpc(Unicode, _returns=Unicode)
    def getMansByDwmWithXml(ctx, dwm):
        mans = _safe(legacy_adapter.list_mans_by_dwm, dwm)
        if mans is None:
            return build_list_error_xml("服务暂不可用")
        if not mans:
            return build_list_error_xml(rules.UNIT_NOT_FOUND_MESSAGE)
        return build_man_list_xml(mans=mans)

    @rpc(Unicode, Unicode, _returns=Unicode)
    def getMansPage(ctx, userid, password):
        page = _safe(legacy_adapter.get_mans_page, 1)
        if page is None:
            return build_list_error_xml("服务暂不可用")
        return build_man_list_xml(mans=page["mans"], fzdw=page["fzdw"])

    @rpc(Unicode, Unicode, Unicode, _returns=Unicode)
    def getMansByPageIndex(ctx, userid, password, pageIndex):
        page = _safe(legacy_adapter.get_mans_by_page_index, pageIndex)
        if page is None:
            return build_list_error_xml("服务暂不可用")
        return build_man_list_xml(mans=page["mans"], fzdw=page["fzdw"])


application = Application(
    [SgzData],
    tns=rules.NAMESPACE,
    name="SgzDataService",
    in_protocol=Soap11(validator=None),
    out_protocol=Soap11(),
)

# views.py 自己做 Django → WSGI 桥接，这里必须是 WSGI 应用（不是 DjangoApplication）
soap_app = wsgi_application = WsgiApplication(application)
