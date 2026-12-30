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

import re
from datetime import date, datetime

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    Application,
    AuditLog,
    Certificate,
    CertificateChange,
    CertificateNumberLedger,
    CertificateSubject,
    CityAccount,
    EduBatch,
    EduEnrollment,
    EduTask,
    EduTaskItem,
    ExamPlan,
    KsglKscjPxz,
    KsglKscc,
    Material,
    OpPublicity,
    OpRecallItem,
    OpScore,
    PromiseApplication,
    PromiseMaterial,
    PromisePerson,
    PromisePublicity,
    PxbmClass,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    Unit,
    UnitAccount,
    UnitAlias,
    new_id,
)
from . import cert_pdf, cert_storage, legacy_major

# 角色只有三档（2026-12-30 收敛）：省协会 / 地市协会 / 机构。
# 省协会 = 后台管理账号（is_staff / is_superuser），全站唯一写入口，不做内部分权；
# 地市协会 = 「地市协会」组 + 绑定地区，按 area_code 只读本市数据；
# 机构 = 其余登录账号，按绑定单位看本单位数据。
CITY_ASSOCIATION_GROUP = settings.CITY_ASSOCIATION_GROUP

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
def _in_groups(user, names) -> bool:
    return bool(user.groups.filter(name__in=set(names)).exists())


def role_for(user) -> str:
    """账号角色：province / city / unit / anonymous。

    三档口径（2026-12-30 收敛）：
    - province：后台管理账号（is_superuser / is_staff），全省数据 + 全部写动作；
    - city：「地市协会」组，按绑定地区只读本市数据；
    - unit：其余登录账号，按绑定单位看本单位数据。

    与老系统按 `MAN.land_ty` 分流登录框架（xh→协会、dq→地区、jcdw→机构）一致。
    """
    if not getattr(user, "is_authenticated", False):
        return "anonymous"
    if user.is_superuser or user.is_staff:
        return "province"
    if _in_groups(user, {CITY_ASSOCIATION_GROUP}):
        return "city"
    return "unit"


def is_association(user) -> bool:
    """协会侧读权限：省协会（后台账号）与地市协会。"""
    return role_for(user) in ("province", "city")


def is_city_association(user) -> bool:
    return role_for(user) == "city"


def is_province(user) -> bool:
    """省协会角色：后台管理账号，独占撤证、变更台账写入等动作。"""
    return role_for(user) == "province"


def can_operate(user) -> bool:
    """写权限：只归省协会（后台管理账号）；地市协会本期只读。"""
    return role_for(user) == "province"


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


def city_account_for(user):
    """地市协会账号绑定的地区；机构/省协会返回 None。"""
    if not getattr(user, "is_authenticated", False):
        return None
    return CityAccount.objects.filter(user=user).first()


def city_area(user) -> tuple[str, str]:
    """地市账号的 (地区代码, 地区名称)。

    没绑定地区直接 403：不允许在缺省情况下退化成全省可见。
    """
    account = city_account_for(user)
    if account is None or not account.area_code:
        raise PermissionDenied(
            "地市协会账号还没有绑定地区，无法进入业务页；请联系省协会在后台绑定后再使用"
        )
    return account.area_code, account.area_name


def practice_area_q(prefix: str, area_code: str) -> Q:
    """从业机构地区过滤（带历史兜底）。

    地市协会的可见范围按**从业机构地区**（人真实工作地区）收敛，不看主体机构地区。
    两套字段刚拆分、历史数据还没回填从业侧时，`practice_area_code` 为空的行
    按主体地区算，避免老数据整片掉出可见范围。
    """
    practice = f"{prefix}practice_area_code"
    subject = f"{prefix}area_code"
    return Q(**{practice: area_code}) | (
        (Q(**{f"{practice}__isnull": True}) | Q(**{practice: ""}))
        & Q(**{subject: area_code})
    )


def scoped_by_area(queryset, user, prefix: str = ""):
    """地市账号按本地区（从业机构地区）收敛；省协会与机构保持原查询。"""
    if role_for(user) == "city":
        area_code, _area_name = city_area(user)
        return queryset.filter(practice_area_q(prefix, area_code))
    return queryset


def unit_by_dwid(dwid: str):
    """按老库单位ID取主数据，兼容同名同地区重复行的旧标识（`UnitAlias`）。"""
    value = (dwid or "").strip()
    if not value:
        return None
    unit = Unit.objects.filter(dwid=value).first()
    if unit is not None:
        return unit
    alias = UnitAlias.objects.select_related("unit").filter(dwid=value).first()
    return alias.unit if alias else None


def certificates_for(user):
    """后台证书查询的数据范围（登录后按角色收敛）。

    - 机构：只看本单位持证人员（证书登记单位是本机构，或该人报名过本机构）；
    - 地市协会：只看本市人员（按**从业机构地区** `practice_area_code`，
      为空的历史数据按主体地区兜底；跨地区即空集）；
    - 省协会（后台账号）：全量；
    - 未登录：空集（页面本身还有 `login_required` 兜底）。
    """
    queryset = Certificate.objects.all()
    role = role_for(user)
    if role == "anonymous":
        return queryset.none()
    if role == "unit":
        unit = require_unit(user)
        sfzhm = PxbmRegistration.objects.filter(dwid=unit.dwid).values_list(
            "sfzhm", flat=True
        )
        queryset = queryset.filter(Q(dwid=unit.dwid) | Q(sfzhm__in=sfzhm))
    elif role == "city":
        area_code, _area_name = city_area(user)
        queryset = queryset.filter(practice_area_q("", area_code))
    return queryset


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
        # 历史口径：老系统只有单一单位，从业机构先取主体机构同值；
        # 从业侧等宜搭字段导入后由 backfill_certificate_area 覆盖。
        practice_unit_name=unit.dwm,
        practice_area_code=unit.area_code,
        practice_area_name=unit.area_name,
        unit=unit.unit,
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


@transaction.atomic
def delete_application(application: Application, *, actor, ip: str = "") -> None:
    """删除报名（老 `pxbmData2` 的「删除报名」）：核定通过后不允许删。

    报名单被删后主键不复存在，审计行留着也无法回指，故这里只删数据不写审计；
    谁删的由调用方用 messages 告知操作人。
    """
    if application.state == Application.STATE_APPROVED:
        raise ValidationError("协会已核定的报名不能删除")
    # Application.pxbm 是 OneToOne(CASCADE)，删 pxbm 会带走报名单与材料/审核记录
    application.pxbm.delete()


# ---------------------------------------------------------------------------
# 材料与照片
# ---------------------------------------------------------------------------
PHOTO_SIGNATURES = ((b"\xff\xd8", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"))


def check_photo_upload(content: bytes) -> str:
    """照片的字节级校验：非空、限大小、只收 JPG/PNG（不看扩展名，看文件头）。"""
    if not content:
        raise ValidationError("照片内容为空")
    if len(content) > settings.UPLOAD_PHOTO_MAX_BYTES:
        raise ValidationError(
            f"照片不能超过 {settings.UPLOAD_PHOTO_MAX_BYTES // (1024 * 1024)} MB"
        )
    for signature, mime in PHOTO_SIGNATURES:
        if content.startswith(signature):
            return mime
    raise ValidationError("照片只支持 JPG 或 PNG 格式")


def check_material_upload(content: bytes, filename: str) -> None:
    """材料/Excel 的字节级校验：非空、限大小、扩展名白名单（表单层已先校验一次）。"""
    import os

    if not content:
        raise ValidationError("材料内容为空")
    if len(content) > settings.UPLOAD_MATERIAL_MAX_BYTES:
        raise ValidationError(
            f"材料不能超过 {settings.UPLOAD_MATERIAL_MAX_BYTES // (1024 * 1024)} MB"
        )
    suffix = os.path.splitext(filename or "")[1].lstrip(".").lower()
    allowed = {item.lower().lstrip(".") for item in settings.UPLOAD_MATERIAL_EXTENSIONS}
    if suffix not in allowed:
        raise ValidationError(f"材料不支持 .{suffix or '（无扩展名）'} 格式")


@transaction.atomic
def save_photo(application: Application, *, actor, content: bytes, filename: str, ip: str = "") -> PxbmPhoto:
    """报名照片写老表 `pxbm_photo`（主键为人员 u_id，一人一张）。"""
    if application.state not in EDITABLE_STATES:
        raise ValidationError("报名已提交，不能更换照片")
    check_photo_upload(content)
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
    filename = getattr(upload, "name", "") or "material"
    check_material_upload(content, filename)
    digest = hashlib.sha256(content).hexdigest()
    rel = Path("enroll_materials") / digest[:2] / digest
    target = Path(settings.MEDIA_ROOT) / rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    material = Material.objects.create(
        application=application,
        kind=kind,
        file_name=filename[:255],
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


# ---------------------------------------------------------------------------
# 培训计划与编班（M4 第二段）
# ---------------------------------------------------------------------------
def _class_name(yyyy: str, djc: str, kmm: str, djq: str, t1, t2) -> str:
    span = ""
    if t1 and t2:
        span = f"（{t1:%Y年%m月%d日} ～ {t2:%Y年%m月%d日}）"
    return f"{yyyy}年第{djc}次{kmm}第{djq}期{span}"[:500]


def _next_djq(yyyy: str, djc: str, km_code: str) -> str:
    """期次按「同一批次同一科目」从 01 递增（老列注释口径）。"""
    used = [
        int(v)
        for v in PxbmClass.objects.filter(yyyy=yyyy, djc=djc, km_code=km_code).values_list("djq", flat=True)
        if v and str(v).isdigit()
    ]
    return f"{(max(used) + 1 if used else 1):02d}"


def _refresh_class_size(*class_ids: str) -> None:
    for cid in {c for c in class_ids if c}:
        count = PxbmRegistration.objects.filter(class_id=cid).count()
        PxbmClass.objects.filter(pk=cid).update(u_n=count, edit_t=timezone.now())


@transaction.atomic
def create_class(
    *, actor, batch, km_code: str, kmm: str, t1=None, t2=None, pxdd: str = "", djq: str = "", ip: str = ""
) -> PxbmClass:
    if not km_code or not kmm:
        raise ValidationError("科目代码与科目名称必填")
    if t1 and t2 and t1 > t2:
        raise ValidationError("培训开始时间不能晚于结束时间")
    djq = djq.strip() or _next_djq(batch.yyyy or "", batch.djc or "", km_code)
    class_obj = PxbmClass.objects.create(
        mid=batch.id,
        yyyy=batch.yyyy or "",
        djc=batch.djc or "",
        name=_class_name(batch.yyyy or "", batch.djc or "", kmm, djq, t1, t2),
        km_code=km_code,
        kmm=kmm,
        u_n=0,
        t1=t1,
        t2=t2,
        pxdd=pxdd,
        djq=djq,
        addt=timezone.now(),
        edit_t=timezone.now(),
        is_down="0",
        down_n=0,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CLASS_CREATE,
        object_type=AuditLog.OBJECT_CLASS,
        object_id=class_obj.id,
        basis=f"{class_obj.yyyy}-{class_obj.djc} {kmm} 第{djq}期",
        detail={"科目": kmm, "地点": pxdd},
        ip=ip,
    )
    return class_obj


@transaction.atomic
def delete_class(class_obj: PxbmClass, *, actor, ip: str = "") -> None:
    """删除培训班级（老 `createPxClass.jsp` 的「删除」）：已有人则拒绝。"""
    if Application.objects.filter(pxbm__class_id=class_obj.id).exists():
        raise ValidationError("班级已编入人员，不能删除")
    class_obj.delete()


@transaction.atomic
def assign_to_class(application: Application, *, class_obj: PxbmClass, actor, ip: str = "") -> Application:
    if application.state != Application.STATE_APPROVED:
        raise ValidationError("只有审核通过的报名可以编班")
    if application.stage in (Application.STAGE_TRAINED, Application.STAGE_EXAMINED):
        raise ValidationError("已登记培训或成绩，不能再调整班级")
    pxbm = application.pxbm
    if class_obj.km_code != pxbm.km_code:
        raise ValidationError("科目不一致，不能编入该班级")
    if (class_obj.yyyy or "") != (pxbm.yyyy or "") or (class_obj.djc or "") != (pxbm.djc or ""):
        raise ValidationError("批次不一致，不能编入该班级")

    previous = pxbm.class_id or ""
    pxbm.class_id = class_obj.id
    pxbm.save(update_fields=["class_id"])
    from_stage = application.stage
    application.stage = Application.STAGE_ASSIGNED
    application.save(update_fields=["stage", "updated_at"])
    _refresh_class_size(class_obj.id, previous)
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_CLASS_ASSIGN,
        object_type=AuditLog.OBJECT_CLASS,
        object_id=class_obj.id,
        from_state=from_stage,
        to_state=Application.STAGE_ASSIGNED,
        basis=class_obj.name,
        detail={"班级": class_obj.name, "科目": class_obj.kmm},
        ip=ip,
    )
    return application


@transaction.atomic
def mark_trained(application: Application, *, actor, attended: bool, ip: str = "") -> Application:
    if application.stage not in (Application.STAGE_ASSIGNED, Application.STAGE_TRAINED):
        raise ValidationError("先编班，再登记培训情况")
    pxbm = application.pxbm
    pxbm.is_real_px = "1" if attended else "2"
    pxbm.kq = "1" if attended else "2"
    pxbm.save(update_fields=["is_real_px", "kq"])
    from_stage = application.stage
    application.stage = Application.STAGE_TRAINED
    application.save(update_fields=["stage", "updated_at"])
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_TRAIN_MARK,
        object_type=AuditLog.OBJECT_CLASS,
        object_id=pxbm.class_id or "",
        from_state=from_stage,
        to_state=Application.STAGE_TRAINED,
        detail={"实际参加培训": attended, "考勤": "全勤" if attended else "缺勤"},
        ip=ip,
    )
    return application


# ---------------------------------------------------------------------------
# 考试计划与成绩
# ---------------------------------------------------------------------------
@transaction.atomic
def create_exam_plan(
    *, actor, class_obj: PxbmClass, t1, t2, ksdd: str, plan_size: int = 0, note: str = "", ip: str = ""
) -> ExamPlan:
    if not class_obj.km_code:
        raise ValidationError("班级没有科目，不能排考试计划")
    if t1 and t2 and t1 > t2:
        raise ValidationError("考试开始时间不能晚于结束时间")
    used = KsglKscc.objects.filter(
        yyyy=class_obj.yyyy or "", djc=class_obj.djc or "", km_code=class_obj.km_code
    ).count()
    cc_bh = f"{used + 1:03d}"
    kscc = KsglKscc.objects.create(
        mid=class_obj.mid or "",
        yyyy=class_obj.yyyy or "",
        djc=class_obj.djc or "",
        cc_bh=cc_bh,
        t1=t1,
        t2=t2,
        ksdd=ksdd,
        km_code=class_obj.km_code,
        addt=timezone.now(),
        add_ty="man",
        px_class_id=class_obj.id,
        px_class_name=class_obj.name or "",
        add_ksbm_u="0",
        px_un=class_obj.u_n or 0,
        create_zkz="0",
        un=0,
        same_dwid=0,
    )
    plan = ExamPlan.objects.create(
        kscc=kscc,
        class_obj=class_obj,
        plan_size=plan_size,
        note=note[:200],
        created_by=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EXAM_PLAN_CREATE,
        object_type=AuditLog.OBJECT_EXAM_PLAN,
        object_id=plan.id,
        basis=f"{class_obj.yyyy}-{class_obj.djc} {class_obj.kmm} 考场 {cc_bh}",
        detail={"地点": ksdd, "计划人数": plan_size},
        ip=ip,
    )
    return plan


@transaction.atomic
def delete_exam_plan(plan: ExamPlan, *, actor, ip: str = "") -> None:
    """删除考试场次（老 `ksbmDjcGl.jsp` 的「删除」）：已有成绩则拒绝。"""
    if KsglKscjPxz.objects.filter(kscc_id=plan.kscc_id).exists():
        raise ValidationError("该场次已有成绩记录，不能删除")
    kscc = plan.kscc
    plan.delete()
    kscc.delete()


SCORE_RESULT_JG = {
    "pass": "1",  # pxbm.jg：1=合格
    "fail": "2",  # 2=不合格
    "absent": "3",  # 3=缺考（4 含义未明，不写）
}


@transaction.atomic
def record_score(
    application: Application,
    *,
    actor,
    result: str,
    score=None,
    exam_plan: ExamPlan | None = None,
    ip: str = "",
) -> KsglKscjPxz:
    """录成绩：pass=合格 / fail=不合格 / absent=缺考（老表 `jg` 1/2/3，4 含义未明不写）。"""
    if application.stage not in (Application.STAGE_TRAINED, Application.STAGE_EXAMINED):
        raise ValidationError("先登记培训情况，再录成绩")
    if result not in SCORE_RESULT_JG:
        raise ValidationError("成绩结论只能是合格、不合格或缺考")

    pxbm = application.pxbm
    passed_exists = KsglKscjPxz.objects.filter(
        mid=pxbm.mid or "", u_id=pxbm.u_id or "", km_code=pxbm.km_code or "",
        result=KsglKscjPxz.RESULT_PASS,
    ).exists()
    if passed_exists:
        raise ValidationError("该科目已有合格成绩，不能重复录入")

    if result == "absent":
        cj = 0
        nan, ty, is_input = "缺考", KsglKscjPxz.TY_ABSENT, "0"
    else:
        try:
            cj = int(score)
        except (TypeError, ValueError) as exc:
            raise ValidationError("请填写 0-100 的整数成绩") from exc
        if not 0 <= cj <= 100:
            raise ValidationError("成绩必须在 0-100 之间")
        nan, ty, is_input = "其它", KsglKscjPxz.TY_NORMAL, "1"

    result_text = (
        KsglKscjPxz.RESULT_PASS if result == "pass" else KsglKscjPxz.RESULT_FAIL
    )
    kscc = exam_plan.kscc if exam_plan else None
    if kscc and (kscc.km_code or "") != (pxbm.km_code or ""):
        raise ValidationError("考试场次的科目与报名科目不一致")

    record = KsglKscjPxz.objects.create(
        mid=pxbm.mid or "",
        yyyy=pxbm.yyyy or "",
        djc=pxbm.djc or "",
        u_id=pxbm.u_id or "",
        xm=pxbm.xm or "",
        xb=pxbm.xb or "",
        sfzhm=pxbm.sfzhm or "",
        zc_code=pxbm.zc_code or "",
        zc=pxbm.zc or "",
        area_code=pxbm.area_code or "",
        dwid=pxbm.dwid or "",
        dwm=pxbm.dwm or "",
        km_code=pxbm.km_code or "",
        kmm=pxbm.kmm or "",
        old_cj=str(score) if result != "absent" and score is not None else "",
        cj=cj,
        nan=nan,
        result=result_text,
        ty=ty,
        kscc_id=kscc.id if kscc else "",
        addt=timezone.now(),
        edit_t=timezone.now(),
        is_input=is_input,
        is_lnbk="0",
        is_use_lnbk="0",
        tj_inuse="0",
        is_tr_dw="0",
        is_create_hgz="0",
    )

    pxbm.fs = cj
    pxbm.jg = SCORE_RESULT_JG[result]
    pxbm.kscj_id = record.id
    pxbm.save(update_fields=["fs", "jg", "kscj_id"])
    from_stage = application.stage
    application.stage = Application.STAGE_EXAMINED
    application.save(update_fields=["stage", "updated_at"])
    if kscc:
        KsglKscc.objects.filter(pk=kscc.pk).update(un=KsglKscjPxz.objects.filter(kscc_id=kscc.pk).count())
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_SCORE_RECORD,
        object_type=AuditLog.OBJECT_APPLICATION,
        object_id=application.id,
        from_state=from_stage,
        to_state=Application.STAGE_EXAMINED,
        basis=(f"考试场次 {kscc.cc_bh}" if kscc else "未指定场次")[:200],
        detail={"分数": cj, "结论": result_text, "归类": ty},
        ip=ip,
    )
    return record


# ---------------------------------------------------------------------------
# 实操承诺申请（M4 第三段）
# ---------------------------------------------------------------------------
PROMISE_EDITABLE_STATES = {PromiseApplication.STATE_DRAFT, PromiseApplication.STATE_RETURNED}


def default_promise_category(*, dwid: str) -> str:
    """自动带出本单位上一次承诺申请的类别（没有就按 A 类）。"""
    last = PromiseApplication.objects.filter(dwid=dwid or "").order_by("-created_at").first()
    return last.category if last else PromiseApplication.CATEGORY_A


def promise_candidates(*, batch, dwid: str):
    """可承诺人员：本单位在本批次下报名已审核通过的人。"""
    return (
        Application.objects.filter(
            state=Application.STATE_APPROVED, batch=batch, pxbm__dwid=dwid or ""
        )
        .select_related("pxbm")
        .order_by("pxbm__km_code", "pxbm__xm")
    )


def _check_promise_person(*, application: Application, unit: UnitAccount, batch, km_code: str) -> None:
    pxbm = application.pxbm
    if pxbm.dwid != unit.dwid:
        raise ValidationError(f"{pxbm.xm} 不属于本单位，不能加入承诺申请")
    if application.state != Application.STATE_APPROVED:
        raise ValidationError(f"{pxbm.xm} 的报名尚未审核通过，不能加入承诺申请")
    if batch is not None and (pxbm.mid or "") != batch.id:
        raise ValidationError(f"{pxbm.xm} 不在所选批次")
    if (pxbm.km_code or "") != km_code:
        raise ValidationError(f"{pxbm.xm} 的报名科目与承诺科目不一致")


@transaction.atomic
def create_promise(
    *,
    actor,
    batch,
    km_code: str,
    kmm: str,
    category: str,
    persons: list[tuple[str, str]],
    note: str = "",
    ip: str = "",
) -> PromiseApplication:
    """新建承诺申请（草稿）。`persons` 是 [(报名单ID, 'A'|'B'), ...]。"""
    unit = require_unit(actor)
    km_code = (km_code or "").strip()
    kmm = (kmm or "").strip()
    category = (category or "").strip()
    if not km_code or not kmm:
        raise ValidationError("科目代码与科目名称必填")
    if category not in {c for c, _ in PromiseApplication.CATEGORY_CHOICES}:
        raise ValidationError("承诺类别只能是 A 类、B 类或 A+B 类")
    if not persons:
        raise ValidationError("请至少勾选一名承诺人员")

    promise = PromiseApplication.objects.create(
        batch=batch,
        yyyy=batch.yyyy or "",
        djc=batch.djc or "",
        dwid=unit.dwid,
        dwm=unit.dwm,
        area_code=unit.area_code or "",
        area_name=unit.area_name or "",
        km_code=km_code,
        kmm=kmm,
        category=category,
        note=note[:200],
        state=PromiseApplication.STATE_DRAFT,
        created_by=actor if getattr(actor, "pk", None) else None,
    )
    seen: set[tuple[str, str]] = set()
    for application_id, person_category in persons:
        person_category = (person_category or "").strip()
        if person_category not in {c for c, _ in PromisePerson.CATEGORY_CHOICES}:
            raise ValidationError("承诺人员的类别只能是 A 类或 B 类")
        if category != PromiseApplication.CATEGORY_AB and person_category != category:
            raise ValidationError("承诺类别与人员所属类别不一致（选 A/B 时人员只能在同一类别）")
        application = Application.objects.select_related("pxbm").filter(pk=application_id).first()
        if application is None:
            raise ValidationError("勾选的承诺人员不存在")
        _check_promise_person(application=application, unit=unit, batch=batch, km_code=km_code)
        pxbm = application.pxbm
        key = (pxbm.sfzhm or "", person_category)
        if key in seen:
            raise ValidationError(f"{pxbm.xm} 在同一类别下重复勾选")
        seen.add(key)
        PromisePerson.objects.create(
            promise=promise,
            application=application,
            u_id=pxbm.u_id or "",
            xm=pxbm.xm or "",
            sfzhm=pxbm.sfzhm or "",
            xb=pxbm.xb or "",
            dwid=pxbm.dwid or "",
            dwm=pxbm.dwm or "",
            km_code=pxbm.km_code or "",
            kmm=pxbm.kmm or "",
            category=person_category,
            publicity_state=PromisePerson.PUBLICITY_NONE,
        )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PROMISE_CREATE,
        object_type=AuditLog.OBJECT_PROMISE,
        object_id=promise.id,
        to_state=PromiseApplication.STATE_DRAFT,
        detail={"科目": kmm, "类别": category, "人数": len(seen)},
        ip=ip,
    )
    return promise


@transaction.atomic
def add_promise_material(
    promise: PromiseApplication, *, actor, upload, note: str = "", ip: str = ""
) -> PromiseMaterial:
    """承诺材料落文件系统（MEDIA_ROOT/promise_materials/<sha 前两位>/<sha>）。"""
    import hashlib
    from pathlib import Path

    from django.conf import settings

    if promise.state not in PROMISE_EDITABLE_STATES:
        raise ValidationError("承诺申请已提交，不能再补材料")
    content = upload.read()
    filename = getattr(upload, "name", "") or "material"
    check_material_upload(content, filename)
    digest = hashlib.sha256(content).hexdigest()
    rel = Path("promise_materials") / digest[:2] / digest
    target = Path(settings.MEDIA_ROOT) / rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    material = PromiseMaterial.objects.create(
        promise=promise,
        file_name=filename[:255],
        mime=getattr(upload, "content_type", "") or "",
        byte_size=len(content),
        sha256=digest,
        object_key=str(rel).replace("\\", "/"),
        note=note[:200],
        uploaded_by=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PROMISE_MATERIAL,
        object_type=AuditLog.OBJECT_PROMISE,
        object_id=promise.id,
        basis=f"材料：{material.file_name}"[:200],
        detail={"文件名": material.file_name, "字节": material.byte_size},
        ip=ip,
    )
    return material


@transaction.atomic
def submit_promise(promise: PromiseApplication, *, actor, ip: str = "") -> PromiseApplication:
    if promise.state not in PROMISE_EDITABLE_STATES:
        raise ValidationError("当前状态不能提交（只有草稿或已退回可以提交）")
    if not promise.persons.exists():
        raise ValidationError("承诺申请至少要有 1 名承诺人员")
    if not promise.materials.exists():
        raise ValidationError("请先上传承诺材料再提交")

    from_state = promise.state
    promise.submitted_at = timezone.now()
    promise.save(update_fields=["submitted_at", "updated_at"])
    promise.state = PromiseApplication.STATE_SUBMITTED
    promise.save(update_fields=["state", "updated_at"])
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PROMISE_SUBMIT,
        object_type=AuditLog.OBJECT_PROMISE,
        object_id=promise.id,
        from_state=from_state,
        to_state=PromiseApplication.STATE_SUBMITTED,
        detail={"人数": promise.persons.count()},
        ip=ip,
    )
    return promise


@transaction.atomic
def approve_promise(
    promise: PromiseApplication, *, actor, basis: str = "", ip: str = ""
) -> PromiseApplication:
    if promise.state != PromiseApplication.STATE_SUBMITTED:
        raise ValidationError("只有「已提交待审批」的承诺申请可以审批通过")

    promise.reviewed_at = timezone.now()
    promise.save(update_fields=["reviewed_at", "updated_at"])
    promise.state = PromiseApplication.STATE_APPROVED
    promise.save(update_fields=["state", "updated_at"])
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PROMISE_APPROVE,
        object_type=AuditLog.OBJECT_PROMISE,
        object_id=promise.id,
        from_state=PromiseApplication.STATE_SUBMITTED,
        to_state=PromiseApplication.STATE_APPROVED,
        basis=basis,
        detail={"科目": promise.kmm, "类别": promise.category},
        ip=ip,
    )
    return promise


@transaction.atomic
def return_promise(
    promise: PromiseApplication, *, actor, reason: str, basis: str = "", ip: str = ""
) -> PromiseApplication:
    if promise.state != PromiseApplication.STATE_SUBMITTED:
        raise ValidationError("只有「已提交待审批」的承诺申请可以退回")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("退回必须填写理由，机构要按理由整改")

    promise.reviewed_at = timezone.now()
    promise.return_count += 1
    promise.save(update_fields=["reviewed_at", "return_count", "updated_at"])
    promise.state = PromiseApplication.STATE_RETURNED
    promise.save(update_fields=["state", "updated_at"])
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PROMISE_RETURN,
        object_type=AuditLog.OBJECT_PROMISE,
        object_id=promise.id,
        from_state=PromiseApplication.STATE_SUBMITTED,
        to_state=PromiseApplication.STATE_RETURNED,
        basis=basis,
        detail={"理由": reason},
        ip=ip,
    )
    return promise


# ---------------------------------------------------------------------------
# 承诺人员公示（生成 → 开始公示 → 公示确认 → 导出）
# ---------------------------------------------------------------------------
@transaction.atomic
def generate_publicity(*, actor, batch, note: str = "", ip: str = "") -> list[PromisePublicity]:
    """把本批次「承诺审批通过且未公示」的人员按 科目 × 类别 分组成公示名单。"""
    persons = list(
        PromisePerson.objects.filter(
            publicity__isnull=True,
            promise__state=PromiseApplication.STATE_APPROVED,
            promise__batch=batch,
        )
        .select_related("promise")
        .order_by("km_code", "category", "xm")
    )
    if not persons:
        raise ValidationError("该批次没有待公示的承诺人员（需承诺申请审批通过）")

    groups: dict[tuple[str, str, str], list[PromisePerson]] = {}
    for person in persons:
        groups.setdefault((person.km_code, person.kmm, person.category), []).append(person)

    created: list[PromisePublicity] = []
    for (km_code, kmm, category), people in groups.items():
        used = PromisePublicity.objects.filter(
            yyyy=batch.yyyy or "", djc=batch.djc or "", km_code=km_code, category=category
        ).count()
        batch_no = f"GS{batch.yyyy or ''}{batch.djc or ''}-{km_code}{category}-{used + 1:02d}"
        publicity = PromisePublicity.objects.create(
            batch_no=batch_no,
            batch=batch,
            yyyy=batch.yyyy or "",
            djc=batch.djc or "",
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=PromisePublicity.STATE_NONE,
            person_count=len(people),
            note=note[:200],
            generated_by=actor if getattr(actor, "pk", None) else None,
        )
        PromisePerson.objects.filter(pk__in=[p.pk for p in people]).update(
            publicity=publicity, publicity_state=PromisePublicity.STATE_NONE
        )
        _audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_PUBLICITY_GENERATE,
            object_type=AuditLog.OBJECT_PUBLICITY,
            object_id=publicity.id,
            to_state=PromisePublicity.STATE_NONE,
            basis=batch_no,
            detail={"科目": kmm, "类别": category, "人数": len(people)},
            ip=ip,
        )
        created.append(publicity)
    return created


@transaction.atomic
def start_publicity(publicity: PromisePublicity, *, actor, ip: str = "") -> PromisePublicity:
    """未公示 → 公示期（人工点，不判断天数）。"""
    if publicity.state != PromisePublicity.STATE_NONE:
        raise ValidationError("只有「未公示」的名单可以开始公示")
    publicity.state = PromisePublicity.STATE_PERIOD
    publicity.started_at = timezone.now()
    publicity.save(update_fields=["state", "started_at"])
    publicity.persons.update(publicity_state=PromisePublicity.STATE_PERIOD)
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PUBLICITY_START,
        object_type=AuditLog.OBJECT_PUBLICITY,
        object_id=publicity.id,
        from_state=PromisePublicity.STATE_NONE,
        to_state=PromisePublicity.STATE_PERIOD,
        basis=publicity.batch_no,
        ip=ip,
    )
    return publicity


@transaction.atomic
def confirm_publicity(
    publicity: PromisePublicity, *, actor, basis: str = "", ip: str = ""
) -> PromisePublicity:
    """公示期 → 已公示（人工确认），并同步报名单的公示状态。"""
    if publicity.state != PromisePublicity.STATE_PERIOD:
        raise ValidationError("先点「开始公示」，再点「公示确认」")
    publicity.state = PromisePublicity.STATE_PUBLISHED
    publicity.confirmed_by = actor if getattr(actor, "pk", None) else None
    publicity.confirmed_at = timezone.now()
    publicity.save(update_fields=["state", "confirmed_by", "confirmed_at"])
    publicity.persons.update(publicity_state=PromisePublicity.STATE_PUBLISHED)

    # 与已有报名链衔接：把公示结果写回 enroll_application 的公示位
    for person in publicity.persons.select_related("application"):
        application = person.application
        if application is None:
            continue
        from_state = application.publicity_state
        application.publicity_state = Application.PUBLICITY_PUBLISHED
        application.publicity_batch = publicity.batch_no
        application.save(update_fields=["publicity_state", "publicity_batch", "updated_at"])
        _audit(
            application=application,
            actor=actor,
            action=AuditLog.ACTION_PUBLICITY_CONFIRM,
            object_type=AuditLog.OBJECT_PUBLICITY,
            object_id=publicity.id,
            from_state=from_state,
            to_state=Application.PUBLICITY_PUBLISHED,
            basis=(basis or publicity.batch_no)[:200],
            detail={"公示批次": publicity.batch_no, "承诺类别": person.category},
            ip=ip,
        )

    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PUBLICITY_CONFIRM,
        object_type=AuditLog.OBJECT_PUBLICITY,
        object_id=publicity.id,
        from_state=PromisePublicity.STATE_PERIOD,
        to_state=PromisePublicity.STATE_PUBLISHED,
        basis=(basis or publicity.batch_no)[:200],
        detail={"人数": publicity.person_count},
        ip=ip,
    )
    return publicity


def build_publicity_workbook(publicity: PromisePublicity) -> bytes:
    """导出公示名单为 xlsx（openpyxl，表头照「姓名/身份证/单位/科目/类别/公示状态」）。"""
    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "承诺人员公示"
    sheet.append(["序号", "姓名", "身份证号", "单位名称", "科目", "承诺类别", "公示状态"])
    for index, person in enumerate(publicity.persons.order_by("category", "xm"), start=1):
        sheet.append(
            [
                index,
                person.xm,
                person.sfzhm,
                person.dwm,
                person.kmm,
                f"{person.kmm}{person.category}",
                person.get_publicity_state_display(),
            ]
        )
    for column, width in {"A": 6, "B": 12, "C": 22, "D": 36, "E": 20, "F": 20, "G": 12}.items():
        sheet.column_dimensions[column].width = width

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@transaction.atomic
def mark_publicity_exported(
    publicity: PromisePublicity, *, actor, ip: str = ""
) -> PromisePublicity:
    """导出动作留痕（导出次数 + 审计），名单本身不改。"""
    PromisePublicity.objects.filter(pk=publicity.pk).update(
        export_count=publicity.export_count + 1
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_PUBLICITY_EXPORT,
        object_type=AuditLog.OBJECT_PUBLICITY,
        object_id=publicity.id,
        basis=publicity.batch_no,
        detail={"人数": publicity.person_count},
        ip=ip,
    )
    return publicity


# ---------------------------------------------------------------------------
# 证书与编号（M5）
#
# 三种编号场景（2026-12-29 用户口径）：
# 1. **首次发证**：按台账「当前最大 +1」取号（照老 `utils.get_larger_code`：
#    第一段连续数字 +1、按原宽度补零、前缀原样保留）；
# 2. **增科**（本人已有证书，新版本证书完成培训考试后发布新科目）：
#    沿用原编号，只加科目行，绝不重新取号；
# 3. **继续教育换证**：沿用原证书版本与编号，也不重新取号，只记换证次数与变更记录。
#
# 取号一律在数据库事务内对台账行 `select_for_update` 后 +1，不靠 Redis 锁：
# 换证与增科都不走取号路径，只有台账为空（首次部署）时才用 max+1 初始化台账。
# ---------------------------------------------------------------------------
def _first_number(code: str) -> int | None:
    """取编号里第一段连续数字（老 `get_larger_code` 的正则口径）。"""
    match = re.search(r"\d+", code or "")
    return int(match.group(0)) if match else None


def _bump_code(code: str) -> str:
    """照抄老 `get_larger_code`：第一段连续数字 +1、按原宽度补零、替换回原串。"""
    match = re.search(r"\d+", code or "")
    if not match:
        raise ValidationError(f"编号「{code}」里没有数字，无法 +1")
    digits = match.group(0)
    bumped = f"{int(digits) + 1:0{len(digits)}d}"
    return f"{code[: match.start()]}{bumped}{code[match.end():]}"


def _initial_hgz_current() -> int:
    """台账首次建立时的起点：配置基线，与库内**同号段**已有最大编号取大。

    老证号不能当序列起点：上岗证号（`MAN.SGZ_BH`，6 位纯数字）与 2007–2017
    旧合格证号（`HGZ_BH`，9 位纯数字）跟当代合格证不是同一号段，它们的第一段
    数字可能远大于当代流水，拿来取大就会让新证号直接跳过几万号。
    只认「合格证前缀 + 纯数字」的当代/上一版培训证编号，其余一律忽略。
    """
    base = int(getattr(settings, "CERT_HGZ_INITIAL", 0) or 0)
    prefix = getattr(settings, "CERT_HGZ_PREFIX", "浙质检")
    same_series = re.compile(rf"^{re.escape(prefix)}\d+$")
    codes = Certificate.objects.filter(hgz_no__startswith=prefix).values_list(
        "hgz_no", flat=True
    )
    for code in codes:
        match = same_series.match((code or "").strip())
        if not match:
            continue
        value = _first_number(code)
        if value is not None and value > base:
            base = value
    return base


def next_hgz_no() -> str:
    """取合格证编号（唯一入口）：事务内锁台账行 → +1 → 回写 → 返回编号。"""
    series = CertificateNumberLedger.SERIES_HGZ
    with transaction.atomic():
        ledger = (
            CertificateNumberLedger.objects.select_for_update()
            .filter(series=series)
            .first()
        )
        if ledger is None:
            try:
                CertificateNumberLedger.objects.create(
                    series=series,
                    prefix=getattr(settings, "CERT_HGZ_PREFIX", "浙质检"),
                    width=int(getattr(settings, "CERT_HGZ_WIDTH", 6)),
                    current=_initial_hgz_current(),
                )
            except IntegrityError:
                # 并发下别人刚建好，落到下面的加锁查询
                pass
            ledger = (
                CertificateNumberLedger.objects.select_for_update()
                .filter(series=series)
                .first()
            )
        if ledger is None:
            raise ValidationError("证书编号台账初始化失败")
        ledger.current += 1
        ledger.save(update_fields=["current", "updated_at"])
        return ledger.next_code()


def _record_cert_change(
    cert: Certificate,
    *,
    actor,
    change_type: str,
    subjects: str = "",
    content: str = "",
    edu_major: str = "",
    credit: str = "",
    old_unit: str = "",
    new_unit: str = "",
    old_place: str = "",
    new_place: str = "",
    change_date: date | None = None,
    source: str = CertificateChange.SOURCE_SYSTEM,
    ip: str = "",
) -> CertificateChange:
    """写一条变更记录（扫码页按 `content` 直接展示）。"""
    change = CertificateChange.objects.create(
        certificate=cert,
        xm=cert.xm,
        sfzhm=cert.sfzhm,
        change_date=change_date or timezone.localdate(),
        change_type=change_type,
        cert_no=cert.cert_no,
        old_unit=old_unit[:300],
        new_unit=new_unit[:300],
        old_place=old_place[:300],
        new_place=new_place[:300],
        subjects=subjects[:300],
        edu_major=edu_major[:60],
        credit=credit[:20],
        content=content[:300],
        source=source,
        created_by=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_CHANGE,
        object_type=AuditLog.OBJECT_CERT_CHANGE,
        object_id=change.id,
        basis=change.content,
        detail={"证书": cert.hgz_no, "变更类型": change.get_change_type_display()},
        ip=ip,
    )
    return change


# ---------------------------------------------------------------------------
# 证书状态机（2026-12-30 收敛）
#
# 预发证、发证、继续教育换证、按身份证重出证、撤证五个入口以前各自改
# `CertificateSubject.state` / `Certificate.state`，加锁与判定散落在五处。现在统一收口到
# `transition_certificate_subject`：
#   - 事务内 `select_for_update` **重读**科目行，不信调用方手里的旧对象；
#   - 按转移表判定，非法转移一律 `ValidationError`；
#   - 目标状态与当前相同视为幂等重跑，不写库、不写审计；
#   - 状态落库后由 `_settle_certificate_state` 按「还有没有未撤科目」收敛证书主表。
#
# 状态覆盖：待发证 → 已发证 → 已撤证；已发证 --换证（沿用编号）--> 已发证。
# 「待发证」是新建科目行的初始态（预发证建行时直接落），不是一次转移；
# 重跑预发证时已发证/已撤证的行原样保留，不退回、不复活。
# ---------------------------------------------------------------------------
CERT_ACTION_PRE_ISSUE = "pre_issue"
CERT_ACTION_ISSUE = "issue"
CERT_ACTION_RENEW = "renew"
CERT_ACTION_REVOKE = "revoke"

CERT_ACTION_NAMES = {
    CERT_ACTION_PRE_ISSUE: "预发证",
    CERT_ACTION_ISSUE: "发证",
    CERT_ACTION_RENEW: "换证",
    CERT_ACTION_REVOKE: "撤证",
}

# 动作 → {源状态: 目标状态}；表里没有的组合即非法转移
SUBJECT_STATE_MACHINE = {
    CERT_ACTION_PRE_ISSUE: {
        CertificateSubject.STATE_PRE_ISSUED: CertificateSubject.STATE_PRE_ISSUED,
        CertificateSubject.STATE_ISSUED: CertificateSubject.STATE_ISSUED,
        CertificateSubject.STATE_REVOKED: CertificateSubject.STATE_REVOKED,
    },
    # 发证只推进「待发证」行；已发证不重复发，已撤证是终态
    CERT_ACTION_ISSUE: {
        CertificateSubject.STATE_PRE_ISSUED: CertificateSubject.STATE_ISSUED,
    },
    # 换证/重出证沿用编号：已发证自转（幂等），待发证的科目顺带发出
    CERT_ACTION_RENEW: {
        CertificateSubject.STATE_PRE_ISSUED: CertificateSubject.STATE_ISSUED,
        CertificateSubject.STATE_ISSUED: CertificateSubject.STATE_ISSUED,
    },
    # 撤证：待发证/已发证 → 已撤证；已撤证不能重复撤
    CERT_ACTION_REVOKE: {
        CertificateSubject.STATE_PRE_ISSUED: CertificateSubject.STATE_REVOKED,
        CertificateSubject.STATE_ISSUED: CertificateSubject.STATE_REVOKED,
    },
}


def _settle_certificate_state(cert: Certificate) -> str:
    """证书主表状态按科目行收敛：还有未撤科目 → 有效，全部撤完 → 已撤证。"""
    alive = cert.subjects.exclude(state=CertificateSubject.STATE_REVOKED).exists()
    wanted = Certificate.STATE_VALID if alive else Certificate.STATE_REVOKED
    if cert.state != wanted:
        cert.state = wanted
        cert.save(update_fields=["state", "updated_at"])
    return wanted


def transition_certificate_subject(
    subject: CertificateSubject,
    action: str,
    *,
    now=None,
    source: str = "",
) -> tuple[CertificateSubject, bool]:
    """证书科目状态转移的**唯一入口**，返回 (加锁后的行, 状态是否真的变了)。

    调用方可以传任何旧对象：函数在事务里按主键 `select_for_update` 重读，
    并发抢同一张证时后到的调用看到的是已提交状态，非法转移直接报错，
    不会用旧快照覆盖别人的结果。
    """
    if action not in SUBJECT_STATE_MACHINE:
        raise ValidationError(f"未知的证书动作：{action}")
    with transaction.atomic():
        locked = (
            CertificateSubject.objects.select_for_update()
            .select_related("certificate", "application")
            .get(pk=subject.pk)
        )
        from_state = locked.state
        to_state = SUBJECT_STATE_MACHINE[action].get(from_state)
        if to_state is None:
            raise ValidationError(
                f"证书「{locked.certificate.hgz_no}」科目「{locked.display_name}」"
                f"当前是「{locked.get_state_display()}」，不能执行「{CERT_ACTION_NAMES[action]}」"
            )

        fields: list[str] = []
        if to_state != from_state:
            locked.state = to_state
            fields.append("state")
        if action in (CERT_ACTION_ISSUE, CERT_ACTION_RENEW):
            # 发证/换证都要刷新发证时间；换证是自转，只有时间是新的
            locked.issued_at = now or timezone.now()
            fields.append("issued_at")
        if source:
            locked.source = source
            fields.append("source")
        if not fields:
            # 幂等重跑（如预发证碰到已发证/已撤证的行）：原样返回，不写库
            return locked, False

        locked.save(update_fields=fields + ["updated_at"])
        _settle_certificate_state(locked.certificate)
        return locked, to_state != from_state


def _pre_issue_one(
    *,
    sfzhm: str,
    xm: str,
    km_code: str,
    kmm: str,
    category: str,
    actor,
    application: Application | None = None,
    dwid: str = "",
    dwm: str = "",
    area_code: str = "",
    area_name: str = "",
    practice_unit_name: str = "",
    practice_area_code: str = "",
    practice_area_name: str = "",
    source: str = Certificate.SOURCE_PUBLICITY,
    ip: str = "",
) -> dict:
    """给一个人预发一个科目：无证首证取号，有证增科复用编号。"""
    value = (sfzhm or "").strip().upper()
    if not value:
        raise ValidationError("身份证号为空，无法发证")

    cert = Certificate.objects.select_for_update().filter(sfzhm=value).first()
    allocated = ""
    if cert is None:
        allocated = next_hgz_no()
        cert = Certificate.objects.create(
            sfzhm=value,
            xm=(xm or "")[:32],
            dwid=(dwid or "")[:36],
            dwm=(dwm or "")[:300],
            area_code=(area_code or "")[:2],
            area_name=(area_name or "")[:36],
            # 从业机构缺省先取主体机构同值（老系统单一单位口径）
            practice_unit_name=(practice_unit_name or dwm or "")[:300],
            practice_area_code=(practice_area_code or area_code or "")[:2],
            practice_area_name=(practice_area_name or area_name or "")[:36],
            unit=unit_by_dwid(dwid or ""),
            hgz_no=allocated,
            source=source,
        )
        _audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_CERT_NUMBER,
            object_type=AuditLog.OBJECT_CERTIFICATE,
            object_id=cert.id,
            to_state=allocated,
            basis="首次发证：台账当前最大 +1",
            detail={"姓名": cert.xm, "合格证编号": allocated},
            ip=ip,
        )

    category = (category or "A")[:2]
    subject, created = CertificateSubject.objects.get_or_create(
        certificate=cert,
        km_code=(km_code or "")[:2],
        category=category,
        defaults={
            "application": application,
            "kmm": (kmm or "")[:60],
            "state": CertificateSubject.STATE_PRE_ISSUED,
            "source": (
                CertificateSubject.SOURCE_FIRST if allocated else CertificateSubject.SOURCE_ADD
            ),
        },
    )
    if not created:
        # 预发证只推进「待发证」行：已发证、已撤证都原样保留（状态机自转即幂等）。
        # 撤证是终态，重跑公示不能把撤掉的科目再变回待发证。
        row, _changed = transition_certificate_subject(
            subject, CERT_ACTION_PRE_ISSUE
        )
        return {
            "certificate": row.certificate,
            "subject": row,
            "allocated": allocated,
            "created": False,
            "skipped": True,
        }

    if not allocated:
        # 增科：沿用原编号，必须留一条变更记录给扫码页
        _record_cert_change(
            cert,
            actor=actor,
            change_type=CertificateChange.TYPE_ADD_SUBJECT,
            subjects=f"{kmm}{category}",
            content=f"增加专业类别：{kmm}",
            ip=ip,
        )
    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_CERT_PRE_ISSUE,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id=cert.id,
        to_state=CertificateSubject.STATE_PRE_ISSUED,
        basis=cert.hgz_no,
        detail={
            "姓名": cert.xm,
            "科目": kmm,
            "类别": category,
            "首证取号": bool(allocated),
            "编号": cert.hgz_no,
        },
        ip=ip,
    )
    return {
        "certificate": cert,
        "subject": subject,
        "allocated": allocated,
        "created": True,
        "skipped": False,
    }


@transaction.atomic
def pre_issue_publicity(publicity: PromisePublicity, *, actor, ip: str = "") -> list[dict]:
    """公示确认后预发证：逐人取号或复用编号，科目行置「待发证」。"""
    if publicity.state != PromisePublicity.STATE_PUBLISHED:
        raise ValidationError("只有「已公示」的名单可以预发证，请先完成公示确认")
    persons = list(
        publicity.persons.select_related("application", "application__pxbm").order_by(
            "category", "xm"
        )
    )
    if not persons:
        raise ValidationError("公示名单里没有人员")

    results: list[dict] = []
    for person in persons:
        pxbm = person.application.pxbm if person.application else None
        results.append(
            _pre_issue_one(
                sfzhm=person.sfzhm,
                xm=person.xm,
                km_code=person.km_code,
                kmm=person.kmm,
                category=person.category,
                application=person.application,
                dwid=person.dwid or (pxbm.dwid if pxbm else ""),
                dwm=person.dwm or (pxbm.dwm if pxbm else ""),
                area_code=pxbm.area_code if pxbm else "",
                area_name=pxbm.area_name if pxbm else "",
                practice_unit_name=pxbm.practice_unit_name if pxbm else "",
                practice_area_code=pxbm.practice_area_code if pxbm else "",
                practice_area_name=pxbm.practice_area_name if pxbm else "",
                actor=actor,
                ip=ip,
            )
        )
    return results


@transaction.atomic
def issue_certificates(
    *,
    actor,
    publicity: PromisePublicity | None = None,
    certificate: Certificate | None = None,
    ip: str = "",
) -> int:
    """一键发证：待发证 → 已发证，只推进已有科目行，不取号。"""
    queryset = CertificateSubject.objects.select_for_update().filter(
        state=CertificateSubject.STATE_PRE_ISSUED
    )
    if publicity is not None:
        queryset = queryset.filter(
            certificate__sfzhm__in=list(publicity.persons.values_list("sfzhm", flat=True))
        )
    if certificate is not None:
        queryset = queryset.filter(certificate=certificate)

    subjects = list(queryset.select_related("certificate", "application"))
    if not subjects:
        raise ValidationError("没有待发证的科目（可能已经发过证）")

    now = timezone.now()
    for subject in subjects:
        row, _changed = transition_certificate_subject(
            subject, CERT_ACTION_ISSUE, now=now
        )
        cert = row.certificate
        if cert.first_issued_at is None:
            cert.first_issued_at = now
            cert.save(update_fields=["first_issued_at", "updated_at"])

        application = row.application
        if application is not None:
            application.cert_state = Application.CERT_ISSUED
            application.cert_no = cert.hgz_no
            application.save(update_fields=["cert_state", "cert_no", "updated_at"])

        _audit(
            application=application,
            actor=actor,
            action=AuditLog.ACTION_CERT_ISSUE,
            object_type=AuditLog.OBJECT_CERTIFICATE,
            object_id=cert.id,
            from_state=CertificateSubject.STATE_PRE_ISSUED,
            to_state=CertificateSubject.STATE_ISSUED,
            basis=cert.hgz_no,
            detail={"姓名": cert.xm, "科目": row.kmm, "类别": row.category},
            ip=ip,
        )
    return len(subjects)


@transaction.atomic
def renew_by_education(
    id_no: str, *, actor, edu_major: str = "", credit: str = "", ip: str = ""
) -> Certificate:
    """继续教育换证（单证入口）：沿用原证书版本与编号，不重新取号。

    M9 起**禁止整证换证**：证书上只要还有「上一版培训证编号非空且尚未转换」的科目，
    这个入口就直接拒绝——必须走科目级的继续教育批次（`convert_edu_subject`），
    否则会把本批没完成培训的旧科目一起换掉。没有旧科目的证书行为不变（M5 契约）。
    """
    value = (id_no or "").strip().upper()
    if not value:
        raise ValidationError("缺少身份证号")
    cert = Certificate.objects.select_for_update().filter(sfzhm=value).first()
    if cert is None:
        raise ValidationError("该身份证还没有证书，换证前需先完成首次发证")
    pending = cert.subjects.filter(prev_cert_no__gt="", converted_at__isnull=True)
    if pending.exists():
        names = "、".join(row.legacy_major or row.kmm for row in pending[:5])
        raise ValidationError(
            f"该证书还有上一版培训证科目未转换（{names}），禁止整证换证："
            "请到「继续教育批次」按科目换证，只转本批完成的科目"
        )
    subjects = list(
        cert.subjects.exclude(state=CertificateSubject.STATE_REVOKED).filter(prev_cert_no="")
    )
    if not subjects:
        raise ValidationError("该证书没有有效科目，不能换证")

    # 幂等：当天已经用同一「继续教育专业 + 学分」换过、且科目都已发证，
    # 说明是页面重复提交/刷新，直接返回，不叠加换证次数与变更记录。
    last_change = (
        cert.changes.filter(change_type=CertificateChange.TYPE_EDUCATION)
        .order_by("-created_at")
        .first()
    )
    duplicate = (
        last_change is not None
        and timezone.localdate(last_change.created_at) == timezone.localdate()
        and (last_change.edu_major or "") == (edu_major or "").strip()
        and (last_change.credit or "") == (credit or "").strip()
        and all(subject.state == CertificateSubject.STATE_ISSUED for subject in subjects)
    )
    if duplicate:
        return cert

    now = timezone.now()
    renewed: list[CertificateSubject] = []
    for subject in subjects:
        row, _changed = transition_certificate_subject(
            subject,
            CERT_ACTION_RENEW,
            now=now,
            source=CertificateSubject.SOURCE_RENEW,
        )
        renewed.append(row)
    subjects = renewed

    # 编号与版本（version）都原样保留，只累计换证次数；证书状态由状态机收敛
    cert.renew_count += 1
    cert.save(update_fields=["renew_count", "updated_at"])

    kmm_text = "、".join(f"{s.kmm}{s.category}" for s in subjects)
    _record_cert_change(
        cert,
        actor=actor,
        change_type=CertificateChange.TYPE_EDUCATION,
        subjects=kmm_text,
        edu_major=edu_major,
        credit=credit,
        content=(
            f"继续教育：{edu_major}" if edu_major else "继续教育换证"
        )
        + (f"（{credit} 学分）" if credit else "")
        + f"；沿用编号 {cert.hgz_no}",
        ip=ip,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_RENEW,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id=cert.id,
        basis=cert.hgz_no,
        detail={
            "姓名": cert.xm,
            "科目": kmm_text,
            "继续教育专业": edu_major,
            "换证次数": cert.renew_count,
        },
        ip=ip,
    )
    return cert


@transaction.atomic
def gen_single_certificate(id_no: str, *, actor=None, ip: str = "") -> dict:
    """对外接口：按身份证重出证书 PDF 并返回 600 秒预签名 URL（老 `views.py:650`）。

    现网行为逐条对齐：
    - 合格证信息表查不到人 → `success(null)`，不报错；
    - 该人已无任何有效科目 → 删掉 OSS 上的 PDF，返回 `撤证成功`；
    - 其余失败文案见 `cert_pdf` 五句硬契约，由视图转成 400。

    幂等：已发完的科目不再重复发证（`issued=0`）。
    """
    value = (id_no or "").strip().upper()
    if not value:
        raise ValidationError("缺少参数 id_no（身份证号）")

    cert = Certificate.objects.filter(sfzhm=value).first()
    if cert is None:
        # 现网：合格证信息表查不到 → ApiResponse.success(None)
        _audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_CERT_PDF,
            object_type=AuditLog.OBJECT_CERTIFICATE,
            object_id="",
            basis=value,
            detail={"结果": "未找到证书，返回空"},
            ip=ip,
        )
        return {"data": None, "certificate": None, "issued": 0}

    try:
        issued = issue_certificates(actor=actor, certificate=cert, ip=ip)
    except ValidationError:
        issued = 0

    storage = cert_storage.get_storage()
    key = cert_storage.pdf_key(value)
    subjects = cert_pdf.active_subjects(cert)
    if not subjects:
        # 还有上一版培训证科目没转换：不是撤证，而是「暂时没有可上证的当代科目」
        if cert.subjects.filter(prev_cert_no__gt="", converted_at__isnull=True).exists():
            raise ValidationError("上一版培训证科目尚未完成继续教育换证，暂不能出证")
        # 现网：清单为空 → 删 PDF 并返回「撤证成功」
        storage.delete(key)
        _audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_CERT_PDF,
            object_type=AuditLog.OBJECT_CERTIFICATE,
            object_id=cert.id,
            basis=cert.hgz_no,
            detail={"结果": "撤证成功（无有效科目，已删除 PDF）"},
            ip=ip,
        )
        return {"data": "撤证成功", "certificate": cert, "issued": issued}

    pdf = cert_pdf.render_certificate_pdf(cert)
    storage.put(key, pdf)
    url = storage.presign(key, expires=settings.CERT_PDF_URL_EXPIRES)
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_PDF,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id=cert.id,
        basis=cert.hgz_no,
        detail={"科目数": len(subjects), "对象键": key, "本次发证": issued},
        ip=ip,
    )
    return {
        "data": url,
        "certificate": cert,
        "hgz_no": cert.hgz_no,
        "issued": issued,
        "key": key,
    }


@transaction.atomic
def revoke_subjects(
    cert: Certificate, *, categories, actor, reason: str = "", ip: str = ""
) -> list[CertificateSubject]:
    """按专业类别撤证（A / B 各自独立），并删掉 OSS 上该人的证书 PDF。

    - 只撤指定类别，另一类别不受影响；
    - 所有类别都撤完时证书主表置「已撤证」；
    - 写一条变更记录，类型沿用宜搭既有选项「收回」，供扫码页展示；
    - 审计留痕（动作 `cert_revoke`）。
    """
    wanted = {str(item).strip().upper() for item in categories if str(item).strip()}
    wanted &= {"A", "B"}
    if not wanted:
        raise ValidationError("请选择要撤证的专业类别（A 类 / B 类）")

    subjects = list(
        cert.subjects.filter(category__in=wanted).exclude(
            state=CertificateSubject.STATE_REVOKED
        )
    )
    if not subjects:
        raise ValidationError("所选专业类别没有可撤的科目")

    before = sorted({subject.state for subject in subjects})
    revoked: list[CertificateSubject] = []
    for subject in subjects:
        row, _changed = transition_certificate_subject(subject, CERT_ACTION_REVOKE)
        revoked.append(row)
    subjects = revoked
    # 全部撤完时证书主表由状态机置「已撤证」，这里按最新状态写审计
    cert.refresh_from_db(fields=["state"])

    # 一人一份 PDF，直接按身份证路径删；下次对外接口调用会按剩余科目重出
    storage = cert_storage.get_storage()
    storage.delete(cert_storage.pdf_key(cert.sfzhm))

    kmm_text = "、".join(f"{subject.kmm}{subject.category}" for subject in subjects)
    _record_cert_change(
        cert,
        actor=actor,
        change_type=CertificateChange.TYPE_RECALL,
        subjects=kmm_text,
        content=f"收回证书：{kmm_text}" + (f"（{reason}）" if reason else ""),
        ip=ip,
    )

    previous = "issued" if cert.state == Certificate.STATE_VALID else cert.state
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_REVOKE,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id=cert.id,
        from_state=before[0] if len(before) == 1 else "mixed",
        to_state=CertificateSubject.STATE_REVOKED,
        basis=(reason or kmm_text)[:200],
        detail={
            "姓名": cert.xm,
            "合格证编号": cert.hgz_no,
            "撤证科目": kmm_text,
            "类别": sorted(wanted),
        },
        ip=ip,
    )
    return subjects


# ---------------------------------------------------------------------------
# 实操考核与考核结果公示（M6）
#
# 流程：机构录入（六值结果 + 首考/补考）→ 协会确认 → 生成结果公示 →
# 开始公示 → 公示确认（写证书科目实操结论 + 生成待撤证清单 + 未通过进待补考）
# → 省协会按清单执行撤证（复用 `revoke_subjects`）。
# 公示仍是状态位，不做时间卡点。
# ---------------------------------------------------------------------------
OP_CATEGORIES = {"A", "B"}


def default_op_category(application: Application) -> str:
    """默认带出该报名单在承诺人员里的类别（没有就按 A 类）。"""
    person = (
        PromisePerson.objects.filter(application=application).order_by("-created_at").first()
    )
    return person.category if person else "A"


def _op_parse_score(raw):
    """实操分数可空；填了就必须是 0-100 的数字。"""
    text = (str(raw).strip() if raw is not None else "")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ValidationError("实操分数必须填数字（不填则留空）") from exc
    if not 0 <= value <= 100:
        raise ValidationError("实操分数必须在 0-100 之间")
    return round(value, 2)


@transaction.atomic
def record_op_score(
    *,
    actor,
    application: Application,
    category: str,
    attempt: str,
    result: str,
    exam_date=None,
    score=None,
    exam_place: str = "",
    note: str = "",
    ip: str = "",
) -> OpScore:
    """录入实操考核结果（同一人同科目同类别同轮次只一条，未确认前可改）。

    机构只能给自己单位的人录；省协会（后台账号）可代录任意单位，落库仍记报名单位。
    """
    role = role_for(actor)
    unit = require_unit(actor) if role != "province" else None
    pxbm = application.pxbm
    if unit is not None and pxbm.dwid != unit.dwid:
        raise PermissionDenied(f"{pxbm.xm} 不属于本单位，不能录入实操成绩")
    if application.state != Application.STATE_APPROVED:
        raise ValidationError("报名尚未审核通过，不能录入实操成绩")

    category = (category or "").strip().upper()
    if category not in OP_CATEGORIES:
        raise ValidationError("承诺类别只能是 A 类或 B 类")
    if attempt not in {value for value, _ in OpScore.ATTEMPT_CHOICES}:
        raise ValidationError("考核轮次只能是首考或补考")
    if result not in {value for value, _ in OpScore.RESULT_CHOICES}:
        raise ValidationError("考核结果只能是通过、未通过、缺考、违纪、弃考、参考")
    score_value = _op_parse_score(score)

    existing = (
        OpScore.objects.select_for_update()
        .filter(
            batch=application.batch,
            sfzhm=pxbm.sfzhm or "",
            km_code=pxbm.km_code or "",
            category=category,
            attempt=attempt,
        )
        .first()
    )
    if existing is not None and existing.state == OpScore.STATE_CONFIRMED:
        raise ValidationError("该科目该类别的这一轮成绩已由协会确认，不能再修改")

    fields = {
        "application": application,
        "yyyy": pxbm.yyyy or "",
        "djc": pxbm.djc or "",
        "dwid": pxbm.dwid or "",
        "dwm": pxbm.dwm or "",
        "area_code": pxbm.area_code or "",
        "area_name": pxbm.area_name or "",
        "xm": pxbm.xm or "",
        "xb": pxbm.xb or "",
        "kmm": pxbm.kmm or "",
        "result": result,
        "score": score_value,
        "exam_date": exam_date,
        "exam_place": exam_place[:300],
        "note": note[:200],
        "recorded_by": actor if getattr(actor, "pk", None) else None,
        "state": OpScore.STATE_RECORDED,
    }
    if existing is None:
        record = OpScore.objects.create(
            batch=application.batch,
            sfzhm=pxbm.sfzhm or "",
            km_code=pxbm.km_code or "",
            category=category,
            attempt=attempt,
            **fields,
        )
    else:
        for key, value in fields.items():
            setattr(existing, key, value)
        existing.confirmed_by = None
        existing.confirmed_at = None
        existing.save()
        record = existing

    # 1:1 回写老表口径（通过 1 / 未通过 2 / 其余 0）
    pxbm.op_zt = OpScore.RESULT_TO_OP_ZT.get(result, "0")
    pxbm.save(update_fields=["op_zt"])

    _audit(
        application=application,
        actor=actor,
        action=AuditLog.ACTION_OP_SCORE_RECORD,
        object_type=AuditLog.OBJECT_OP_SCORE,
        object_id=record.id,
        to_state=OpScore.STATE_RECORDED,
        basis=f"{record.kmm}{record.category} {record.get_attempt_display()}",
        detail={
            "姓名": record.xm,
            "结果": record.get_result_display(),
            "轮次": record.get_attempt_display(),
            "回写 pxbm.op_zt": pxbm.op_zt,
            "更新已有记录": existing is not None,
        },
        ip=ip,
    )
    return record


@transaction.atomic
def confirm_op_scores(
    *, actor, batch, km_code: str = "", category: str = "", ip: str = ""
) -> list[OpScore]:
    """协会确认实操成绩：recorded → confirmed，并把报名单阶段推到「实操已考核」。"""
    queryset = OpScore.objects.select_for_update().filter(
        batch=batch, state=OpScore.STATE_RECORDED
    )
    if km_code:
        queryset = queryset.filter(km_code=km_code)
    if category:
        queryset = queryset.filter(category=category)
    scores = list(queryset.select_related("application").order_by("km_code", "category", "xm"))
    if not scores:
        raise ValidationError("没有待确认的实操成绩（机构录入后才会出现在这里）")

    now = timezone.now()
    for score in scores:
        score.state = OpScore.STATE_CONFIRMED
        score.confirmed_by = actor if getattr(actor, "pk", None) else None
        score.confirmed_at = now
        score.save(update_fields=["state", "confirmed_by", "confirmed_at", "updated_at"])

        application = score.application
        from_stage = application.stage if application else ""
        if application is not None and application.stage != Application.STAGE_PRACTICAL:
            application.stage = Application.STAGE_PRACTICAL
            application.save(update_fields=["stage", "updated_at"])
        _audit(
            application=application,
            actor=actor,
            action=AuditLog.ACTION_OP_SCORE_CONFIRM,
            object_type=AuditLog.OBJECT_OP_SCORE,
            object_id=score.id,
            from_state=from_stage,
            to_state=Application.STAGE_PRACTICAL if application else OpScore.STATE_CONFIRMED,
            basis=f"{score.kmm}{score.category} {score.get_attempt_display()}",
            detail={"姓名": score.xm, "结果": score.get_result_display()},
            ip=ip,
        )
    return scores


@transaction.atomic
def generate_op_publicity(*, actor, batch, note: str = "", ip: str = "") -> list[OpPublicity]:
    """把本批次「协会已确认且未公示」的实操成绩按 科目 × 类别 分组生成公示名单。"""
    scores = list(
        OpScore.objects.filter(
            batch=batch, state=OpScore.STATE_CONFIRMED, publicity__isnull=True
        ).order_by("km_code", "category", "xm")
    )
    if not scores:
        raise ValidationError("该批次没有待公示的实操成绩（需先由协会确认成绩）")

    groups: dict[tuple[str, str, str], list[OpScore]] = {}
    for score in scores:
        groups.setdefault((score.km_code, score.kmm, score.category), []).append(score)

    created: list[OpPublicity] = []
    for (km_code, kmm, category), items in groups.items():
        used = OpPublicity.objects.filter(
            yyyy=batch.yyyy or "",
            djc=batch.djc or "",
            km_code=km_code,
            category=category,
        ).count()
        batch_no = f"SJ{batch.yyyy or ''}{batch.djc or ''}-{km_code}{category}-{used + 1:02d}"
        passed = sum(1 for item in items if item.passed)
        publicity = OpPublicity.objects.create(
            batch_no=batch_no,
            batch=batch,
            yyyy=batch.yyyy or "",
            djc=batch.djc or "",
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=OpPublicity.STATE_NONE,
            score_count=len(items),
            pass_count=passed,
            fail_count=len(items) - passed,
            note=note[:200],
            generated_by=actor if getattr(actor, "pk", None) else None,
        )
        OpScore.objects.filter(pk__in=[item.pk for item in items]).update(publicity=publicity)
        _audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_OP_PUBLICITY_GENERATE,
            object_type=AuditLog.OBJECT_OP_PUBLICITY,
            object_id=publicity.id,
            to_state=OpPublicity.STATE_NONE,
            basis=batch_no,
            detail={
                "科目": kmm,
                "类别": category,
                "考核人数": len(items),
                "通过": passed,
                "未通过": len(items) - passed,
            },
            ip=ip,
        )
        created.append(publicity)
    return created


@transaction.atomic
def start_op_publicity(publicity: OpPublicity, *, actor, ip: str = "") -> OpPublicity:
    """未公示 → 公示期（人工点，不判断天数）。"""
    if publicity.state != OpPublicity.STATE_NONE:
        raise ValidationError("只有「未公示」的名单可以开始公示")
    publicity.state = OpPublicity.STATE_PERIOD
    publicity.started_at = timezone.now()
    publicity.save(update_fields=["state", "started_at"])
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_OP_PUBLICITY_START,
        object_type=AuditLog.OBJECT_OP_PUBLICITY,
        object_id=publicity.id,
        from_state=OpPublicity.STATE_NONE,
        to_state=OpPublicity.STATE_PERIOD,
        basis=publicity.batch_no,
        ip=ip,
    )
    return publicity


@transaction.atomic
def confirm_op_publicity(
    publicity: OpPublicity, *, actor, basis: str = "", ip: str = ""
) -> OpPublicity:
    """公示期 → 已公示：写证书科目实操结论、生成待撤证清单、未通过进待补考。"""
    if publicity.state != OpPublicity.STATE_PERIOD:
        raise ValidationError("先点「开始公示」，再点「公示确认」")

    publicity.state = OpPublicity.STATE_PUBLISHED
    publicity.confirmed_by = actor if getattr(actor, "pk", None) else None
    publicity.confirmed_at = timezone.now()
    publicity.save(update_fields=["state", "confirmed_by", "confirmed_at"])

    pending = 0
    for score in publicity.scores.select_related("application").order_by("category", "xm"):
        cert = Certificate.objects.filter(sfzhm=(score.sfzhm or "").upper()).first()
        subject = None
        if cert is not None:
            subject = cert.subjects.filter(
                km_code=score.km_code or "", category=score.category or ""
            ).first()
            if subject is not None and subject.state != CertificateSubject.STATE_REVOKED:
                subject.practical_result = score.get_result_display()[:24]
                subject.save(update_fields=["practical_result", "updated_at"])

        if not score.passed:
            has_subject = subject is not None and subject.state != CertificateSubject.STATE_REVOKED
            OpRecallItem.objects.create(
                publicity=publicity,
                score=score,
                certificate=cert,
                subject=subject,
                xm=score.xm or "",
                sfzhm=score.sfzhm or "",
                dwm=score.dwm or "",
                km_code=score.km_code or "",
                kmm=score.kmm or "",
                category=score.category or "",
                attempt=score.attempt,
                result=score.result,
                state=(
                    OpRecallItem.STATE_PENDING if has_subject else OpRecallItem.STATE_SKIPPED
                ),
                reason="" if has_subject else "没有有效证书科目可撤",
            )
            if has_subject:
                pending += 1

        _audit(
            application=score.application,
            actor=actor,
            action=AuditLog.ACTION_OP_PUBLICITY_CONFIRM,
            object_type=AuditLog.OBJECT_OP_PUBLICITY,
            object_id=publicity.id,
            from_state=OpPublicity.STATE_PERIOD,
            to_state=score.result,
            basis=(basis or publicity.batch_no)[:200],
            detail={
                "公示批次": publicity.batch_no,
                "实操结果": score.get_result_display(),
                "轮次": score.get_attempt_display(),
                "证书编号": cert.hgz_no if cert else "",
            },
            ip=ip,
        )

    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_OP_PUBLICITY_CONFIRM,
        object_type=AuditLog.OBJECT_OP_PUBLICITY,
        object_id=publicity.id,
        from_state=OpPublicity.STATE_PERIOD,
        to_state=OpPublicity.STATE_PUBLISHED,
        basis=(basis or publicity.batch_no)[:200],
        detail={
            "考核人数": publicity.score_count,
            "未通过": publicity.fail_count,
            "待撤证": pending,
        },
        ip=ip,
    )
    return publicity


def op_retake_rows(*, dwid: str = "", area_code: str = "") -> list[OpScore]:
    """实操待补考：已确认、非通过，且同科目同类别还没有通过记录。

    以「人 × 科目 × 类别」的最新口径判断：补考通过后自动从待补考清单消失。
    `area_code` 给地市协会用，按报名人的从业机构地区收敛（与报名/证书同一套口径）。
    """
    queryset = OpScore.objects.filter(state=OpScore.STATE_CONFIRMED)
    if dwid:
        queryset = queryset.filter(dwid=dwid)
    elif area_code:
        queryset = queryset.filter(
            sfzhm__in=Application.objects.filter(
                practice_area_q("pxbm__", area_code)
            ).values_list("pxbm__sfzhm", flat=True)
        )
    rows = list(queryset.order_by("km_code", "category", "xm"))
    passed = {(row.sfzhm.upper(), row.km_code, row.category) for row in rows if row.passed}
    return [
        row
        for row in rows
        if not row.passed and (row.sfzhm.upper(), row.km_code, row.category) not in passed
    ]


@transaction.atomic
def execute_op_recall(
    item: OpRecallItem, *, actor, reason: str = "", ip: str = ""
) -> OpRecallItem:
    """按清单执行撤证：复用 `revoke_subjects`（按类别撤），同证书同类别其余项一起落定。"""
    item = OpRecallItem.objects.select_for_update().select_related("certificate").get(pk=item.pk)
    if item.state != OpRecallItem.STATE_PENDING:
        raise ValidationError("该条不是「待撤证」状态")
    cert = item.certificate
    if cert is None:
        raise ValidationError("该人员没有证书，无法撤证")

    reason = (reason or "").strip() or f"{item.kmm}{item.category}实操{item.get_result_display()}"
    subjects = revoke_subjects(cert, categories=[item.category], actor=actor, reason=reason, ip=ip)

    now = timezone.now()
    OpRecallItem.objects.filter(
        certificate=cert, category=item.category, state=OpRecallItem.STATE_PENDING
    ).update(
        state=OpRecallItem.STATE_REVOKED,
        revoked_by=actor if getattr(actor, "pk", None) else None,
        revoked_at=now,
        reason=reason[:200],
    )
    item.refresh_from_db()
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_OP_RECALL,
        object_type=AuditLog.OBJECT_OP_RECALL,
        object_id=item.id,
        from_state=OpRecallItem.STATE_PENDING,
        to_state=OpRecallItem.STATE_REVOKED,
        basis=reason[:200],
        detail={
            "姓名": item.xm,
            "合格证编号": cert.hgz_no,
            "撤证科目": "、".join(f"{s.kmm}{s.category}" for s in subjects),
            "清单批次": item.publicity.batch_no,
        },
        ip=ip,
    )
    return item


# ---------------------------------------------------------------------------
# 证书变更记录与扫码页（M7）
#
# 口径来自宜搭「证书变更记录」表单 `FORM-73E91A6EB357447E88501189E6CB0732Q9VA`：
# - 类型枚举 18 个（与 `CertificateChange.TYPE_CHOICES` 一一对应）；
# - 主查询键是身份证号，扫码页按变更日期**升序**；
# - `content` 存可读摘要，`CertificateChange.preview` 输出 `{date,type,content}`；
# - 省协会手工新增与 Excel 导入都只落本库，不回写宜搭。
# ---------------------------------------------------------------------------
ID_CARD_PATTERN = re.compile(r"^\d{17}[\dXx]$")

# Excel 导入列名（表头即契约；多余列忽略，缺必需列直接报错）
CHANGE_IMPORT_HEADERS = {
    "姓名": "xm",
    "身份证号": "sfzhm",
    "证书编号": "cert_no",
    "变更类型": "change_type",
    "变更日期": "change_date",
    "变更科目": "subjects",
    "继续教育专业": "edu_major",
    "学分": "credit",
    "原机构": "old_unit",
    "变更机构": "new_unit",
    "原场所": "old_place",
    "变更场所": "new_place",
    "变更内容": "content",
}
CHANGE_IMPORT_REQUIRED = {"身份证号", "变更类型"}

# 宜搭导出的是中文类型，本库存内部 code；导入时按标签反查
CHANGE_TYPE_BY_LABEL = {label: value for value, label in CertificateChange.TYPE_CHOICES}


def _change_type_from_text(text: str) -> str:
    """Excel 里既可能是中文标签（宜搭导出），也可能是内部 code，两种都收。"""
    value = (text or "").strip()
    return CHANGE_TYPE_BY_LABEL.get(value, value)


def _parse_change_date(raw) -> date | None:
    """变更日期：接受 date/datetime、`2026-12-29` 一类文本、毫秒/秒时间戳。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if text.isdigit():
        stamp = int(text)
        if len(text) >= 12:  # 宜搭存毫秒
            stamp //= 1000
        return datetime.fromtimestamp(stamp, tz=timezone.utc).date()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValidationError(f"变更日期格式无法识别：{text}")


def _build_change_content(
    change_type: str,
    *,
    content: str = "",
    old_unit: str = "",
    new_unit: str = "",
    old_place: str = "",
    new_place: str = "",
    edu_major: str = "",
    credit: str = "",
    subjects: str = "",
) -> str:
    """没填内容时按现网「由 X 变更为 Y」口径自动生成摘要。"""
    if content:
        return content
    if change_type in (
        CertificateChange.TYPE_INSTITUTION_NAME,
        CertificateChange.TYPE_UNIT_OVERALL,
        CertificateChange.TYPE_TRANSFER,
        CertificateChange.TYPE_UNIT_MERGE,
        CertificateChange.TYPE_UNIT_SPLIT,
        CertificateChange.TYPE_UNIT_CANCEL,
    ):
        return f"由 {old_unit or '—'} 变更为 {new_unit or '—'}"
    if change_type in (CertificateChange.TYPE_PLACE, CertificateChange.TYPE_BUSINESS_PLACE):
        return f"由 {old_place or '—'} 变更为 {new_place or '—'}"
    if change_type == CertificateChange.TYPE_EDUCATION:
        return f"继续教育：{edu_major}" + (f"（{credit} 学分）" if credit else "")
    if change_type == CertificateChange.TYPE_ADD_SUBJECT:
        return f"增加专业类别：{subjects}"
    if change_type == CertificateChange.TYPE_RESIGN:
        return "离职"
    return dict(CertificateChange.TYPE_CHOICES).get(change_type, "")


def _validate_change_fields(
    change_type: str,
    *,
    new_unit: str = "",
    new_place: str = "",
    edu_major: str = "",
    subjects: str = "",
) -> None:
    """按类型校验必填字段（与宜搭表单的显隐规则一致）。"""
    if (
        change_type
        in (
            CertificateChange.TYPE_INSTITUTION_NAME,
            CertificateChange.TYPE_UNIT_OVERALL,
            CertificateChange.TYPE_TRANSFER,
        )
        and not new_unit
    ):
        raise ValidationError("机构变更类记录必须填「变更机构」")
    if (
        change_type in (CertificateChange.TYPE_PLACE, CertificateChange.TYPE_BUSINESS_PLACE)
        and not new_place
    ):
        raise ValidationError("场所变更类记录必须填「变更场所」")
    if change_type == CertificateChange.TYPE_EDUCATION and not edu_major:
        raise ValidationError("继续教育记录必须填「继续教育专业」")
    if change_type == CertificateChange.TYPE_ADD_SUBJECT and not subjects:
        raise ValidationError("增加专业类别必须填「变更科目」")


@transaction.atomic
def record_cert_change(
    sfzhm: str,
    *,
    actor,
    change_type: str,
    change_date=None,
    xm: str = "",
    cert_no: str = "",
    subjects: str = "",
    edu_major: str = "",
    credit: str = "",
    old_unit: str = "",
    new_unit: str = "",
    old_place: str = "",
    new_place: str = "",
    content: str = "",
    source: str = CertificateChange.SOURCE_MANUAL,
    ip: str = "",
) -> CertificateChange:
    """省协会手工新增一条变更记录（证书必须已存在）。"""
    value = (sfzhm or "").strip().upper()
    if not ID_CARD_PATTERN.match(value):
        raise ValidationError("身份证号必须是 18 位（末位可为 X）")
    if change_type not in dict(CertificateChange.TYPE_CHOICES):
        raise ValidationError("变更类型必须是宜搭表单里的 18 种之一")
    _validate_change_fields(
        change_type,
        new_unit=new_unit,
        new_place=new_place,
        edu_major=edu_major,
        subjects=subjects,
    )

    cert = Certificate.objects.select_for_update().filter(sfzhm=value).first()
    if cert is None:
        raise ValidationError("该身份证还没有证书，变更记录只能登记在已有证书上")

    text = _build_change_content(
        change_type,
        content=content,
        old_unit=old_unit,
        new_unit=new_unit,
        old_place=old_place,
        new_place=new_place,
        edu_major=edu_major,
        credit=credit,
        subjects=subjects,
    )
    return _record_cert_change(
        cert,
        actor=actor,
        change_type=change_type,
        subjects=subjects,
        content=text,
        edu_major=edu_major,
        credit=credit,
        old_unit=old_unit,
        new_unit=new_unit,
        old_place=old_place,
        new_place=new_place,
        change_date=_parse_change_date(change_date),
        source=source,
        ip=ip,
    )


def cert_change_rows(sfzhm: str = "", *, limit: int = 500, certificates=None):
    """按身份证取变更记录：命中时按变更日期升序；未填身份证看最近 200 条。

    `certificates` 传入可见范围（机构侧按本单位收敛），在切片前收窄。
    """
    queryset = CertificateChange.objects.select_related("certificate")
    if certificates is not None:
        queryset = queryset.filter(certificate__in=certificates)
    value = (sfzhm or "").strip().upper()
    if value:
        return queryset.filter(sfzhm=value).order_by("change_date", "created_at")
    return queryset.order_by("-change_date", "-created_at")[:limit]


def import_cert_changes(payload: bytes, *, actor, ip: str = "") -> dict:
    """Excel 导入变更记录：逐行校验，成功行落库，失败行带行号返回。

    表头即契约（见 `CHANGE_IMPORT_HEADERS`），必需列「身份证号」「变更类型」。
    """
    from io import BytesIO

    from openpyxl import load_workbook

    if not payload:
        raise ValidationError("请选择要导入的 Excel 文件（.xlsx）")
    if len(payload) > settings.UPLOAD_MATERIAL_MAX_BYTES:
        raise ValidationError(
            f"Excel 文件不能超过 {settings.UPLOAD_MATERIAL_MAX_BYTES // (1024 * 1024)} MB"
        )
    try:
        book = load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - 统一成用户可读文案
        raise ValidationError("Excel 解析失败，请确认是 .xlsx 文件") from exc
    sheet = book.active
    rows = sheet.iter_rows(values_only=True)

    header = None
    for raw in rows:
        cells = [str(cell).strip() if cell is not None else "" for cell in raw]
        if any(cells):
            header = cells
            break
    if header is None:
        raise ValidationError("Excel 是空的，第一行需要是表头")
    missing = CHANGE_IMPORT_REQUIRED - set(header)
    if missing:
        raise ValidationError("Excel 缺少必需列：" + "、".join(sorted(missing)))

    index_of = {
        CHANGE_IMPORT_HEADERS[name]: position
        for position, name in enumerate(header)
        if name in CHANGE_IMPORT_HEADERS
    }

    def _cell(cells, key: str) -> str:
        position = index_of.get(key)
        if position is None or position >= len(cells):
            return ""
        value = cells[position]
        if value is None:
            return ""
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d")
        return str(value).strip()

    created: list[CertificateChange] = []
    errors: list[str] = []
    for number, raw in enumerate(rows, start=2):
        cells = list(raw or ())
        if not any(str(cell).strip() for cell in cells if cell is not None):
            continue
        try:
            with transaction.atomic():
                change = record_cert_change(
                    _cell(cells, "sfzhm"),
                    actor=actor,
                    change_type=_change_type_from_text(_cell(cells, "change_type")),
                    change_date=_cell(cells, "change_date"),
                    xm=_cell(cells, "xm"),
                    cert_no=_cell(cells, "cert_no"),
                    subjects=_cell(cells, "subjects"),
                    edu_major=_cell(cells, "edu_major"),
                    credit=_cell(cells, "credit"),
                    old_unit=_cell(cells, "old_unit"),
                    new_unit=_cell(cells, "new_unit"),
                    old_place=_cell(cells, "old_place"),
                    new_place=_cell(cells, "new_place"),
                    content=_cell(cells, "content"),
                    source=CertificateChange.SOURCE_YIDA,
                    ip=ip,
                )
        except ValidationError as exc:
            errors.append(f"第 {number} 行：{'；'.join(exc.messages)}")
        else:
            created.append(change)

    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_CHANGE,
        object_type=AuditLog.OBJECT_CERT_CHANGE,
        object_id="",
        basis="Excel 导入变更记录",
        detail={"成功": len(created), "失败": len(errors), "首条错误": errors[0] if errors else ""},
        ip=ip,
    )
    return {"ok": len(created), "failed": len(errors), "errors": errors, "created": created}


# ---------------------------------------------------------------------------
# 继续教育批次与一键批量换证（M8，M9 改为科目粒度）
#
# 现网链路是「Excel 名单 → 脚本换证 → redis 队列出 PDF」三段人工操作；
# 这里收敛为一个批次任务：建批次 → 按**上一版培训证科目**报名 →
# 登记培训结果（五值）→ 一键批量换证（只转本批完成的科目，沿用编号/版本、
# 写「继续教育」变更记录、只渲染当代科目重出 PDF），明细逐科目落库，失败可重试。
#
# M9 返工口径（宜搭 D943「证书编号」非空 = 上一版培训证的人员科目）：
# - 候选是科目行，不是人：同一人还有未转换科目就还在名单里，不因已有新证剔除；
# - 换证只转本批「完成」的科目，未完成科目留在培训证侧，**禁止整证换证**；
# - 老专业按 `legacy_major` 映射成现行专业，映射不到（已取消/未识别）不换证。
#
# 对外 `GET /api/v1/association/gen_single_certificate` 行为不变。
# ---------------------------------------------------------------------------
EDU_RESULTS = {value for value, _ in EduEnrollment.RESULT_CHOICES}

# 批次状态只能按 未开放 → 报名中 → 已截止 推进；已截止可重新开放补报
EDU_STATE_TRANSITIONS = {
    EduBatch.STATE_DRAFT: {EduBatch.STATE_ENROLLING},
    EduBatch.STATE_ENROLLING: {EduBatch.STATE_CLOSED},
    EduBatch.STATE_CLOSED: {EduBatch.STATE_ENROLLING},
}


def _next_edu_batch_no(yyyy: str) -> str:
    """批次号 `JXJY<年度>-<两位序号>`（继续教育缩写，与公示批次号区分）。"""
    prefix = f"JXJY{yyyy}"
    seq = 1
    for code in EduBatch.objects.filter(batch_no__startswith=prefix).values_list(
        "batch_no", flat=True
    ):
        tail = code[len(prefix):].lstrip("-")
        if tail.isdigit():
            seq = max(seq, int(tail) + 1)
    return f"{prefix}-{seq:02d}"


@transaction.atomic
def create_edu_batch(*, actor, title: str = "", yyyy: str = "", major: str = "", note: str = "", ip: str = "") -> EduBatch:
    """建继续教育批次（默认「未开放报名」）。"""
    year = (yyyy or str(timezone.localdate().year)).strip()
    if not (len(year) == 4 and year.isdigit()):
        raise ValidationError("年度必须是 4 位数字，如 2026")
    batch = EduBatch.objects.create(
        batch_no=_next_edu_batch_no(year),
        yyyy=year,
        title=(title or f"{year} 年继续教育").strip()[:120],
        major=(major or "").strip()[:60],
        note=(note or "").strip()[:200],
        created_by=actor if getattr(actor, "pk", None) else None,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_BATCH_CREATE,
        object_type=AuditLog.OBJECT_EDU_BATCH,
        object_id=batch.id,
        to_state=batch.state,
        basis=batch.batch_no,
        detail={"名称": batch.title, "年度": batch.yyyy, "默认专业": batch.major},
        ip=ip,
    )
    return batch


@transaction.atomic
def set_edu_batch_state(batch: EduBatch, state: str, *, actor, ip: str = "") -> EduBatch:
    """批次状态推进：未开放 → 报名中 → 已截止（已截止可重新开放补报）。"""
    if state not in {value for value, _ in EduBatch.STATE_CHOICES}:
        raise ValidationError("批次状态不合法")
    allowed = EDU_STATE_TRANSITIONS.get(batch.state, set())
    if state not in allowed:
        raise ValidationError(
            f"批次不能从「{batch.get_state_display()}」直接变为「"
            + dict(EduBatch.STATE_CHOICES)[state]
            + "」"
        )
    from_state = batch.state
    batch.state = state
    now = timezone.now()
    if state == EduBatch.STATE_ENROLLING:
        batch.opened_at = batch.opened_at or now
        batch.closed_at = None
    else:
        batch.closed_at = now
    batch.save(update_fields=["state", "opened_at", "closed_at"])
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_BATCH_STATE,
        object_type=AuditLog.OBJECT_EDU_BATCH,
        object_id=batch.id,
        from_state=from_state,
        to_state=state,
        basis=batch.batch_no,
        detail={"名称": batch.title},
        ip=ip,
    )
    return batch


# ---------------------------------------------------------------------------
# 来源链路查询（老科目 → 当代科目）
# ---------------------------------------------------------------------------
def legacy_subject_targets(subject: CertificateSubject) -> list[str]:
    """一条培训证科目能换成的合格证科目（一对三时为三个，已取消返回空）。"""
    if subject.deprecated or subject.kind != CertificateSubject.KIND_PREV:
        return []
    return legacy_major.normalize_major(subject.legacy_major or subject.kmm)


def converted_targets(subject: CertificateSubject) -> set[str]:
    """这条老科目已经换出来的目标科目（读派生行；「检测」后缀写法按容错比对）。"""
    done: set[str] = set()
    for row in subject.derived_subjects.all():
        for name in {row.kmm, legacy_major.strip_suffix(row.kmm)}:
            if name:
                done.add(name)
    return done


def legacy_subjects(prev_cert_no: str):
    """按**上一版培训证编号**查老科目行（一个编号对多个科目）。"""
    return (
        CertificateSubject.objects.filter(prev_cert_no=(prev_cert_no or "").strip())
        .select_related("certificate")
        .prefetch_related("derived_subjects")
        .order_by("legacy_major", "kmm")
    )


def current_subjects(hgz_no: str):
    """按**合格证编号**查当代科目（新培训发证 + 继续教育换证）。"""
    return (
        CertificateSubject.objects.filter(
            certificate__hgz_no=(hgz_no or "").strip(),
            prev_cert_no="",
            kind__in=(CertificateSubject.KIND_CERT, CertificateSubject.KIND_RENEW),
        )
        .select_related("certificate", "source_subject")
        .order_by("kmm", "category")
    )


def batch_converted_subjects(batch: EduBatch):
    """按**批次**查这批换了哪些当代科目（`converted_batch` 指回批次）。"""
    return (
        CertificateSubject.objects.filter(
            converted_batch=batch, prev_cert_no="", kind=CertificateSubject.KIND_RENEW
        )
        .select_related("certificate", "source_subject")
        .order_by("certificate__xm", "kmm")
    )


def conversion_chain(subject: CertificateSubject) -> dict:
    """一条老科目的换证链路：可选目标 / 已换出的当代科目 / 转换时间与批次。"""
    return {
        "legacy": subject,
        "targets": legacy_subject_targets(subject),
        "converted": converted_targets(subject),
        "derived": list(subject.derived_subjects.select_related("converted_batch").order_by("kmm")),
        "converted_at": subject.converted_at,
        "converted_batch": subject.converted_batch,
        "deprecated": subject.deprecated,
    }


def edu_candidates(batch: EduBatch, keyword: str = "", *, limit: int = 500) -> list[dict]:
    """报名候选 = 培训证科目 × **可选合格证科目**（一行一个可选项）。

    口径：
    - 只有培训证这一代（`kind=prev`）参与换证，更早的合格证（2007–2017）与上岗证不进候选；
    - 一条培训证科目对多个合格证科目时**不自动展开成换证结果**，而是列成多个可选项，
      报名时自选，报 1 个或 3 个都行；
    - 已换出的目标科目、本批次已报的目标科目不再出现在可选项里；
    - 新标准已取消（05 建筑智能化）的行打标记后不参与候选；
    - 只要还有可选目标，这个人就还在名单里（已有新证也不剔除）。
    """
    queryset = (
        CertificateSubject.objects.filter(
            kind=CertificateSubject.KIND_PREV,
            prev_cert_no__gt="",
            deprecated=False,
            certificate__state=Certificate.STATE_VALID,
        )
        .select_related("certificate")
        .prefetch_related("derived_subjects")
        .order_by("certificate__xm", "legacy_major")
    )
    text = (keyword or "").strip()
    if text:
        queryset = queryset.filter(
            Q(certificate__xm__icontains=text)
            | Q(certificate__sfzhm__icontains=text)
            | Q(prev_cert_no__icontains=text)
            | Q(legacy_major__icontains=text)
            | Q(kmm__icontains=text)
        )

    taken = {(row.subject_id, legacy_major.strip_suffix(row.target_major)) for row in batch.enrollments.all()}
    rows: list[dict] = []
    for subject in queryset:
        done = converted_targets(subject)
        for name in legacy_subject_targets(subject):
            if name in done or (subject.id, name) in taken:
                continue
            rows.append({"subject": subject, "target": name, "converted": sorted(done)})
            if len(rows) >= limit:
                return rows
    return rows


def _normalize_picks(picks) -> list[tuple[str, str]]:
    """报名入参归一：(科目ID, 目标专业)；也接受只给 ID（一对一科目可自动定目标）。"""
    pairs: list[tuple[str, str]] = []
    for pick in picks or []:
        if isinstance(pick, dict):
            subject_id, target = pick.get("subject_id"), pick.get("target_major")
        elif isinstance(pick, (tuple, list)):
            subject_id, target = (list(pick) + ["", ""])[:2]
        else:
            subject_id, target = pick, ""
        subject_id = str(subject_id or "").strip()
        pair = (subject_id, str(target or "").strip())
        if subject_id and pair not in pairs:
            pairs.append(pair)
    return pairs


@transaction.atomic
def enroll_edu(batch: EduBatch, picks, *, actor, major: str = "", ip: str = "") -> dict:
    """按「老科目 + 目标专业」批量报名；一对多科目必须选目标。

    同一人在同一批次可以有多条报名（一个目标专业一条），换证时互不影响。
    """
    if batch.state != EduBatch.STATE_ENROLLING:
        raise ValidationError("批次不在「报名中」，请先开放报名")
    pairs = _normalize_picks(picks)
    if not pairs:
        raise ValidationError("请先勾选要报名的科目")

    subjects = {
        row.id: row
        for row in CertificateSubject.objects.select_related("certificate").filter(
            id__in=[subject_id for subject_id, _ in pairs]
        )
    }
    if not subjects:
        raise ValidationError("勾选的科目都不存在")

    created: list[EduEnrollment] = []
    skipped = 0
    for subject_id, target in pairs:
        subject = subjects.get(subject_id)
        if subject is None or subject.kind != CertificateSubject.KIND_PREV or subject.deprecated:
            skipped += 1
            continue
        options = legacy_subject_targets(subject)
        if not options:
            skipped += 1
            continue
        old_name = subject.legacy_major or subject.kmm
        if not target:
            if len(options) != 1:
                raise ValidationError(
                    f"科目「{old_name}」有 {len(options)} 个可选目标专业，报名前必须选一个"
                )
            target = options[0]
        if target not in options:
            raise ValidationError(f"目标专业「{target}」不在「{old_name}」的可选范围内")
        if any(legacy_major.same_major(row.kmm, target) for row in subject.derived_subjects.all()):
            skipped += 1
            continue

        cert = subject.certificate
        enrollment, is_new = EduEnrollment.objects.get_or_create(
            batch=batch,
            subject=subject,
            target_major=target,
            defaults={
                "certificate": cert,
                "sfzhm": cert.sfzhm,
                "xm": cert.xm,
                "hgz_no": subject.prev_cert_no,
                "major": (major or batch.major or target)[:60],
                "enrolled_by": actor if getattr(actor, "pk", None) else None,
            },
        )
        if is_new:
            created.append(enrollment)
        else:
            skipped += 1

    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_ENROLL,
        object_type=AuditLog.OBJECT_EDU_BATCH,
        object_id=batch.id,
        to_state=batch.state,
        basis=batch.batch_no,
        detail={
            "新增科目": len(created),
            "跳过": skipped,
            "姓名": [row.xm for row in created][:20],
            "上一版科目": [row.subject_name for row in created][:20],
            "目标专业": [row.target_major for row in created][:20],
            "继续教育专业": (major or batch.major or ""),
        },
        ip=ip,
    )
    return {"created": created, "skipped": skipped}


@transaction.atomic
def record_edu_result(
    enrollment: EduEnrollment,
    *,
    actor,
    result: str,
    credit: str = "",
    trained_at=None,
    note: str = "",
    ip: str = "",
) -> EduEnrollment:
    """登记继续教育培训结果（宜搭 `selectField_lol5numl` 五值），按科目登记。"""
    if result not in EDU_RESULTS:
        raise ValidationError("培训结果只能是未培训 / 完成 / 未完成 / 缺堂 / 违纪")
    from_state = enrollment.state
    enrollment.result = result
    enrollment.credit = (credit or "").strip()[:20]
    enrollment.note = (note or "").strip()[:200]
    if result == EduEnrollment.RESULT_UNTRAINED:
        enrollment.state = EduEnrollment.STATE_ENROLLED
        enrollment.trained_at = None
    else:
        enrollment.state = EduEnrollment.STATE_TRAINED
        enrollment.trained_at = _parse_change_date(trained_at) or timezone.localdate()
    enrollment.save(
        update_fields=["result", "credit", "note", "state", "trained_at", "updated_at"]
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_RESULT,
        object_type=AuditLog.OBJECT_EDU_BATCH,
        object_id=enrollment.batch_id,
        from_state=from_state,
        to_state=enrollment.state,
        basis=f"{enrollment.xm} {enrollment.get_result_display()}",
        detail={
            "批次": enrollment.batch.batch_no,
            "姓名": enrollment.xm,
            "科目": enrollment.subject_name,
            "培训结果": enrollment.get_result_display(),
            "学分": enrollment.credit,
        },
        ip=ip,
    )
    return enrollment


def _current_subject(
    cert: Certificate,
    name: str,
    *,
    now,
    source_subject: CertificateSubject | None = None,
    batch: EduBatch | None = None,
) -> tuple[CertificateSubject, bool]:
    """生成/复用一条**换证**科目行（无 A/B 类别），并把来源链路补上。

    同名科目若已有当代行（A/B 新证行或早前换证行），直接复用那一行、保留它的类别，
    不再建重复行；「检测」后缀写法按容错比对（早期换证遗留）。

    已撤证的行**不复活**：撤证是终态，换证不能把它拉回「已发证」。
    A/B 两行都在时按「已发证且未撤证」判定，判不出唯一一行就报错，不猜。
    """
    rows = [
        row
        for row in CertificateSubject.objects.select_for_update().filter(
            certificate=cert, prev_cert_no=""
        )
        if legacy_major.same_major(row.kmm, name)
    ]
    alive = [row for row in rows if row.state != CertificateSubject.STATE_REVOKED]
    row = None
    if alive:
        # 换证行优先；没有换证行才看新培训发的 A/B 行
        pool = [item for item in alive if item.kind == CertificateSubject.KIND_RENEW] or alive
        if len(pool) > 1:
            issued = [item for item in pool if item.state == CertificateSubject.STATE_ISSUED]
            if len(issued) == 1:
                pool = issued
        if len(pool) == 1:
            row = pool[0]
        else:
            detail = "、".join(
                f"{item.display_name or item.kmm}（{item.get_state_display()}）" for item in pool
            )
            raise ValidationError(
                f"科目「{name}」在证书上有多条当代科目行（{detail}），"
                "判不出该落到哪一行，请先人工核对证书记录"
            )
    if row is None:
        if rows:
            raise ValidationError(
                f"科目「{name}」在证书上已撤证，换证不能恢复已撤科目；如需重发请走发证流程"
            )
        row = CertificateSubject.objects.create(
            certificate=cert,
            km_code="",
            kmm=name,
            category="",
            kind=CertificateSubject.KIND_RENEW,
            state=CertificateSubject.STATE_ISSUED,
            source=CertificateSubject.SOURCE_RENEW,
            issued_at=now,
            source_subject=source_subject,
            converted_batch=batch,
        )
        return row, True

    row, _changed = transition_certificate_subject(
        row,
        CERT_ACTION_RENEW,
        now=now,
        # 换证行才改来源；新培训发的 A/B 行保留它自己的来源
        source=(
            ""
            if row.kind == CertificateSubject.KIND_CERT
            else CertificateSubject.SOURCE_RENEW
        ),
    )
    fields: list[str] = []
    if source_subject is not None and row.source_subject_id is None:
        row.source_subject = source_subject
        fields.append("source_subject")
    if batch is not None:
        row.converted_batch = batch
        fields.append("converted_batch")
    if fields:
        row.save(update_fields=fields + ["updated_at"])
    return row, False


@transaction.atomic
def convert_edu_subject(enrollment: EduEnrollment, *, actor, ip: str = "") -> list[CertificateSubject]:
    """按报名选定的**目标专业**换证（科目级换证，不整证换、不批量展开）。

    - 只生成 `enrollment.target_major` 这一条当代科目行，新行 `source_subject` 指回老科目行、
      `converted_batch` 指回本批次；
    - 老行原样保留，只补 `converted_at` / `converted_batch` 两个转换标记；
    - 同一人同一批次只累加一次换证次数；编号与版本都不动（沿用原证书编号）。
    """
    enrollment = EduEnrollment.objects.select_related("certificate").get(pk=enrollment.pk)
    if not enrollment.subject_id:
        raise ValidationError("报名记录没有对应科目，不能换证")
    subject = CertificateSubject.objects.select_for_update().get(pk=enrollment.subject_id)
    if not subject.prev_cert_no:
        raise ValidationError("只能按科目换证：该科目不是上一版培训证科目，禁止整证换证")

    old_name = subject.legacy_major or subject.kmm
    options = legacy_subject_targets(subject)
    if subject.deprecated:
        raise ValidationError(f"科目「{old_name}」新标准已取消，换证直接跳过")
    if not options:
        raise ValidationError(f"科目「{old_name}」识别不了对应的合格证科目，不能换证")
    target = (enrollment.target_major or "").strip()
    if not target:
        raise ValidationError(f"科目「{old_name}」的报名没有指定目标专业，不能换证")
    if target not in options:
        raise ValidationError(f"目标专业「{target}」不在「{old_name}」的可选范围内，不能换证")
    if any(legacy_major.same_major(row.kmm, target) for row in subject.derived_subjects.all()):
        raise ValidationError(
            f"科目「{old_name}」的目标专业「{target}」已换证，不能重复换证"
        )

    cert = Certificate.objects.select_for_update().get(pk=subject.certificate_id)
    now = timezone.now()
    first_in_batch = not CertificateSubject.objects.filter(
        certificate=cert,
        converted_batch=enrollment.batch_id,
        kind=CertificateSubject.KIND_RENEW,
    ).exists()

    row, _created = _current_subject(
        cert,
        target,
        now=now,
        source_subject=subject,
        batch=enrollment.batch,
    )

    if subject.converted_at is None:
        subject.converted_at = now
    subject.converted_batch = enrollment.batch
    subject.save(update_fields=["converted_at", "converted_batch", "updated_at"])

    if first_in_batch:
        cert.renew_count += 1
    # 证书状态已由状态机按科目行收敛，这里只累计换证次数
    cert.save(update_fields=["renew_count", "updated_at"])

    done = sorted(converted_targets(subject))
    _record_cert_change(
        cert,
        actor=actor,
        change_type=CertificateChange.TYPE_EDUCATION,
        subjects=target,  # 换证科目不分 A/B 类，直接写科目名
        edu_major=enrollment.major,
        credit=enrollment.credit,
        content=(
            f"继续教育换证：{old_name} → {target}"
            f"（第 {len(done)}/{len(options)} 个目标专业，无专业类别）"
            + (f"（{enrollment.credit} 学分）" if enrollment.credit else "")
            + f"；沿用编号 {cert.hgz_no}"
        ),
        ip=ip,
    )
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_CERT_RENEW,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id=cert.id,
        basis=cert.hgz_no,
        detail={
            "姓名": cert.xm,
            "上一版培训证编号": subject.prev_cert_no,
            "上一版科目": old_name,
            "目标专业": target,
            "已换目标": done,
            "可选目标": options,
            "批次": enrollment.batch.batch_no,
            "换证次数": cert.renew_count,
        },
        ip=ip,
    )
    return [row]


# ---------------------------------------------------------------------------
# 上一版培训证科目灌入（演练 / 正式切换按宜搭 D943 同口径迁入）
# ---------------------------------------------------------------------------
def is_d943_converted_row(row: dict) -> bool:
    """宜搭 D943 行识别：**合格证编号 / 专业类别 / 证书编号** 任一非空即为换证后的行。

    待换证的培训证行特征是：姓名、身份证、专业名称、换证日期有值，
    合格证编号 / 专业类别 / 证书编号三项为空。迁入时按此过滤，避免把已换证的行再灌一遍。
    """
    return any((row.get(key) or "").strip() for key in ("hgz_no", "category", "cert_no"))


@transaction.atomic
def import_prev_subjects(persons, *, actor=None, ip: str = "") -> dict:
    """把上一版培训证人员灌成「旧科目行」（`prev_cert_no` 非空）。

    `persons` 每项：`sfzhm` / `xm` / `prev_cert_no`（= 宜搭 D943「证书编号」）/
    `dwm` / `dwid` / `area_code` / `area_name` / `issue_date` / `subjects`
    （整格文本或列表，可含顿号）。

    一条培训证科目只建**一行**（一对三的目标科目在报名时自选，不在这里展开）；
    新标准已取消的科目（05 建筑智能化）也落一行、打 `deprecated` 标记，但不进候选；
    识别不了的老科目不入库，只在返回值里计数。
    """
    people = 0
    created = 0
    existing = 0
    skipped = 0
    deprecated_count = 0
    errors: list[str] = []

    for person in persons:
        sfzhm = (person.get("sfzhm") or "").strip().upper()
        prev_no = (person.get("prev_cert_no") or "").strip()
        if not sfzhm or not prev_no:
            skipped += 1
            errors.append(f"{person.get('xm') or sfzhm or '（空）'}：缺少身份证号或上一版培训证编号")
            continue
        if is_d943_converted_row(person):
            skipped += 1
            errors.append(
                f"{person.get('xm') or sfzhm}：已有合格证编号/专业类别/证书编号，属换证后行，跳过"
            )
            continue

        raw = person.get("subjects") or []
        raw_names = legacy_major.split_majors(raw) if isinstance(raw, str) else list(raw)
        # 一条培训证科目只建一行（一对三不展开：目标科目在报名时自选）
        names: list[str] = []
        for item in raw_names:
            canonical = legacy_major.canonical_major(item)
            if not canonical and not legacy_major.is_deprecated(item):
                skipped += 1
                continue
            if item not in names:
                names.append(item)
        if not names:
            continue

        cert = Certificate.objects.select_for_update().filter(sfzhm=sfzhm).first()
        if cert is None:
            if Certificate.objects.filter(hgz_no=prev_no).exists():
                skipped += 1
                errors.append(f"{person.get('xm') or sfzhm}：证号 {prev_no} 已被其他证书占用")
                continue
            cert = Certificate.objects.create(
                sfzhm=sfzhm,
                xm=(person.get("xm") or "")[:32],
                dwid=(person.get("dwid") or "")[:36],
                dwm=(person.get("dwm") or "")[:300],
                area_code=(person.get("area_code") or "")[:2],
                area_name=(person.get("area_name") or "")[:36],
                # 老系统单一单位：从业机构先取主体同值，等宜搭从业字段覆盖
                practice_unit_name=(person.get("dwm") or "")[:300],
                practice_area_code=(person.get("area_code") or "")[:2],
                practice_area_name=(person.get("area_name") or "")[:36],
                unit=unit_by_dwid(person.get("dwid") or ""),
                hgz_no=prev_no,
                cert_no=prev_no,
                source=Certificate.SOURCE_LEGACY,
                note="上一版培训证迁入",
            )
        people += 1

        issued_at = timezone.now()
        issue_day = _parse_change_date(person.get("issue_date"))
        if issue_day:
            issued_at = timezone.make_aware(
                datetime.combine(issue_day, datetime.min.time())
            )
        for old_name in names:
            deprecated = legacy_major.is_deprecated(old_name)
            _row, is_new = CertificateSubject.objects.get_or_create(
                certificate=cert,
                prev_cert_no=prev_no,
                km_code="",
                kmm=old_name[:60],
                category="",
                kind=CertificateSubject.KIND_PREV,
                defaults={
                    "legacy_major": old_name[:60],
                    "state": CertificateSubject.STATE_ISSUED,
                    "source": CertificateSubject.SOURCE_LEGACY,
                    "issued_at": issued_at,
                    "deprecated": deprecated,
                    "note": (
                        "上一版培训证科目：新标准已取消，不换证"
                        if deprecated
                        else "上一版培训证科目（待继续教育换证）"
                    ),
                },
            )
            if deprecated:
                deprecated_count += 1
            if is_new:
                created += 1
            else:
                existing += 1

    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_LEGACY_IMPORT,
        object_type=AuditLog.OBJECT_CERTIFICATE,
        object_id="",
        basis="上一版培训证科目迁入",
        detail={
            "人数": people,
            "新增科目": created,
            "已存在": existing,
            "已取消": deprecated_count,
            "跳过": skipped,
            "错误": errors[:10],
        },
        ip=ip,
    )
    return {
        "people": people,
        "created": created,
        "existing": existing,
        "deprecated": deprecated_count,
        "skipped": skipped,
        "errors": errors,
    }


def _refresh_edu_task(task: EduTask) -> EduTask:
    success = task.items.filter(state=EduTaskItem.STATE_SUCCESS).count()
    failed = task.items.filter(state=EduTaskItem.STATE_FAILED).count()
    pending = task.items.filter(state=EduTaskItem.STATE_PENDING).count()
    task.success = success
    task.failed = failed
    if pending:
        task.state = EduTask.STATE_RUNNING
    elif failed and success:
        task.state = EduTask.STATE_PARTIAL
    elif failed:
        task.state = EduTask.STATE_FAILED
    else:
        task.state = EduTask.STATE_SUCCESS
    task.finished_at = None if pending else timezone.now()
    task.save(update_fields=["state", "success", "failed", "finished_at"])
    return task


# 批量换证的批次大小：每处理这么多条就刷新一次任务进度，
# 事务也按条提交，不把整批几百人锁在同一个长事务里。
EDU_RENEW_CHUNK = 50


def _edu_item_converted(item: EduTaskItem) -> bool:
    """该明细的目标专业是否已经换过证（重试时据此跳过换证，只补 PDF）。"""
    enrollment = (
        EduEnrollment.objects.select_related("subject")
        .filter(pk=item.enrollment_id)
        .first()
    )
    if enrollment is None or not enrollment.subject_id or not enrollment.target_major:
        return False
    return any(
        legacy_major.same_major(row.kmm, enrollment.target_major)
        for row in enrollment.subject.derived_subjects.all()
    )


def _process_edu_item(item: EduTaskItem, *, task: EduTask, actor, ip: str = "") -> None:
    """单条科目明细：先换证（独立短事务），再重出 PDF（不占事务）。

    PDF 要起 soffice、上传要等对象存储，耗时可到几十秒；放在换证事务里会让整批
    在数据库侧长时间持锁，且上传成功而事务回滚时文件已经落地、库却没改。
    所以换证先提交，再渲染上传：PDF 失败只记失败明细，重试时跳过已换过的科目。
    """
    item.attempts += 1
    try:
        if not _edu_item_converted(item):
            with transaction.atomic():
                enrollment = EduEnrollment.objects.select_related("certificate").get(
                    pk=item.enrollment_id
                )
                convert_edu_subject(enrollment, actor=actor, ip=ip)
    except ValidationError as exc:
        item.state = EduTaskItem.STATE_FAILED
        item.error = "；".join(exc.messages)[:200]
        item.save(update_fields=["state", "attempts", "error"])
        return
    except Exception as exc:  # noqa: BLE001 - 明细失败要落原因，不能中断整批
        item.state = EduTaskItem.STATE_FAILED
        item.error = f"换证异常：{exc.__class__.__name__}"[:200]
        item.save(update_fields=["state", "attempts", "error"])
        return

    try:
        cert = Certificate.objects.get(pk=item.certificate_id)
        pdf = cert_pdf.render_certificate_pdf(cert)
        cert_storage.get_storage().put(cert_storage.pdf_key(cert.sfzhm), pdf)
    except cert_pdf.CertificateError as exc:
        item.state = EduTaskItem.STATE_FAILED
        item.error = f"换证已落库，证书 PDF 未重出：{exc}"[:200]
        item.save(update_fields=["state", "attempts", "error"])
        return
    except Exception as exc:  # noqa: BLE001 - 同上，落原因后可重试
        item.state = EduTaskItem.STATE_FAILED
        item.error = f"换证已落库，证书 PDF 上传失败：{exc.__class__.__name__}"[:200]
        item.save(update_fields=["state", "attempts", "error"])
        return

    renewed_at = timezone.now()
    item.state = EduTaskItem.STATE_SUCCESS
    item.error = ""
    item.renewed_at = renewed_at
    item.save(update_fields=["state", "attempts", "error", "renewed_at"])
    EduEnrollment.objects.filter(pk=item.enrollment_id).update(
        renewed_at=renewed_at, renewed_task=task
    )


def _run_edu_items(task: EduTask, *, actor, ip: str = "") -> None:
    """按 `EDU_RENEW_CHUNK` 分批跑待处理明细，每批结束刷新一次任务进度。"""
    item_ids = list(
        task.items.filter(state=EduTaskItem.STATE_PENDING).values_list("id", flat=True)
    )
    for start in range(0, len(item_ids), EDU_RENEW_CHUNK):
        chunk = item_ids[start : start + EDU_RENEW_CHUNK]
        for item in (
            task.items.select_related("enrollment", "certificate")
            .filter(id__in=chunk)
            .order_by("xm")
        ):
            _process_edu_item(item, task=task, actor=actor, ip=ip)
        _refresh_edu_task(task)
    _refresh_edu_task(task)


def run_edu_renewal(batch: EduBatch, *, actor, ip: str = "") -> EduTask:
    """一键批量换证：本批「结果=完成」且尚未转换的**科目**逐条换证并重出 PDF。

    未完成 / 缺堂 / 违纪的科目不换，继续留在培训证侧，下次批次再报名。
    不套整批事务：每条明细自己短事务提交，PDF 在提交后才渲染上传（见 `_process_edu_item`）。
    """
    if batch.state == EduBatch.STATE_DRAFT:
        raise ValidationError("批次还没开放报名，不能换证")
    pending = list(
        batch.enrollments.filter(
            result=EduEnrollment.RESULT_DONE,
            renewed_at__isnull=True,
            subject__prev_cert_no__gt="",
        )
        .select_related("certificate", "subject")
        .order_by("xm", "target_major")
    )
    # 只换「报了名 + 已完成 + 这个目标科目还没换过」的科目
    targets = [
        enrollment
        for enrollment in pending
        if enrollment.target_major
        and not any(
            legacy_major.same_major(row.kmm, enrollment.target_major)
            for row in enrollment.subject.derived_subjects.all()
        )
    ]
    if not targets:
        raise ValidationError("没有可换证的科目（需培训结果=完成、已选目标专业且尚未转换）")

    task = EduTask.objects.create(
        batch=batch,
        total=len(targets),
        started_by=actor if getattr(actor, "pk", None) else None,
        note=(batch.title or batch.batch_no)[:200],
    )
    EduTaskItem.objects.bulk_create(
        [
            EduTaskItem(
                task=task,
                enrollment=enrollment,
                certificate=enrollment.certificate,
                sfzhm=enrollment.sfzhm,
                xm=enrollment.xm,
                major=enrollment.major,
                credit=enrollment.credit,
            )
            for enrollment in targets
        ]
    )
    _run_edu_items(task, actor=actor, ip=ip)
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_TASK_RUN,
        object_type=AuditLog.OBJECT_EDU_TASK,
        object_id=task.id,
        to_state=task.state,
        basis=batch.batch_no,
        detail={
            "目标科目": task.total,
            "成功": task.success,
            "失败": task.failed,
            "失败明细": [
                f"{item.xm}：{item.error}"
                for item in task.items.filter(state=EduTaskItem.STATE_FAILED)[:10]
            ],
        },
        ip=ip,
    )
    return task


def retry_edu_task(task: EduTask, *, actor, ip: str = "") -> EduTask:
    """只重试失败明细：已成功的不会重复换证（报名行上的 renewed_at 拦住重跑）。"""
    if task.state not in (EduTask.STATE_PARTIAL, EduTask.STATE_FAILED):
        raise ValidationError("只有「部分失败 / 全部失败」的任务可以重试")
    failed = task.items.filter(state=EduTaskItem.STATE_FAILED)
    if not failed.exists():
        raise ValidationError("没有失败的明细需要重试")
    failed.update(state=EduTaskItem.STATE_PENDING, error="")
    _run_edu_items(task, actor=actor, ip=ip)
    _audit(
        application=None,
        actor=actor,
        action=AuditLog.ACTION_EDU_TASK_RETRY,
        object_type=AuditLog.OBJECT_EDU_TASK,
        object_id=task.id,
        to_state=task.state,
        basis=task.batch.batch_no,
        detail={"成功": task.success, "失败": task.failed},
        ip=ip,
    )
    return task
