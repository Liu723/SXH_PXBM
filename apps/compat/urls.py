from django.urls import path

from . import views

app_name = "compat"

urlpatterns = [
    # 老系统路径不带尾斜杠，WSDL 走同一路径的 ?wsdl
    path("soap", views.soap_endpoint, name="soap"),
]
