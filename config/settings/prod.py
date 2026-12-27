"""生产配置：省协会 121.43.210.193，nginx :8080 -> gunicorn 127.0.0.1:8081。

所有敏感项（SECRET_KEY、DB_PASSWORD、ALLOWED_HOSTS）必须由 systemd 环境变量注入，
缺失即启动失败，避免"忘记配就上生产"。
"""

import os

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401,F403
from .base import BASE_DIR, env_list

DEBUG = False

if not os.environ.get("DJANGO_SECRET_KEY"):
    raise ImproperlyConfigured("生产环境必须通过环境变量 DJANGO_SECRET_KEY 注入 SECRET_KEY")

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS")
if not ALLOWED_HOSTS:
    raise ImproperlyConfigured("生产环境必须通过环境变量 DJANGO_ALLOWED_HOSTS 配置域名或 IP")

if not os.environ.get("DB_NAME"):
    raise ImproperlyConfigured("生产环境必须通过环境变量 DB_NAME 显式指定库名（sxh_pxbm）")

if not os.environ.get("DB_PASSWORD"):
    raise ImproperlyConfigured("生产环境必须通过环境变量 DB_PASSWORD 注入数据库口令")

# nginx 反代到本机 gunicorn，需要保留原始 Host 与协议
USE_X_FORWARDED_HOST = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

# 生产静态文件由 nginx 直接托管，collectstatic 输出到 STATIC_ROOT
STATIC_ROOT = BASE_DIR / "staticfiles"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        }
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        }
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        # 慢查询/连接异常排查用，日志进 journald，由 logrotate/journal 上限兜底
        "django.db.backends": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}
