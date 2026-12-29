"""后台登记口：演练期建批次与账号用，业务动作仍走页面/服务层。"""

from django.contrib import admin

from .models import (
    Application,
    AuditLog,
    Material,
    PxbmBatch,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    UnitAccount,
)


@admin.register(PxbmBatch)
class PxbmBatchAdmin(admin.ModelAdmin):
    list_display = ("id", "yyyy", "djc", "t1", "t2", "allow_pr")
    list_filter = ("yyyy", "djc")
    search_fields = ("id",)


@admin.register(PxbmRegistration)
class PxbmRegistrationAdmin(admin.ModelAdmin):
    list_display = ("id", "xm", "sfzhm", "dwm", "kmm", "yyyy", "djc", "zt", "addt")
    list_filter = ("zt", "yyyy", "djc")
    search_fields = ("xm", "sfzhm", "dwm")


@admin.register(UnitAccount)
class UnitAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "dwm", "dwid", "area_name")
    search_fields = ("user__username", "dwm", "dwid")


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = ("id", "pxbm", "state", "return_count", "publicity_state", "cert_state", "submitted_at")
    list_filter = ("state", "publicity_state", "cert_state")


@admin.register(Material)
class MaterialAdmin(admin.ModelAdmin):
    list_display = ("id", "application", "kind", "file_name", "byte_size", "state", "uploaded_at")
    list_filter = ("kind", "state")


@admin.register(ReviewRecord)
class ReviewRecordAdmin(admin.ModelAdmin):
    list_display = ("id", "application", "target_type", "decision", "reviewer", "reviewed_at")
    list_filter = ("target_type", "decision")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("id", "action", "actor_name", "actor_unit", "object_type", "from_state", "to_state", "created_at")
    list_filter = ("action", "object_type")
    search_fields = ("actor_name", "application__id")


@admin.register(PxbmPhoto)
class PxbmPhotoAdmin(admin.ModelAdmin):
    list_display = ("id", "xm", "sfzhm", "dwm", "zt", "addt")
    list_filter = ("zt", "ty")
    search_fields = ("xm", "sfzhm")
