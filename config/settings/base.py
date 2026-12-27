"""基础配置：dev 与 prod 共用，环境差异只放在 dev.py / prod.py。

数据库连接参数全部来自环境变量（见 .env.example），任何口令都不入库、不入代码。
"""

import os
from pathlib import Path

from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured

# 仓库根目录：config/settings/base.py -> config/settings -> config -> 根目录
BASE_DIR = Path(__file__).resolve().parents[2]

# 本地开发从 .env 读取；服务器用系统环境变量注入，.env 不存在时静默跳过
load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str | None = None) -> str:
    """读取环境变量；没有默认值且未设置时直接失败，避免连错库。"""
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise ImproperlyConfigured(f"缺少必需的环境变量：{name}")
    return value


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"环境变量 {name} 必须是整数，当前值：{raw}") from exc


def env_list(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
# 生产必须通过 DJANGO_SECRET_KEY 注入，prod.py 会强制校验
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "insecure-dev-only-key-please-change")

DEBUG = False

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # 业务应用：按方案 §2.1 逐模块追加
    "apps.platform",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# --------------------------------------------------------------------------
# 数据库：阿里云 RDS MySQL 8.0（utf8mb4），参数见方案 V1.1 §3.2
# --------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        # 本地默认连 SSH 隧道：127.0.0.1:13306 -> 省协会 -> RDS 内网 3306
        "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
        "PORT": os.environ.get("DB_PORT", "13306"),
        "NAME": os.environ.get("DB_NAME", "sxh_pxbm"),
        "USER": os.environ.get("DB_USER", "pxbm_app"),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        # 连接上限：3 worker × 每 worker ≤5 + 异步池，整体控制在 20 以内
        "CONN_MAX_AGE": env_int("DB_CONN_MAX_AGE", 60),
        "CONN_HEALTH_CHECKS": True,
        "ATOMIC_REQUESTS": False,
        "OPTIONS": {
            "charset": "utf8mb4",
            # 显式收紧 sql_mode，防静默截断；排序规则跟随实例默认，不手写 COLLATE
            "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
            "isolation_level": "read committed",
        },
        "TEST": {
            "CHARSET": "utf8mb4",
        },
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------
# 账号与国际化
# --------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
# 库内存 UTC，展示按 TIME_ZONE 转换，时区转换只在一处发生
USE_TZ = True

# --------------------------------------------------------------------------
# 静态文件
# --------------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").is_dir() else []
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
