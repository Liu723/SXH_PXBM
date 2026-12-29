"""报名状态机与审核动作（M4 第一段）。

状态机（`enroll_application.state`）：
    draft ──提交──▶ submitted ──通过──▶ approved
                        │
                        └──退回──▶ returned ──再提交──▶ submitted

与老表 `pxbm.zt` 的映射（老枚举只有 3 个值，退回借用「已报名」并靠新表区分）：
    draft / returned → zt='0' 已报名
    submitted        → zt='1' 单位已回复（新系统里表示「机构已提交，等协会核定」）
    approved         → zt='2' 协会已核定通过

所有写动作都在事务里做，并统一写一条 `AuditLog`（谁、何时、依据什么、状态从哪到哪）。
"""

from __future__ import annotations

from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .models import (
    Application,
    AuditLog,
    Material,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    UnitAccount,
    new_id,
)

ASSOCIATION_GROUP = "协会审核"

STATE_TO_ZT = {
    Application.STATE_DRAFT: PxbmRegistration.ZT_REGISTERED,
    Application.STATE_RETURNED: PxbmRegistration.ZT_REGISTERED,
    Application.STATE_SUBMITTED: PxbmRegistration.ZT_UNIT_REPLIED,
    Application.STATE_APPROVED: PxbmRegistration.ZT_APPROVED,
}

# 只有草稿和已退回可以改内容、可以提交
EDITABLE_STATES = {Application.STATE_DRAFT, Application.STATE_RETURNED}

# 报名年龄上限：男 65、女 60「不能报名」→ 达到上限即拒绝
AGE_LIMIT = {"男": 65, "女": 60}


# ---------------------------------------------------------------------------
# 账号与权限
# ---------------------------------------------------------------------------
def is_association(user) -> bool:
    """协会侧账号：后台管理员，或在「协会审核」组里。"""
    if not getattr(user, "is_authenticated", False):
        return False
    return bool(user.is_staff or user.groups.filter(name=ASSOCIATION_GROUP).exists())


def unit_for(user) -> UnitAccount | None:
    """机构账号绑定的单位；没有绑定返回 None。"""
    if not getattr(user, "is_authenticated", False):
        return None
    return UnitAccount.objects.filter(user=user).first()


def require_unit(user) -> UnitAccount:
    unit = unit_for(user)
    if unit is None:
        raise PermissionDenied("当前账号没有绑定单位，不能填报报名信息")
    return unit


# ---------------------------------------------------------------------------
# 身份证解析
# ---------------------------------------------------------------------------
def parse_id_card(sfzhm: str) -> tuple[date, str]:
    """从 18 位身份证解析出生日期与性别，格式不对直接报错。"""
    value = (sfzhm or "").strip().upper()
    if len(value) != 18 or not value[:17].isdigit() or value[17] not in "0123456789X":
        raise ValidationError("身份证号必须是 18 位（末位可为 X）")
    try:
        birth = date(int(value[6:10]), int(value[10:12]), int(value[12:14]))
    except ValueError as exc:
        raise ValidationError("身份证号里的出生日期不合法") from exc
    gender = "男" if int(value[16]) % 2 == 1 else "女"
    return birth, gender


def age_at(birth: date, today: date | None = None) -> int:
    today = today or timezone.localdate()
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------
def _audit(
    *,
    application: Application | None,
    actor,
    action: str,
    object_type: str = AuditLog.OBJECT_APPLICATION,
    object_id: str = "",
    from_state: str = "",
    to_state: str = "",
    basis: str = "",
    detail: dict | None = None,
    ip: str = "",
) -> AuditLog:
    unit = unit_for(actor)
    return AuditLog.objects.create(
        application=application,
        actor=actor if getattr(actor, "pk", None) else None,
        actor_name=getattr(actor, "username", "") or "",
        actor_unit=unit.dwm if unit else "",
        action=action,
        object_type=object_type,
        object_id=object_id or (application.id if application else ""),
        from_state=from_state,
        to_state=to_state,
        basis=basis[:200],
        detail=detail or {},
        ip=ip or "",
    )


def _set_state(application: Application, state: str) -> None:
    application.state = state
    application.save(update_fields=["state", "updated_at"])
    PxbmRegistration.objects.filter(pk=application.pxbm_id).update(zt=STATE_TO_ZT[state])


# ---------------------------------------------------------------------------
# 填报
# ---------------------------------------------------------------------------
def _apply_form(pxbm: PxbmRegistration, data: dict) -> None:
    """把表单字段落到老表列上（只碰报名核心列，成绩类列不动）。"""
    birth, gender = parse_id_card(data["sfzhm"])
    age = age_at(birth)
    if gender != data["xb"]:
        raise ValidationError("身份证号与所选性别不一致")
    limit = AGE_LIMIT[gender]
    if age >= limit:
        raise ValidationError(f"{gender}性报名年龄上限为 {limit} 周岁（达到 {limit} 不能报名）")

    pxbm.xm = data["xm"].strip()
    pxbm.xb = gender
    pxbm.sfzhm = data["sfzhm"].strip().upper()
    pxbm.age2 = age
    pxbm.xl = (data.get("xl") or "").strip()
    pxbm.zc = (data.get("zc") or "").strip()
    pxbm.zy = (data.get("zy") or "").strip()
    pxbm.km_code = (data.get("km_code") or "").strip()
    pxbm.kmm = (data.get("kmm") or "").strip()
    pxbm.is_zs = data.get("is_zs") or "0"
    pxbm.bz = (data.get("bz") or "").strip()


def _check_duplicate(pxbm: PxbmRegistration, batch_id: str) -> None:
    exists = (
        PxbmRegistration.objects.filter(mid=batch_id, sfzhm=pxbm.sfzhm, km_code=pxbm.km_code)
        .exclude(pk=pxbm.pk)
        .exists()
    )
    if exists:
        raise ValidationError("该人员在本批次同一科目已报名，不能重复报名")


@transaction.atomic
def create_application(*, actor, batch, data: dict, ip: str = "") -> Application:
    unit = require_unit(actor)
    pxbm = PxbmRegistration(
        mid=batch.id,
        yyyy=batch.yyyy or "",
        djc=batch.djc or "",
        area_code=unit.area_code,
        area_name=unit.area_name,
        dwid=unit.dwid,
        dwm=unit.dwm,
        addt=timezone.now(),
        zt=PxbmRegistration.ZT_REGISTERED,
    )
    _apply_form(pxbm, data)
    _check_duplicate(pxbm, batch.id)
    pxbm.save()

    application = Application.objects.create(
        pxbm=pxbm,
        batch=batch,
        state=Application.STATE_DRAFT,
        created_by=actor,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_CREATE,
        to_state=Application.STATE_DRAFT,
        detail={"姓名": pxbm.xm, "身份证": pxbm.sfzhm, "科目": pxbm.kmm},
        ip=ip,
    )
    return application


@transaction.atomic
def update_application(application: Application, *, actor, data: dict, ip: str = "") -> Application:
    if application.state not in EDITABLE_STATES:
        raise ValidationError("只有草稿或已退回的报名可以修改")
    pxbm = application.pxbm
    _apply_form(pxbm, data)
    _check_duplicate(pxbm, pxbm.mid or "")
    pxbm.save()
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_EDIT,
        from_state=application.state,
        to_state=application.state,
        detail={"姓名": pxbm.xm, "科目": pxbm.kmm},
        ip=ip,
    )
    return application


# ---------------------------------------------------------------------------
# 材料与照片
# ---------------------------------------------------------------------------
@transaction.atomic
def save_photo(application: Application, *, actor, content: bytes, filename: str, ip: str = "") -> PxbmPhoto:
    """报名照片写老表 `pxbm_photo`（主键为人员 u_id，一人一张）。"""
    if application.state not in EDITABLE_STATES:
        raise ValidationError("报名已提交，不能更换照片")
    pxbm = application.pxbm
    if not pxbm.u_id:
        pxbm.u_id = new_id()
        pxbm.save(update_fields=["u_id"])
    photo, _ = PxbmPhoto.objects.update_or_create(
        id=pxbm.u_id,
        defaults={
            "xm": pxbm.xm or "",
            "sfzhm": pxbm.sfzhm or "",
            "area_code": pxbm.area_code or "",
            "area_name": pxbm.area_name or "",
            "dwid": pxbm.dwid or "",
            "dwm": pxbm.dwm or "",
            "photo": content,
            "zt": PxbmPhoto.ZT_PENDING,
            "addt": timezone.now(),
            "ty": PxbmPhoto.TY_PXBM,
            "edit_t": timezone.now(),
        },
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_PHOTO_UPLOAD,
        object_type=AuditLog.OBJECT_PHOTO,
        object_id=photo.id,
        detail={"文件名": filename, "字节": len(content)},
        ip=ip,
    )
    return photo


@transaction.atomic
def add_material(application: Application, *, actor, kind: str, upload, note: str = "", ip: str = "") -> Material:
    """材料落文件系统（MEDIA_ROOT/enroll_materials/<sha 前两位>/<sha>）。"""
    import hashlib
    from pathlib import Path

    from django.conf import settings

    if application.state not in EDITABLE_STATES:
        raise ValidationError("报名已提交，不能再补材料")
    content = upload.read()
    if not content:
        raise ValidationError("材料内容为空")
    digest = hashlib.sha256(content).hexdigest()
    rel = Path("enroll_materials") / digest[:2] / digest
    target = Path(settings.MEDIA_ROOT) / rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    material = Material.objects.create(
        application=application,
        kind=kind,
        file_name=(upload.name or "material")[:255],
        mime=getattr(upload, "content_type", "") or "",
        byte_size=len(content),
        sha256=digest,
        storage=Material.STORAGE_FS,
        object_key=str(rel).replace("\\", "/"),
        note=note[:200],
        uploaded_by=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_MATERIAL_UPLOAD,
        object_type=AuditLog.OBJECT_MATERIAL,
        object_id=material.id,
        detail={"类型": material.get_kind_display(), "文件名": material.file_name, "字节": material.byte_size},
        ip=ip,
    )
    return material


# ---------------------------------------------------------------------------
# 提交与审核
# ---------------------------------------------------------------------------
@transaction.atomic
def submit_application(application: Application, *, actor, ip: str = "") -> Application:
    if application.state not in EDITABLE_STATES:
        raise ValidationError("当前状态不能提交（只有草稿或已退回可以提交）")
    pxbm = application.pxbm
    photo = PxbmPhoto.objects.filter(pk=pxbm.u_id or "").first() if pxbm.u_id else None
    if photo is None or not photo.photo:
        raise ValidationError("请先上传报名照片再提交")
    if photo.zt == PxbmPhoto.ZT_REJECTED:
        raise ValidationError("照片审核不通过，请更换照片后再提交")

    from_state = application.state
    application.submitted_at = timezone.now()
    application.save(update_fields=["submitted_at", "updated_at"])
    _set_state(application, Application.STATE_SUBMITTED)
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_SUBMIT,
        from_state=from_state,
        to_state=Application.STATE_SUBMITTED,
        ip=ip,
    )
    return application


@transaction.atomic
def approve_application(application: Application, *, actor, basis: str = "", ip: str = "") -> Application:
    if application.state != Application.STATE_SUBMITTED:
        raise ValidationError("只有「已提交待审核」的报名可以核定通过")
    pending = application.materials.filter(state=Material.STATE_PENDING).count()
    if pending:
        raise ValidationError(f"还有 {pending} 份材料未审核，先审完材料再核定")
    photo = PxbmPhoto.objects.filter(pk=application.pxbm.u_id or "").first() if application.pxbm.u_id else None
    if photo is not None and photo.zt != PxbmPhoto.ZT_PASSED:
        raise ValidationError("照片尚未审核通过，先审照片再核定")

    application.reviewed_at = timezone.now()
    application.save(update_fields=["reviewed_at", "updated_at"])
    _set_state(application, Application.STATE_APPROVED)
    ReviewRecord.objects.create(
        application=application,
        target_type=ReviewRecord.TARGET_APPLICATION,
        decision=ReviewRecord.DECISION_APPROVE,
        basis=basis[:200],
        reviewer=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_APPROVE,
        from_state=Application.STATE_SUBMITTED,
        to_state=Application.STATE_APPROVED,
        basis=basis,
        ip=ip,
    )
    return application


@transaction.atomic
def return_application(application: Application, *, actor, reason: str, basis: str = "", ip: str = "") -> Application:
    if application.state != Application.STATE_SUBMITTED:
        raise ValidationError("只有「已提交待审核」的报名可以退回")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("退回必须填写理由，机构要按理由整改")

    application.reviewed_at = timezone.now()
    application.return_count += 1
    application.save(update_fields=["reviewed_at", "return_count", "updated_at"])
    _set_state(application, Application.STATE_RETURNED)
    ReviewRecord.objects.create(
        application=application,
        target_type=ReviewRecord.TARGET_APPLICATION,
        decision=ReviewRecord.DECISION_RETURN,
        reason=reason,
        basis=basis[:200],
        reviewer=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_RETURN,
        from_state=Application.STATE_SUBMITTED,
        to_state=Application.STATE_RETURNED,
        basis=basis,
        detail={"理由": reason},
        ip=ip,
    )
    return application


@transaction.atomic
def review_material(material: Material, *, actor, passed: bool, reason: str = "", ip: str = "") -> Material:
    if material.state != Material.STATE_PENDING:
        raise ValidationError("该材料已审核过")
    application = material.application
    if application.state != Application.STATE_SUBMITTED:
        raise ValidationError("报名不在待审核状态，不能审材料")
    reason = (reason or "").strip()
    if not passed and not reason:
        raise ValidationError("材料不通过必须填写理由")

    material.state = Material.STATE_PASSED if passed else Material.STATE_REJECTED
    material.save(update_fields=["state"])
    ReviewRecord.objects.create(
        application=application,
        target_type=ReviewRecord.TARGET_MATERIAL,
        material=material,
        decision=ReviewRecord.DECISION_APPROVE if passed else ReviewRecord.DECISION_RETURN,
        reason=reason,
        basis=f"材料：{material.get_kind_display()}/{material.file_name}"[:200],
        reviewer=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_MATERIAL_PASS if passed else AuditLog.ACTION_MATERIAL_REJECT,
        object_type=AuditLog.OBJECT_MATERIAL,
        object_id=material.id,
        basis=f"材料：{material.get_kind_display()}/{material.file_name}",
        detail={"理由": reason} if reason else {},
        ip=ip,
    )
    return material


@transaction.atomic
def review_photo(application: Application, *, actor, passed: bool, reason: str = "", ip: str = "") -> PxbmPhoto:
    photo = PxbmPhoto.objects.filter(pk=application.pxbm.u_id or "").first() if application.pxbm.u_id else None
    if photo is None:
        raise ValidationError("该报名还没有照片")
    if photo.zt != PxbmPhoto.ZT_PENDING:
        raise ValidationError("照片已审核过")
    if application.state != Application.STATE_SUBMITTED:
        raise ValidationError("报名不在待审核状态，不能审照片")
    reason = (reason or "").strip()
    if not passed and not reason:
        raise ValidationError("照片不通过必须填写理由")

    photo.zt = PxbmPhoto.ZT_PASSED if passed else PxbmPhoto.ZT_REJECTED
    photo.edit_t = timezone.now()
    photo.save(update_fields=["zt", "edit_t"])
    ReviewRecord.objects.create(
        application=application,
        target_type=ReviewRecord.TARGET_PHOTO,
        decision=ReviewRecord.DECISION_APPROVE if passed else ReviewRecord.DECISION_RETURN,
        reason=reason,
        basis="材料：报名照片"[:200],
        reviewer=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_PHOTO_PASS if passed else AuditLog.ACTION_PHOTO_REJECT,
        object_type=AuditLog.OBJECT_PHOTO,
        object_id=photo.id,
        basis="材料：报名照片",
        detail={"理由": reason} if reason else {},
        ip=ip,
    )
    return photo
