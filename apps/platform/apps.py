from django.apps import AppConfig


class PlatformConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.platform"
    label = "platform"
    verbose_name = "平台基础"

    def ready(self):
        # 注册系统检查（连接预算 platform.E001），Django 启动与 check 时自动执行
        from . import checks  # noqa: F401
