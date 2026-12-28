from django.apps import AppConfig


class CompatConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.compat"
    label = "compat"
    verbose_name = "老系统接口兼容层"
