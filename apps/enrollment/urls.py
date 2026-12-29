from django.urls import path

from . import views

app_name = "enrollment"

urlpatterns = [
    # 协会侧（先匹配字面量，别被 <pk> 吞掉）
    path("review/", views.review_list, name="review-list"),
    path("review/<str:pk>/", views.review_detail, name="review-detail"),
    path("review/<str:pk>/decide/", views.review_decide, name="review-decide"),
    path(
        "review/<str:pk>/materials/<str:mid>/decide/",
        views.review_material_decide,
        name="review-material-decide",
    ),
    path("review/<str:pk>/photo/decide/", views.review_photo_decide, name="review-photo-decide"),
    # 机构侧
    path("", views.my_applications, name="my-list"),
    path("new/", views.application_create, name="create"),
    path("<str:pk>/", views.application_detail, name="detail"),
    path("<str:pk>/edit/", views.application_edit, name="edit"),
    path("<str:pk>/submit/", views.application_submit, name="submit"),
    path("<str:pk>/photo/", views.photo_upload, name="photo-upload"),
    path("<str:pk>/photo/file/", views.photo_file, name="photo-file"),
    path("<str:pk>/materials/", views.material_upload, name="material-upload"),
    path("<str:pk>/materials/<str:mid>/file/", views.material_file, name="material-file"),
]
