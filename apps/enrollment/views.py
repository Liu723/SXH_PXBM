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
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import cert_pdf, cert_storage, services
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
    CertificateSubject,
    ExamPlan,
    KsglKscjPxz,
    Material,
    PromiseApplication,
    PromisePublicity,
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
    if services.is_association(request.user):
        return get_object_or_404(PromiseApplication.objects.select_related("batch"), pk=pk)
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
    _association_only(request)
    keyword = (request.GET.get("q") or "").strip()
    queryset = Certificate.objects.all().order_by("-created_at")
    if keyword:
        queryset = queryset.filter(
            Q(xm__icontains=keyword)
            | Q(sfzhm__icontains=keyword)
            | Q(hgz_no__icontains=keyword)
        )
    publicities = PromisePublicity.objects.filter(
        state=PromisePublicity.STATE_PUBLISHED
    ).order_by("-confirmed_at")[:50]
    return render(
        request,
        "enrollment/certs.html",
        {
            "rows": queryset.prefetch_related("subjects")[:200],
            "keyword": keyword,
            "publicities": publicities,
            "total": Certificate.objects.count(),
            "pending_count": CertificateSubject.objects.filter(
                state=CertificateSubject.STATE_PRE_ISSUED
            ).count(),
        },
    )


@login_required
def cert_detail(request, hgz_no: str):
    _association_only(request)
    cert = get_object_or_404(Certificate, hgz_no=hgz_no)
    return render(
        request,
        "enrollment/cert_detail.html",
        {
            "cert": cert,
            "subjects": cert.subjects.order_by("km_code", "category"),
            "changes": cert.changes.order_by("-change_date", "-created_at"),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_CERTIFICATE, object_id=cert.id
            ).order_by("-created_at")[:30],
            "pending": cert.subjects.filter(
                state=CertificateSubject.STATE_PRE_ISSUED
            ).count(),
            "can_revoke": services.is_province_association(request.user),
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
    try:
        cert = services.renew_by_education(
            request.POST.get("id_no", ""),
            actor=request.user,
            edu_major=request.POST.get("edu_major", ""),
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


def cert_verify(request, hgz_no: str):
    """证书扫码页（公开，不需登录）：专业类别记录 + 变更记录。"""
    cert = Certificate.objects.filter(hgz_no=hgz_no).first()
    if cert is None:
        raise Http404("证书不存在")
    return render(
        request,
        "enrollment/cert_verify.html",
        {
            "cert": cert,
            "subjects": cert.subjects.exclude(
                state=CertificateSubject.STATE_REVOKED
            ).order_by("km_code", "category"),
            "changes": cert.changes.order_by("change_date", "created_at"),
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
    if not services.is_province_association(request.user):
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


def cert_pdf_file(request, sfzhm: str):
    """本地演练后端的证书 PDF 下载口（OSS 后端下不会用到）。"""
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
