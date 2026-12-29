"""SgzData 兼容服务：方法签名按老 WSDL 复刻，数据走 `adapters`。

状态（M3 第三步）：
- `getMansByDwmWithXml` / `getMansPage` / `getMansByPageIndex` → 老库 staging（只读）
- `manPxzAndKmsInfo` → 宜搭只读接口（承诺制/已考核、科目 A/B 类别、手机号只在宜搭），
  科目判定复用 `apps.compat.kms`，与老生产 `views.py` 的分支顺序一致
"""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from spyne import Application, ServiceBase, Unicode, rpc
from spyne.protocol.soap import Soap11
from spyne.server.wsgi import WsgiApplication

from apps.compat import rules
from apps.compat.adapters import legacy as legacy_adapter
from apps.compat.adapters import yida as yida_adapter
from apps.compat.kms import build_kms
from apps.compat.xml_envelope import (
    build_empty_inner_xml,
    build_list_error_xml,
    build_man_list_xml,
    build_pxz_xml,
)

logger = logging.getLogger(__name__)

UNAVAILABLE_MESSAGE = "服务暂不可用"


def _safe(callable_, *args, **kwargs) -> str | None:
    """适配器异常不能把 SOAP 打成 500：降级成老口径的错误报文。"""
    try:
        return callable_(*args, **kwargs)
    except Exception:  # noqa: BLE001 - 老客户端只认报文，不认 HTTP 500
        logger.exception("compat 适配器调用失败：%s", getattr(callable_, "__name__", callable_))
        return None


def _auth_ok(userid: str, password: str) -> bool:
    """老客户端固定发 userid + 32 位 md5；口令只从环境变量注入，未配置则不通过。"""
    expected_user = getattr(settings, "COMPAT_SOAP_USER", "")
    expected_hash = getattr(settings, "COMPAT_SOAP_PASSWORD_HASH", "")
    if not expected_user or not expected_hash:
        return False
    return userid == expected_user and password == expected_hash


def _issue_date(timestamp) -> str | None:
    """宜搭毫秒时间戳 -> 东八区 YYYY-MM-DD（与老服务 convert_js_timestamp_to_date 同口径）。"""
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp / 1000, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


class SgzData(ServiceBase):
    """老系统 `SgzData`，仅保留四个单位端在用的方法。"""

    @rpc(Unicode, Unicode, Unicode, _returns=Unicode)
    def manPxzAndKmsInfo(ctx, userid, password, sfzhm):
        if not _auth_ok(userid, password):
            return build_pxz_xml(code="err", fields=[("msg", rules.AUTH_FAILED_MESSAGE)])

        try:
            cert = yida_adapter.fetch_cert(sfzhm)
        except Exception:  # noqa: BLE001 - 宜搭异常也要 200 + 内层 XML
            logger.exception("compat 查询宜搭合格证失败")
            return build_pxz_xml(code="err", fields=[("msg", UNAVAILABLE_MESSAGE)])

        if not cert:
            return build_empty_inner_xml()

        person = _safe(yida_adapter.fetch_person, sfzhm) or {}
        # 有报名信息但手机号为空 → 老报文给空元素 `<mtel></mtel>`（G11 实采证据）；
        # 连报名信息都查不到才退回半角减号（G01 口径）
        mtel = person.get("mtel")
        if mtel is None:
            mtel = "" if person else "-"
        return build_pxz_xml(
            fields=[
                ("dwm", cert.get("dwm")),
                ("pxzbh", cert.get("pxzbh")),
                ("kms", build_kms(cert.get("kms_rows") or [])),
                ("fzrq", _issue_date(cert.get("fzrq_ts"))),
                ("xm", cert.get("xm")),
                ("sfzhm", (sfzhm or "").strip()),
                ("mtel", mtel),
            ]
        )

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
