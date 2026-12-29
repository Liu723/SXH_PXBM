from django.urls import path

from apps.enrollment.views import gen_single_certificate

from . import views

app_name = "compat"

urlpatterns = [
    # 老系统路径不带尾斜杠，WSDL 走同一路径的 ?wsdl
    path("soap", views.soap_endpoint, name="soap"),
    # 老系统「按身份证生成单个证书」接口，路径与参数原样保留（M5）
    path("gen_single_certificate", gen_single_certificate, name="gen-single-certificate"),
]
