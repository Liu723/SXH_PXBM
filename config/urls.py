"""根路由。"""

from django.contrib import admin
from django.shortcuts import render
from django.urls import include, path

from apps.enrollment import views as enrollment_views

urlpatterns = [
    path("admin/", admin.site.urls),
    # 根路径只做角色分流（未登录 → 登录页；登录后按角色回各自首页）
    path("", enrollment_views.home, name="home"),
    # 老证书查询（仅后台管理员，staff_member_required）
    path("archive/", include("apps.archive.urls")),
    # 老系统 SOAP 兼容层（M3）：/api/v1/association/soap[?wsdl]
    path("api/v1/association/", include("apps.compat.urls")),
    # 培训报名（M4）：机构填报 + 协会办理审核
    path("enroll/", include("apps.enrollment.urls")),
    # 报名/审核登录入口（Django 内置 login/logout，默认 LOGIN_URL=/accounts/login/）
    path("accounts/", include("django.contrib.auth.urls")),
    path("", include("apps.platform.urls")),
]

# ---------------------------------------------------------------------------
# 状态页：403 / 404 都走统一模板，不裸抛技术页
# ---------------------------------------------------------------------------
def handler403(request, exception=None):
    return render(request, "enrollment/403.html", {"exception": exception}, status=403)


def handler404(request, exception=None):
    return render(request, "enrollment/404.html", status=404)
