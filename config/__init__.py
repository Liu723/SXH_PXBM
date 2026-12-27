"""工程包：在 Django 初始化前把 PyMySQL 注册为 MySQLdb。

MySQL 8.0 默认认证插件是 caching_sha2_password，PyMySQL 需要 cryptography 才能完成认证，
因此 requirements.txt 里同时锁定了 cryptography。
"""

import pymysql

# PyMySQL 自身版本号形如 1.2.4，低于 Django 要求的 mysqlclient 1.4.3，
# Django 会直接抛 ImproperlyConfigured，故显式抬高版本标识（社区通行做法）。
pymysql.version_info = (2, 2, 3, "final", 0)
pymysql.install_as_MySQLdb()
