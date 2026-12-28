"""根路由。"""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    # 老证书查询（仅后台管理员，staff_member_required）
    path("archive/", include("apps.archive.urls")),
    path("", include("apps.platform.urls")),
]
