"""本地开发配置：直接引用，另需在 .env 配好 DB_* 与 SSH 隧道。

绝不在此连接生产库做 migrate：本地只连演练库或本地 MySQL 8。
"""

from .base import *  # noqa: F401,F403

DEBUG = True

ALLOWED_HOSTS = ["127.0.0.1", "localhost"]

# 本地开发允许跨域调试的入口（如需前端分离调试再放开）
CSRF_TRUSTED_ORIGINS = ["http://127.0.0.1:8000", "http://localhost:8000"]

# 邮件等外部依赖在开发环境直接打印到控制台
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
