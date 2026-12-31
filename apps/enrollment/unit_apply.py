"""注册审核六栏的后端（对应 `screens.py` 里 `xhsh_*` 六栏）。

老库有表，一律 1:1 兼容建（列名/宽度/枚举照 `SGZ2` 数据字典，见 `models.py` 同名类）：

- `CONFIG_PARAS` → `ConfigPara`：三个审核开关（老系统就存在这三个 key）
- `DW_SUBMIT2` → `DwSubmit2`：新单位注册 / 老单位注册账号 / 单位完善
- `DW_ZHMM_SQ2` → `DwZhmmSq2`：账号密码重置申请
- `MAN_EDIT_SQ` + `MAN_EDIT_SQ_FIELDS` → `ManEditSq` / `ManEditSqField`：人员修改删除申请

状态机统一为 提交(0 未审批) → 通过(1) / 退回(2) → 可再提交；
每次动作写 `AuditLog`（谁/何时/动作/from→to/意见/IP），不另建流转表。

与老系统的**行为**差异只有两处，都写在这里，不改表：
1. 老系统批准后由机构自己点「执行修改」，新系统批准即代执行（`edited` 置 1、写 `edit_t`）；
2. 老库 `DW_SUBMIT2` 按「未登录也能填」设计，新系统要求先有账号，
   故补一列 `applicant_id`（models 里已注明新系统补列）。
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import (
    AuditLog,
    ConfigPara,
    DwSubmit2,
    DwZhmmSq2,
    ManEditSq,
    ManEditSqField,
    PxbmPhoto,
    PxbmRegistration,
    Unit,
    UnitAccount,
    new_id,
)

User = get_user_model()

# 建号时的兜底口令：提交里没填密码时用它，并在审计 detail 里写明
DEFAULT_PASSWORD = "Pxbm@2026"
MAX_LICENSE_BYTES = 2 * 1024 * 1024

# ------------------------------------------------------------------ 配置开关
CONFIG_NEW_DW = "new_dw_register_sh"
CONFIG_OLD_DW = "old_dw_register_sh"
CONFIG_RESET_PWD = "zhmm_reset_sh"

CONFIG_LABELS = {
    CONFIG_NEW_DW: "新单位注册信息是否要审核",
    CONFIG_OLD_DW: "老单位注册信息是否要审核",
    CONFIG_RESET_PWD: "重置的账号密码是否要审核",
}
CONFIG_DEFAULTS = {CONFIG_NEW_DW: "1", CONFIG_OLD_DW: "0", CONFIG_RESET_PWD: "0"}
# 配置页表单字段名 → CONFIG_PARAS.CODE（字段名照截图，不照老库 key）
CONFIG_FORM_MAP = {"newDw": CONFIG_NEW_DW, "oldDw": CONFIG_OLD_DW, "resetPwd": CONFIG_RESET_PWD}


def _ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    for part in forwarded.split(","):
        if part.strip():
            return part.strip()
    return request.META.get("REMOTE_ADDR", "")


def _province_only(request) -> None:
    if services.role_for(request.user) != "province":
        raise PermissionDenied("注册审核栏只对省协会后台账号开放")


def _unit_only(request) -> None:
    """机构侧入口：省协会/地市不开放（它们没有「本单位」这回事）。"""
    if services.role_for(request.user) != "unit":
        raise PermissionDenied("单位信息与申请只对机构账号开放")


def config_value(code: str) -> str:
    """取审核开关；库里没有这一行时按老系统默认值。"""
    value = ConfigPara.objects.filter(code=code).values_list("v", flat=True).first()
    if value is None or value == "":
        return CONFIG_DEFAULTS.get(code, "0")
    return value


def config_snapshot() -> dict:
    return {code: config_value(code) for code in CONFIG_LABELS}


def set_config(code: str, value: str, *, actor, ip: str = "") -> ConfigPara:
    """写开关（有则更新、无则新建），并留一条审计。"""
    if value not in ("0", "1"):
        raise ValidationError(f"{CONFIG_LABELS.get(code, code)}只能取 0 或 1")
    old = config_value(code)
    row, _created = ConfigPara.objects.update_or_create(
        code=code, defaults={"v": value, "bz": CONFIG_LABELS.get(code, "")}
    )
    if old != value:
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_APPROVE,
            object_type=AuditLog.OBJECT_UNIT_REGISTER,
            object_id=code,
            from_state=old,
            to_state=value,
            basis=CONFIG_LABELS.get(code, ""),
            detail={"配置代码": code},
            ip=ip,
        )
    return row


def _area_options() -> list[tuple[str, str]]:
    return [
        (row["area_code"], row["area_name"] or row["area_code"])
        for row in Unit.objects.exclude(area_code="")
        .values("area_code", "area_name")
        .distinct()
        .order_by("area_code")
    ]


def _area_name(area_code: str) -> str:
    return (
        Unit.objects.filter(area_code=area_code).exclude(area_name="")
        .values_list("area_name", flat=True)
        .first()
        or ""
    )


# -------------------------------------------------------------- 单位注册申请
def _latest_returned(*, actor, ty: str) -> DwSubmit2 | None:
    return (
        DwSubmit2.objects.filter(applicant=actor, ty=ty, zt=DwSubmit2.ZT_REJECTED)
        .order_by("-addt")
        .first()
    )


def submit_registration(
    *, actor, ty: str, data: dict, license_bytes: bytes | None = None, ip: str = ""
) -> DwSubmit2:
    """提交/再提交一条注册或完善申请。

    退回（zt=2）后再提交时复用那一条：内容覆盖、状态回 0、清掉上次的审核
    时间与意见，历史本身留在 `AuditLog` 里（一条 submit 记为 rejected→pending）。
    """
    if ty not in dict(DwSubmit2.TY_CHOICES):
        raise ValidationError("提交类型不对")
    name = (data.get("name") or "").strip()
    if not name:
        raise ValidationError("单位名称必填")
    area_code = (data.get("area_code") or "").strip()
    if not area_code:
        raise ValidationError("地区必选")

    account = services.unit_for(actor)
    if ty == DwSubmit2.TY_FULL:
        if account is None:
            raise PermissionDenied("当前账号还没有绑定单位，不能提交单位完善申请")
    elif account is not None:
        raise PermissionDenied("当前账号已绑定单位，不能提交单位注册申请")

    base = {
        "ty": ty,
        "area_code": area_code,
        "area_name": _area_name(area_code),
        "name": name,
        "dwty": (data.get("dwty") or "").strip(),
        "tax_bh": (data.get("tax_bh") or "").strip(),
        "address": (data.get("address") or "").strip(),
        "lxr": (data.get("lxr") or "").strip(),
        "tel": (data.get("tel") or "").strip(),
        "tel_move": (data.get("tel_move") or "").strip(),
        "email": (data.get("email") or "").strip(),
        "pxzh": (data.get("pxzh") or "").strip(),
        "pxmm": (data.get("pxmm") or "").strip(),
        "kszh": (data.get("kszh") or "").strip(),
        "ksmm": (data.get("ksmm") or "").strip(),
    }
    if ty in (DwSubmit2.TY_OLD, DwSubmit2.TY_OLD_FULL):
        unit = _match_unit(name, area_code)
        if unit is None:
            raise ValidationError("老单位库里没有这个单位，请确认名称与地区，或按新单位注册提交")
        base["dwid"] = unit.dwid
    elif ty == DwSubmit2.TY_FULL:
        base["dwid"] = account.dwid
        base["pxzh"] = (data.get("pxzh") or "").strip() or actor.username

    with transaction.atomic():
        sub = _latest_returned(actor=actor, ty=ty)
        from_state = ""
        if sub is None:
            sub = DwSubmit2(applicant=actor, addt=timezone.now(), ip=ip[:32])
        else:
            from_state = DwSubmit2.ZT_REJECTED
            sub.addt = timezone.now()
            sub.ip = ip[:32]
        for key, value in base.items():
            setattr(sub, key, value)
        if license_bytes:
            sub.yyzz = license_bytes
        sub.zt = DwSubmit2.ZT_PENDING
        sub.sh_t = None
        sub.yj = ""
        sub.is_auto_sh = ""
        sub.save()

        auto = config_value(CONFIG_NEW_DW if ty == DwSubmit2.TY_NEW else CONFIG_OLD_DW)
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_SUBMIT,
            object_type=AuditLog.OBJECT_UNIT_REGISTER,
            object_id=sub.id,
            from_state=from_state,
            to_state=DwSubmit2.ZT_PENDING,
            basis="再提交" if from_state else "首次提交",
            detail={"类型": sub.get_ty_display(), "单位": sub.name},
            ip=ip,
        )
        if ty in (DwSubmit2.TY_NEW, DwSubmit2.TY_OLD) and auto != "1":
            # 配置开关为「不需要审核」：提交即通过，仍写审批流水
            sub.is_auto_sh = "1"
            sub.save(update_fields=["is_auto_sh"])
            approve_registration(
                sub, actor=actor, opinion="配置为不需要审核，提交即通过", ip=ip
            )
    return sub


def _match_unit(name: str, area_code: str):
    qs = Unit.objects.filter(name=name)
    if area_code:
        qs = qs.filter(area_code=area_code)
    return qs.first()


def _unit_for_submission(sub: DwSubmit2):
    unit = services.unit_by_dwid(sub.dwid) if sub.dwid else None
    if unit is not None:
        return unit
    if sub.name:
        return _match_unit(sub.name, sub.area_code or "")
    return None


def _resolve_user(sub: DwSubmit2, actor):
    """按提交里的报名账号建号/改密；没填账号就用**提交人**的账号（不是审批人）。"""
    created = False
    username = (sub.pxzh or "").strip()
    password = (sub.pxmm or "").strip()
    if not username:
        applicant = sub.applicant if getattr(sub, "applicant_id", None) else None
        return (applicant or (actor if getattr(actor, "pk", None) else None)), created
    user = User.objects.filter(username=username).first()
    if user is None:
        user = User.objects.create_user(
            username=username, password=password or DEFAULT_PASSWORD
        )
        created = True
    elif password:
        user.set_password(password)
        user.save(update_fields=["password"])
    return user, created


def approve_registration(sub: DwSubmit2, *, actor, opinion: str = "", ip: str = "") -> dict:
    """审批通过：落 `enroll_unit`，按提交内容开/绑账号，写审计。"""
    if sub.zt != DwSubmit2.ZT_PENDING:
        raise ValidationError("这条申请已经审核过，不能重复审批")
    with transaction.atomic():
        detail = _apply_registration(sub, actor=actor)
        sub.zt = DwSubmit2.ZT_PASSED
        sub.sh_t = timezone.now()
        sub.yj = (opinion or "")[:100]
        sub.save(update_fields=["zt", "sh_t", "yj"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_APPROVE,
            object_type=AuditLog.OBJECT_UNIT_REGISTER,
            object_id=sub.id,
            from_state=DwSubmit2.ZT_PENDING,
            to_state=DwSubmit2.ZT_PASSED,
            basis=opinion,
            detail=detail,
            ip=ip,
        )
    return detail


def _apply_registration(sub: DwSubmit2, *, actor) -> dict:
    detail: dict = {"类型": sub.get_ty_display(), "单位": sub.name}

    if sub.ty == DwSubmit2.TY_FULL:
        unit = _unit_for_submission(sub)
        if unit is None:
            raise ValidationError("找不到要完善的单位，请让机构重新提交")
        unit.name = (sub.name or unit.name)[:300]
        unit.area_code = (sub.area_code or unit.area_code)[:2]
        unit.area_name = (sub.area_name or unit.area_name)[:36]
        unit.tax_no = (sub.tax_bh or unit.tax_no)[:32]
        unit.address = (sub.address or unit.address)[:300]
        unit.save()
        detail["单位ID"] = unit.dwid
        detail["动作"] = "更新单位主数据"
        account_user, created = _resolve_user(sub, actor)
        _bind_account(unit, account_user, created=created, detail=detail)
        return detail

    if sub.ty in (DwSubmit2.TY_OLD, DwSubmit2.TY_OLD_FULL):
        unit = _unit_for_submission(sub)
        if unit is None:
            raise ValidationError("老单位库里没有这个单位，审批前请先补单位主数据")
        detail["动作"] = "绑定既有单位"
    else:
        if Unit.objects.filter(name=sub.name, area_code=sub.area_code or "").exists():
            raise ValidationError("该地区已有同名单位；老单位请按「老单位注册账号」提交")
        unit = Unit.objects.create(
            dwid=sub.dwid or new_id(),
            name=sub.name[:300],
            area_code=(sub.area_code or "")[:2],
            area_name=(sub.area_name or "")[:36],
            tax_no=(sub.tax_bh or "")[:32],
            address=(sub.address or "")[:300],
            source=Unit.SOURCE_MANUAL,
        )
        detail["动作"] = "新建单位主数据"

    detail["单位ID"] = unit.dwid
    if sub.dwid != unit.dwid:
        sub.dwid = unit.dwid
        sub.save(update_fields=["dwid"])
    account_user, created = _resolve_user(sub, actor)
    _bind_account(unit, account_user, created=created, detail=detail)
    return detail


def _bind_account(unit: Unit, user, *, created: bool, detail: dict) -> None:
    """把账号绑到单位；已绑到别的单位就直接拒绝，不踩掉别人的绑定。"""
    if user is None:
        detail["账号"] = "提交人没有账号（历史数据），未绑定"
        return
    account = UnitAccount.objects.filter(user=user).first()
    if account is not None and account.unit_id != unit.id:
        raise ValidationError(
            f"账号 {user.username} 已经绑定到「{account.dwm}」，不能重复绑定"
        )
    if account is None:
        UnitAccount.objects.create(user=user, unit=unit)
        detail["账号"] = f"{'新建并绑定' if created else '绑定'} {user.username}"
    else:
        account.unit = unit
        account.save()
        detail["账号"] = f"{user.username} 已绑定该单位"
    services._audit(
        application=None,
        actor=user if created else None,
        action=AuditLog.ACTION_APPROVE,
        object_type=AuditLog.OBJECT_UNIT_ACCOUNT,
        object_id=user.username[:36],
        from_state="",
        to_state="bound",
        basis=unit.name[:200],
        detail={"单位ID": unit.dwid, "新建账号": created},
    )


def reject_registration(sub: DwSubmit2, *, actor, reason: str, ip: str = "") -> DwSubmit2:
    """退回：理由必填（老库 `yj` 宽 100，完整理由进审计 detail）。"""
    if sub.zt != DwSubmit2.ZT_PENDING:
        raise ValidationError("这条申请已经审核过，不能重复审批")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("退回必须填写理由")
    with transaction.atomic():
        sub.zt = DwSubmit2.ZT_REJECTED
        sub.sh_t = timezone.now()
        sub.yj = reason[:100]
        sub.save(update_fields=["zt", "sh_t", "yj"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_RETURN,
            object_type=AuditLog.OBJECT_UNIT_REGISTER,
            object_id=sub.id,
            from_state=DwSubmit2.ZT_PENDING,
            to_state=DwSubmit2.ZT_REJECTED,
            basis=reason[:200],
            detail={"理由": reason},
            ip=ip,
        )
    return sub


# -------------------------------------------------------------- 账号密码重置
def submit_password_reset(*, actor, account, password: str, ip: str = "") -> DwZhmmSq2:
    """提交改密申请；配置为「不需要审核」时立即生效。"""
    if account is None:
        raise PermissionDenied("当前账号没有绑定单位，不能提交改密申请")
    password = (password or "").strip()
    if len(password) < 6:
        raise ValidationError("新密码至少 6 位")
    with transaction.atomic():
        sq = DwZhmmSq2.objects.create(
            name=account.dwm[:300],
            dwid=account.dwid,
            zh=actor.username[:60],
            mm=password[:60],
            addt=timezone.now(),
            zt=DwZhmmSq2.ZT_PENDING,
            ip=ip[:32],
        )
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_SUBMIT,
            object_type=AuditLog.OBJECT_UNIT_ACCOUNT,
            object_id=sq.id,
            from_state="",
            to_state=DwZhmmSq2.ZT_PENDING,
            basis="账号密码重置申请",
            detail={"单位": account.dwm, "账号": actor.username},
            ip=ip,
        )
        if config_value(CONFIG_RESET_PWD) != "1":
            approve_password_reset(sq, actor=actor, opinion="配置为不需要审核，立即生效", ip=ip)
    return sq


def approve_password_reset(
    sq: DwZhmmSq2, *, actor, opinion: str = "", ip: str = ""
) -> DwZhmmSq2:
    if sq.zt != DwZhmmSq2.ZT_PENDING:
        raise ValidationError("这条改密申请已经处理过")
    user = User.objects.filter(username=sq.zh).first()
    if user is None:
        raise ValidationError(f"账号 {sq.zh} 不存在，不能重置密码")
    with transaction.atomic():
        user.set_password(sq.mm or DEFAULT_PASSWORD)
        user.save(update_fields=["password"])
        sq.zt = DwZhmmSq2.ZT_PASSED
        sq.sh_t = timezone.now()
        sq.yj = (opinion or "")[:300]
        sq.save(update_fields=["zt", "sh_t", "yj"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_APPROVE,
            object_type=AuditLog.OBJECT_UNIT_ACCOUNT,
            object_id=sq.zh[:36],
            from_state=DwZhmmSq2.ZT_PENDING,
            to_state=DwZhmmSq2.ZT_PASSED,
            basis=opinion,
            detail={"单位": sq.name, "账号": sq.zh, "申请ID": sq.id},
            ip=ip,
        )
    return sq


def reject_password_reset(
    sq: DwZhmmSq2, *, actor, reason: str, ip: str = ""
) -> DwZhmmSq2:
    if sq.zt != DwZhmmSq2.ZT_PENDING:
        raise ValidationError("这条改密申请已经处理过")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("退回必须填写理由")
    with transaction.atomic():
        sq.zt = DwZhmmSq2.ZT_REJECTED
        sq.sh_t = timezone.now()
        sq.yj = reason[:300]
        sq.save(update_fields=["zt", "sh_t", "yj"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_RETURN,
            object_type=AuditLog.OBJECT_UNIT_ACCOUNT,
            object_id=sq.zh[:36],
            from_state=DwZhmmSq2.ZT_PENDING,
            to_state=DwZhmmSq2.ZT_REJECTED,
            basis=reason[:200],
            detail={"理由": reason, "申请ID": sq.id},
            ip=ip,
        )
    return sq


# ------------------------------------------------------------ 照片审核（写库）
def review_photo(photo: PxbmPhoto, *, actor, passed: bool, reason: str = "", ip: str = "") -> PxbmPhoto:
    """照片审核：`pxbm_photo.zt` 真写（1 通过 / 2 不通过），并留审计。"""
    with transaction.atomic():
        before = photo.zt
        photo.zt = PxbmPhoto.ZT_PASSED if passed else PxbmPhoto.ZT_REJECTED
        photo.edit_t = timezone.now()
        photo.save(update_fields=["zt", "edit_t"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_PHOTO_PASS if passed else AuditLog.ACTION_PHOTO_REJECT,
            object_type=AuditLog.OBJECT_PHOTO,
            object_id=photo.id,
            from_state=before or PxbmPhoto.ZT_PENDING,
            to_state=photo.zt,
            basis=(reason or "")[:200],
            detail={"姓名": photo.xm, "身份证": photo.sfzhm, "单位": photo.dwm},
            ip=ip,
        )
    return photo


def photo_bytes(photo: PxbmPhoto) -> tuple[bytes, str] | None:
    """照片内容：先读 BLOB，再按 `photo_key` 取外置文件，最后兼容老约定路径。

    老库 45368 张照片约 486 MB，迁入时外置到 `settings.LEGACY_BLOB_DIR`
    （`import_pxbm_photos` 写入 `photo_key`）；`photo` 列留给新上传的小图。
    三条都拿不到时返回 None，页面上明确写「没有照片」，不摆占位框。
    """
    content = photo.photo
    if content:
        raw = bytes(content)
        return raw, _sniff(raw, "")
    root = Path(settings.LEGACY_BLOB_DIR).resolve()
    if photo.photo_key:
        path = (root / photo.photo_key).resolve()
        # 防目录穿越：photo_key 必须落在照片根目录内
        if root != path and root not in path.parents:
            raise ValueError("非法照片路径")
        if path.is_file():
            raw = path.read_bytes()
            return raw, photo.photo_mime or _sniff(raw, path.name)
    for suffix in (".jpg", ".jpeg", ".png"):
        path = root / "pxbm_photo" / f"{photo.id}{suffix}"
        if path.is_file():
            return path.read_bytes(), _sniff(path.read_bytes(), path.name)
    return None


def _sniff(content: bytes, filename: str) -> str:
    if content[:2] == b"\xff\xd8":
        return "image/jpeg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


# ------------------------------------------------------- 人员修改删除申请
# 可申请修改的字段：只放开 `pxbm` 上人员信息类的列，成绩/证号/状态不让人自己改
PERSON_FIELDS = [
    ("xm", "姓名", "c"),
    ("xb", "性别", "c"),
    ("sfzhm", "身份证号码", "c"),
    ("xl", "学历", "c"),
    ("zc", "职称", "c"),
    ("zy", "专业", "c"),
]
PERSON_FIELD_LABELS = {name: hz for name, hz, _ in PERSON_FIELDS}


def unit_people(account: UnitAccount):
    """本单位人员（已批准删除的不再出现）。"""
    return (
        PxbmRegistration.objects.filter(dwid=account.dwid)
        .exclude(del_flag="1")
        .order_by("-addt")
    )


def submit_person_change(
    *,
    actor,
    account: UnitAccount,
    pxbm: PxbmRegistration,
    ty: str,
    reason: str,
    contact: str = "",
    changes: dict | None = None,
    ip: str = "",
) -> ManEditSq:
    if pxbm.dwid != account.dwid:
        raise PermissionDenied("只能对本单位人员提交申请")
    if pxbm.del_flag == "1":
        raise ValidationError("该人员已经删除，不能再提交申请")
    if ty not in (ManEditSq.TY_EDIT, ManEditSq.TY_DEL):
        raise ValidationError("申请类型不对")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("必须填写修改/删除原因")

    pairs: list[tuple[str, str, str, str, str]] = []
    if ty == ManEditSq.TY_EDIT:
        for name, hz, ftype in PERSON_FIELDS:
            new = ((changes or {}).get(name) or "").strip()
            old = (getattr(pxbm, name) or "").strip()
            if not new or new == old:
                continue
            if name == "sfzhm" and len(new) != 18:
                raise ValidationError("身份证号码必须是 18 位")
            pairs.append((name, hz, ftype, old, new))
        if not pairs:
            raise ValidationError("没有可提交的修改内容（新值为空或与原值相同）")

    with transaction.atomic():
        sq = ManEditSq.objects.create(
            dwid=account.dwid,
            dwm=account.dwm[:3000],
            sqr=(getattr(actor, "username", "") or "")[:32],
            lxdh=(contact or "")[:32],
            ty=ty,
            u_id=(pxbm.u_id or pxbm.id)[:36],
            xm=(pxbm.xm or "")[:32],
            sfzhm=(pxbm.sfzhm or "")[:18],
            yy=reason[:2000],
            addt=timezone.now(),
            zt=ManEditSq.ZT_PENDING,
            edited="0",
        )
        for xh, (name, hz, ftype, old, new) in enumerate(pairs, start=1):
            ManEditSqField.objects.create(
                fid=sq.id,
                xh=xh,
                field_name=name,
                field_hz=hz,
                field_type=ftype,
                input_char_type=ftype,
                is_drop_list="1" if name == "xb" else "0",
                max_len=0,
                old_value=old[:1000],
                new_value=new[:1000],
                is_have_value_ob="1" if old else "0",
                is_ok="0",
            )
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_SUBMIT,
            object_type=AuditLog.OBJECT_PERSON_CHANGE,
            object_id=sq.id,
            from_state="",
            to_state=ManEditSq.ZT_PENDING,
            basis=reason[:200],
            detail={"类型": sq.get_ty_display(), "人员": sq.xm, "字段": [p[0] for p in pairs]},
            ip=ip,
        )
    return sq


def approve_person_change(
    sq: ManEditSq, *, actor, opinion: str = "", ip: str = ""
) -> dict:
    """批准即代执行：改 `pxbm` 对应列 / 打删除标记，并留审计。"""
    if sq.zt != ManEditSq.ZT_PENDING:
        raise ValidationError("这条申请已经审批过")
    pxbm = PxbmRegistration.objects.filter(pk=sq.u_id).first() or (
        PxbmRegistration.objects.filter(u_id=sq.u_id, dwid=sq.dwid).first()
    )
    if pxbm is None:
        raise ValidationError("找不到申请对应的人员记录，请核对人员ID")

    detail: dict = {"类型": sq.get_ty_display(), "人员": sq.xm, "身份证": sq.sfzhm}
    with transaction.atomic():
        if sq.ty == ManEditSq.TY_DEL:
            pxbm.del_flag = "1"
            pxbm.del_at = timezone.now()
            pxbm.save(update_fields=["del_flag", "del_at"])
            detail["动作"] = "打删除标记（不物理删）"
        else:
            fields = list(ManEditSqField.objects.filter(fid=sq.id).order_by("xh"))
            if not fields:
                raise ValidationError("这条修改申请没有字段明细")
            changed = {}
            for field in fields:
                if field.field_name not in PERSON_FIELD_LABELS:
                    raise ValidationError(f"字段 {field.field_name} 不在可修改范围")
                setattr(pxbm, field.field_name, field.new_value)
                changed[field.field_hz or field.field_name] = {
                    "改前": field.old_value,
                    "改后": field.new_value,
                }
                field.is_ok = "1"
                field.save(update_fields=["is_ok"])
            pxbm.save(update_fields=list({f.field_name for f in fields}))
            detail["动作"] = "更新人员信息"
            detail["字段"] = changed
        sq.zt = ManEditSq.ZT_PASSED
        sq.sh_t = timezone.now()
        sq.yy2 = (opinion or "")[:1000]
        sq.edited = "1"
        sq.edit_t = timezone.now()
        sq.save(update_fields=["zt", "sh_t", "yy2", "edited", "edit_t"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_APPROVE,
            object_type=AuditLog.OBJECT_PERSON_CHANGE,
            object_id=sq.id,
            from_state=ManEditSq.ZT_PENDING,
            to_state=ManEditSq.ZT_PASSED,
            basis=opinion[:200],
            detail=detail,
            ip=ip,
        )
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_EDIT,
            object_type=AuditLog.OBJECT_PERSON_CHANGE,
            object_id=pxbm.id,
            from_state="",
            to_state="applied",
            basis=f"批准申请 {sq.id}",
            detail=detail,
            ip=ip,
        )
    return detail


def reject_person_change(sq: ManEditSq, *, actor, reason: str, ip: str = "") -> ManEditSq:
    if sq.zt != ManEditSq.ZT_PENDING:
        raise ValidationError("这条申请已经审批过")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("不批准必须填写理由")
    with transaction.atomic():
        sq.zt = ManEditSq.ZT_REJECTED
        sq.sh_t = timezone.now()
        sq.yy2 = reason[:1000]
        sq.save(update_fields=["zt", "sh_t", "yy2"])
        services._audit(
            application=None,
            actor=actor,
            action=AuditLog.ACTION_RETURN,
            object_type=AuditLog.OBJECT_PERSON_CHANGE,
            object_id=sq.id,
            from_state=ManEditSq.ZT_PENDING,
            to_state=ManEditSq.ZT_REJECTED,
            basis=reason[:200],
            detail={"理由": reason},
            ip=ip,
        )
    return sq


def change_history(pxbm: PxbmRegistration) -> list[dict]:
    """某个人员的修改删除历史（用老申请表当历史表读）。"""
    rows = []
    for sq in ManEditSq.objects.filter(u_id=pxbm.u_id or pxbm.id).order_by("-addt"):
        rows.append(
            {
                "sq": sq,
                "fields": list(ManEditSqField.objects.filter(fid=sq.id).order_by("xh")),
            }
        )
    return rows


# ------------------------------------------------------------------- 页面
@login_required
def config_save(request, key: str = "xhsh_config"):
    """保存三个审核开关（配置页表单 POST 到这里）。"""
    _province_only(request)
    back = reverse("enrollment:screen", args=[key])
    if request.method != "POST":
        return redirect(back)
    saved = {}
    with transaction.atomic():
        for form_name, code in CONFIG_FORM_MAP.items():
            value = (request.POST.get(form_name) or "").strip()
            if value not in ("0", "1"):
                messages.error(request, f"{CONFIG_LABELS[code]}取值不对，本次没有保存")
                return redirect(back)
            set_config(code, value, actor=request.user, ip=_ip(request))
            saved[CONFIG_LABELS[code]] = "需要审核" if value == "1" else "不需要审核"
    messages.success(request, "配置已保存：" + "；".join(f"{k}={v}" for k, v in saved.items()))
    return redirect(back)


@login_required
def unit_home(request):
    """机构侧：本单位信息 + 自己提交的申请状态（新系统补充的入口）。"""
    _unit_only(request)
    account = services.unit_for(request.user)
    if account is None:
        return render(
            request,
            "enrollment/unit_home.html",
            {
                "account": None,
                "submits": DwSubmit2.objects.filter(applicant=request.user).order_by("-addt")[:10],
            },
        )
    return render(
        request,
        "enrollment/unit_home.html",
        {
            "account": account,
            "unit": account.unit,
            "submits": DwSubmit2.objects.filter(applicant=request.user).order_by("-addt")[:10],
            "passwords": DwZhmmSq2.objects.filter(dwid=account.dwid).order_by("-addt")[:10],
            "changes": ManEditSq.objects.filter(dwid=account.dwid).order_by("-addt")[:10],
        },
    )


def _text(name: str, label: str, value: str = "", *, required: bool = False, kind: str = "text") -> dict:
    return {"name": name, "label": label, "value": value, "required": required, "kind": kind}


def _select(name: str, label: str, options, value: str = "", *, required: bool = False) -> dict:
    return {
        "name": name,
        "label": label,
        "value": value,
        "required": required,
        "kind": "select",
        "options": options,
    }


@login_required
def unit_register(request, ty: str = DwSubmit2.TY_NEW):
    """单位注册（新/老）与单位完善申请：提交后可再提交，审批在省协会那栏。"""
    ty = ty if ty in dict(DwSubmit2.TY_CHOICES) else DwSubmit2.TY_NEW
    _unit_only(request)
    account = services.unit_for(request.user)
    if ty == DwSubmit2.TY_FULL and account is None:
        raise PermissionDenied("当前账号还没有绑定单位，不能提交单位完善申请")
    if ty in (DwSubmit2.TY_NEW, DwSubmit2.TY_OLD) and account is not None:
        raise PermissionDenied("当前账号已绑定单位，不能再提交单位注册申请")

    unit = account.unit if account is not None else None
    values = {
        "name": (unit.name if unit else ""),
        "area_code": (unit.area_code if unit else ""),
        "dwty": "",
        "tax_bh": (unit.tax_no if unit else ""),
        "address": (unit.address if unit else ""),
        "lxr": "",
        "tel": "",
        "tel_move": "",
        "email": "",
        "pxzh": (request.user.username if account is not None else ""),
    }
    error = ""
    if request.method == "POST":
        for key in values:
            values[key] = (request.POST.get(key) or "").strip()
        license_file = request.FILES.get("yyzz")
        content = None
        if license_file is not None:
            content = license_file.read()
            if len(content) > MAX_LICENSE_BYTES:
                error = "营业执照图片不能超过 2M"
            elif not content[:2] == b"\xff\xd8" and content[:8] != b"\x89PNG\r\n\x1a\n":
                error = "营业执照只收 jpg / png 图片"
        if not error:
            try:
                sub = submit_registration(
                    actor=request.user,
                    ty=ty,
                    data={
                        **values,
                        "pxmm": (request.POST.get("pxmm") or "").strip(),
                        "kszh": "",
                        "ksmm": "",
                    },
                    license_bytes=content,
                    ip=_ip(request),
                )
            except ValidationError as exc:
                error = "；".join(exc.messages)
            except PermissionDenied as exc:
                raise exc
            else:
                messages.success(
                    request,
                    "已提交，当前状态：" + sub.get_zt_display() + "（可在本单位信息里看审批结果）",
                )
                return redirect("enrollment:unit-home")
        else:
            messages.error(request, error)
    fields = [
        _text("name", "单位名称：", values["name"], required=True),
        _select("area_code", "地区：", _area_options(), values["area_code"], required=True),
        _select("dwty", "检测单位类型：", [("jc", "一般检测单位"), ("hnt", "混凝土检测单位")], values["dwty"]),
        _text("tax_bh", "统一社会信用代码：", values["tax_bh"]),
        _text("address", "单位地址：", values["address"]),
        _text("lxr", "联系人：", values["lxr"]),
        _text("tel", "固定电话：", values["tel"]),
        _text("tel_move", "移动电话：", values["tel_move"]),
        _text("email", "E-mail：", values["email"]),
        {"name": "yyzz", "label": "营业执照：", "value": "", "kind": "file"},
        _text("pxzh", "培训报名账号：", values["pxzh"]),
        _text("pxmm", "培训报名密码：", "", kind="password"),
    ]
    if ty in (DwSubmit2.TY_OLD,):
        fields[0]["hint"] = "这里填老单位库里的单位名称与地区，系统按名称+地区匹配已有单位"
    return render(
        request,
        "enrollment/unit_form.html",
        {
            "title": dict(DwSubmit2.TY_CHOICES)[ty] + "申请",
            "intro": "提交后进入待审；省协会退回会给出理由，改完可以再提交。",
            "fields": fields,
            "action": reverse("enrollment:unit-register", args=[ty]),
            "back": reverse("enrollment:unit-home"),
            "multipart": True,
        },
    )


@login_required
def unit_password(request):
    """账号密码重置申请：按配置决定要不要省协会审核。"""
    _unit_only(request)
    account = services.unit_for(request.user)
    if account is None:
        raise PermissionDenied("当前账号没有绑定单位，不能提交改密申请")
    if request.method == "POST":
        try:
            sq = submit_password_reset(
                actor=request.user,
                account=account,
                password=request.POST.get("mm") or "",
                ip=_ip(request),
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        else:
            messages.success(request, "改密申请已提交：" + sq.get_zt_display())
            return redirect("enrollment:unit-home")
    return render(
        request,
        "enrollment/unit_form.html",
        {
            "title": "重置账号密码",
            "intro": f"当前登录账号：{request.user.username}（账号名不能改，只能重置密码）"
            f"；配置为{'需要审核' if config_value(CONFIG_RESET_PWD) == '1' else '不需要审核'}。",
            "fields": [_text("mm", "新密码：", "", required=True, kind="password")],
            "action": reverse("enrollment:unit-password"),
            "back": reverse("enrollment:unit-home"),
        },
    )


@login_required
def unit_person_change(request):
    """人员修改删除申请：列表 + 新建入口（机构侧）。"""
    account = services.require_unit(request.user)
    rows = [
        {"sq": sq, "fields": list(ManEditSqField.objects.filter(fid=sq.id).order_by("xh"))}
        for sq in ManEditSq.objects.filter(dwid=account.dwid).order_by("-addt")[:30]
    ]
    return render(
        request,
        "enrollment/unit_person_change.html",
        {"account": account, "rows": rows, "field_labels": PERSON_FIELD_LABELS},
    )


@login_required
def unit_person_change_new(request):
    """新建人员修改/删除申请。"""
    account = services.require_unit(request.user)
    people = list(unit_people(account)[:200])
    selected_id = (request.GET.get("u") or "").strip()
    selected = next((p for p in people if p.id == selected_id), None)

    if request.method == "POST":
        pxbm = PxbmRegistration.objects.filter(pk=(request.POST.get("u_id") or "").strip()).first()
        if pxbm is None or pxbm.dwid != account.dwid:
            raise Http404("人员不存在")
        ty = request.POST.get("ty") or ManEditSq.TY_EDIT
        try:
            sq = submit_person_change(
                actor=request.user,
                account=account,
                pxbm=pxbm,
                ty=ty,
                reason=request.POST.get("reason") or "",
                contact=request.POST.get("contact") or "",
                changes={name: request.POST.get(name) or "" for name, _hz, _t in PERSON_FIELDS},
                ip=_ip(request),
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
            selected = pxbm
        else:
            messages.success(request, "申请已提交，等待省协会审批（可在这里看结果）")
            return redirect("enrollment:unit-person-change")

    return render(
        request,
        "enrollment/unit_person_change_new.html",
        {
            "account": account,
            "people": people,
            "selected": selected,
            "picks": [
                {
                    "id": p.id,
                    "label": f"{p.xm}（{p.sfzhm}）{p.kmm or ''}",
                    "selected": selected is not None and p.id == selected.id,
                }
                for p in people
            ],
            "fields": [
                _text(name, f"{hz}：", (getattr(selected, name) or "") if selected else "")
                for name, hz, _t in PERSON_FIELDS
            ],
            "types": [
                {"value": ManEditSq.TY_EDIT, "label": "修改申请", "selected": True},
                {"value": ManEditSq.TY_DEL, "label": "删除申请", "selected": False},
            ],
        },
    )


# ------------------------------------------------------- 省协会侧：审批页面
@login_required
def review_registration(request, key: str, pk: str):
    """单位注册/完善申请审批页：看提交内容 + 通过/退回。"""
    _province_only(request)
    sub = get_object_or_404(DwSubmit2, pk=pk)
    if request.method == "POST":
        decision = request.POST.get("decision") or ""
        opinion = (request.POST.get("opinion") or "").strip()
        try:
            if decision == "pass":
                detail = approve_registration(
                    sub, actor=request.user, opinion=opinion, ip=_ip(request)
                )
                messages.success(request, "已通过：" + "；".join(f"{k} {v}" for k, v in detail.items()))
            elif decision == "reject":
                reject_registration(sub, actor=request.user, reason=opinion, ip=_ip(request))
                messages.success(request, "已退回，机构可以改完再提交")
            else:
                messages.error(request, "没有选择审批动作")
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:unit-registration-review", key=key, pk=sub.pk)

    audited = AuditLog.objects.filter(
        object_type=AuditLog.OBJECT_UNIT_REGISTER, object_id=sub.id
    ).order_by("-created_at")
    unit = _unit_for_submission(sub)
    return render(
        request,
        "enrollment/unit_review.html",
        {
            "key": key,
            "sub": sub,
            "unit": unit,
            "audits": audited,
            "has_license": bool(sub.yyzz),
            "back": reverse("enrollment:screen", args=[key]),
        },
    )


@login_required
def registration_license(request, key: str, pk: str):
    """营业执照图片通道（老库 BLOB 原样输出，不落盘）。"""
    _province_only(request)
    sub = get_object_or_404(DwSubmit2, pk=pk)
    if not sub.yyzz:
        raise Http404("这条申请没有上传营业执照")
    content = bytes(sub.yyzz)
    response = HttpResponse(content, content_type=_sniff(content, ""))
    response["Cache-Control"] = "private, max-age=600"
    return response


@login_required
def photo_image(request, key: str, pk: str):
    """照片预览：读 `pxbm_photo.photo`（BLOB）或 `photo_key` 外置文件，没有就 404。"""
    _province_only(request)
    photo = get_object_or_404(PxbmPhoto, pk=pk)
    try:
        found = photo_bytes(photo)
    except ValueError:
        raise Http404("非法照片路径")
    if found is None:
        raise Http404("该人员没有照片内容")
    content, mime = found
    response = HttpResponse(content, content_type=mime)
    response["Cache-Control"] = "private, max-age=600"
    return response


@login_required
def photo_decide(request, key: str, pk: str, decision: str):
    """照片审核动作（POST）：写 `pxbm_photo.zt`。"""
    _province_only(request)
    if request.method != "POST":
        raise PermissionDenied("照片审核必须用 POST 提交")
    photo = get_object_or_404(PxbmPhoto, pk=pk)
    passed = decision == "pass"
    review_photo(photo, actor=request.user, passed=passed, ip=_ip(request))
    messages.success(request, f"{photo.xm or photo.id} 的照片已设为{'通过' if passed else '不通过'}")
    return redirect(request.POST.get("next") or reverse("enrollment:screen", args=[key]))


@login_required
def review_person_change(request, key: str, pk: str):
    """人员修改删除申请审批页：字段前后值 + 通过/退回。"""
    _province_only(request)
    sq = get_object_or_404(ManEditSq, pk=pk)
    if request.method == "POST":
        decision = request.POST.get("decision") or ""
        opinion = (request.POST.get("opinion") or "").strip()
        try:
            if decision == "pass":
                detail = approve_person_change(
                    sq, actor=request.user, opinion=opinion, ip=_ip(request)
                )
                messages.success(request, "已通过并落库：" + "；".join(f"{k} {v}" for k, v in detail.items()))
            elif decision == "reject":
                reject_person_change(sq, actor=request.user, reason=opinion, ip=_ip(request))
                messages.success(request, "已不批准，理由已记录")
            else:
                messages.error(request, "没有选择审批动作")
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:person-change-review", key=key, pk=sq.pk)

    pxbm = PxbmRegistration.objects.filter(pk=sq.u_id).first() or (
        PxbmRegistration.objects.filter(u_id=sq.u_id, dwid=sq.dwid).first()
    )
    return render(
        request,
        "enrollment/unit_person_change_review.html",
        {
            "key": key,
            "sq": sq,
            "pxbm": pxbm,
            "fields": list(ManEditSqField.objects.filter(fid=sq.id).order_by("xh")),
            "audits": AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_PERSON_CHANGE, object_id=sq.id
            ).order_by("-created_at"),
            "back": reverse("enrollment:screen", args=[key]),
        },
    )


@login_required
def zhmm_review(request, key: str):
    """账号密码重置申请审批（配置为「需要审核」时才会有待审数据）。"""
    _province_only(request)
    if request.method == "POST":
        sq = get_object_or_404(DwZhmmSq2, pk=request.POST.get("pk") or "")
        decision = request.POST.get("decision") or ""
        opinion = (request.POST.get("opinion") or "").strip()
        try:
            if decision == "pass":
                approve_password_reset(sq, actor=request.user, opinion=opinion, ip=_ip(request))
                messages.success(request, "已重置密码：" + sq.zh)
            elif decision == "reject":
                reject_password_reset(sq, actor=request.user, reason=opinion, ip=_ip(request))
                messages.success(request, "已退回改密申请")
            else:
                messages.error(request, "没有选择审批动作")
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        return redirect("enrollment:zhmm-review", key=key)
    return render(
        request,
        "enrollment/zhmm_review.html",
        {
            "key": key,
            "rows": DwZhmmSq2.objects.order_by("-addt")[:100],
            "pending": DwZhmmSq2.objects.filter(zt=DwZhmmSq2.ZT_PENDING).count(),
            "back": reverse("enrollment:screen", args=[key]),
        },
    )
