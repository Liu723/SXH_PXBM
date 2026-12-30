"""后台登记口：演练期建批次与账号用，业务动作仍走页面/服务层。"""

from django.contrib import admin

from .models import (
    Application,
    AuditLog,
    Certificate,
    CertificateChange,
    CertificateNumberLedger,
    CertificateSubject,
    CityAccount,
    ExamPlan,
    KsglKscjPxz,
    KsglKscc,
    Material,
    PxbmBatch,
    PxbmClass,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    Subject,
    Unit,
    UnitAccount,
    UnitAlias,
)


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "generation", "sort_order", "deprecated")
    list_filter = ("generation", "deprecated")
    search_fields = ("code", "name")
    filter_horizontal = ("maps_to",)


@admin.register(Unit)
class UnitAdmin(admin.ModelAdmin):
    list_display = ("name", "area_name", "area_code", "dwid", "is_active", "source")
    list_filter = ("area_code", "is_active", "source")
    search_fields = ("name", "dwid", "tax_no")


@admin.register(UnitAlias)
class UnitAliasAdmin(admin.ModelAdmin):
    list_display = ("dwid", "unit", "note")
    search_fields = ("dwid", "unit__name")


@admin.register(CityAccount)
class CityAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "area_code", "area_name", "note")
    list_filter = ("area_code",)
    search_fields = ("user__username", "area_name")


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
    list_display = (
        "id", "pxbm", "state", "stage", "return_count", "publicity_state", "cert_state", "submitted_at",
    )
    list_filter = ("state", "stage", "publicity_state", "cert_state")


@admin.register(PxbmClass)
class PxbmClassAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "km_code", "kmm", "djq", "u_n", "t1", "t2", "pxdd")
    list_filter = ("yyyy", "djc", "km_code")
    search_fields = ("name", "kmm")


@admin.register(KsglKscc)
class KsglKsccAdmin(admin.ModelAdmin):
    list_display = ("id", "yyyy", "djc", "km_code", "cc_bh", "t1", "t2", "ksdd", "un")
    list_filter = ("yyyy", "djc", "km_code")


@admin.register(ExamPlan)
class ExamPlanAdmin(admin.ModelAdmin):
    list_display = ("id", "kscc", "class_obj", "plan_size", "state", "published_at")
    list_filter = ("state",)


@admin.register(KsglKscjPxz)
class KsglKscjPxzAdmin(admin.ModelAdmin):
    list_display = ("id", "xm", "sfzhm", "km_code", "kmm", "cj", "result", "ty", "yyyy", "djc")
    list_filter = ("result", "ty", "yyyy", "djc")
    search_fields = ("xm", "sfzhm")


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


@admin.register(CertificateNumberLedger)
class CertificateNumberLedgerAdmin(admin.ModelAdmin):
    list_display = ("series", "prefix", "width", "current", "updated_at")


@admin.register(Certificate)
class CertificateAdmin(admin.ModelAdmin):
    list_display = ("hgz_no", "xm", "sfzhm", "dwm", "state", "source", "renew_count", "first_issued_at")
    list_filter = ("state", "source")
    search_fields = ("xm", "sfzhm", "hgz_no")


@admin.register(CertificateSubject)
class CertificateSubjectAdmin(admin.ModelAdmin):
    list_display = ("certificate", "kmm", "category", "state", "source", "issued_at")
    list_filter = ("state", "source", "category")
    search_fields = ("certificate__hgz_no", "certificate__xm", "kmm")


@admin.register(CertificateChange)
class CertificateChangeAdmin(admin.ModelAdmin):
    list_display = ("certificate", "change_type", "change_date", "content", "source")
    list_filter = ("change_type", "source")
    search_fields = ("certificate__hgz_no", "xm", "sfzhm")
