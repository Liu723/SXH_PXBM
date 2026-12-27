"""平台级探针：健康检查（方案 §7.4 最小监控集）。"""

import logging

from django.db import connections
from django.http import JsonResponse

logger = logging.getLogger(__name__)


def healthz_live(request):
    """存活探针：只证明进程活着，不碰数据库 / Redis / OSS。"""
    return JsonResponse({"status": "ok", "service": "sxh_pxbm"})


def healthz(request):
    """就绪探针：探数据库连通性。

    目前只有 DB 一项；Redis 与 OSS 接入后按同样结构追加 checks 子项。
    不返回异常详情（避免泄露连接串），只回异常类型便于排查。
    """
    checks = {}
    healthy = True

    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["db"] = "ok"
    except Exception as exc:  # 健康检查必须吞掉异常并返回 503，否则监控拿不到状态
        logger.warning("健康检查：数据库不可用（%s）", type(exc).__name__)
        checks["db"] = f"error:{type(exc).__name__}"
        healthy = False

    return JsonResponse(
        {"status": "ok" if healthy else "error", "service": "sxh_pxbm", "checks": checks},
        status=200 if healthy else 503,
    )
