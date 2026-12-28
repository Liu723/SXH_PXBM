"""根路由。"""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    # 老证书查询（仅后台管理员，staff_member_required）
    path("archive/", include("apps.archive.urls")),
    # 老系统 SOAP 兼容层（M3）：/api/v1/association/soap[?wsdl]
    path("api/v1/association/", include("apps.compat.urls")),
    path("", include("apps.platform.urls")),
]
