"""数据库连接预算自检（方案 §3.3）。

RDS `rm-bp1493yge6578brt0` 是共享实例（`yida_first` / `xm_detection` / `xm_server` / `exam` 同实例），
本系统对它的连接总数硬上限为 20 条。连接数不是靠"记得少开"来保证的，而是靠这道检查：

    计划占用 = workers × threads + 异步任务池 + 运维预留

任何一项调整导致超限，`manage.py check` 立即报错（platform.E001），CI 可直接拦下。
"""

from django.conf import settings
from django.core.checks import Error, register


@register("database")
def check_db_connection_budget(app_configs, **kwargs):
    budget = getattr(settings, "DB_CONN_BUDGET", 20)
    workers = getattr(settings, "GUNICORN_WORKERS", 3)
    threads = getattr(settings, "GUNICORN_THREADS", 2)
    async_pool = getattr(settings, "ASYNC_POOL_CONNECTIONS", 2)
    ops = getattr(settings, "OPS_RESERVED_CONNECTIONS", 2)

    planned = workers * threads + async_pool + ops
    if planned > budget:
        return [
            Error(
                f"数据库连接预算超限：计划 {planned} 条 > 上限 {budget} 条",
                hint=(
                    "RDS 为共享实例，请下调 GUNICORN_WORKERS / GUNICORN_THREADS / "
                    "ASYNC_POOL_CONNECTIONS，或与 DBA 确认后再提高 DB_CONN_BUDGET。"
                ),
                id="platform.E001",
            )
        ]
    return []
