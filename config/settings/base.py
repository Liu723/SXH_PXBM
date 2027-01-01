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
    # 老库归档与镜像 ETL（只读 Oracle -> legacy_* staging），见方案 §4.8
    "apps.legacy",
    # 老证书只读查询（staging -> legacy_certificate 读模型），见方案 §4.4
    "apps.archive",
    # 老系统 SOAP 兼容层（SgzData 契约复刻），见方案 §4.5
    "apps.compat",
    # 培训报名：机构填报 → 协会办理审核（M4 第一段，老表 1:1 兼容）
    "apps.enrollment",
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
                # 顶栏角色兜底：视图没传 association 时按账号角色判断
                "apps.enrollment.context_processors.enrollment_role",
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
            # 排序规则与 sql_mode 均跟随 RDS 实例默认，连接侧不再下发 init_command
            "isolation_level": "read committed",
        },
        "TEST": {
            "CHARSET": "utf8mb4",
        },
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------
# 档案库 sxh_legacy（老库 MySQL 快照，**只读**）
# --------------------------------------------------------------------------
# 老账号清单核对要读 `man` / `dw` 原表（列名全大写的 Oracle 兼容名），
# 与 default 同一 RDS 实例，所以默认沿用 DB_HOST/DB_PORT，只把库名指向 sxh_legacy。
# 只用于 management 命令的 SELECT；不给路由、不参与 migrate、不建表。
DATABASES["legacy_archive"] = {
    "ENGINE": "django.db.backends.mysql",
    "HOST": os.environ.get("LEGACY_DB_HOST", os.environ.get("DB_HOST", "127.0.0.1")),
    "PORT": os.environ.get("LEGACY_DB_PORT", os.environ.get("DB_PORT", "13306")),
    "NAME": os.environ.get("LEGACY_DB_NAME", "sxh_legacy"),
    "USER": os.environ.get("LEGACY_DB_USER", os.environ.get("DB_USER", "pxbm_app")),
    "PASSWORD": os.environ.get("LEGACY_DB_PASSWORD", os.environ.get("DB_PASSWORD", "")),
    # 只读查询，用完即断，不占连接预算里给业务的额度
    "CONN_MAX_AGE": 0,
    "ATOMIC_REQUESTS": False,
    "OPTIONS": {"charset": "utf8mb4", "isolation_level": "read committed"},
}

# --------------------------------------------------------------------------
# 数据库连接预算（方案 §3.3：RDS 为共享实例，本系统硬上限 20 条）
# --------------------------------------------------------------------------
# 计划占用 = workers × threads（每线程最多 1 条，CONN_MAX_AGE 复用）
#          + 异步任务池 + 运维/隧道预留
GUNICORN_WORKERS = env_int("GUNICORN_WORKERS", 3)
GUNICORN_THREADS = env_int("GUNICORN_THREADS", 2)
ASYNC_POOL_CONNECTIONS = env_int("ASYNC_POOL_CONNECTIONS", 2)
OPS_RESERVED_CONNECTIONS = env_int("OPS_RESERVED_CONNECTIONS", 2)
DB_CONN_BUDGET = env_int("DB_CONN_BUDGET", 20)
# 默认：3×2 + 2 + 2 = 10，余下 10 条留给发布、迁移与排查。
# 超限时 `manage.py check` 会报 platform.E001，CI 可直接拦下。

# --------------------------------------------------------------------------
# 账号与国际化
# --------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# 报名/审核的登录入口（Django 内置 login/logout 视图）
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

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

# 老库 BLOB 外置目录（ETL 的 --blob-dir），照片查询通道从这里读文件
LEGACY_BLOB_DIR = Path(os.environ.get("LEGACY_BLOB_DIR", BASE_DIR / "_legacy_blobs"))

# ---- 老系统 SOAP 兼容层（M3 契约层，见方案 §4.5）----
# 内层 XML 以文本形式返回（外层转义），不能内嵌为子元素
INNER_XML_MODE = "escape"
# 内层 XML 字节编码，老客户端按 GBK 解析
INNER_XML_ENCODING = "GBK"
# 移动端对 HTTP 500 处理异常；置 True 时错误也以 200 + 内层 XML 返回（默认关闭）
COMPAT_FIX_MTEL_500 = False

# ---- 兼容层口令：老客户端固定发 userid + 32 位 md5，值只从环境变量注入 ----
# 未配置时一律按「用户名或密码错误」拒绝，不做任何默认放行
COMPAT_SOAP_USER = os.environ.get("COMPAT_SOAP_USER", "bjjs")
COMPAT_SOAP_PASSWORD_HASH = os.environ.get("COMPAT_SOAP_PASSWORD_HASH", "")

# ---- 宜搭只读数据源（manPxzAndKmsInfo 的科目/承诺制/手机号只在宜搭）----
# 未配置齐时适配器直接报错，服务层降级成老口径错误报文，不影响其它三个方法
COMPAT_YIDA_APP_KEY = os.environ.get("COMPAT_YIDA_APP_KEY", "")
COMPAT_YIDA_APP_SECRET = os.environ.get("COMPAT_YIDA_APP_SECRET", "")
COMPAT_YIDA_SYSTEM_TOKEN = os.environ.get("COMPAT_YIDA_SYSTEM_TOKEN", "")
COMPAT_YIDA_APP_TYPE = os.environ.get("COMPAT_YIDA_APP_TYPE", "")
COMPAT_YIDA_ADMIN_USER_ID = os.environ.get("COMPAT_YIDA_ADMIN_USER_ID", "276568491421414876")
COMPAT_YIDA_FORM_CERT = os.environ.get(
    "COMPAT_YIDA_FORM_CERT", "FORM-8D65B1A0B12A4407A83444F985E2688DL62O"
)
COMPAT_YIDA_FORM_PERSON = os.environ.get(
    "COMPAT_YIDA_FORM_PERSON", "FORM-DEB49A5A5C8B4BD19115A1AA9F766963SIFX"
)

# ---- 合格证编号取号（M5 发证与编号）----
# 口径照老 Django `utils.get_larger_code`：正则取第一段连续数字 → +1 → 按原宽度补零。
# 新系统首次建台账时以此为起点（不改老库、不回写老系统）：
# 2026-12-29 只读实测老系统最大合格证编号 = 浙质检031423，故默认 31423。
# 数据迁移段可用 `manage.py loaddata` / 管理命令覆盖台账行的 current。
CERT_HGZ_PREFIX = os.environ.get("CERT_HGZ_PREFIX", "浙质检")
CERT_HGZ_WIDTH = env_int("CERT_HGZ_WIDTH", 6)
CERT_HGZ_INITIAL = env_int("CERT_HGZ_INITIAL", 31423)

# ---- 证书 PDF 与对象存储（M5 对外契约）----
# 模板取自 121.43 生产目录 association_service/resource/certificate_model.docx（只读复制，
# sha256=0ba602bf6b1cec3847fb4ceeeef54c3ffc709d3ac5dc11e4cc4bd36c4e799406），样式不许改。
CERT_PDF_TEMPLATE = BASE_DIR / "apps/enrollment/resources/certificate_model.docx"
# auto：有 OSS 环境变量凭据就走 OSS，否则落本地演练后端；oss/local 可强制
CERT_PDF_STORAGE = os.environ.get("CERT_PDF_STORAGE", "auto")
CERT_OSS_ENDPOINT = os.environ.get("CERT_OSS_ENDPOINT", "https://doc.zjxmyq.cn")
CERT_OSS_BUCKET = os.environ.get("CERT_OSS_BUCKET", "xiaming-report")
CERT_OSS_IS_CNAME = os.environ.get("CERT_OSS_IS_CNAME", "1").lower() not in {"0", "false", "no"}
# 预签名有效期：现网就是 600 秒
CERT_PDF_URL_EXPIRES = env_int("CERT_PDF_URL_EXPIRES", 600)
CERT_SOFFICE_BIN = os.environ.get("CERT_SOFFICE_BIN", "")
CERT_SOFFICE_TIMEOUT = env_int("CERT_SOFFICE_TIMEOUT", 120)
# 转换器可用点号路径替换；本地无 LibreOffice 时改成
# apps.enrollment.cert_pdf.placeholder_convert 产出演练占位 PDF
CERT_PDF_CONVERTER = os.environ.get(
    "CERT_PDF_CONVERTER", "apps.enrollment.cert_pdf.soffice_convert"
)
# 纸质证书二维码指向的查验地址（与现网一致）
CERT_QR_URL = os.environ.get(
    "CERT_QR_URL",
    "https://qr.zjgcjs.org.cn/api/v1/association/get_certificate_info?certificate_id={}",
)
# 角色三档（2026-12-30 收敛）：省协会 = 后台管理账号（is_staff / is_superuser），
# 地市协会 = 「地市协会」组 + 地区绑定；CERT_PROVINCE_GROUP 仅保留环境变量兼容，不再参与判定。
CERT_PROVINCE_GROUP = os.environ.get("CERT_PROVINCE_GROUP", "省协会")
CITY_ASSOCIATION_GROUP = os.environ.get("CITY_ASSOCIATION_GROUP", "地市协会")

# ---- 上传限制（照片 / 材料 / Excel 导入）----
# 只收业务需要的少数格式，并限单文件大小：上传口不限流会被超大文件拖垮 worker。
UPLOAD_PHOTO_MAX_BYTES = env_int("UPLOAD_PHOTO_MAX_BYTES", 2 * 1024 * 1024)
UPLOAD_MATERIAL_MAX_BYTES = env_int("UPLOAD_MATERIAL_MAX_BYTES", 10 * 1024 * 1024)
UPLOAD_PHOTO_EXTENSIONS = env_list("UPLOAD_PHOTO_EXTENSIONS", "jpg,jpeg,png")
UPLOAD_MATERIAL_EXTENSIONS = env_list(
    "UPLOAD_MATERIAL_EXTENSIONS", "pdf,jpg,jpeg,png,doc,docx,xls,xlsx,zip"
)
