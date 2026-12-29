"""测试配置：单测走本地 SQLite 内存库。

原因：RDS 上的 `pxbm_app` 只有 `sxh_pxbm*` 三套库的权限、没有建库权限，
`manage.py test` 默认要建 `test_sxh_pxbm_rehearsal`，会被拒绝（1044）。
MySQL 侧的建表/索引由演练库 `migrate` 负责验证，单测只验状态机与权限，
所以这里切内存 SQLite，跑完即销毁，不落文件、不碰 RDS。

`archive` 的 ROWID 列要求 `utf8mb4_bin` 排序规则，SQLite 没有内置同名排序规则，
这里注册一个等价的字节序比较函数，避免为了跑单测去改业务模型。
"""

from django.db.backends.signals import connection_created

from .dev import *  # noqa: F401,F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}


def _register_sqlite_collation(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    connection.connection.create_collation(
        "utf8mb4_bin", lambda a, b: (a > b) - (a < b)
    )


connection_created.connect(_register_sqlite_collation)
