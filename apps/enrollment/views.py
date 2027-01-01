"""报名与审核页面。

机构侧：只能看/改本单位报名（`UnitAccount`），按 `pxbm.dwid` 隔离；
协会侧：省协会（后台管理账号）看全省并办理业务，地市协会按绑定地区只读。
权限不满足一律 403/404，不在页面上提示「该报名存在但无权限」。
"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import cert_pdf, cert_storage, legacy_major, menus, screens, services, unit_apply
from .context_processors import ROLE_HOME
from .forms import (
    ApplicationForm,
    ClassForm,
    ExamPlanForm,
    MaterialForm,
    PhotoForm,
    PromiseForm,
    PromiseMaterialForm,
)
from .models import (
    Application,
    AuditLog,
    Certificate,
    CertificateChange,
    CertificateSubject,
    EduBatch,
    EduEnrollment,
    EduTask,
    ExamPlan,
    KsglKscjPxz,
    Material,
    OpPublicity,
    OpRecallItem,
    OpScore,
    PromiseApplication,
    PromisePublicity,
    PxbmBatch,
    PxbmClass,
    PxbmPhoto,
    PxbmRegistration,
    Subject,
)

# 地市协会账号可访问的页面（只读，且数据按地区收敛）；其余协会页一律 403
CITY_READABLE_VIEWS = {
    "review-list",
    "review-detail",
    "class-list",
    "class-detail",
    "exam-list",
    "exam-detail",
    "cert-list",
    "cert-detail",
    "cert-changes",
}


def _ip(request) -> str:
    """审计日志的来源 IP：优先取反代写入的 `X-Forwarded-For` 第一段。

    生产是 nginx → gunicorn，`REMOTE_ADDR` 恒为 127.0.0.1，直接用会把所有
    审计记录写成同一个本机地址；`X-Forwarded-For` 由 nginx 追加真实客户端。
    """
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    for part in forwarded.split(","):
        candidate = part.strip()
        if candidate:
            return candidate
    return request.META.get("REMOTE_ADDR", "")


def _org_application(request, pk: str) -> Application:
    """机构侧取报名：非本单位直接 404。"""
    unit = services.require_unit(request.user)
    application = get_object_or_404(
        Application.objects.select_related("pxbm", "batch"), pk=pk
    )
    if application.pxbm.dwid != unit.dwid:
        raise Http404("报名不存在")
    return application


def _association_only(request) -> None:
    """协会侧页面守卫：机构（及未登录）403；地市协会只读本地区、只开放菜单页。

    写动作统一走 POST，所以「地市协会只读」在这一处就能兜住；
    地市协会未绑定地区直接 403，不退化为全省可见。
    """
    role = services.role_for(request.user)
    if role in ("unit", "anonymous"):
        raise PermissionDenied("只有协会人员可以访问审核台")
    if role == "city":
        services.city_area(request.user)  # 未绑定地区在这里直接 403 并给提示
        url_name = getattr(getattr(request, "resolver_match", None), "url_name", "")
        if url_name not in CITY_READABLE_VIEWS:
            raise PermissionDenied("地市协会账号本期只开放报名审核与证书管理（只读）")
        if request.method != "GET":
            raise PermissionDenied("地市协会账号本期只能查看，不能办理业务")


def _city_scope(request, queryset, prefix: str = ""):
    """地市账号按本地区（从业机构地区）收敛；省协会保持全量。"""
    return services.scoped_by_area(queryset, request.user, prefix)


def _pxbm_in_city(pxbm, area_code: str) -> bool:
    """报名人的从业机构地区是否属于该地市（从业为空时按主体地区兜底）。"""
    return ((pxbm.practice_area_code or "") or (pxbm.area_code or "")) == area_code


def _readable_application(request, pk: str) -> Application:
    """文件下载通道：省协会能看全部；地市按地区；机构按本单位。"""
    role = services.role_for(request.user)
    if role == "province":
        return get_object_or_404(Application.objects.select_related("pxbm"), pk=pk)
    if role == "city":
        area_code, _area_name = services.city_area(request.user)
        application = get_object_or_404(
            Application.objects.select_related("pxbm"), pk=pk
        )
        if not _pxbm_in_city(application.pxbm, area_code):
            raise Http404("报名不存在")
        return application
    return _org_application(request, pk)


def _photo_of(application: Application) -> PxbmPhoto | None:
    uid = application.pxbm.u_id
    if not uid:
        return None
    return PxbmPhoto.objects.filter(pk=uid).first()


def _sniff_mime(content: bytes, filename: str = "") -> str:
    if content[:2] == b"\xff\xd8":
        return "image/jpeg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


def _form_errors(form) -> str:
    """表单错误压成一行提示（上传口的类型/大小限制直接给用户看）。"""
    return "；".join(
        error for errors in form.errors.values() for error in errors
    )


# ---------------------------------------------------------------------------
# 列表页公用：老系统的「页：P/P 记录数：N + 首页/前页/后页/末页 + 转到」分页
# ---------------------------------------------------------------------------
PAGE_SIZE = 20


def _paginate(request, queryset, size: int = PAGE_SIZE) -> dict:
    """把 queryset 切成老式分页上下文（模板 `_pager.html` 直接吃）。"""
    extra = request.GET.copy()
    extra.pop("page", None)
    encoded = extra.urlencode()
    total = queryset.count()
    pages = max(1, (total + size - 1) // size)
    try:
        page = int(request.GET.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    start = (page - 1) * size
    return {
        "rows": list(queryset[start : start + size]),
        "pg": {
            "page": page,
            "pages": pages,
            "total": total,
            "prev": page - 1 if page > 1 else pages,
            "next": page + 1 if page < pages else 1,
            "qs": f"{encoded}&" if encoded else "",
            "base": request.path,
        },
    }


def _area_options() -> list[dict]:
    """地区下拉（老 areaList）：按报名单里出现过的地区去重。"""
    return list(
        PxbmRegistration.objects.exclude(area_code="")
        .values("area_code", "area_name")
        .distinct()
        .order_by("area_code")
    )


def _subject_options() -> list[dict]:
    """科目下拉（老 kmList）：取科目主数据，选项文字仍按老格式 `(code)名称`。"""
    return list(Subject.objects.order_by("sort_order", "code").values("code", "name"))


def _year_djc_options(queryset, prefix: str = "") -> tuple[list[str], list[str]]:
    """年度 / 第几次 下拉（老 yyyyList / djcList）。"""
    years = sorted(
        {v for v in queryset.values_list(f"{prefix}yyyy", flat=True) if v}, reverse=True
    )
    djcs = sorted({v for v in queryset.values_list(f"{prefix}djc", flat=True) if v})
    return years, djcs


# ---------------------------------------------------------------------------
# 机构侧
# ---------------------------------------------------------------------------
def home(request):
    """根路径入口：只做角色分流，不渲染页面。

    未登录 → 登录页；登录后机构回 /enroll/，地市与省协会回 /enroll/review/，
    与菜单落点（context_processors.ROLE_HOME）保持同一套，不另写首页。
    """
    if not request.user.is_authenticated:
        return redirect("login")
    role = services.role_for(request.user)
    return redirect(f"enrollment:{ROLE_HOME.get(role, 'my-list')}")


def _screens_only(request) -> None:
    """按截图复刻的省协会后台栏：只对省协会（后台管理账号）开放。"""
    if services.role_for(request.user) != "province":
        raise PermissionDenied("这几栏是省协会后台的审核页，其他角色不开放")


@login_required
def screen_page(request, key: str):
    """按老系统截图复刻的栏目页（规格在 screens.py）。"""
    spec = screens.SPECS.get(key)
    if spec is None:
        raise Http404(f"没有这一栏：{key}")
    _screens_only(request)
    params = {f["name"]: (request.GET.get(f["name"]) or "").strip() for f in spec["query"]}
    template = spec.get("template") or "enrollment/screen.html"
    return render(request, template, screens.build(spec, request, params))


@login_required
def screen_action(request, key: str, action: str):
    """栏目动作：已接通的落到真实视图，没接通的照旧写「后端未实现」。"""
    spec = screens.SPECS.get(key)
    if spec is None:
        raise Http404(f"没有这一栏：{key}")
    _screens_only(request)
    if key == "xhsh_config" and action == "config-save":
        return unit_apply.config_save(request, key)
    if key == "xhpx_pxbmExport" and action == "export-new":
        # 老页面「下载(新)」＝预填表导出，落到新的导出页（带批次参数）
        query = "&".join(
            f"{name}={value}"
            for name, value in (("yyyy", request.GET.get("yyyy")), ("djc", request.GET.get("djc")))
            if value
        )
        target = reverse("enrollment:export-registration")
        return redirect(f"{target}?{query}" if query else target)
    from . import unit_library

    handled = unit_library.handle(request, key, action)
    if handled is not None:
        return handled
    return render(
        request,
        "enrollment/unsupported.html",
        {
            "spec": spec,
            "action": action,
            "action_label": screens.ACTION_LABELS.get(action, action),
            "back": reverse("enrollment:screen", args=[key]),
        },
    )


@login_required
def todo_page(request, step: str):
    """老系统有、新系统还没实现的栏目：菜单照旧显示，点进来是这页占位。"""
    found = menus.find(step)
    if found is None:
        raise Http404(f"老系统没有 step={step} 这个页面")
    group, item = found["group"], found["item"]
    if item["name"] == "screen":
        return redirect("enrollment:screen", key=item["step"])
    if item["name"]:
        return redirect(f"enrollment:{item['name']}")
    return render(
        request,
        "enrollment/todo.html",
        {
            "group": group,
            "item": item,
            "old_url": menus.old_url(group, item),
            "flag_note": menus.FLAG_NOTES.get(item["flag"], ""),
        },
    )


@login_required
def export_registration(request):
    """报名数据导出（E1）：老系统批次列表页 + 预填 xlsx。

    规格见 `docs/page_rebuild_matrix.md` §4.2 E1：导出的是**预填空表格**，
    供「导入培训结果」回填，不是报表；省协会看全部、地市按从业地区、机构按本单位。
    """
    from . import exports as export_service

    if services.role_for(request.user) == "anonymous":
        raise PermissionDenied("未登录不能导出报名数据")

    source = request.POST if request.method == "POST" else request.GET
    yyyy = (source.get("yyyy") or "").strip()
    djc = (source.get("djc") or "").strip()
    t1 = _parse_time_bound(source.get("t1"))
    t2 = _parse_time_bound(source.get("t2"))
    areas = [code.strip() for code in source.getlist("areas") if code.strip()]
    subjects = [code.strip() for code in source.getlist("subjects") if code.strip()]
    flags = [key for key in source.getlist("flags") if key in export_service.OPTIONAL_COLUMNS]
    sheet_dim = source.get("sheet_dim") or export_service.SHEET_AREA
    if sheet_dim not in export_service.SHEET_DIMS:
        sheet_dim = export_service.SHEET_AREA

    queryset = export_service.apply_filters(
        export_service.scoped_queryset(request.user),
        yyyy=yyyy,
        djc=djc,
        areas=areas,
        subjects=subjects,
        t1=t1,
        t2=t2,
    )

    if request.method == "POST":
        row_count = queryset.count()
        buffer = export_service.build_workbook(queryset, sheet_dim=sheet_dim, flags=flags)
        export_service.audit_export(
            actor=request.user,
            batch=f"{yyyy or '全部'}-{djc or '全部'}",
            row_count=row_count,
            areas=areas,
            subjects=subjects,
            flags=flags,
            sheet_dim=sheet_dim,
            ip=_ip(request),
        )
        filename = f"报名数据_{yyyy or '全部'}_{djc or '全部'}_{timezone.localtime():%Y%m%d%H%M}.xlsx"
        response = StreamingHttpResponse(
            export_service.chunks(buffer),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
        return response

    role = services.role_for(request.user)
    return render(
        request,
        "enrollment/export_registration.html",
        {
            "rows": export_service.batch_rows(request.user),
            "options": export_service.filter_options(request.user),
            "optional_columns": export_service.OPTIONAL_COLUMNS,
            "sheet_dims": export_service.SHEET_DIMS,
            "yyyy": yyyy,
            "djc": djc,
            "t1": (t1.date() if t1 else ""),
            "t2": (t2.date() if t2 else ""),
            "areas": areas,
            "subjects": subjects,
            "flags": flags,
            "sheet_dim": sheet_dim,
            "total": queryset.count(),
            "role": role,
            "scope_note": {
                "province": "省协会：全省报名数据",
                "city": "地市协会：仅本地区（按从业机构地区收敛）",
                "unit": "机构：仅本单位报名数据",
            }.get(role, ""),
        },
    )


def _parse_time_bound(value):
    """导出弹窗的时段边界：只填一端也允许，解析不了就当没填。

    与列表页里的 `_parse_date`（只到日）区分开：这里要参与 `addt__gte/__lte` 比较，
    必须返回带时区的 datetime，否则 SQLite 下会按字符串前缀比较出错。
    """
    from datetime import datetime

    from django.utils.dateparse import parse_datetime

    value = (value or "").strip()
    if not value:
        return None
    parsed = parse_datetime(value)
    if parsed is not None:
        # parse_datetime 对「只有日期」的输入会返回 naive datetime，必须补时区
        return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return timezone.make_aware(naive)
    return None


@login_required
def my_applications(request):
    unit = services.require_unit(request.user)
    base = Application.objects.filter(pxbm__dwid=unit.dwid).select_related("pxbm", "batch")
    years, djcs = _year_djc_options(base, "pxbm__")
    params = {
        "yyyy_eq_": (request.GET.get("yyyy_eq_") or "").strip(),
        "djc_eq_": (request.GET.get("djc_eq_") or "").strip(),
        "state_eq_": (request.GET.get("state_eq_") or "").strip(),
        "km_code_eq_": (request.GET.get("km_code_eq_") or "").strip(),
        "xm_like_": (request.GET.get("xm_like_") or "").strip(),
        "sfzhm_eq_": (request.GET.get("sfzhm_eq_") or "").strip(),
    }
    rows_qs = base.order_by("-pxbm__addt", "-created_at")
    if params["yyyy_eq_"]:
        rows_qs = rows_qs.filter(pxbm__yyyy=params["yyyy_eq_"])
    if params["djc_eq_"]:
        rows_qs = rows_qs.filter(pxbm__djc=params["djc_eq_"])
    if params["state_eq_"]:
        rows_qs = rows_qs.filter(state=params["state_eq_"])
    if params["km_code_eq_"]:
        rows_qs = rows_qs.filter(pxbm__km_code=params["km_code_eq_"])
    if params["xm_like_"]:
        rows_qs = rows_qs.filter(pxbm__xm__icontains=params["xm_like_"])
    if params["sfzhm_eq_"]:
        rows_qs = rows_qs.filter(pxbm__sfzhm=params["sfzhm_eq_"])
    page = _paginate(request, rows_qs)
    return render(
        request,
        "enrollment/my_list.html",
        {
            "unit": unit,
            "rows": page["rows"],
            "pg": page["pg"],
            "query": params,
            "years": years,
            "djcs": djcs,
            "kms": _subject_options(),
            "states": Application.STATE_CHOICES,
        },
    )


@login_required
def application_create(request):
    unit = services.require_unit(request.user)
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])
    if not batches:
        messages.error(request, "还没有可用的报名批次，请先让协会在后台建立「培训报名年」")
        return redirect("enrollment:my-list")

    form = ApplicationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        batch_id = request.POST.get("batch_id") or batches[0].id
        batch = get_object_or_404(PxbmBatch, pk=batch_id)
        try:
            application = services.create_application(
                actor=request.user, batch=batch, data=form.as_payload(), ip=_ip(request)
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "报名已保存为草稿，请上传照片后提交审核")
            return redirect("enrollment:detail", pk=application.id)

    return render(
        request,
        "enrollment/form.html",
        {
            "form": form,
            "unit": unit,
            "batches": batches,
            "selected_batch": request.POST.get("batch_id") or (batches[0].id if batches else ""),
            "mode": "create",
        },
    )


@login_required
def application_detail(request, pk: str):
    application = _org_application(request, pk)
    return render(
        request,
        "enrollment/detail.html",
        _detail_context(application, association=False),
    )


@login_required
def application_edit(request, pk: str):
    application = _org_application(request, pk)
    if application.state not in services.EDITABLE_STATES:
        messages.error(request, "只有草稿或已退回的报名可以修改")
        return redirect("enrollment:detail", pk=application.id)

    pxbm = application.pxbm
    initial = {
        "xm": pxbm.xm,
        "xb": pxbm.xb,
        "sfzhm": pxbm.sfzhm,
        "xl": pxbm.xl,
        "zc": pxbm.zc,
        "zy": pxbm.zy,
        "km_code": pxbm.km_code,
        "is_zs": pxbm.is_zs or "0",
        "bz": pxbm.bz,
    }
    form = ApplicationForm(
        request.POST or None,
        initial=initial,
        current_code=pxbm.km_code or "",
        current_name=pxbm.kmm or "",
    )
    if request.method == "POST" and form.is_valid():
        try:
            services.update_application(
                application, actor=request.user, data=form.as_payload(), ip=_ip(request)
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "报名信息已更新")
            return redirect("enrollment:detail", pk=application.id)

    return render(
        request,
        "enrollment/form.html",
        {"form": form, "unit": services.unit_for(request.user), "mode": "edit", "application": application},
    )


@login_required
@require_POST
def application_delete(request, pk: str):
    """机构删除报名（老 pxbmData2「删除报名」）：核定通过后不能删。"""
    application = _org_application(request, pk)
    try:
        services.delete_application(application, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "报名已删除")
    return redirect("enrollment:my-list")


@login_required
@require_POST
def application_submit(request, pk: str):
    application = _org_application(request, pk)
    try:
        services.submit_application(application, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "已提交，等待省协会核定")
    return redirect("enrollment:detail", pk=application.id)


@login_required
@require_POST
def photo_upload(request, pk: str):
    application = _org_application(request, pk)
    form = PhotoForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, _form_errors(form) or "请选择照片文件")
        return redirect("enrollment:detail", pk=application.id)
    upload = form.cleaned_data["photo"]
    try:
        services.save_photo(
            application,
            actor=request.user,
            content=upload.read(),
            filename=upload.name,
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "照片已上传，等待省协会核定")
    return redirect("enrollment:detail", pk=application.id)


@login_required
def photo_file(request, pk: str):
    application = _readable_application(request, pk)
    photo = _photo_of(application)
    if photo is None or not photo.photo:
        raise Http404("没有照片")
    content = bytes(photo.photo)
    return HttpResponse(content, content_type=_sniff_mime(content))


@login_required
@require_POST
def material_upload(request, pk: str):
    application = _org_application(request, pk)
    form = MaterialForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, _form_errors(form) or "材料表单不完整（类型、文件必填）")
        return redirect("enrollment:detail", pk=application.id)
    try:
        services.add_material(
            application,
            actor=request.user,
            kind=form.cleaned_data["kind"],
            upload=form.cleaned_data["file"],
            note=form.cleaned_data.get("note", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "材料已上传")
    return redirect("enrollment:detail", pk=application.id)


@login_required
def material_file(request, pk: str, mid: str):
    application = _readable_application(request, pk)
    material = get_object_or_404(Material, pk=mid, application=application)
    return _serve_material(material)


def _serve_material(material: Material) -> FileResponse:
    path = Path(settings.MEDIA_ROOT) / material.object_key
    if not path.exists():
        raise Http404("材料文件不存在")
    return FileResponse(
        path.open("rb"),
        as_attachment=True,
        filename=material.file_name,
        content_type=_sniff_mime(b"", material.file_name),
    )


def _detail_context(application: Application, *, association: bool, can_operate=None) -> dict:
    photo = _photo_of(application)
    class_obj = (
        PxbmClass.objects.filter(pk=application.pxbm.class_id).first()
        if application.pxbm.class_id
        else None
    )
    scores = (
        KsglKscjPxz.objects.filter(
            mid=application.pxbm.mid or "",
            u_id=application.pxbm.u_id or "",
            km_code=application.pxbm.km_code or "",
        ).order_by("-addt")
        if application.pxbm.u_id
        else KsglKscjPxz.objects.none()
    )
    return {
        "application": application,
        "pxbm": application.pxbm,
        "batch": application.batch,
        "class_obj": class_obj,
        "scores": scores,
        "photo": photo,
        "photo_url": (
            reverse("enrollment:photo-file", args=[application.id]) if photo and photo.photo else ""
        ),
        "materials": application.materials.order_by("uploaded_at"),
        "reviews": application.reviews.select_related("material").order_by("-reviewed_at"),
        "audits": application.audits.order_by("-created_at")[:50],
        "can_edit": application.state in services.EDITABLE_STATES,
        "can_submit": application.state in services.EDITABLE_STATES,
        "can_assign": application.state == Application.STATE_APPROVED
        and application.stage in ("", Application.STAGE_ASSIGNED),
        "association": association,
        # 地市协会只读：详情页不渲染审核动作按钮（视图侧本来就 403）
        "can_action": association if can_operate is None else can_operate,
        "material_kinds": Material.KIND_CHOICES,
        "back_url": (
            reverse("enrollment:review-list") if association else reverse("enrollment:my-list")
        ),
    }


# ---------------------------------------------------------------------------
# 协会侧
# ---------------------------------------------------------------------------
@login_required
def review_list(request):
    _association_only(request)
    base = _city_scope(
        request,
        Application.objects.select_related("pxbm", "batch"),
        "pxbm__",
    )
    years, djcs = _year_djc_options(base, "pxbm__")
    params = {
        "yyyy_eq_": (request.GET.get("yyyy_eq_") or "").strip(),
        "djc_eq_": (request.GET.get("djc_eq_") or "").strip(),
        "state_eq_": (request.GET.get("state_eq_") or request.GET.get("state") or "").strip(),
        "area_code_eq_": (request.GET.get("area_code_eq_") or "").strip(),
        "km_code_eq_": (request.GET.get("km_code_eq_") or "").strip(),
        "dwm_like_": (request.GET.get("dwm_like_") or "").strip(),
        "xm_like_": (request.GET.get("xm_like_") or "").strip(),
        "sfzhm_eq_": (request.GET.get("sfzhm_eq_") or "").strip(),
    }
    state = params["state_eq_"] or Application.STATE_SUBMITTED
    rows_qs = base.order_by("-updated_at")
    if state != "all":
        rows_qs = rows_qs.filter(state=state)
    if params["yyyy_eq_"]:
        rows_qs = rows_qs.filter(pxbm__yyyy=params["yyyy_eq_"])
    if params["djc_eq_"]:
        rows_qs = rows_qs.filter(pxbm__djc=params["djc_eq_"])
    if params["area_code_eq_"]:
        rows_qs = rows_qs.filter(pxbm__area_code=params["area_code_eq_"])
    if params["km_code_eq_"]:
        rows_qs = rows_qs.filter(pxbm__km_code=params["km_code_eq_"])
    if params["dwm_like_"]:
        rows_qs = rows_qs.filter(pxbm__dwm__icontains=params["dwm_like_"])
    if params["xm_like_"]:
        rows_qs = rows_qs.filter(pxbm__xm__icontains=params["xm_like_"])
    if params["sfzhm_eq_"]:
        rows_qs = rows_qs.filter(pxbm__sfzhm=params["sfzhm_eq_"])
    page = _paginate(request, rows_qs)
    for row in page["rows"]:
        row.age_display = _age_of(row.pxbm.sfzhm)
    return render(
        request,
        "enrollment/review_list.html",
        {
            "rows": page["rows"],
            "pg": page["pg"],
            "state": state,
            "states": Application.STATE_CHOICES,
            "query": params,
            "areas": _area_options(),
            "kms": _subject_options(),
            "years": years,
            "djcs": djcs,
        },
    )


def _age_of(sfzhm: str) -> str:
    try:
        birth, _gender = services.parse_id_card(sfzhm or "")
    except ValidationError:
        return ""
    return str(services.age_at(birth))


@login_required
def review_detail(request, pk: str):
    _association_only(request)
    application = get_object_or_404(
        Application.objects.select_related("pxbm", "batch"), pk=pk
    )
    if services.role_for(request.user) == "city":
        area_code, _area_name = services.city_area(request.user)
        if not _pxbm_in_city(application.pxbm, area_code):
            raise Http404("报名不存在")
    return render(
        request,
        "enrollment/detail.html",
        _detail_context(
            application, association=True, can_operate=services.can_operate(request.user)
        ),
    )


@login_required
@require_POST
def review_decide(request, pk: str):
    _association_only(request)
    application = get_object_or_404(Application.objects.select_related("pxbm"), pk=pk)
    decision = request.POST.get("decision")
    basis = request.POST.get("basis", "")
    try:
        if decision == "approve":
            services.approve_application(
                application, actor=request.user, basis=basis, ip=_ip(request)
            )
            messages.success(request, "已核定通过")
        elif decision == "return":
            services.return_application(
                application,
                actor=request.user,
                reason=request.POST.get("reason", ""),
                basis=basis,
                ip=_ip(request),
            )
            messages.success(request, "已退回机构整改")
        else:
            messages.error(request, "未知的审核动作")
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("enrollment:review-detail", pk=application.id)


@login_required
@require_POST
def review_delete(request, pk: str):
    """协会删除报名（老 pxbmData2「删除」）：核定通过后不能删。"""
    _association_only(request)
    application = get_object_or_404(Application.objects.select_related("pxbm"), pk=pk)
    try:
        services.delete_application(application, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "报名已删除")
    return redirect("enrollment:review-list")


@login_required
@require_POST
def review_material_decide(request, pk: str, mid: str):
    _association_only(request)
    application = get_object_or_404(Application, pk=pk)
    material = get_object_or_404(Material, pk=mid, application=application)
    try:
        services.review_material(
            material,
            actor=request.user,
            passed=request.POST.get("decision") == "pass",
            reason=request.POST.get("reason", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "材料审核已记录")
    return redirect("enrollment:review-detail", pk=application.id)


@login_required
@require_POST
def review_photo_decide(request, pk: str):
    _association_only(request)
    application = get_object_or_404(Application.objects.select_related("pxbm"), pk=pk)
    try:
        services.review_photo(
            application,
            actor=request.user,
            passed=request.POST.get("decision") == "pass",
            reason=request.POST.get("reason", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "照片审核已记录")
    return redirect("enrollment:review-detail", pk=application.id)


# ---------------------------------------------------------------------------
# 培训编班 / 考试计划 / 成绩（M4 第二段，全部协会人工动作）
# ---------------------------------------------------------------------------
def _classes_in_area(area_code: str):
    """地市范围：有本市学员的班级（班级本身没有地区列，按学员从业地区收敛）。"""
    return PxbmClass.objects.filter(
        id__in=Application.objects.filter(
            services.practice_area_q("pxbm__", area_code)
        ).values("pxbm__class_id")
    )


@login_required
def class_list(request):
    _association_only(request)
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])
    form = ClassForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        batch_id = request.POST.get("batch_id") or (batches[0].id if batches else "")
        if not batch_id:
            messages.error(request, "还没有报名批次，先建「培训报名年」")
        else:
            batch = get_object_or_404(PxbmBatch, pk=batch_id)
            try:
                class_obj = services.create_class(
                    actor=request.user, batch=batch, **form.as_payload(), ip=_ip(request)
                )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, f"已建班级：{class_obj.name}")
                return redirect("enrollment:class-detail", pk=class_obj.id)

    rows_qs = PxbmClass.objects.order_by("-yyyy", "-djc", "km_code", "djq")
    if services.role_for(request.user) == "city":
        area_code, _area_name = services.city_area(request.user)
        rows_qs = rows_qs.filter(pk__in=_classes_in_area(area_code).values("pk"))
    mid_filter = (request.GET.get("mid_eq_") or "").strip()
    km_filter = (request.GET.get("km_code_eq_") or "").strip()
    if mid_filter:
        rows_qs = rows_qs.filter(mid=mid_filter)
    if km_filter:
        rows_qs = rows_qs.filter(km_code=km_filter)
    page = _paginate(request, rows_qs)
    real_counts = dict(
        Application.objects.filter(pxbm__class_id__in=[row.id for row in page["rows"]])
        .values_list("pxbm__class_id")
        .annotate(n=Count("id"))
    )
    for row in page["rows"]:
        row.real_un = real_counts.get(row.id, 0)
    return render(
        request,
        "enrollment/classes.html",
        {
            "rows": page["rows"],
            "pg": page["pg"],
            "batches": batches,
            "form": form,
            "selected_batch": request.POST.get("batch_id") or (batches[0].id if batches else ""),
            "query": {"mid_eq_": mid_filter, "km_code_eq_": km_filter},
            "kms": _subject_options(),
        },
    )


@login_required
def class_detail(request, pk: str):
    _association_only(request)
    class_obj = get_object_or_404(PxbmClass, pk=pk)
    area_code = ""
    if services.role_for(request.user) == "city":
        area_code, _area_name = services.city_area(request.user)
        if not Application.objects.filter(
            services.practice_area_q("pxbm__", area_code)
        ).filter(pxbm__class_id=pk).exists():
            raise Http404("班级不存在")
    members_qs = Application.objects.filter(pxbm__class_id=pk)
    candidates_qs = Application.objects.filter(
        state=Application.STATE_APPROVED,
        pxbm__km_code=class_obj.km_code,
        pxbm__yyyy=class_obj.yyyy,
        pxbm__djc=class_obj.djc,
    ).exclude(pxbm__class_id=pk)
    if area_code:
        members_qs = members_qs.filter(services.practice_area_q("pxbm__", area_code))
        candidates_qs = candidates_qs.filter(
            services.practice_area_q("pxbm__", area_code)
        )
    members = list(members_qs.select_related("pxbm").order_by("pxbm__xm"))
    candidates = [
        app
        for app in candidates_qs.select_related("pxbm").order_by("pxbm__xm")
        if app.stage in ("", Application.STAGE_ASSIGNED)
    ]

    uids = [m.pxbm.u_id for m in members if m.pxbm.u_id]
    latest_score: dict[str, KsglKscjPxz] = {}
    for score in KsglKscjPxz.objects.filter(mid=class_obj.mid or "", u_id__in=uids).order_by("addt"):
        latest_score[score.u_id] = score

    return render(
        request,
        "enrollment/class_detail.html",
        {
            "class_obj": class_obj,
            "member_rows": [
                {"app": app, "score": latest_score.get(app.pxbm.u_id)} for app in members
            ],
            "candidates": candidates,
            "plans": class_obj.exam_plans.select_related("kscc").order_by("-created_at"),
        },
    )


@login_required
@require_POST
def class_delete(request, pk: str):
    """协会删除班级（老 createPxClass「删除」）：已编人则拒绝，与老 real_un==0 同义。"""
    _association_only(request)
    class_obj = get_object_or_404(PxbmClass, pk=pk)
    try:
        services.delete_class(class_obj, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "培训班级已删除")
    return redirect("enrollment:class-list")


@login_required
@require_POST
def class_assign(request, pk: str):
    _association_only(request)
    class_obj = get_object_or_404(PxbmClass, pk=pk)
    application = get_object_or_404(
        Application.objects.select_related("pxbm"), pk=request.POST.get("application_id") or ""
    )
    try:
        services.assign_to_class(
            application, class_obj=class_obj, actor=request.user, ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, f"已编入班级：{class_obj.name}")
    return redirect("enrollment:class-detail", pk=class_obj.id)


@login_required
@require_POST
def class_mark_trained(request, pk: str):
    _association_only(request)
    class_obj = get_object_or_404(PxbmClass, pk=pk)
    application = get_object_or_404(
        Application.objects.select_related("pxbm"), pk=request.POST.get("application_id") or ""
    )
    try:
        services.mark_trained(
            application,
            actor=request.user,
            attended=request.POST.get("attended") == "1",
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "培训情况已登记")
    return redirect("enrollment:class-detail", pk=class_obj.id)


@login_required
def exam_list(request):
    _association_only(request)
    form = ExamPlanForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        class_obj = get_object_or_404(PxbmClass, pk=form.cleaned_data["class_id"])
        try:
            plan = services.create_exam_plan(
                actor=request.user, class_obj=class_obj, **form.as_payload(), ip=_ip(request)
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f"已生成考试计划：考场 {plan.kscc.cc_bh}")
            return redirect("enrollment:exam-detail", pk=plan.id)

    classes = PxbmClass.objects.order_by("-yyyy", "-djc", "km_code", "djq")
    rows_qs = ExamPlan.objects.select_related("kscc", "class_obj").order_by("-created_at")
    if services.role_for(request.user) == "city":
        area_code, _area_name = services.city_area(request.user)
        local_classes = _classes_in_area(area_code)
        classes = classes.filter(pk__in=local_classes.values("pk"))
        rows_qs = rows_qs.filter(class_obj__in=local_classes)
    yyyy_filter = (request.GET.get("yyyy_eq_") or "").strip()
    djc_filter = (request.GET.get("djc_eq_") or "").strip()
    if yyyy_filter:
        rows_qs = rows_qs.filter(kscc__yyyy=yyyy_filter)
    if djc_filter:
        rows_qs = rows_qs.filter(kscc__djc=djc_filter)
    years, djcs = _year_djc_options(ExamPlan.objects, "kscc__")
    page = _paginate(request, rows_qs)
    return render(
        request,
        "enrollment/exams.html",
        {
            "form": form,
            "classes": classes[:200],
            "rows": page["rows"],
            "pg": page["pg"],
            "years": years,
            "djcs": djcs,
            "query": {"yyyy_eq_": yyyy_filter, "djc_eq_": djc_filter},
        },
    )


@login_required
def exam_detail(request, pk: str):
    _association_only(request)
    plan = get_object_or_404(ExamPlan.objects.select_related("kscc", "class_obj"), pk=pk)
    class_obj = plan.class_obj
    area_code = ""
    if services.role_for(request.user) == "city":
        area_code, _area_name = services.city_area(request.user)
        if class_obj is None or not Application.objects.filter(
            services.practice_area_q("pxbm__", area_code)
        ).filter(pxbm__class_id=class_obj.id).exists():
            raise Http404("考试计划不存在")
    members = []
    if class_obj is not None:
        members_qs = Application.objects.filter(pxbm__class_id=class_obj.id)
        if area_code:
            members_qs = members_qs.filter(services.practice_area_q("pxbm__", area_code))
        members = list(members_qs.select_related("pxbm").order_by("pxbm__xm"))
    latest_score: dict[str, KsglKscjPxz] = {}
    for score in KsglKscjPxz.objects.filter(kscc_id=plan.kscc_id).order_by("addt"):
        latest_score[score.u_id] = score
    return render(
        request,
        "enrollment/exam_detail.html",
        {
            "plan": plan,
            "kscc": plan.kscc,
            "class_obj": class_obj,
            "member_rows": [
                {"app": app, "score": latest_score.get(app.pxbm.u_id)} for app in members
            ],
        },
    )


@login_required
@require_POST
def exam_plan_delete(request, pk: str):
    """协会删除考试场次（老 ksbmDjcGl「删除」）：已有成绩则拒绝。"""
    _association_only(request)
    plan = get_object_or_404(ExamPlan.objects.select_related("kscc"), pk=pk)
    try:
        services.delete_exam_plan(plan, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "考试场次已删除")
    return redirect("enrollment:exam-list")


@login_required
@require_POST
def score_record(request, pk: str):
    _association_only(request)
    plan = get_object_or_404(ExamPlan.objects.select_related("kscc"), pk=pk)
    application = get_object_or_404(
        Application.objects.select_related("pxbm"), pk=request.POST.get("application_id") or ""
    )
    try:
        services.record_score(
            application,
            actor=request.user,
            result=request.POST.get("result", ""),
            score=request.POST.get("score") or None,
            exam_plan=plan,
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "成绩已录入")
    return redirect("enrollment:exam-detail", pk=plan.id)


# ---------------------------------------------------------------------------
# 实操承诺申请（M4 第三段）
# ---------------------------------------------------------------------------
def _org_promise(request, pk: str) -> PromiseApplication:
    unit = services.require_unit(request.user)
    promise = get_object_or_404(PromiseApplication.objects.select_related("batch"), pk=pk)
    if promise.dwid != unit.dwid:
        raise Http404("承诺申请不存在")
    return promise


def _readable_promise(request, pk: str) -> PromiseApplication:
    role = services.role_for(request.user)
    if role == "province":
        return get_object_or_404(PromiseApplication.objects.select_related("batch"), pk=pk)
    if role == "city":
        raise PermissionDenied("地市协会账号本期不开放实操承诺")
    return _org_promise(request, pk)


@login_required
def promise_list(request):
    unit = services.require_unit(request.user)
    rows = (
        PromiseApplication.objects.filter(dwid=unit.dwid)
        .select_related("batch")
        .order_by("-created_at")
    )
    publicities = (
        PromisePublicity.objects.filter(persons__promise__dwid=unit.dwid)
        .distinct()
        .order_by("-generated_at")
    )
    return render(
        request,
        "enrollment/promise_list.html",
        {"unit": unit, "rows": rows, "publicities": publicities, "association": False},
    )


@login_required
def promise_create(request):
    unit = services.require_unit(request.user)
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])
    if not batches:
        messages.error(request, "还没有可用的报名批次，请先让协会在后台建立「培训报名年」")
        return redirect("enrollment:promise-list")

    batch_id = request.POST.get("batch_id") or request.GET.get("batch_id") or batches[0].id
    batch = get_object_or_404(PxbmBatch, pk=batch_id)
    form = PromiseForm(
        request.POST or None,
        initial={"category": services.default_promise_category(dwid=unit.dwid)},
    )
    if request.method == "POST" and form.is_valid():
        payload = form.as_payload()
        ids_a = request.POST.getlist("ids_a")
        ids_b = request.POST.getlist("ids_b")
        if payload["category"] == PromiseApplication.CATEGORY_A and ids_b:
            form.add_error(None, "承诺类别为 A 类，只能在 A 类列勾选人员")
        elif payload["category"] == PromiseApplication.CATEGORY_B and ids_a:
            form.add_error(None, "承诺类别为 B 类，只能在 B 类列勾选人员")
        else:
            persons = [(pk, PromiseApplication.CATEGORY_A) for pk in ids_a]
            persons += [(pk, PromiseApplication.CATEGORY_B) for pk in ids_b]
            try:
                promise = services.create_promise(
                    actor=request.user,
                    batch=batch,
                    persons=persons,
                    ip=_ip(request),
                    **payload,
                )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, "承诺申请已保存为草稿，上传承诺材料后提交")
                return redirect("enrollment:promise-detail", pk=promise.id)

    return render(
        request,
        "enrollment/promise_form.html",
        {
            "form": form,
            "unit": unit,
            "batches": batches,
            "batch": batch,
            "candidates": services.promise_candidates(batch=batch, dwid=unit.dwid),
            "association": False,
        },
    )


@login_required
def promise_detail(request, pk: str):
    promise = _readable_promise(request, pk)
    association = services.is_association(request.user)
    return render(
        request,
        "enrollment/promise_detail.html",
        {
            "promise": promise,
            "association": association,
            "persons": promise.persons.order_by("category", "xm"),
            "materials": promise.materials.order_by("uploaded_at"),
            "publicities": PromisePublicity.objects.filter(persons__promise=promise).distinct(),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_PROMISE, object_id=promise.id
            ).order_by("-created_at")[:30],
            "can_edit": promise.state in services.PROMISE_EDITABLE_STATES,
            "back_url": (
                reverse("enrollment:promise-review-list")
                if association
                else reverse("enrollment:promise-list")
            ),
        },
    )


@login_required
@require_POST
def promise_submit(request, pk: str):
    promise = _org_promise(request, pk)
    try:
        services.submit_promise(promise, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "承诺申请已提交，等待协会审批")
    return redirect("enrollment:promise-detail", pk=promise.id)


@login_required
@require_POST
def promise_material_upload(request, pk: str):
    promise = _org_promise(request, pk)
    form = PromiseMaterialForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "请选择承诺材料文件")
        return redirect("enrollment:promise-detail", pk=promise.id)
    try:
        services.add_promise_material(
            promise,
            actor=request.user,
            upload=form.cleaned_data["file"],
            note=form.cleaned_data.get("note", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "承诺材料已上传")
    return redirect("enrollment:promise-detail", pk=promise.id)


@login_required
def promise_material_file(request, pk: str, mid: str):
    promise = _readable_promise(request, pk)
    material = get_object_or_404(promise.materials, pk=mid)
    path = Path(settings.MEDIA_ROOT) / material.object_key
    if not path.exists():
        raise Http404("承诺材料文件不存在")
    return FileResponse(
        path.open("rb"),
        as_attachment=True,
        filename=material.file_name,
        content_type=_sniff_mime(b"", material.file_name),
    )


@login_required
def promise_review_list(request):
    _association_only(request)
    state = request.GET.get("state") or PromiseApplication.STATE_SUBMITTED
    queryset = PromiseApplication.objects.select_related("batch").order_by("-updated_at")
    if state != "all":
        queryset = queryset.filter(state=state)
    return render(
        request,
        "enrollment/promise_review_list.html",
        {"rows": queryset[:200], "state": state, "states": PromiseApplication.STATE_CHOICES},
    )


@login_required
@require_POST
def promise_decide(request, pk: str):
    _association_only(request)
    promise = get_object_or_404(PromiseApplication, pk=pk)
    decision = request.POST.get("decision")
    basis = request.POST.get("basis", "")
    try:
        if decision == "approve":
            services.approve_promise(promise, actor=request.user, basis=basis, ip=_ip(request))
            messages.success(request, "承诺申请已审批通过")
        elif decision == "return":
            services.return_promise(
                promise,
                actor=request.user,
                reason=request.POST.get("reason", ""),
                basis=basis,
                ip=_ip(request),
            )
            messages.success(request, "承诺申请已退回机构整改")
        else:
            messages.error(request, "未知的审批动作")
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("enrollment:promise-detail", pk=promise.id)


# ---------------------------------------------------------------------------
# 承诺人员公示（生成 → 开始公示 → 公示确认 → 导出）
# ---------------------------------------------------------------------------
@login_required
def publicity_list(request):
    _association_only(request)
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])
    rows = PromisePublicity.objects.select_related("batch").order_by("-generated_at")[:200]
    return render(
        request,
        "enrollment/publicities.html",
        {"rows": rows, "batches": batches, "states": PromisePublicity.STATE_CHOICES},
    )


@login_required
@require_POST
def publicity_generate(request):
    _association_only(request)
    batch = get_object_or_404(PxbmBatch, pk=request.POST.get("batch_id") or "")
    try:
        created = services.generate_publicity(
            actor=request.user, batch=batch, note=request.POST.get("note", ""), ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        numbers = "、".join(item.batch_no for item in created)
        messages.success(request, f"已生成 {len(created)} 份公示名单：{numbers}")
    return redirect("enrollment:publicity-list")


@login_required
def publicity_detail(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(
        PromisePublicity.objects.select_related("batch"), pk=pk
    )
    return render(
        request,
        "enrollment/publicity_detail.html",
        {
            "publicity": publicity,
            "persons": publicity.persons.order_by("category", "xm"),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_PUBLICITY, object_id=publicity.id
            ).order_by("-created_at")[:30],
        },
    )


@login_required
@require_POST
def publicity_start(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(PromisePublicity, pk=pk)
    try:
        services.start_publicity(publicity, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "已进入公示期（系统不卡天数，公示确认由工作人员人工点击）")
    return redirect("enrollment:publicity-detail", pk=publicity.id)


@login_required
@require_POST
def publicity_confirm(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(PromisePublicity, pk=pk)
    try:
        services.confirm_publicity(
            publicity,
            actor=request.user,
            basis=request.POST.get("basis", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "公示已确认，报名单公示状态同步为「已公示」")
    return redirect("enrollment:publicity-detail", pk=publicity.id)


@login_required
def publicity_export(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(PromisePublicity, pk=pk)
    content = services.build_publicity_workbook(publicity)
    services.mark_publicity_exported(publicity, actor=request.user, ip=_ip(request))
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="publicity-{publicity.batch_no}.xlsx"'
    return response


# ---------------------------------------------------------------------------
# 证书台账与发证（M5）
# ---------------------------------------------------------------------------
@login_required
def cert_list(request):
    """证书台账：机构只看本单位持证人员，地市/协会/省协会看全量。

    发证类动作（预发证、一键发证、换证、重出证）仍只对协会侧写角色开放，
    模板用 `can_operate` 控制区块显示，视图侧由各自动作再校验一次。
    """
    params = {
        "q": (request.GET.get("q") or "").strip(),
        "area_code_eq_": (request.GET.get("area_code_eq_") or "").strip(),
        "dwm_like_": (request.GET.get("dwm_like_") or "").strip(),
        "xm_like_": (request.GET.get("xm_like_") or "").strip(),
        "sfzhm_eq_": (request.GET.get("sfzhm_eq_") or "").strip(),
        "xh_ge_": (request.GET.get("xh_ge_") or "").strip(),
        "xh_le_": (request.GET.get("xh_le_") or "").strip(),
    }
    keyword = params["q"]
    scope = services.certificates_for(request.user)
    queryset = scope.order_by("-created_at")
    if keyword:
        queryset = queryset.filter(
            Q(xm__icontains=keyword)
            | Q(sfzhm__icontains=keyword)
            | Q(hgz_no__icontains=keyword)
        )
    if params["area_code_eq_"]:
        queryset = queryset.filter(
            Q(practice_area_code=params["area_code_eq_"])
            | Q(practice_area_code="", area_code=params["area_code_eq_"])
        )
    if params["dwm_like_"]:
        queryset = queryset.filter(
            Q(practice_unit_name__icontains=params["dwm_like_"]) | Q(dwm__icontains=params["dwm_like_"])
        )
    if params["xm_like_"]:
        queryset = queryset.filter(xm__icontains=params["xm_like_"])
    if params["sfzhm_eq_"]:
        queryset = queryset.filter(sfzhm=params["sfzhm_eq_"])
    if params["xh_ge_"]:
        queryset = queryset.filter(hgz_no__gte=params["xh_ge_"])
    if params["xh_le_"]:
        queryset = queryset.filter(hgz_no__lte=params["xh_le_"])
    can_operate = services.can_operate(request.user)
    publicities = (
        PromisePublicity.objects.filter(state=PromisePublicity.STATE_PUBLISHED).order_by(
            "-confirmed_at"
        )[:50]
        if can_operate
        else PromisePublicity.objects.none()
    )
    page = _paginate(request, queryset.prefetch_related("subjects"))
    for row in page["rows"]:
        row.xb_display = _gender_of(row.sfzhm)
    return render(
        request,
        "enrollment/certs.html",
        {
            "rows": page["rows"],
            "pg": page["pg"],
            "query": params,
            "keyword": keyword,
            "areas": _area_options(),
            "publicities": publicities,
            "total": scope.count(),
            "pending_count": scope.filter(
                subjects__state=CertificateSubject.STATE_PRE_ISSUED
            )
            .values("pk")
            .distinct()
            .count(),
            "can_operate": can_operate,
            "role": services.role_for(request.user),
            "edu_majors": Subject.training_choices(),
        },
    )


def _gender_of(sfzhm: str) -> str:
    try:
        _birth, gender = services.parse_id_card(sfzhm or "")
    except ValidationError:
        return ""
    return gender


@login_required
def cert_detail(request, hgz_no: str):
    """证书详情：数据范围同台账，机构按本单位收敛，越权直接 404。"""
    cert = get_object_or_404(services.certificates_for(request.user), hgz_no=hgz_no)
    legacy_rows = [
        services.conversion_chain(row)
        for row in cert.subjects.filter(kind=CertificateSubject.KIND_PREV)
        .prefetch_related("derived_subjects")
        .order_by("legacy_major", "kmm")
    ]
    return render(
        request,
        "enrollment/cert_detail.html",
        {
            "cert": cert,
            "subjects": cert.subjects.filter(
                kind__in=(CertificateSubject.KIND_CERT, CertificateSubject.KIND_RENEW)
            ).order_by("kind", "kmm", "category"),
            "legacy_rows": legacy_rows,
            "changes": cert.changes.order_by("-change_date", "-created_at"),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_CERTIFICATE, object_id=cert.id
            ).order_by("-created_at")[:30],
            "pending": cert.subjects.filter(
                state=CertificateSubject.STATE_PRE_ISSUED, kind=CertificateSubject.KIND_CERT
            ).count(),
            "can_revoke": services.is_province(request.user),
            "can_operate": services.can_operate(request.user),
        },
    )


@login_required
@require_POST
def cert_pre_issue(request):
    _association_only(request)
    publicity = get_object_or_404(
        PromisePublicity, pk=request.POST.get("publicity_id") or ""
    )
    try:
        results = services.pre_issue_publicity(
            publicity, actor=request.user, ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        created = sum(1 for item in results if item["created"])
        skipped = sum(1 for item in results if item["skipped"])
        allocated = [item["allocated"] for item in results if item["allocated"]]
        messages.success(
            request,
            f"预发证完成：新增科目 {created} 条、跳过 {skipped} 条；首次取号 {len(allocated)} 人"
            + (f"（{'、'.join(allocated)}）" if allocated else ""),
        )
    return redirect("enrollment:cert-list")


@login_required
@require_POST
def cert_issue(request):
    _association_only(request)
    publicity = None
    publicity_id = request.POST.get("publicity_id") or ""
    if publicity_id:
        publicity = get_object_or_404(PromisePublicity, pk=publicity_id)
    certificate = None
    hgz_no = (request.POST.get("hgz_no") or "").strip()
    if hgz_no:
        certificate = get_object_or_404(Certificate, hgz_no=hgz_no)
    try:
        count = services.issue_certificates(
            actor=request.user,
            publicity=publicity,
            certificate=certificate,
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, f"一键发证完成：{count} 条科目置为「已发证」")
    if hgz_no:
        return redirect("enrollment:cert-detail", hgz_no=hgz_no)
    return redirect("enrollment:cert-list")


@login_required
@require_POST
def cert_renew(request):
    _association_only(request)
    edu_major = (request.POST.get("edu_major") or "").strip()
    if edu_major and not Subject.objects.filter(
        generation=Subject.GEN_TRAINING, name=edu_major, deprecated=False
    ).exists():
        messages.error(request, "继续教育专业请从下拉里选择，已取消的科目不能换证")
        return redirect("enrollment:cert-list")
    try:
        cert = services.renew_by_education(
            request.POST.get("id_no", ""),
            actor=request.user,
            edu_major=edu_major,
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:cert-list")
    messages.success(
        request,
        f"换证完成：{cert.xm} 沿用编号 {cert.hgz_no}，累计换证 {cert.renew_count} 次",
    )
    return redirect("enrollment:cert-detail", hgz_no=cert.hgz_no)


@login_required
@require_POST
def cert_regenerate(request):
    """按身份证重出证书 PDF：把对外手工接口内部化，页面直接可用。

    与 `GET /api/v1/association/gen_single_certificate` 走同一段服务
    （`services.gen_single_certificate`），区别是这里记操作人、失败用页面提示；
    对外 GET 的契约与返回格式不变。
    """
    _association_only(request)
    id_no = (request.POST.get("id_no") or "").strip()
    try:
        result = services.gen_single_certificate(
            id_no, actor=request.user, ip=_ip(request)
        )
    except (ValidationError, cert_pdf.CertificateError) as exc:
        message = (
            "；".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        )
        messages.error(request, message)
        return redirect("enrollment:cert-list")

    data = result["data"]
    cert = result.get("certificate")
    if data is None:
        messages.warning(request, f"身份证 {id_no} 没有证书记录，无需重出")
    elif data == "撤证成功":
        messages.warning(
            request,
            f"{cert.xm if cert else id_no}：已无有效科目，证书 PDF 已删除（撤证成功）",
        )
    else:
        messages.success(
            request,
            f"已重出证书 PDF：{cert.xm}｜{result.get('hgz_no', '')}，"
            f"本次新发证 {result.get('issued', 0)} 条；下载地址 600 秒内有效：{data}",
        )
    return redirect("enrollment:cert-list")


@login_required
def cert_changes(request):
    """变更记录台账：按身份证查询、按变更日期升序。

    可见范围与证书台账同一套口径（`services.certificates_for`）：
    机构只看本单位持证人员、地市协会只看本市人员、省协会全量。
    """
    sfzhm = (request.GET.get("sfzhm") or "").strip().upper()
    role = services.role_for(request.user)
    rows = services.cert_change_rows(
        sfzhm,
        # 省协会不传范围，避免把全量证书塞进 IN 子查询
        certificates=(
            services.certificates_for(request.user) if role in ("unit", "city") else None
        ),
    )
    return render(
        request,
        "enrollment/cert_changes.html",
        {
            "rows": rows,
            "sfzhm": sfzhm,
            "total": rows.count(),
            "type_choices": CertificateChange.TYPE_CHOICES,
            "can_add": services.is_province(request.user),
        },
    )


def _change_back(sfzhm: str, anchor: str = ""):
    url = f"{reverse('enrollment:cert-changes')}?sfzhm={sfzhm or ''}"
    return redirect(f"{url}#{anchor}" if anchor else url)


def _change_payload(post) -> dict:
    """表单 → `record_cert_change` 关键字（只取存在的字段）。"""
    return {
        "change_type": (post.get("change_type") or "").strip(),
        "change_date": (post.get("change_date") or "").strip() or None,
        "xm": (post.get("xm") or "").strip(),
        "cert_no": (post.get("cert_no") or "").strip(),
        "subjects": (post.get("subjects") or "").strip(),
        "edu_major": (post.get("edu_major") or "").strip(),
        "credit": (post.get("credit") or "").strip(),
        "old_unit": (post.get("old_unit") or "").strip(),
        "new_unit": (post.get("new_unit") or "").strip(),
        "old_place": (post.get("old_place") or "").strip(),
        "new_place": (post.get("new_place") or "").strip(),
        "content": (post.get("content") or "").strip(),
    }


@login_required
@require_POST
def cert_change_create(request):
    """省协会手工新增变更记录。"""
    if not services.is_province(request.user):
        raise PermissionDenied("只有省协会可以手工新增变更记录")
    sfzhm = (request.POST.get("sfzhm") or "").strip().upper()
    payload = _change_payload(request.POST)
    try:
        change = services.record_cert_change(
            sfzhm, actor=request.user, ip=_ip(request), **payload
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
        return _change_back(sfzhm, "add")
    messages.success(
        request,
        f"已新增变更记录：{change.get_change_type_display()}（{change.date_text}）",
    )
    return _change_back(sfzhm, "rows")


@login_required
@require_POST
def cert_change_import(request):
    """省协会 Excel 导入变更记录（逐行校验，失败行回显）。"""
    if not services.is_province(request.user):
        raise PermissionDenied("只有省协会可以导入变更记录")
    upload = request.FILES.get("file")
    try:
        result = services.import_cert_changes(
            upload.read() if upload else b"", actor=request.user, ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
        return _change_back((request.POST.get("sfzhm") or "").strip().upper(), "import")
    if result["failed"]:
        messages.error(
            request,
            f"导入完成：成功 {result['ok']} 条、失败 {result['failed']} 条；"
            + "；".join(result["errors"][:5]),
        )
    else:
        messages.success(request, f"导入完成：成功 {result['ok']} 条")
    return _change_back((request.POST.get("sfzhm") or "").strip().upper(), "rows")


def _cert_company(cert: Certificate) -> str:
    """从业单位：人员表最新一条优先；没有单位按现网口径显示「待入职」。"""
    latest = PxbmRegistration.objects.filter(sfzhm=cert.sfzhm).order_by("-addt").first()
    return (latest.dwm if latest else cert.dwm) or "待入职"


def cert_verify(request, hgz_no: str):
    """证书扫码页（公开，不需登录）。

    与现网一致：查不到合格证编号**不是 404**，而是渲染「继续教育未完成，
    合格证已被冻结」；变更记录只把 4 种类型拆成结构化区块，其余类型只进「预览」。
    """
    cert = Certificate.objects.filter(hgz_no=hgz_no).first()
    if cert is None:
        return render(request, "enrollment/cert_frozen.html", {"hgz_no": hgz_no})

    changes = list(cert.changes.order_by("change_date", "created_at"))
    institution_records: list[dict] = []
    place_records: list[dict] = []
    next_education_records: list[dict] = []
    for change in changes:
        section = CertificateChange.SECTION_MAP.get(change.change_type)
        if section is None:
            continue
        target, type_text = section
        if target == CertificateChange.SECTION_INSTITUTION:
            institution_records.append(
                {
                    "date": change.date_text,
                    "type": type_text,
                    "original": change.old_unit,
                    "current": change.new_unit,
                }
            )
        elif target == CertificateChange.SECTION_PLACE:
            place_records.append(
                {
                    "date": change.date_text,
                    "type": type_text,
                    "original": change.old_place,
                    "current": change.new_place,
                }
            )
        else:
            next_education_records.append(
                {
                    "date": change.date_text,
                    "type": type_text,
                    "content": change.edu_major,
                    "credit": change.credit,
                }
            )

    return render(
        request,
        "enrollment/cert_verify.html",
        {
            "cert": cert,
            "subjects": cert.subjects.exclude(
                state=CertificateSubject.STATE_REVOKED
            ).order_by("km_code", "category"),
            "changes": changes,
            "masked_id": cert_pdf.mask_id_no(cert.sfzhm),
            "company": _cert_company(cert),
            "institution_records": institution_records,
            "place_records": place_records,
            "next_education_records": next_education_records,
            # 现网 `type_records` 在视图里定义后从未赋值，恒为空数组（现状即契约）
            "type_records": [],
            "modify_records": [
                {
                    "date": change.date_text,
                    "type": change.get_change_type_display(),
                    "content": change.content,
                }
                for change in changes
            ],
        },
    )


@csrf_exempt
@require_GET
def gen_single_certificate(request):
    """对外接口（契约照老系统）：GET /api/v1/association/gen_single_certificate?id_no=...

    成功 `{"code":200,"message":null,"data":<600 秒预签名 PDF 地址 | "撤证成功" | null>}`，
    失败 `{"code":400,"message":<五句硬契约之一>,"data":null}`，HTTP 状态恒为 200。
    """
    try:
        result = services.gen_single_certificate(
            request.GET.get("id_no", ""), ip=_ip(request)
        )
    except (ValidationError, cert_pdf.CertificateError) as exc:
        message = (
            "；".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        )
        return JsonResponse({"code": 400, "message": message, "data": None}, status=200)

    data = result["data"]
    if isinstance(data, str) and data.startswith("/"):
        # 本地演练后端返回站内相对地址，补成绝对地址
        data = request.build_absolute_uri(data)
    return JsonResponse({"code": 200, "message": None, "data": data}, status=200)


@login_required
@require_POST
def cert_revoke(request, hgz_no: str):
    """按专业类别撤证：限省协会角色，同步删 PDF、写变更记录与审计。"""
    if not services.is_province(request.user):
        raise PermissionDenied("只有省协会角色可以撤证")
    cert = get_object_or_404(Certificate, hgz_no=hgz_no)
    categories = request.POST.getlist("category") or [request.POST.get("category", "")]
    try:
        subjects = services.revoke_subjects(
            cert,
            categories=categories,
            actor=request.user,
            reason=request.POST.get("reason", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        names = "、".join(f"{subject.kmm}{subject.category}" for subject in subjects)
        messages.success(request, f"已撤证并删除证书 PDF：{names}")
    return redirect("enrollment:cert-detail", hgz_no=cert.hgz_no)


# ---------------------------------------------------------------------------
# 实操考核与结果公示（M6）
# ---------------------------------------------------------------------------
def _op_application(request, application_id: str) -> Application:
    """取报名单录入实操成绩：机构只能给自己单位的人录，省协会可代录，地市传不到这里。"""
    application = get_object_or_404(
        Application.objects.select_related("pxbm", "batch"), pk=application_id or ""
    )
    role = services.role_for(request.user)
    if role == "unit":
        unit = services.require_unit(request.user)
        if (application.pxbm.dwid or "") != unit.dwid:
            raise Http404("报名不存在")
    return application


def _parse_date(raw: str):
    from django.utils.dateparse import parse_date

    return parse_date((raw or "").strip()) if (raw or "").strip() else None


@login_required
def op_scores(request):
    """实操成绩录入台。

    三档口径与实操待补考、实操确认保持一致：
    机构只看本单位、可录入；省协会看全省、可代录；地市协会只看本市、只读。
    """
    role = services.role_for(request.user)
    unit = services.require_unit(request.user) if role == "unit" else None
    can_edit = role in ("unit", "province")
    area_code = services.city_area(request.user)[0] if role == "city" else ""
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])

    if request.method == "POST":
        if not can_edit:
            raise PermissionDenied("地市协会账号本期只能查看，不能录入实操成绩")
        application = _op_application(request, request.POST.get("application_id"))
        try:
            services.record_op_score(
                actor=request.user,
                application=application,
                category=request.POST.get("category", ""),
                attempt=request.POST.get("attempt", ""),
                result=request.POST.get("result", ""),
                exam_date=_parse_date(request.POST.get("exam_date", "")),
                score=request.POST.get("score", ""),
                exam_place=request.POST.get("exam_place", ""),
                note=request.POST.get("note", ""),
                ip=_ip(request),
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        else:
            messages.success(request, f"{application.pxbm.xm} 的实操成绩已保存（待协会确认）")
        return redirect("enrollment:op-scores")

    batch_id = (request.GET.get("batch_id") or (batches[0].id if batches else "")).strip()
    applications = Application.objects.filter(state=Application.STATE_APPROVED)
    scores = OpScore.objects.all()
    if role == "unit":
        applications = applications.filter(pxbm__dwid=unit.dwid)
        scores = scores.filter(dwid=unit.dwid)
    elif role == "city":
        applications = applications.filter(services.practice_area_q("pxbm__", area_code))
        # 地市按本人所属地区收敛（成绩行记的是主体地区，跨地区人员靠报名侧兜住）
        scores = scores.filter(
            sfzhm__in=Application.objects.filter(
                services.practice_area_q("pxbm__", area_code)
            ).values_list("pxbm__sfzhm", flat=True)
        )
    applications = applications.select_related("pxbm", "batch").order_by(
        "pxbm__km_code", "pxbm__xm"
    )
    if batch_id:
        applications = applications.filter(batch_id=batch_id)
    apps = list(applications[:300])

    score_map: dict[tuple[str, str, str, str], OpScore] = {}
    for score in scores.order_by("recorded_at"):
        score_map[(score.sfzhm.upper(), score.km_code, score.category, score.attempt)] = score

    rows = []
    for application in apps:
        pxbm = application.pxbm
        category = services.default_op_category(application)
        key = (pxbm.sfzhm.upper(), pxbm.km_code or "", category, "")
        rows.append(
            {
                "app": application,
                "category": category,
                "first": score_map.get((pxbm.sfzhm.upper(), pxbm.km_code or "", category, OpScore.ATTEMPT_FIRST)),
                "retake": score_map.get((pxbm.sfzhm.upper(), pxbm.km_code or "", category, OpScore.ATTEMPT_RETAKE)),
                "other": [
                    value
                    for k, value in score_map.items()
                    if k[0] == key[0] and k[1] == key[1] and k[2] != category
                ],
            }
        )

    return render(
        request,
        "enrollment/op_scores.html",
        {
            "unit": unit,
            "can_edit": can_edit,
            "batches": batches,
            "batch_id": batch_id,
            "rows": rows,
            "recent": scores.select_related("application").order_by("-recorded_at")[:50],
            "categories": [(value, f"{value} 类") for value in sorted(services.OP_CATEGORIES)],
            "attempts": OpScore.ATTEMPT_CHOICES,
            "results": OpScore.RESULT_CHOICES,
            "association": role in ("province", "city"),
        },
    )


@login_required
def op_retakes(request):
    """实操待补考清单：机构只看本单位、省协会看全部、地市协会只看本市（只读）。"""
    role = services.role_for(request.user)
    dwid = services.require_unit(request.user).dwid if role == "unit" else ""
    area_code = services.city_area(request.user)[0] if role == "city" else ""
    rows = services.op_retake_rows(dwid=dwid, area_code=area_code)
    return render(
        request,
        "enrollment/op_retakes.html",
        {"rows": rows, "association": role in ("province", "city"), "role": role},
    )


@login_required
def op_review(request):
    """协会侧：实操成绩确认台（按批次/科目/类别批量确认）。"""
    _association_only(request)
    batches = list(PxbmBatch.objects.order_by("-yyyy", "-djc")[:20])
    batch_id = (
        request.POST.get("batch_id") if request.method == "POST" else request.GET.get("batch_id")
    ) or (batches[0].id if batches else "")
    batch_id = batch_id.strip()

    if request.method == "POST":
        batch = get_object_or_404(PxbmBatch, pk=batch_id)
        try:
            scores = services.confirm_op_scores(
                actor=request.user,
                batch=batch,
                km_code=(request.POST.get("km_code") or "").strip(),
                category=(request.POST.get("category") or "").strip(),
                ip=_ip(request),
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        else:
            messages.success(request, f"已确认 {len(scores)} 条实操成绩，可生成结果公示")
        return redirect(f"{reverse('enrollment:op-review')}?batch_id={batch_id}")

    recorded = OpScore.objects.filter(state=OpScore.STATE_RECORDED)
    confirmed = OpScore.objects.filter(state=OpScore.STATE_CONFIRMED)
    if batch_id:
        recorded = recorded.filter(batch_id=batch_id)
        confirmed = confirmed.filter(batch_id=batch_id)
    return render(
        request,
        "enrollment/op_review.html",
        {
            "batches": batches,
            "batch_id": batch_id,
            "rows": recorded.order_by("km_code", "category", "xm")[:300],
            "confirmed_rows": confirmed.order_by("-confirmed_at", "km_code")[:50],
            "categories": [(value, f"{value} 类") for value in sorted(services.OP_CATEGORIES)],
            "association": True,
        },
    )


@login_required
def op_publicities(request):
    """协会侧：实操结果公示台账（生成 + 列表）。"""
    _association_only(request)
    if request.method == "POST":
        batch = get_object_or_404(PxbmBatch, pk=request.POST.get("batch_id") or "")
        try:
            created = services.generate_op_publicity(
                actor=request.user, batch=batch, note=request.POST.get("note", ""), ip=_ip(request)
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        else:
            numbers = "、".join(item.batch_no for item in created)
            messages.success(request, f"已生成 {len(created)} 份实操结果公示：{numbers}")
        return redirect("enrollment:op-publicities")

    return render(
        request,
        "enrollment/op_publicities.html",
        {
            "batches": PxbmBatch.objects.order_by("-yyyy", "-djc")[:20],
            "rows": OpPublicity.objects.select_related("batch").order_by("-generated_at")[:200],
            "states": OpPublicity.STATE_CHOICES,
            "pending_recall": OpRecallItem.objects.filter(
                state=OpRecallItem.STATE_PENDING
            ).count(),
            "association": True,
        },
    )


@login_required
def op_publicity_detail(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(OpPublicity.objects.select_related("batch"), pk=pk)
    return render(
        request,
        "enrollment/op_publicity_detail.html",
        {
            "publicity": publicity,
            "scores": publicity.scores.order_by("result", "xm"),
            "recall_items": publicity.recall_items.order_by("state", "xm"),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_OP_PUBLICITY, object_id=publicity.id
            ).order_by("-created_at")[:30],
            "association": True,
        },
    )


@login_required
@require_POST
def op_publicity_start(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(OpPublicity, pk=pk)
    try:
        services.start_op_publicity(publicity, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "已进入公示期（系统不卡天数，公示确认由工作人员人工点击）")
    return redirect("enrollment:op-publicity-detail", pk=publicity.id)


@login_required
@require_POST
def op_publicity_confirm(request, pk: str):
    _association_only(request)
    publicity = get_object_or_404(OpPublicity, pk=pk)
    try:
        services.confirm_op_publicity(
            publicity,
            actor=request.user,
            basis=request.POST.get("basis", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        pending = publicity.recall_items.filter(state=OpRecallItem.STATE_PENDING).count()
        messages.success(
            request,
            f"公示已确认：证书科目实操结论已写入，生成待撤证清单 {pending} 条，未通过科目进入「实操待补考」",
        )
    return redirect("enrollment:op-publicity-detail", pk=publicity.id)


@login_required
def op_recalls(request):
    """协会侧：待撤证清单（省协会执行撤证）。"""
    _association_only(request)
    state = (request.GET.get("state") or "").strip()
    queryset = OpRecallItem.objects.select_related("certificate", "publicity").order_by(
        "state", "km_code", "xm"
    )
    if state:
        queryset = queryset.filter(state=state)
    return render(
        request,
        "enrollment/op_recalls.html",
        {
            "rows": queryset[:300],
            "state": state,
            "states": OpRecallItem.STATE_CHOICES,
            "pending": OpRecallItem.objects.filter(state=OpRecallItem.STATE_PENDING).count(),
            "can_revoke": services.is_province(request.user),
            "association": True,
        },
    )


@login_required
@require_POST
def op_recall_execute(request, pk: str):
    """按清单执行撤证：限省协会角色，复用按类别撤证服务。"""
    if not services.is_province(request.user):
        raise PermissionDenied("只有省协会角色可以撤证")
    item = get_object_or_404(
        OpRecallItem.objects.select_related("certificate", "publicity"), pk=pk
    )
    try:
        services.execute_op_recall(
            item, actor=request.user, reason=request.POST.get("reason", ""), ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, f"已按清单撤证：{item.xm} {item.kmm}{item.category}")
    return redirect("enrollment:op-recalls")


# ---------------------------------------------------------------------------
# 继续教育批次与一键批量换证（M8）
# ---------------------------------------------------------------------------
@login_required
def edu_batches(request):
    """继续教育批次台账（协会）。"""
    _association_only(request)
    return render(
        request,
        "enrollment/edu_batches.html",
        {
            "rows": EduBatch.objects.annotate(enroll_count=Count("enrollments")).order_by(
                "-created_at"
            )[:100],
            "total": EduBatch.objects.count(),
            "association": True,
        },
    )


@login_required
@require_POST
def edu_batch_create(request):
    _association_only(request)
    try:
        batch = services.create_edu_batch(
            actor=request.user,
            title=request.POST.get("title", ""),
            yyyy=request.POST.get("yyyy", ""),
            major=request.POST.get("major", ""),
            note=request.POST.get("note", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:edu-batches")
    messages.success(request, f"已创建继续教育批次 {batch.batch_no}")
    return redirect("enrollment:edu-batch-detail", pk=batch.id)


@login_required
def edu_batch_detail(request, pk: str):
    _association_only(request)
    batch = get_object_or_404(EduBatch, pk=pk)
    keyword = (request.GET.get("q") or "").strip()
    enrollments = batch.enrollments.select_related("certificate", "subject").order_by("xm", "target_major")
    enrollment_rows = [
        {
            "enrollment": row,
            "converted": bool(row.target_major)
            and any(
                legacy_major.same_major(derived.kmm, row.target_major)
                for derived in row.subject.derived_subjects.all()
            ),
        }
        for row in enrollments
    ]
    latest_task = batch.tasks.order_by("-started_at").first()
    return render(
        request,
        "enrollment/edu_batch_detail.html",
        {
            "batch": batch,
            "keyword": keyword,
            "candidates": services.edu_candidates(batch, keyword),
            "enrollments": enrollments,
            "enrollment_rows": enrollment_rows,
            "results": EduEnrollment.RESULT_CHOICES,
            "tasks": batch.tasks.order_by("-started_at")[:10],
            "latest_task": latest_task,
            "done_count": enrollments.filter(result=EduEnrollment.RESULT_DONE).count(),
            "renewed_count": sum(1 for row in enrollment_rows if row["converted"]),
            "can_run": batch.state != EduBatch.STATE_DRAFT
            and any(
                not row["converted"]
                and row["enrollment"].result == EduEnrollment.RESULT_DONE
                for row in enrollment_rows
            ),
            "association": True,
        },
    )


@login_required
@require_POST
def edu_batch_state(request, pk: str):
    _association_only(request)
    batch = get_object_or_404(EduBatch, pk=pk)
    try:
        services.set_edu_batch_state(
            batch, request.POST.get("state", ""), actor=request.user, ip=_ip(request)
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, f"批次状态已改为「{batch.get_state_display()}」")
    return redirect("enrollment:edu-batch-detail", pk=batch.id)


@login_required
@require_POST
def edu_enroll(request, pk: str):
    _association_only(request)
    batch = get_object_or_404(EduBatch, pk=pk)
    try:
        picks = []
        for value in request.POST.getlist("pick"):
            subject_id, _, target = value.partition("|")
            picks.append((subject_id, target))
        result = services.enroll_edu(
            batch,
            picks,
            actor=request.user,
            major=request.POST.get("major", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(
            request,
            f"报名完成：新增 {len(result['created'])} 个科目、跳过 {result['skipped']} 个科目",
        )
    return redirect("enrollment:edu-batch-detail", pk=batch.id)


@login_required
@require_POST
def edu_result(request, pk: str):
    _association_only(request)
    batch = get_object_or_404(EduBatch, pk=pk)
    enrollment = get_object_or_404(EduEnrollment, pk=request.POST.get("enrollment_id") or "")
    try:
        services.record_edu_result(
            enrollment,
            actor=request.user,
            result=request.POST.get("result", ""),
            credit=request.POST.get("credit", ""),
            trained_at=request.POST.get("trained_at") or None,
            note=request.POST.get("note", ""),
            ip=_ip(request),
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(
            request, f"{enrollment.xm} 培训结果已登记为「{enrollment.get_result_display()}」"
        )
    return redirect("enrollment:edu-batch-detail", pk=batch.id)


@login_required
@require_POST
def edu_run(request, pk: str):
    _association_only(request)
    batch = get_object_or_404(EduBatch, pk=pk)
    try:
        task = services.run_edu_renewal(batch, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:edu-batch-detail", pk=batch.id)
    messages.success(
        request,
        f"批量换证完成：成功 {task.success} 个科目、失败 {task.failed} 个科目（明细见任务页）",
    )
    return redirect("enrollment:edu-task", pk=task.id)


@login_required
def edu_task(request, pk: str):
    _association_only(request)
    task = get_object_or_404(EduTask.objects.select_related("batch"), pk=pk)
    return render(
        request,
        "enrollment/edu_task.html",
        {
            "task": task,
            "items": task.items.order_by("state", "xm"),
            "can_retry": task.state in (EduTask.STATE_PARTIAL, EduTask.STATE_FAILED),
            "association": True,
        },
    )


@login_required
@require_POST
def edu_task_retry(request, pk: str):
    _association_only(request)
    task = get_object_or_404(EduTask, pk=pk)
    try:
        services.retry_edu_task(task, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(
            request, f"重试完成：成功 {task.success} 个科目、失败 {task.failed} 个科目"
        )
    return redirect("enrollment:edu-task", pk=task.id)


@login_required
def cert_pdf_file(request, sfzhm: str):
    """本地演练后端的证书 PDF 下载口（OSS 后端下不会用到）。

    证书 PDF 含姓名、身份证、照片，等同个人证件，不能匿名可取：
    必须登录且限协会侧；地市协会只能下载本地区的证书。生产对外接口返回的是
    OSS 600 秒预签名地址，不经过这个站内下载口。
    """
    if not services.is_association(request.user):
        raise PermissionDenied("只有协会人员可以下载证书 PDF")
    if services.role_for(request.user) == "city":
        value = (sfzhm or "").strip().upper()
        if not services.certificates_for(request.user).filter(sfzhm=value).exists():
            raise Http404("证书 PDF 不存在")
    storage = cert_storage.get_storage()
    if not isinstance(storage, cert_storage.LocalCertificateStorage):
        raise Http404("证书 PDF 由对象存储直出")
    key = cert_storage.pdf_key(sfzhm)
    if not storage.exists(key):
        raise Http404("证书 PDF 不存在")
    return FileResponse(
        open(storage._path(key), "rb"),  # noqa: SLF001 - 同一模块的路径约定
        as_attachment=False,
        filename="certificate.pdf",
        content_type="application/pdf",
    )
