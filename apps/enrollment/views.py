"""报名与审核页面。

机构侧：只能看/改本单位报名（`UnitAccount`），按 `pxbm.dwid` 隔离；
协会侧：后台管理员或「协会审核」组，能看全部待审并做通过/退回。
权限不满足一律 403/404，不在页面上提示「该报名存在但无权限」。
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import services
from .forms import ApplicationForm, ClassForm, ExamPlanForm, MaterialForm, PhotoForm
from .models import (
    Application,
    ExamPlan,
    KsglKscjPxz,
    Material,
    PxbmBatch,
    PxbmClass,
    PxbmPhoto,
)


def _ip(request) -> str:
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
    if not services.is_association(request.user):
        raise PermissionDenied("只有协会审核人员可以访问审核台")


def _readable_application(request, pk: str) -> Application:
    """文件下载通道：协会能看全部；机构按本单位隔离。"""
    if services.is_association(request.user):
        return get_object_or_404(Application.objects.select_related("pxbm"), pk=pk)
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


# ---------------------------------------------------------------------------
# 机构侧
# ---------------------------------------------------------------------------
@login_required
def my_applications(request):
    unit = services.require_unit(request.user)
    queryset = (
        Application.objects.filter(pxbm__dwid=unit.dwid)
        .select_related("pxbm", "batch")
        .order_by("-created_at")
    )
    return render(
        request,
        "enrollment/my_list.html",
        {
            "unit": unit,
            "rows": queryset,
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
        "kmm": pxbm.kmm,
        "is_zs": pxbm.is_zs or "0",
        "bz": pxbm.bz,
    }
    form = ApplicationForm(request.POST or None, initial=initial)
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
def application_submit(request, pk: str):
    application = _org_application(request, pk)
    try:
        services.submit_application(application, actor=request.user, ip=_ip(request))
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    else:
        messages.success(request, "已提交，等待协会审核")
    return redirect("enrollment:detail", pk=application.id)


@login_required
@require_POST
def photo_upload(request, pk: str):
    application = _org_application(request, pk)
    form = PhotoForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "请选择照片文件")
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
        messages.success(request, "照片已上传，等待协会审核照片")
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
        messages.error(request, "材料表单不完整（类型、文件必填）")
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


def _detail_context(application: Application, *, association: bool) -> dict:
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
    state = request.GET.get("state") or Application.STATE_SUBMITTED
    queryset = Application.objects.select_related("pxbm", "batch").order_by("-updated_at")
    if state != "all":
        queryset = queryset.filter(state=state)
    return render(
        request,
        "enrollment/review_list.html",
        {"rows": queryset[:200], "state": state, "states": Application.STATE_CHOICES},
    )


@login_required
def review_detail(request, pk: str):
    _association_only(request)
    application = get_object_or_404(
        Application.objects.select_related("pxbm", "batch"), pk=pk
    )
    return render(
        request,
        "enrollment/detail.html",
        _detail_context(application, association=True),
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

    rows = PxbmClass.objects.order_by("-yyyy", "-djc", "km_code", "djq")[:200]
    return render(
        request,
        "enrollment/classes.html",
        {
            "rows": rows,
            "batches": batches,
            "form": form,
            "selected_batch": request.POST.get("batch_id") or (batches[0].id if batches else ""),
        },
    )


@login_required
def class_detail(request, pk: str):
    _association_only(request)
    class_obj = get_object_or_404(PxbmClass, pk=pk)
    members = list(
        Application.objects.filter(pxbm__class_id=pk)
        .select_related("pxbm")
        .order_by("pxbm__xm")
    )
    candidate_qs = (
        Application.objects.filter(
            state=Application.STATE_APPROVED,
            pxbm__km_code=class_obj.km_code,
            pxbm__yyyy=class_obj.yyyy,
            pxbm__djc=class_obj.djc,
        )
        .exclude(pxbm__class_id=pk)
        .select_related("pxbm")
        .order_by("pxbm__xm")
    )
    candidates = [
        app
        for app in candidate_qs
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

    return render(
        request,
        "enrollment/exams.html",
        {
            "form": form,
            "classes": PxbmClass.objects.order_by("-yyyy", "-djc", "km_code", "djq")[:200],
            "rows": ExamPlan.objects.select_related("kscc", "class_obj").order_by("-created_at")[:200],
        },
    )


@login_required
def exam_detail(request, pk: str):
    _association_only(request)
    plan = get_object_or_404(ExamPlan.objects.select_related("kscc", "class_obj"), pk=pk)
    class_obj = plan.class_obj
    members = []
    if class_obj is not None:
        members = list(
            Application.objects.filter(pxbm__class_id=class_obj.id)
            .select_related("pxbm")
            .order_by("pxbm__xm")
        )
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
