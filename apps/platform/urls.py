from django.urls import path

from . import views

app_name = "platform"

urlpatterns = [
    # 就绪探针：探数据库，故障返回 503
    path("healthz", views.healthz, name="healthz"),
    # 存活探针：不依赖任何外部服务
    path("healthz/live", views.healthz_live, name="healthz-live"),
]
