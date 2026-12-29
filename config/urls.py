"""根路由。"""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    # 老证书查询（仅后台管理员，staff_member_required）
    path("archive/", include("apps.archive.urls")),
    # 老系统 SOAP 兼容层（M3）：/api/v1/association/soap[?wsdl]
    path("api/v1/association/", include("apps.compat.urls")),
    # 培训报名（M4）：机构填报 + 协会审核
    path("enroll/", include("apps.enrollment.urls")),
    # 报名/审核登录入口（Django 内置 login/logout，默认 LOGIN_URL=/accounts/login/）
    path("accounts/", include("django.contrib.auth.urls")),
    path("", include("apps.platform.urls")),
]
