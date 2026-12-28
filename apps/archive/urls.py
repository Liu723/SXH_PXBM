from django.urls import path

from . import views

app_name = "archive"

urlpatterns = [
    path("legacy-certs/", views.cert_list, name="cert-list"),
    path("legacy-certs/export/", views.cert_export, name="cert-export"),
    path("legacy-certs/<int:pk>/photo/", views.cert_photo, name="cert-photo"),
]
