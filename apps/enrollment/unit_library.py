"""省协会「单位人员库」栏目后端。

对应老系统 `COM.WXG.WEB.CONTROLLS.XHDWU` 的 step 与 `AddDw` / `EditDw` /
`AddMan` / `AddManFromDw` / `EditMan` / `DownDwMember` 等 Servlet，
以及 SGZ2 存储过程 `p_lock_pxz_info` / `p_may_del_4classu` /
`p_dw_member_synchronized` / `p_ok_all_dw_member` 的等价逻辑。

写库口径：
- 人员写 `man`（1:1 兼容表），同步 `pxbm` / `pxbm_photo`；
- 单位写 `enroll_unit`（主数据），同步 `man` / `pxbm` 的地区快照；
- 科目写 `man_km`，锁定/撤销历史分别写 `man_lock_km_hi` / `man_del_km_hi`；
- 人员修改历史写 `man_baseinfo_edit_hi`，完整审计写 `enroll_audit_log`；
- 所有删除只打标记，不物理删。
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime, time

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import DataError, IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseNotFound
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from openpyxl import Workbook
from PIL import Image

from . import services
from .models import (
    AuditLog,
    Certificate,
    CertificateSubject,
    DwMember,
    Man,
    ManBaseinfoEditHi,
    ManDelKmHi,
    ManKm,
    ManLockKmHi,
    PxbmPhoto,
    PxbmRegistration,
    Subject,
    Unit,
    new_id,
)

# 老 CODE_XL / CODE_ZC / CODE_KM 的常用项；库里 legacy_row 有代码表时仍以老表为准。
XL_FALLBACK = [
    ("01", "博士"),
    ("02", "硕士"),
    ("03", "大学本科"),
    ("04", "大学专科"),
    ("05", "中专"),
    ("06", "高中"),
    ("07", "初中及以下"),
]
ZC_FALLBACK = [
    ("01", "高级工程师"),
    ("02", "工程师"),
    ("03", "助理工程师"),
    ("04", "技术员"),
    ("05", "其他"),
]
KM_FALLBACK = {
    "01": "见证取样检测",
    "02": "地基基础工程检测",
    "03": "主体结构工程现场检测",
    "04": "钢结构工程检测",
    "05": "建筑智能化工程检测",
    "06": "建筑节能工程检测",
    "07": "室内环境检测",
    "08": "市政工程检测",
    "09": "建筑幕墙工程检测",
    "10": "道路桥梁工程检测",
}
AREA_FALLBACK = {
    "11": "省直",
    "01": "杭州市",
    "02": "宁波市",
    "03": "温州市",
    "04": "嘉兴市",
    "05": "湖州市",
    "06": "绍兴市",
    "07": "金华市",
    "08": "衢州市",
    "09": "舟山市",
    "10": "台州市",
    "12": "丽水市",
}

UNIT_LIBRARY_KEYS = {
    "xhdwu_dwGl",
    "xhdwu_manGl",
    "xhdwu_memberDwGl",
    "xhdwu_del4ClassMan",
}
PAGE_SIZE = 10


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _ip(request) -> str:
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "") or ""


def _post(request, name: str, default: str = "") -> str:
    value = request.POST.get(name)
    if value is None:
        value = request.GET.get(name, default)
    return str(value or "").strip()


def _param(request, *names: str) -> str:
    for name in names:
        value = request.POST.get(name)
        if value in (None, ""):
            value = request.GET.get(name)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _bad(message: str) -> HttpResponseBadRequest:
    return HttpResponseBadRequest(message, content_type="text/plain; charset=utf-8")


def _require_post(request) -> None:
    if request.method != "POST":
        raise PermissionDenied("该动作必须使用 POST 提交")


def _audit(
    request,
    action: str,
    object_type: str,
    object_id: str,
    detail: dict,
    *,
    from_state: str = "",
    to_state: str = "",
    basis: str = "",
) -> None:
    services._audit(
        application=None,
        actor=request.user,
        action=action,
        object_type=object_type,
        object_id=object_id,
        from_state=from_state,
        to_state=to_state,
        basis=basis,
        detail=detail,
        ip=_ip(request),
    )


def _to_int(value: str, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _page_number(request) -> int:
    n = _to_int(request.GET.get("p", "1"), 1)
    return max(1, n)


def _pager(request, page: int, total: int) -> dict:
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    params = request.GET.copy()
    params.pop("p", None)
    qs = params.urlencode()
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "prev": f"?{qs + '&' if qs else ''}p={page - 1}" if page > 1 else "",
        "next": f"?{qs + '&' if qs else ''}p={page + 1}" if page < pages else "",
    }


def _back(request, fallback: str) -> str:
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt.startswith("/"):
        return nxt
    return fallback


def _screen_url(key: str, action: str = "") -> str:
    if action:
        return reverse("enrollment:screen-action", args=[key, action])
    return reverse("enrollment:screen", args=[key])


def _area_options() -> list[tuple[str, str]]:
    rows = (
        Unit.objects.exclude(area_code="")
        .exclude(area_name="")
        .values_list("area_code", "area_name")
        .distinct()
        .order_by("area_code")
    )
    mapping = {code: name for code, name in rows}
    for code, name in AREA_FALLBACK.items():
        mapping.setdefault(code, name)
    return sorted(mapping.items(), key=lambda item: item[0])


def _area_name(code: str) -> str:
    code = (code or "").strip()
    if not code:
        return ""
    row = Unit.objects.filter(area_code=code).exclude(area_name="").values_list("area_name", flat=True).first()
    return row or AREA_FALLBACK.get(code, code)


def _xl_options():
    return [("", "---请选择---")] + XL_FALLBACK


def _zc_options():
    return [("", "---请选择---")] + ZC_FALLBACK


def _xl_name(code: str) -> str:
    return dict(XL_FALLBACK).get(code, "")


def _zc_name(code: str) -> str:
    return dict(ZC_FALLBACK).get(code, "")


def _km_name(code: str) -> str:
    code = (code or "").strip()
    if not code:
        return ""
    name = (
        Subject.objects.filter(generation=Subject.GEN_TRAINING, code=code)
        .values_list("name", flat=True)
        .first()
        or Subject.objects.filter(code=code).values_list("name", flat=True).first()
    )
    return name or KM_FALLBACK.get(code, code)


def _sniff_image(content: bytes) -> tuple[str, str]:
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    return "application/octet-stream", "bin"


def _fmt_dt(value) -> str:
    if not value:
        return ""
    try:
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, AttributeError):
        return str(value)


def _fmt_date(value) -> str:
    if not value:
        return ""
    return value.strftime("%Y-%m-%d") if hasattr(value, "strftime") else str(value)


def _find_unit(identifier: str) -> Unit | None:
    identifier = (identifier or "").strip()
    if not identifier:
        return None
    unit = Unit.objects.filter(dwid=identifier).first()
    if unit is None and identifier.isdigit():
        unit = Unit.objects.filter(pk=identifier).first()
    return unit


def _find_man(identifier: str) -> Man | None:
    identifier = (identifier or "").strip()
    if not identifier:
        return None
    return Man.objects.filter(pk=identifier).first()


def _man_unit(man: Man) -> Unit | None:
    if not man.dwid:
        return None
    return Unit.objects.filter(dwid=man.dwid).first()


def _man_area_name(man: Man) -> str:
    if man.area_code:
        return _area_name(man.area_code)
    unit = _man_unit(man)
    return unit.area_name if unit else ""


def _man_unit_name(man: Man) -> str:
    unit = _man_unit(man)
    return unit.name if unit else ""


def _pxzzh(man: Man) -> str:
    if not man.pxzxh:
        return ""
    return f"浙质检{int(man.pxzxh):06d}"


# ---------------------------------------------------------------------------
# 单位：添加 / 修改 / 营业执照 / 人员列表
# ---------------------------------------------------------------------------


def _unit_fields(unit: Unit | None, *, include_file: bool) -> list[dict]:
    unit = unit
    fields = [
        {
            "name": "name",
            "label": "单位名称",
            "type": "text",
            "value": unit.name if unit else "",
            "required": True,
            "readonly": unit is not None,
        },
        {
            "name": "area_code",
            "label": "地区",
            "type": "select",
            "value": unit.area_code if unit else "",
            "options": [("", "---请选择---")] + _area_options(),
            "required": True,
        },
        {
            "name": "address",
            "label": "单位地址",
            "type": "text",
            "value": unit.address if unit else "",
            "required": True,
        },
        {
            "name": "lxr",
            "label": "联系人",
            "type": "text",
            "value": unit.lxr if unit else "",
            "required": True,
        },
        {
            "name": "tel",
            "label": "联系电话(固)",
            "type": "text",
            "value": unit.tel if unit else "",
            "required": True,
        },
        {
            "name": "tel_move",
            "label": "移动电话",
            "type": "text",
            "value": unit.tel_move if unit else "",
            "required": True,
        },
        {
            "name": "email",
            "label": "E-mail",
            "type": "text",
            "value": unit.email if unit else "",
            "required": True,
        },
        {
            "name": "tax_bh",
            "label": "税务编号",
            "type": "text",
            "value": unit.tax_no if unit else "",
            "required": True,
        },
        {
            "name": "post_code",
            "label": "邮政编码",
            "type": "text",
            "value": unit.post_code if unit else "",
            "required": False,
        },
    ]
    if include_file:
        fields.append(
            {
                "name": "yyzz",
                "label": "单位营业执照图片",
                "type": "file",
                "required": unit is None,
                "hint": "（修改时如不上传，保留原营业执照；jpg/png，≤2MB）",
            }
        )
    return fields


def _check_phone(value: str, label: str) -> str:
    if not value.isdigit():
        return f"{label}请输入为数字！"
    return ""


def _validate_unit_post(request, unit: Unit | None) -> tuple[dict, str]:
    data = {
        "name": _post(request, "name") if unit is None else unit.name,
        "area_code": _post(request, "area_code"),
        "address": _post(request, "address"),
        "lxr": _post(request, "lxr"),
        "tel": _post(request, "tel"),
        "tel_move": _post(request, "tel_move"),
        "email": _post(request, "email"),
        "tax_bh": _post(request, "tax_bh"),
        "post_code": _post(request, "post_code"),
    }
    errors: list[str] = []
    labels = [
        ("name", "请输入单位名称！"),
        ("area_code", "请选择地区！"),
        ("address", "请输入单位地址！"),
        ("lxr", "请输入联系人！"),
        ("tel", "请输入联系电话！"),
        ("tel_move", "请输入移动电话！"),
        ("email", "请输入E-mail！"),
        ("tax_bh", "请输入税务编号！"),
    ]
    if unit is None:
        for key, message in labels:
            if not data[key]:
                errors.append(message)
    else:
        for key, message in labels[1:]:
            if not data[key]:
                errors.append(message)
    if data["tel"]:
        msg = _check_phone(data["tel"], "固定电话")
        if msg:
            errors.append(msg)
    if data["tel_move"]:
        msg = _check_phone(data["tel_move"], "移动电话")
        if msg:
            errors.append(msg)
    if data["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", data["email"]):
        errors.append("E-mail格式不正确！")
    if not data["area_code"] or data["area_code"] not in dict(_area_options()):
        if data["area_code"]:
            errors.append("地区代码不正确！")
    for key, label, limit in (
        ("name", "单位名称", 300),
        ("address", "单位地址", 300),
        ("lxr", "联系人", 100),
        ("tel", "固定电话", 50),
        ("tel_move", "移动电话", 50),
        ("email", "E-mail", 100),
        ("tax_bh", "税务编号", 32),
        ("post_code", "邮政编码", 32),
    ):
        if len(data[key]) > limit:
            errors.append(f"{label}长度不能超过{limit}个字符！")

    uploaded = request.FILES.get("yyzz")
    yyzz_bytes = b""
    if uploaded is not None:
        try:
            yyzz_bytes = uploaded.read()
        except Exception:  # pragma: no cover - 上传异常兜底
            yyzz_bytes = b""
        if len(yyzz_bytes) > 2 * 1024 * 1024:
            errors.append("上传文件超出了限制的大小！")
        elif yyzz_bytes:
            mime, _ext = _sniff_image(yyzz_bytes)
            if mime not in ("image/jpeg", "image/png"):
                errors.append("营业执照只收 jpg / png 图片！")
    elif unit is None or not unit.yyzz:
        errors.append("请上传单位营业执照图片文件！")

    if unit is None:
        if Unit.objects.filter(name=data["name"], area_code=data["area_code"]).exists():
            errors.append("该地区已有同名单位！")
    else:
        dup = (
            Unit.objects.filter(name=data["name"], area_code=data["area_code"])
            .exclude(pk=unit.pk)
            .exists()
        )
        if dup:
            errors.append("该地区已有同名单位！")
    data["yyzz"] = yyzz_bytes
    return data, " ".join(errors)


def view_unit_add_or_edit(request, unit: Unit | None):
    template = "enrollment/unit_library_form.html"
    if request.method == "POST":
        data, error = _validate_unit_post(request, unit)
        if error:
            messages.error(request, error)
        else:
            now = timezone.now()
            try:
                with transaction.atomic():
                    created = unit is None
                    if created:
                        area_code = data["area_code"]
                        unit = Unit.objects.create(
                            dwid=new_id().replace("-", "")[:32],
                            name=data["name"],
                            area_code=area_code,
                            area_name=_area_name(area_code),
                            address=data["address"],
                            lxr=data["lxr"],
                            tel=data["tel"],
                            tel_move=data["tel_move"],
                            email=data["email"],
                            tax_no=data["tax_bh"],
                            post_code=data["post_code"],
                            yyzz=data["yyzz"],
                            is_member="0",
                            source=Unit.SOURCE_MANUAL,
                            is_active=True,
                        )
                        _audit(
                            request,
                            AuditLog.ACTION_UNIT_CREATE,
                            AuditLog.OBJECT_UNIT,
                            unit.dwid,
                            {
                                "动作": "添加单位",
                                "单位名称": unit.name,
                                "地区": unit.area_code,
                                "改后": {
                                    "name": unit.name,
                                    "area_code": unit.area_code,
                                    "area_name": unit.area_name,
                                    "address": unit.address,
                                    "lxr": unit.lxr,
                                    "tel": unit.tel,
                                    "tel_move": unit.tel_move,
                                    "email": unit.email,
                                    "tax_no": unit.tax_no,
                                    "post_code": unit.post_code,
                                    "yyzz": bool(unit.yyzz),
                                },
                                "IP": _ip(request),
                            },
                            to_state="新增",
                            basis="单位人员库-添加单位",
                        )
                    else:
                        before = {
                            "name": unit.name,
                            "area_code": unit.area_code,
                            "area_name": unit.area_name,
                            "address": unit.address,
                            "lxr": unit.lxr,
                            "tel": unit.tel,
                            "tel_move": unit.tel_move,
                            "email": unit.email,
                            "tax_no": unit.tax_no,
                            "post_code": unit.post_code,
                            "yyzz": bool(unit.yyzz),
                        }
                        unit.area_code = data["area_code"]
                        unit.area_name = _area_name(data["area_code"])
                        unit.address = data["address"]
                        unit.lxr = data["lxr"]
                        unit.tel = data["tel"]
                        unit.tel_move = data["tel_move"]
                        unit.email = data["email"]
                        unit.tax_no = data["tax_bh"]
                        unit.post_code = data["post_code"]
                        if data["yyzz"]:
                            unit.yyzz = data["yyzz"]
                        unit.updated_at = now
                        unit.save()
                        # 单位主数据改了地区，人员库/报名表里的地区快照一起同步
                        if before["area_code"] != unit.area_code:
                            Man.objects.filter(dwid=unit.dwid).update(
                                area_code=unit.area_code
                            )
                            PxbmRegistration.objects.filter(dwid=unit.dwid).update(
                                area_code=unit.area_code, area_name=unit.area_name
                            )
                        after = {
                            "name": unit.name,
                            "area_code": unit.area_code,
                            "area_name": unit.area_name,
                            "address": unit.address,
                            "lxr": unit.lxr,
                            "tel": unit.tel,
                            "tel_move": unit.tel_move,
                            "email": unit.email,
                            "tax_no": unit.tax_no,
                            "post_code": unit.post_code,
                            "yyzz": bool(unit.yyzz),
                        }
                        _audit(
                            request,
                            AuditLog.ACTION_UNIT_EDIT,
                            AuditLog.OBJECT_UNIT,
                            unit.dwid,
                            {
                                "动作": "修改单位",
                                "单位名称": unit.name,
                                "改前": before,
                                "改后": after,
                                "IP": _ip(request),
                            },
                            from_state=before["area_code"],
                            to_state=after["area_code"],
                            basis="单位人员库-修改单位",
                        )
            except (IntegrityError, DataError):
                messages.error(request, "保存失败：该地区已有同名单位或单位ID重复！")
            else:
                messages.success(request, "添加成功！" if created else "保存成功！")
                return redirect(_screen_url("xhdwu_dwGl"))
    ctx = {
        "title": "修改单位" if unit else "添加单位",
        "action_url": request.path,
        "fields": _unit_fields(unit, include_file=True),
        "enctype": "multipart/form-data",
        "back_url": _screen_url("xhdwu_dwGl"),
        "submit_text": "保存" if unit else "添加",
        "current_yyzz": bool(unit and unit.yyzz),
        "hidden": {"id": unit.dwid} if unit else {},
    }
    return render(request, template, ctx)


def view_unit_license(request):
    identifier = _param(request, "id", "dwid", "pk")
    if not identifier:
        return _bad("缺少单位ID")
    unit = _find_unit(identifier)
    if unit is None:
        return HttpResponseNotFound("单位不存在")
    if unit.yyzz:
        mime, _ext = _sniff_image(bytes(unit.yyzz))
        return HttpResponse(bytes(unit.yyzz), content_type=mime)
    # 老库 DW.YYZZ 在 legacy_blob（外置文件），按老库行号回查
    content = _legacy_unit_license(unit.dwid)
    if content:
        mime, _ext = _sniff_image(content)
        return HttpResponse(content, content_type=mime)
    return HttpResponseNotFound("该单位没有上传营业执照")


def _legacy_unit_license(dwid: str) -> bytes:
    try:
        from apps.legacy.models import LegacyBlob, LegacyRow
    except Exception:  # pragma: no cover
        return b""
    try:
        row = (
            LegacyRow.objects.filter(source_table="DW")
            .filter(payload__ID=dwid)
            .first()
        )
        if not row:
            return b""
        blob = LegacyBlob.objects.filter(
            source_table="DW", source_rowid=row.source_rowid, column_name="YYZZ"
        ).first()
        if not blob or not blob.object_key:
            return b""
        return (settings.LEGACY_BLOB_DIR / blob.object_key).read_bytes()
    except Exception:  # 兼容老库 JSON 结构差异/文件缺失，统一按无执照处理
        return b""


def _unit_people_queryset(unit: Unit, kind: str):
    qs = Man.objects.filter(dwid=unit.dwid).exclude(del_flag="1")
    if kind == "sgz":
        qs = qs.exclude(Q(sgz_bh__isnull=True) | Q(sgz_bh=""))
    elif kind == "pxz":
        qs = qs.filter(is_jc="1", is_have_pxz="1")
    else:
        qs = qs.filter(is_jc="1")
    return qs.order_by("xm", "id")


def view_unit_people(request, kind: str):
    identifier = _param(request, "id", "dwid", "pk")
    if not identifier:
        return _bad("缺少单位ID")
    unit = _find_unit(identifier)
    if unit is None:
        return HttpResponseNotFound("单位不存在")
    title_map = {
        "members": f"{unit.name} - 单位全部人员",
        "sgz": f"{unit.name} - 有上岗证人员",
        "pxz": f"{unit.name} - 有培训证人员",
    }
    qs = _unit_people_queryset(unit, kind)
    total = qs.count()
    page = _page_number(request)
    rows_qs = qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    rows = []
    for man in rows_qs:
        rows.append(
            [
                man.xm or "",
                man.xb or "",
                _pxzzh(man) or "—",
                man.sgz_bh or "—",
                man.sfzhm or "",
                _fmt_date(man.csrq),
                _fmt_dt(man.addt),
                man.xl or "",
                man.zc or "",
                _man_unit_name(man),
            ]
        )
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": title_map[kind],
            "columns": [
                "姓名",
                "性别",
                "培训证证号",
                "上岗证号",
                "身份证号",
                "出生日期",
                "添加时间",
                "学历",
                "职称",
                "单位",
            ],
            "rows": rows,
            "pager": _pager(request, page, total),
            "back_url": _screen_url("xhdwu_dwGl"),
        },
    )


def view_unit_info(request):
    identifier = _param(request, "id", "dwid", "pk")
    if not identifier:
        return _bad("缺少单位ID")
    unit = _find_unit(identifier)
    if unit is None:
        return HttpResponseNotFound("单位不存在")
    rows = [
        ["单位名称", unit.name],
        ["地区", f"{unit.area_name or ''}（{unit.area_code or ''}）"],
        ["单位地址", unit.address],
        ["联系人", unit.lxr],
        ["联系电话(固)", unit.tel],
        ["移动电话", unit.tel_move],
        ["E-mail", unit.email],
        ["税务编号", unit.tax_no],
        ["邮政编码", unit.post_code],
        ["是否会员", "会员" if unit.is_member == "1" else "非会员"],
        ["营业执照", "有" if unit.yyzz else ("老库影像" if _legacy_unit_license(unit.dwid) else "无")],
    ]
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": f"单位信息 - {unit.name}",
            "columns": ["项目", "内容"],
            "rows": rows,
            "pager": {},
            "back_url": _screen_url("xhdwu_memberDwGl"),
            "no_header": True,
        },
    )


# ---------------------------------------------------------------------------
# 人员：添加 / 修改 / 详情 / 培训证 / 合格证
# ---------------------------------------------------------------------------


def _default_person_values(man: Man | None = None) -> dict:
    if man is None:
        return {
            "xm": "",
            "xb": "",
            "sfzhm": "",
            "tel_move": "",
            "xl_code": "",
            "xl_get_year": "",
            "xl_zy": "",
            "zc_code": "",
            "zc_get_year": "",
            "zc_zy": "",
        }
    return {
        "xm": man.xm or "",
        "xb": man.xb or "",
        "sfzhm": man.sfzhm or "",
        "tel_move": man.tel_move or "",
        "xl_code": man.xl_code or "",
        "xl_get_year": man.xl_get_year or "",
        "xl_zy": man.xl_zy or "",
        "zc_code": man.zc_code or "",
        "zc_get_year": man.zc_get_year or "",
        "zc_zy": man.zc_zy or "",
    }


def _person_fields(
    values: dict,
    *,
    unit: Unit | None,
    unit_name: str,
    show_unit_input: bool,
    show_tel_move: bool,
    editing: bool,
) -> list[dict]:
    fields: list[dict] = []
    if show_unit_input:
        fields.append(
            {
                "name": "dwm",
                "label": "单位名称",
                "type": "text",
                "value": unit_name,
                "required": True,
            }
        )
    elif unit is not None:
        fields.append(
            {
                "name": "dwm_display",
                "label": "单位名称",
                "type": "static",
                "value": unit.name,
                "required": False,
            }
        )
    fields += [
        {"name": "xm", "label": "姓名", "type": "text", "value": values["xm"], "required": True},
        {
            "name": "xb",
            "label": "性别",
            "type": "select",
            "value": values["xb"],
            "options": [("", "---请选择---"), ("男", "男"), ("女", "女")],
            "required": True,
        },
        {
            "name": "sfzhm",
            "label": "身份证号码",
            "type": "text",
            "value": values["sfzhm"],
            "required": True,
        },
    ]
    if show_tel_move:
        fields.append(
            {
                "name": "tel_move",
                "label": "移动电话",
                "type": "text",
                "value": values["tel_move"],
                "required": True,
            }
        )
    fields += [
        {
            "name": "xl_code",
            "label": "学历",
            "type": "select",
            "value": values["xl_code"],
            "options": _xl_options(),
            "required": True,
        },
        {
            "name": "xl_get_year",
            "label": "学历取得年度",
            "type": "text",
            "value": values["xl_get_year"],
            "required": True,
        },
        {
            "name": "xl_zy",
            "label": "学历专业",
            "type": "text",
            "value": values["xl_zy"],
            "required": True,
        },
        {
            "name": "zc_code",
            "label": "职称",
            "type": "select",
            "value": values["zc_code"],
            "options": _zc_options(),
            "required": True,
        },
        {
            "name": "zc_get_year",
            "label": "职称取得年度",
            "type": "text",
            "value": values["zc_get_year"],
            "required": True,
        },
        {
            "name": "zc_zy",
            "label": "职称专业",
            "type": "text",
            "value": values["zc_zy"],
            "required": True,
        },
        {
            "name": "photo",
            "label": "照片",
            "type": "file",
            "required": False,
            "hint": "（jpg，295×413 像素，≤2MB；不上传则保留原照片/不存照片）"
            if editing
            else "（jpg，295×413 像素，≤2MB）",
        },
    ]
    return fields


def _read_photo(request) -> tuple[bytes | None, str]:
    uploaded = request.FILES.get("photo")
    if uploaded is None:
        return b"", ""
    try:
        content = uploaded.read()
    except Exception:  # pragma: no cover
        return None, "上传的文件大小超出了限制！整个请求流的数据被卡断！"
    if len(content) > 2 * 1024 * 1024:
        return None, "上传的文件大小超出了限制！整个请求流的数据被卡断！"
    if len(content) == 0:
        return b"", ""
    if content[:3] != b"\xff\xd8\xff":
        return None, "照片请用分会指定的处理器处理后再上传！"
    try:
        with Image.open(io.BytesIO(content)) as img:
            if img.size != (295, 413):
                return None, "照片请用分会指定的处理器处理后再上传！"
    except Exception:
        return None, "照片请用分会指定的处理器处理后再上传！"
    return content, ""


def _validate_person_post(
    request,
    *,
    man: Man | None,
    fixed_unit: Unit | None,
) -> tuple[dict, str]:
    data = {
        "xm": _post(request, "xm").replace(" ", ""),
        "xb": _post(request, "xb"),
        "sfzhm": _post(request, "sfzhm").upper(),
        "tel_move": _post(request, "tel_move"),
        "xl_code": _post(request, "xl_code"),
        "xl_get_year": _post(request, "xl_get_year"),
        "xl_zy": _post(request, "xl_zy"),
        "zc_code": _post(request, "zc_code"),
        "zc_get_year": _post(request, "zc_get_year"),
        "zc_zy": _post(request, "zc_zy"),
        "dwm": _post(request, "dwm"),
    }
    errors: list[str] = []
    if not data["xm"]:
        errors.append("请输入姓名！")
    if data["xb"] not in ("男", "女"):
        errors.append("请选择性别！")
    birth = None
    gender = ""
    if not data["sfzhm"]:
        errors.append("请输入身份证号码！")
    else:
        try:
            birth, gender = services.parse_id_card(data["sfzhm"])
        except Exception as exc:
            errors.append(str(exc) or "身份证号码不正确！")
        else:
            if data["xb"] in ("男", "女") and gender != data["xb"]:
                errors.append(
                    f"性别不正确，身份证号码中为“{gender}”，请核对！"
                )
    # 老 AddMan / EditMan 服务端 check() 只校验照片、身份证、单位与重复；
    # 学历/职称等字段由页面表单约束，这里对“填了但填错”的给可读中文提示，
    # 空值按老库行为允许入库（避免历史数据/精简调用被卡死）。
    if data["xl_code"] and data["xl_code"] not in dict(XL_FALLBACK):
        errors.append("学历代码不正确！")
    if data["zc_code"] and data["zc_code"] not in dict(ZC_FALLBACK):
        errors.append("职称代码不正确！")
    # 老库 `xl`/`zc` 是名称快照，未知代码则留空，避免写入自造名称。
    for key, label in (
        ("xl_get_year", "学历取得年度必须是4位数字！"),
        ("zc_get_year", "职称取得年度必须是4位数字！"),
    ):
        if data[key] and not re.fullmatch(r"\d{4}", data[key]):
            errors.append(label)
    for key, label, limit in (
        ("xm", "姓名", 32),
        ("tel_move", "移动电话", 32),
        ("xl_zy", "学历专业", 32),
        ("zc_zy", "职称专业", 32),
    ):
        if len(data[key]) > limit:
            errors.append(f"{label}长度不能超过{limit}个字符！")

    unit = fixed_unit
    if unit is None and man is None:
        if not data["dwm"]:
            errors.append("请输入单位名称！")
        else:
            units = list(Unit.objects.filter(name=data["dwm"]))
            if len(units) == 0:
                errors.append("该单位不存在！")
            elif len(units) > 1:
                errors.append("该单位有多个！")
            else:
                unit = units[0]

    if man is None and data["sfzhm"]:
        dup = Man.objects.filter(sfzhm=data["sfzhm"]).exclude(del_flag="1").count()
        if dup == 1:
            errors.append("该身份证号码已存在！")
        elif dup > 1:
            errors.append(f"该身份证号码已存在！且有多个({dup})身份证号码相同！")
    if man is not None and data["sfzhm"]:
        dup = (
            Man.objects.filter(sfzhm=data["sfzhm"])
            .exclude(pk=man.pk)
            .exclude(del_flag="1")
            .count()
        )
        if dup:
            errors.append("该身份证号码已存在！")

    photo, photo_error = _read_photo(request)
    if photo is None:
        return data, photo_error
    data["photo"] = photo
    data["birth"] = birth
    data["gender"] = gender
    data["unit"] = unit
    data["xl_name"] = _xl_name(data["xl_code"])
    data["zc_name"] = _zc_name(data["zc_code"])
    return data, " ".join(errors)


def _csrq_from_birth(birth: date | None):
    if birth is None:
        return None
    return timezone.make_aware(datetime.combine(birth, time.min))


def view_person_add_or_edit(request, man: Man | None):
    fixed_unit = None
    if man is not None:
        fixed_unit = _man_unit(man)
    identifier = _param(request, "id", "dwid", "pk")
    if man is None and identifier and not _param(request, "dwm"):
        fixed_unit = _find_unit(identifier)
        if fixed_unit is None and _param(request, "dwid"):
            return HttpResponseNotFound("单位不存在")
    if _param(request, "dwid") and man is None:
        fixed_unit = _find_unit(_param(request, "dwid"))
        if fixed_unit is None:
            return HttpResponseNotFound("单位不存在")

    show_unit_input = fixed_unit is None and man is None
    show_tel_move = show_unit_input or man is not None
    values = _default_person_values(man)

    if request.method == "POST":
        data, error = _validate_person_post(request, man=man, fixed_unit=fixed_unit)
        if error:
            messages.error(request, error)
            values.update({k: data.get(k, "") for k in values})
        else:
            unit = data["unit"] or fixed_unit or (man and _man_unit(man))
            if unit is None:
                messages.error(request, "该单位不存在！")
            else:
                now = timezone.now()
                try:
                    with transaction.atomic():
                        if man is None:
                            man = Man.objects.create(
                                dwid=unit.dwid,
                                xm=data["xm"],
                                xb=data["xb"],
                                sfzhm=data["sfzhm"],
                                csrq=_csrq_from_birth(data["birth"]),
                                area_code=unit.area_code,
                                tel_move=data["tel_move"],
                                xl=data["xl_name"],
                                xl_code=data["xl_code"],
                                xl_get_year=data["xl_get_year"],
                                xl_zy=data["xl_zy"],
                                zc=data["zc_name"],
                                zc_code=data["zc_code"],
                                zc_get_year=data["zc_get_year"],
                                zc_zy=data["zc_zy"],
                                from_f="单位人员库",
                                addt=now,
                                add_self="0",
                                is_have_pxz="0",
                                is_jc="1",
                                is_member="1"
                                if DwMember.objects.filter(name=unit.name)
                                .exclude(del_flag="1")
                                .exists()
                                else "0",
                                mycx="1",
                            )
                            PxbmPhoto.objects.update_or_create(
                                id=man.id,
                                defaults={
                                    "xm": man.xm,
                                    "sfzhm": man.sfzhm,
                                    "area_code": unit.area_code,
                                    "area_name": unit.area_name,
                                    "dwid": unit.dwid,
                                    "dwm": unit.name,
                                    "photo": data["photo"] or b"",
                                    "photo_mime": "image/jpeg" if data["photo"] else "",
                                    "zt": PxbmPhoto.ZT_PASSED,
                                    "addt": now,
                                    "ty": PxbmPhoto.TY_ADDU_PX,
                                    "edit_t": now,
                                },
                            )
                            _audit(
                                request,
                                AuditLog.ACTION_MAN_CREATE,
                                AuditLog.OBJECT_MAN,
                                man.id,
                                {
                                    "动作": "添加人员",
                                    "改后": {
                                        "xm": man.xm,
                                        "xb": man.xb,
                                        "sfzhm": man.sfzhm,
                                        "dwid": man.dwid,
                                        "dwm": unit.name,
                                        "area_code": man.area_code,
                                        "tel_move": man.tel_move,
                                        "xl_code": man.xl_code,
                                        "xl": man.xl,
                                        "xl_get_year": man.xl_get_year,
                                        "xl_zy": man.xl_zy,
                                        "zc_code": man.zc_code,
                                        "zc": man.zc,
                                        "zc_get_year": man.zc_get_year,
                                        "zc_zy": man.zc_zy,
                                    },
                                    "IP": _ip(request),
                                },
                                to_state="新增",
                                basis="单位人员库-添加人员"
                                + (f"（单位：{unit.name}）" if unit else ""),
                            )
                        else:
                            before = {
                                "xm": man.xm or "",
                                "xb": man.xb or "",
                                "sfzhm": man.sfzhm or "",
                                "tel_move": man.tel_move or "",
                                "xl_code": man.xl_code or "",
                                "xl": man.xl or "",
                                "xl_get_year": man.xl_get_year or "",
                                "xl_zy": man.xl_zy or "",
                                "zc_code": man.zc_code or "",
                                "zc": man.zc or "",
                                "zc_get_year": man.zc_get_year or "",
                                "zc_zy": man.zc_zy or "",
                            }
                            old_sfzhm = man.sfzhm or ""
                            old_xm = man.xm or ""
                            man.xm = data["xm"]
                            man.xb = data["xb"]
                            man.sfzhm = data["sfzhm"]
                            man.csrq = _csrq_from_birth(data["birth"])
                            man.tel_move = data["tel_move"]
                            man.xl_code = data["xl_code"]
                            man.xl = data["xl_name"]
                            man.xl_get_year = data["xl_get_year"]
                            man.xl_zy = data["xl_zy"]
                            man.zc_code = data["zc_code"]
                            man.zc = data["zc_name"]
                            man.zc_get_year = data["zc_get_year"]
                            man.zc_zy = data["zc_zy"]
                            man.mycx = "1"
                            man.save()
                            # 同步报名表、照片表（对应老库 p_edit_man2 的更新范围）
                            PxbmRegistration.objects.filter(u_id=man.id).update(
                                xm=man.xm, xb=man.xb, sfzhm=man.sfzhm
                            )
                            photo_obj = PxbmPhoto.objects.filter(pk=man.id).first()
                            if photo_obj is not None:
                                photo_obj.xm = man.xm
                                photo_obj.sfzhm = man.sfzhm
                                photo_obj.area_code = man.area_code
                                photo_obj.area_name = _man_area_name(man)
                                photo_obj.dwid = man.dwid
                                photo_obj.dwm = unit.name
                                if data["photo"]:
                                    photo_obj.photo = data["photo"]
                                    photo_obj.photo_mime = "image/jpeg"
                                photo_obj.zt = PxbmPhoto.ZT_PASSED
                                photo_obj.edit_t = now
                                photo_obj.save()
                            else:
                                PxbmPhoto.objects.create(
                                    id=man.id,
                                    xm=man.xm,
                                    sfzhm=man.sfzhm,
                                    area_code=man.area_code,
                                    area_name=_man_area_name(man),
                                    dwid=man.dwid,
                                    dwm=unit.name,
                                    photo=data["photo"] or b"",
                                    photo_mime="image/jpeg" if data["photo"] else "",
                                    zt=PxbmPhoto.ZT_PASSED,
                                    addt=now,
                                    ty=PxbmPhoto.TY_ADDU_PX,
                                    edit_t=now,
                                )
                            # 同步新域证书（老 p_edit_man2 更新 PXZ_INFO 的姓名/身份证）
                            if old_sfzhm and man.sfzhm and old_sfzhm != man.sfzhm:
                                if not Certificate.objects.filter(
                                    sfzhm=man.sfzhm
                                ).exists():
                                    Certificate.objects.filter(sfzhm=old_sfzhm).update(
                                        xm=man.xm, sfzhm=man.sfzhm
                                    )
                            else:
                                Certificate.objects.filter(sfzhm=man.sfzhm).update(
                                    xm=man.xm
                                )
                            after = {
                                "xm": man.xm,
                                "xb": man.xb,
                                "sfzhm": man.sfzhm,
                                "tel_move": man.tel_move,
                                "xl_code": man.xl_code,
                                "xl": man.xl,
                                "xl_get_year": man.xl_get_year,
                                "xl_zy": man.xl_zy,
                                "zc_code": man.zc_code,
                                "zc": man.zc,
                                "zc_get_year": man.zc_get_year,
                                "zc_zy": man.zc_zy,
                            }
                            changed = {
                                k: {"改前": before[k], "改后": after[k]}
                                for k in after
                                if before[k] != after[k]
                            }
                            old_nr = (
                                f"xm:{old_xm} ; xb:{before['xb']} ; sfzhm:{old_sfzhm}"
                            )
                            ManBaseinfoEditHi.objects.create(
                                u_id=man.id,
                                xm=man.xm,
                                xb=man.xb,
                                sfzhm=man.sfzhm,
                                addt=now,
                                old_nr=old_nr,
                            )
                            _audit(
                                request,
                                AuditLog.ACTION_MAN_EDIT,
                                AuditLog.OBJECT_MAN,
                                man.id,
                                {
                                    "动作": "修改人员",
                                    "改前": before,
                                    "改后": after,
                                    "变更字段": changed,
                                    "IP": _ip(request),
                                },
                                from_state=old_sfzhm[:16],
                                to_state=(man.sfzhm or "")[:16],
                                basis="单位人员库-修改人员（省协会直接修改，不走机构申请审批链）",
                            )
                except (IntegrityError, DataError):
                    messages.error(request, "保存失败：人员信息与现有数据冲突或字段过长！")
                else:
                    messages.success(request, "修改成功！" if man else "添加成功！")
                    if _param(request, "dwid"):
                        return redirect(_screen_url("xhdwu_dwGl"))
                    return redirect(_screen_url("xhdwu_manGl"))

    unit_name = (
        fixed_unit.name
        if fixed_unit
        else (man and _man_unit_name(man)) or _post(request, "dwm")
    )
    ctx = {
        "title": "修改人员" if man else "添加人员",
        "action_url": request.path + (f"?dwid={fixed_unit.dwid}" if fixed_unit else ""),
        "fields": _person_fields(
            values,
            unit=fixed_unit,
            unit_name=unit_name,
            show_unit_input=show_unit_input,
            show_tel_move=show_tel_move,
            editing=man is not None,
        ),
        "enctype": "multipart/form-data",
        "back_url": _screen_url(
            "xhdwu_dwGl" if _param(request, "dwid") else "xhdwu_manGl"
        ),
        "submit_text": "保存" if man else "添加",
        "hidden": {"id": man.id} if man else ({"dwid": fixed_unit.dwid} if fixed_unit else {}),
    }
    return render(request, "enrollment/unit_library_form.html", ctx)


def view_man_detail(request):
    identifier = _param(request, "id", "pk")
    if not identifier:
        return _bad("缺少人员ID")
    man = _find_man(identifier)
    if man is None:
        return HttpResponseNotFound("人员不存在")
    unit = _man_unit(man)
    rows = [
        [man.xm or "", man.xb or "", man.sfzhm or ""],
        [unit.name if unit else "", f"{_man_area_name(man)}（{man.area_code or ''}）", man.tel_move or ""],
        [
            f"{man.xl or ''} / {man.xl_get_year or ''} / {man.xl_zy or ''}",
            f"{man.zc or ''} / {man.zc_get_year or ''} / {man.zc_zy or ''}",
            man.sgz_bh or "—",
        ],
        [
            _pxzzh(man) or "—",
            f"发证：{_fmt_date(man.px_fzrq)} 换证：{_fmt_date(man.px_hzrq)}",
            "有培训证" if man.is_have_pxz == "1" else "无培训证",
        ],
    ]
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": f"人员信息 - {man.xm or ''}",
            "columns": ["姓名/性别/身份证", "单位/地区/移动电话", "学历/职称/上岗证", "培训证"],
            "rows": rows,
            "pager": {},
            "back_url": _screen_url("xhdwu_manGl"),
            "no_header": False,
        },
    )


def view_man_cert(request, kind: str):
    identifier = _param(request, "id", "pk")
    if not identifier:
        return _bad("缺少人员ID")
    man = _find_man(identifier)
    if man is None:
        return HttpResponseNotFound("人员不存在")
    cert = (
        Certificate.objects.filter(sfzhm=man.sfzhm)
        .prefetch_related("subjects")
        .order_by("-created_at")
        .first()
    )
    subjects = []
    if cert:
        if kind == "pxz":
            subjects = [
                s
                for s in cert.subjects.all()
                if s.kind in (CertificateSubject.KIND_PREV, CertificateSubject.KIND_SGZ, CertificateSubject.KIND_HGZ_OLD)
            ] or list(cert.subjects.all())
        else:
            subjects = [
                s
                for s in cert.subjects.all()
                if s.kind not in (CertificateSubject.KIND_PREV,)
            ] or list(cert.subjects.all())
    title = "培训证信息" if kind == "pxz" else "合格证信息"
    ctx = {
        "title": f"{title} - {man.xm or ''}",
        "man": man,
        "cert": cert,
        "subjects": subjects,
        "kind": kind,
        "pxzzh": _pxzzh(man),
        "area_name": _man_area_name(man),
        "unit_name": _man_unit_name(man),
        "back_url": _screen_url("xhdwu_manGl"),
    }
    return render(request, "enrollment/unit_cert.html", ctx)


# ---------------------------------------------------------------------------
# 人员历史
# ---------------------------------------------------------------------------


def view_man_history(request):
    qs = ManBaseinfoEditHi.objects.all().order_by("-addt", "-id")
    xm = _param(request, "xm")
    sfzhm = _param(request, "sfzhm")
    if xm:
        qs = qs.filter(xm__icontains=xm)
    if sfzhm:
        qs = qs.filter(sfzhm__icontains=sfzhm)
    total = qs.count()
    page = _page_number(request)
    rows = []
    for item in qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        rows.append(
            [
                item.xm or "",
                item.xb or "",
                item.sfzhm or "",
                _fmt_dt(item.addt),
                item.old_nr or "",
            ]
        )
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": "人员修改历史",
            "columns": ["姓名", "性别", "身份证号码", "修改时间", "修改前内容"],
            "rows": rows,
            "pager": _pager(request, page, total),
            "back_url": _screen_url("xhdwu_manGl"),
        },
    )


def view_km_lock_history(request):
    qs = ManLockKmHi.objects.all().order_by("-addt", "-id")
    xm = _param(request, "xm")
    sfzhm = _param(request, "sfzhm")
    if xm:
        qs = qs.filter(xm__icontains=xm)
    if sfzhm:
        qs = qs.filter(sfzhm__icontains=sfzhm)
    total = qs.count()
    page = _page_number(request)
    rows = []
    for item in qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        rows.append(
            [
                item.xm or "",
                item.xb if hasattr(item, "xb") else "",
                item.sfzhm or "",
                item.dwm or "",
                item.kms or "",
                "锁定" if item.ty == "1" else "解锁",
                item.yy or "",
                _fmt_dt(item.addt),
            ]
        )
    # 老表没有性别列，去掉占位以对齐旧表头
    for row in rows:
        row.pop(1)
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": "人员科目锁定/解锁历史",
            "columns": ["姓名", "身份证号码", "单位", "科目", "类型", "原因", "操作时间"],
            "rows": rows,
            "pager": _pager(request, page, total),
            "back_url": _screen_url("xhdwu_manGl"),
        },
    )


def view_km_del_history(request):
    qs = ManDelKmHi.objects.all().order_by("-addt", "-id")
    xm = _param(request, "xm")
    sfzhm = _param(request, "sfzhm")
    if xm:
        qs = qs.filter(xm__icontains=xm)
    if sfzhm:
        qs = qs.filter(sfzhm__icontains=sfzhm)
    total = qs.count()
    page = _page_number(request)
    rows = []
    for item in qs[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        rows.append(
            [
                item.xm or "",
                item.sfzhm or "",
                item.dwm or "",
                item.kms or "",
                item.yy or "",
                _fmt_dt(item.addt),
            ]
        )
    return render(
        request,
        "enrollment/unit_table.html",
        {
            "title": "人员科目撤销历史",
            "columns": ["姓名", "身份证号码", "单位", "科目", "原因", "撤销时间"],
            "rows": rows,
            "pager": _pager(request, page, total),
            "back_url": _screen_url("xhdwu_manGl"),
        },
    )


# ---------------------------------------------------------------------------
# 锁定 / 撤销科目
# ---------------------------------------------------------------------------


def _km_queryset(man: Man):
    return (
        ManKm.objects.filter(u_id=man.id)
        .exclude(del_flag="1")
        .order_by("kmcode", "id")
    )


def _km_rows(man: Man):
    rows = []
    for km in _km_queryset(man):
        rows.append(
            {
                "id": km.id,
                "kmcode": km.kmcode or "",
                "kmm": _km_name(km.kmcode or ""),
                "is_lock": km.is_lock == "1",
                "addt": _fmt_dt(km.addt),
                "ty": km.ty or "",
            }
        )
    return rows


def view_km_page(request, man: Man, mode: str):
    """mode: lock（锁定/解锁页面） or del（撤销科目页面）。"""
    if mode == "lock":
        title = "锁定/解锁科目"
        post_action = _screen_url("xhdwu_manGl", "man-lock")
        back_action = "man-lock"
    else:
        title = "撤销科目"
        post_action = _screen_url("xhdwu_manGl", "man-unlock")
        back_action = "man-unlock"
    return render(
        request,
        "enrollment/unit_km.html",
        {
            "title": f"{title} - {man.xm or ''}",
            "man": man,
            "unit_name": _man_unit_name(man),
            "rows": _km_rows(man),
            "mode": mode,
            "post_action": post_action,
            "back_url": _screen_url("xhdwu_manGl"),
            "op_lock_label": "锁定/解锁",
            "op_del_label": "撤销",
        },
    )


def _selected_km(man: Man, request) -> list[ManKm]:
    ids: list[str] = []
    if hasattr(request.POST, "getlist"):
        ids = [str(v).strip() for v in request.POST.getlist("ids") if str(v).strip()]
    single = _param(request, "opId", "id")
    if single and single not in ids:
        ids.append(single)
    if not ids:
        return []
    return list(_km_queryset(man).filter(id__in=ids))


def _km_names(rows: list[ManKm]) -> str:
    return " , ".join(
        f"({row.kmcode or ''}) {_km_name(row.kmcode or '')}" for row in rows
    )


def view_km_lock(request):
    _require_post(request)
    uid = _param(request, "uid", "u_id", "man_id", "id")
    if not uid:
        return _bad("缺少人员ID")
    man = _find_man(uid)
    if man is None:
        return HttpResponseNotFound("人员不存在")
    op = _post(request, "opType")
    v = _post(request, "v")
    if op in ("bat_lock", "lock"):
        if v not in ("0", "1"):
            return _bad("锁定/解锁类型不正确！")
    elif op not in ("", "bat_lock", "lock"):
        return _bad("不支持的操作类型！")
    else:
        # 单条表单可能直接带 v
        v = _post(request, "v") or "1"
        if v not in ("0", "1"):
            return _bad("锁定/解锁类型不正确！")
    rows = _selected_km(man, request)
    v2 = "锁定" if v == "1" else "解锁"
    if not rows:
        return _bad(f"请选择要{v2}的科目！")
    yy = _post(request, "yy").strip()
    if not yy:
        return _bad(f"请输入{v2}的原因！")
    now = timezone.now()
    old_state = " , ".join(f"{r.kmcode}:{r.is_lock}" for r in rows)
    try:
        with transaction.atomic():
            ManKm.objects.filter(id__in=[r.id for r in rows]).update(is_lock=v)
            ManLockKmHi.objects.create(
                u_id=man.id,
                xm=man.xm or "",
                sfzhm=man.sfzhm or "",
                dwid=man.dwid or "",
                dwm=_man_unit_name(man),
                yy=yy,
                kms=_km_names(rows),
                addt=now,
                ty=v,
            )
            _audit(
                request,
                AuditLog.ACTION_KM_LOCK if v == "1" else AuditLog.ACTION_KM_UNLOCK,
                AuditLog.OBJECT_MAN,
                man.id,
                {
                    "动作": v2 + "科目",
                    "人员": man.xm or "",
                    "单位": _man_unit_name(man),
                    "改前": old_state,
                    "改后": f"{','.join(r.kmcode or '' for r in rows)}:{v}",
                    "原因": yy,
                    "IP": _ip(request),
                },
                from_state=old_state[:16],
                to_state=v,
                basis=f"单位人员库-{v2}科目",
            )
    except Exception as exc:  # pragma: no cover - DB 层兜底
        return _bad(f"抱歉！{v2}失败！{exc}")
    messages.success(request, f"{v2}成功！")
    return redirect(_screen_url("xhdwu_manGl", "man-lock") + f"?uid={man.id}")


def view_km_del(request):
    _require_post(request)
    uid = _param(request, "uid", "u_id", "man_id", "id")
    if not uid:
        return _bad("缺少人员ID")
    man = _find_man(uid)
    if man is None:
        return HttpResponseNotFound("人员不存在")
    op = _post(request, "opType")
    if op and op not in ("bat_del", "del"):
        return _bad("不支持的操作类型！")
    rows = _selected_km(man, request)
    if not rows:
        return _bad("请选择要撤销的科目！")
    yy = _post(request, "yy").strip()
    if not yy:
        return _bad("请输入撤销的原因！")
    now = timezone.now()
    names = _km_names(rows)
    old_state = " , ".join(f"{r.kmcode}:{r.is_lock}" for r in rows)
    try:
        with transaction.atomic():
            ManKm.objects.filter(id__in=[r.id for r in rows]).update(
                del_flag="1", del_at=now
            )
            ManDelKmHi.objects.create(
                u_id=man.id,
                xm=man.xm or "",
                sfzhm=man.sfzhm or "",
                dwid=man.dwid or "",
                dwm=_man_unit_name(man),
                yy=yy,
                kms=names,
                addt=now,
            )
            _audit(
                request,
                AuditLog.ACTION_KM_DEL,
                AuditLog.OBJECT_MAN,
                man.id,
                {
                    "动作": "撤销科目",
                    "人员": man.xm or "",
                    "单位": _man_unit_name(man),
                    "改前": old_state,
                    "改后": "已撤销（打标记，不物理删除）",
                    "科目": names,
                    "原因": yy,
                    "IP": _ip(request),
                },
                from_state=old_state[:16],
                to_state="撤销",
                basis="单位人员库-撤销科目",
            )
    except Exception as exc:  # pragma: no cover
        return _bad(f"抱歉！撤销失败！{exc}")
    messages.success(request, "撤销成功！")
    return redirect(_screen_url("xhdwu_manGl", "man-unlock") + f"?uid={man.id}")


# ---------------------------------------------------------------------------
# 会员单位
# ---------------------------------------------------------------------------


def _member_filtered(request):
    qs = DwMember.objects.exclude(del_flag="1")
    area = _param(request, "area", "area_code")
    m1 = _param(request, "m1")
    m2 = _param(request, "m2")
    dw = _param(request, "dw", "name")
    if area:
        qs = qs.filter(area_code=area)
    if m1 == "1":
        qs = qs.filter(n=1)
    elif m1 == "0":
        qs = qs.exclude(n=1)
    if m2 == "1":
        qs = qs.filter(n2=1)
    elif m2 == "0":
        qs = qs.exclude(n2=1)
    if dw:
        qs = qs.filter(name__icontains=dw)
    return qs.order_by("area_code", "id")


def _member_fields(member: DwMember | None) -> list[dict]:
    return [
        {
            "name": "name",
            "label": "会员单位名称",
            "type": "text",
            "value": member.name if member else "",
            "required": True,
        },
        {
            "name": "post_code",
            "label": "邮编",
            "type": "text",
            "value": member.post_code if member else "",
            "required": False,
        },
        {
            "name": "area_code",
            "label": "地区",
            "type": "select",
            "value": member.area_code if member else "",
            "options": [("", "---请选择---")] + _area_options(),
            "required": True,
        },
    ]


def view_member_add_or_edit(request, member: DwMember | None):
    if request.method == "POST":
        name = _post(request, "name")
        post_code = _post(request, "post_code")
        area_code = _post(request, "area_code")
        errors = []
        if not name:
            errors.append("请输入会员单位名称！")
        if len(name) > 300:
            errors.append("会员单位名称长度不能超过300个字符！")
        if len(post_code) > 32:
            errors.append("邮政编码长度不能超过32个字符！")
        if not area_code or area_code not in dict(_area_options()):
            errors.append("请选择地区！")
        if errors:
            messages.error(request, " ".join(errors))
        else:
            now = timezone.now()
            try:
                with transaction.atomic():
                    if member is None:
                        member = DwMember.objects.create(
                            name=name,
                            post_code=post_code,
                            area_code=area_code,
                            area_name=_area_name(area_code),
                            xh=None,
                            n=None,
                            n2=None,
                            addt=now,
                        )
                        _audit(
                            request,
                            AuditLog.ACTION_MEMBER_ADD,
                            AuditLog.OBJECT_DW_MEMBER,
                            member.id,
                            {
                                "动作": "添加会员单位",
                                "改后": {
                                    "name": member.name,
                                    "post_code": member.post_code,
                                    "area_code": member.area_code,
                                    "area_name": member.area_name,
                                },
                                "IP": _ip(request),
                            },
                            to_state="新增",
                            basis="单位人员库-会员单位-添加会员",
                        )
                    else:
                        before = {
                            "name": member.name,
                            "post_code": member.post_code,
                            "area_code": member.area_code,
                            "area_name": member.area_name,
                        }
                        member.name = name
                        member.post_code = post_code
                        member.area_code = area_code
                        member.area_name = _area_name(area_code)
                        member.save()
                        _audit(
                            request,
                            AuditLog.ACTION_MEMBER_EDIT,
                            AuditLog.OBJECT_DW_MEMBER,
                            member.id,
                            {
                                "动作": "修改会员单位",
                                "改前": before,
                                "改后": {
                                    "name": member.name,
                                    "post_code": member.post_code,
                                    "area_code": member.area_code,
                                    "area_name": member.area_name,
                                },
                                "IP": _ip(request),
                            },
                            from_state=before["area_code"],
                            to_state=member.area_code,
                            basis="单位人员库-会员单位-修改会员",
                        )
            except Exception:
                messages.error(request, "保存失败，请稍后再试！")
            else:
                messages.success(request, "保存成功！")
                return redirect(_screen_url("xhdwu_memberDwGl"))
    ctx = {
        "title": "修改会员单位" if member else "添加会员",
        "action_url": request.path,
        "fields": _member_fields(member),
        "enctype": "multipart/form-data",
        "back_url": _screen_url("xhdwu_memberDwGl"),
        "submit_text": "保存" if member else "添加",
        "hidden": {"id": member.id} if member else {},
    }
    return render(request, "enrollment/unit_library_form.html", ctx)


def _sync_member_rows(rows: list[DwMember]) -> int:
    """等价老过程 p_dw_member_synchronized / p_dw_member_synch。"""
    # 一次性读单位主数据聚合，避免逐条会员（362 条）跨网查询拖慢页面。
    by_name: dict[str, int] = {}
    by_name_area: dict[tuple[str, str], int] = {}
    dwids_by_name: dict[str, list[str]] = {}
    for name, area_name, dwid in Unit.objects.values_list(
        "name", "area_name", "dwid"
    ):
        by_name[name] = by_name.get(name, 0) + 1
        by_name_area[(name, area_name)] = by_name_area.get((name, area_name), 0) + 1
        dwids_by_name.setdefault(name, []).append(dwid)
    changed = 0
    for row in rows:
        name = row.name or ""
        area = row.area_name or ""
        n = by_name.get(name, 0) if name else 0
        n2 = by_name_area.get((name, area), 0) if name and area else 0
        dwid = dwids_by_name[name][0] if n == 1 else ""
        if (row.n, row.n2, row.dwid or "") != (n, n2, dwid):
            changed += 1
        row.n = n
        row.n2 = n2
        row.dwid = dwid
    if rows:
        DwMember.objects.bulk_update(rows, ["n", "n2", "dwid"], batch_size=500)
    return changed


def _valid_members(dwid_list: list[str], *, clear_all: bool) -> None:
    """等价 p_ok_all_dw_member / p_ok_dw_member 的生效逻辑。"""
    if clear_all:
        Unit.objects.update(is_member="0")
        Man.objects.update(is_member="0")
    if dwid_list:
        Unit.objects.filter(dwid__in=dwid_list).update(is_member="1")
        Man.objects.filter(dwid__in=dwid_list).update(is_member="1")


def view_member_sync_all(request):
    _require_post(request)
    rows = list(DwMember.objects.exclude(del_flag="1"))
    with transaction.atomic():
        changed = _sync_member_rows(rows)
        _audit(
            request,
            AuditLog.ACTION_MEMBER_SYNC,
            AuditLog.OBJECT_DW_MEMBER,
            "all",
            {
                "动作": "同步全部会员单位",
                "会员数": len(rows),
                "发生变化条数": changed,
                "IP": _ip(request),
            },
            to_state="同步全部",
            basis="单位人员库-会员单位-同步全部（等价 p_dw_member_synchronized）",
        )
    messages.success(request, f"同步全部完成，共 {len(rows)} 条，其中 {changed} 条有变化。")
    return redirect(_screen_url("xhdwu_memberDwGl"))


def view_member_valid_all(request):
    _require_post(request)
    dwids = list(
        DwMember.objects.exclude(del_flag="1")
        .exclude(dwid__isnull=True)
        .exclude(dwid="")
        .values_list("dwid", flat=True)
        .distinct()
    )
    with transaction.atomic():
        _valid_members(dwids, clear_all=True)
        _audit(
            request,
            AuditLog.ACTION_MEMBER_VALID,
            AuditLog.OBJECT_DW_MEMBER,
            "all",
            {
                "动作": "生效全部会员单位",
                "生效单位ID": dwids,
                "单位数": len(dwids),
                "IP": _ip(request),
            },
            to_state="生效全部",
            basis="单位人员库-会员单位-生效全部（等价 p_ok_all_dw_member）",
        )
    messages.success(request, f"生效全部完成，共生效 {len(dwids)} 个单位。")
    return redirect(_screen_url("xhdwu_memberDwGl"))


def view_member_row_action(request, action: str):
    _require_post(request)
    mid = _param(request, "id", "mid", "pk")
    if not mid:
        return _bad("缺少会员单位ID")
    member = DwMember.objects.filter(pk=mid).exclude(del_flag="1").first()
    if member is None:
        return HttpResponseNotFound("会员单位不存在")
    now = timezone.now()
    if action == "sync":
        with transaction.atomic():
            _sync_member_rows([member])
            _audit(
                request,
                AuditLog.ACTION_MEMBER_SYNC,
                AuditLog.OBJECT_DW_MEMBER,
                member.id,
                {
                    "动作": "同步会员单位",
                    "会员": member.name,
                    "n": member.n,
                    "n2": member.n2,
                    "dwid": member.dwid,
                    "IP": _ip(request),
                },
                basis="单位人员库-会员单位-同步该条",
            )
        messages.success(request, "同步完成！")
    elif action == "valid":
        with transaction.atomic():
            _valid_members([member.dwid] if member.dwid else [], clear_all=False)
            _audit(
                request,
                AuditLog.ACTION_MEMBER_VALID,
                AuditLog.OBJECT_DW_MEMBER,
                member.id,
                {
                    "动作": "生效该会员单位",
                    "会员": member.name,
                    "dwid": member.dwid,
                    "IP": _ip(request),
                },
                basis="单位人员库-会员单位-生效该条",
            )
        messages.success(request, "生效完成！")
    elif action == "delete":
        before = {"name": member.name, "dwid": member.dwid, "n": member.n}
        with transaction.atomic():
            dwid = member.dwid
            member.del_flag = "1"
            member.del_at = now
            member.save(update_fields=["del_flag", "del_at"])
            # 老 YwUtils2.memberDwGl_del：删会员后，把对应单位/人员 is_member 置 0
            if dwid:
                Unit.objects.filter(dwid=dwid).update(is_member="0")
                Man.objects.filter(dwid=dwid).update(is_member="0")
            _audit(
                request,
                AuditLog.ACTION_MEMBER_DEL,
                AuditLog.OBJECT_DW_MEMBER,
                member.id,
                {
                    "动作": "删除会员单位（打标记）",
                    "改前": before,
                    "改后": {"del_flag": "1"},
                    "IP": _ip(request),
                },
                from_state="有效",
                to_state="已删除标记",
                basis="单位人员库-会员单位-删除此会员",
            )
        messages.success(request, "删除成功！")
    else:
        return HttpResponseNotFound("不支持的操作")
    return redirect(_screen_url("xhdwu_memberDwGl"))


def view_member_export(request):
    qs = _member_filtered(request)
    wb = Workbook()
    ws = wb.active
    ws.title = "会员单位"
    ws.append(["地区", "邮编", "会员单位", "添加时间"])
    count = 0
    for item in qs:
        ws.append(
            [
                item.area_name or _area_name(item.area_code or ""),
                item.post_code or "",
                item.name or "",
                _fmt_dt(item.addt),
            ]
        )
        count += 1
    stream = io.BytesIO()
    wb.save(stream)
    ymd = timezone.localdate().strftime("%Y%m%d")
    filename = f"会员单位清单(导出日期：{ymd}).xlsx"
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    from urllib.parse import quote

    response["Content-Disposition"] = (
        f"attachment; filename=member_units_{ymd}.xlsx; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    response["X-Export-Row-Count"] = str(count)
    return response


# ---------------------------------------------------------------------------
# 删除四类人
# ---------------------------------------------------------------------------


def _del4_filtered(request):
    qs = Man.objects.filter(is_jc="1", is_may_del="1").exclude(del_flag="1")
    area = _param(request, "area")
    xm = _param(request, "xm")
    sfzhm = _param(request, "sfzhm")
    dw = _param(request, "dw")
    if area:
        qs = qs.filter(area_code=area)
    if xm:
        qs = qs.filter(xm__icontains=xm)
    if sfzhm:
        qs = qs.filter(sfzhm__icontains=sfzhm)
    if dw:
        unit_ids = list(
            Unit.objects.filter(name__icontains=dw).values_list("dwid", flat=True)
        )
        qs = qs.filter(dwid__in=unit_ids)
    return qs.order_by("area_code", "xm", "id")


def view_del4_calc(request):
    _require_post(request)
    now = timezone.now()
    safe_qs = (
        Man.objects.exclude(del_flag="1")
        .filter(Q(sgz_bh__isnull=True) | Q(sgz_bh=""))
        .filter(Q(pxzxh__isnull=True))
        .exclude(
            id__in=PxbmRegistration.objects.exclude(u_id="")
            .exclude(u_id__isnull=True)
            .values_list("u_id", flat=True)
        )
        .exclude(
            sfzhm__in=Certificate.objects.exclude(sfzhm="").values_list(
                "sfzhm", flat=True
            )
        )
    )
    with transaction.atomic():
        Man.objects.exclude(del_flag="1").update(is_may_del="0")
        marked = safe_qs.update(is_may_del="1")
        _audit(
            request,
            AuditLog.ACTION_DEL4_CALC,
            AuditLog.OBJECT_MAN,
            "all",
            {
                "动作": "计算全部可删除的四类人",
                "可删人数": marked,
                "IP": _ip(request),
            },
            to_state="计算完成",
            basis="单位人员库-删除四类人-计算全部删除的人（等价 p_may_del_4classu / f_may_del_4classu）",
        )
    messages.success(request, f"计算完成，共筛出可删除人员 {marked} 人。")
    return redirect(_screen_url("xhdwu_del4ClassMan"))


def view_del4_del(request):
    _require_post(request)
    uids = []
    if hasattr(request.POST, "getlist"):
        uids = [str(v).strip() for v in request.POST.getlist("uids") if str(v).strip()]
    if not uids:
        single = _param(request, "id", "uid")
        if single:
            uids = [single]
    if not uids:
        return _bad("请选择要删除的人！")
    now = timezone.now()
    deleted = 0
    with transaction.atomic():
        rows = list(
            Man.objects.filter(id__in=uids, is_jc="1", is_may_del="1").exclude(
                del_flag="1"
            )
        )
        if not rows:
            return _bad("所选人员不在可删除名单中，请先执行“计算全部删除的人”！")
        for man in rows:
            before = {
                "xm": man.xm or "",
                "sfzhm": man.sfzhm or "",
                "dwid": man.dwid or "",
                "is_jc": man.is_jc,
                "is_have_pxz": man.is_have_pxz,
                "sgz_bh": man.sgz_bh or "",
            }
            man.del_flag = "1"
            man.del_at = now
            man.is_may_del = "0"
            man.save(update_fields=["del_flag", "del_at", "is_may_del"])
            deleted += 1
            _audit(
                request,
                AuditLog.ACTION_DEL4_DEL,
                AuditLog.OBJECT_MAN,
                man.id,
                {
                    "动作": "删除四类人（打标记，不物理删除）",
                    "改前": before,
                    "改后": {"del_flag": "1"},
                    "IP": _ip(request),
                },
                from_state="有效",
                to_state="已删除标记",
                basis="单位人员库-删除四类人-删除",
            )
    messages.success(request, f"删除成功，共标记删除 {deleted} 人。")
    return redirect(_screen_url("xhdwu_del4ClassMan"))


# ---------------------------------------------------------------------------
# 入口分发
# ---------------------------------------------------------------------------


def handle(request, key: str, action: str):
    if key not in UNIT_LIBRARY_KEYS:
        return None
    # ---- 单位管理 ----
    if key == "xhdwu_dwGl":
        if action == "dw-add":
            return view_unit_add_or_edit(request, None)
        if action == "dw-edit":
            identifier = _param(request, "id", "dwid", "pk")
            if not identifier:
                return _bad("缺少单位ID")
            unit = _find_unit(identifier)
            if unit is None:
                return HttpResponseNotFound("单位不存在")
            return view_unit_add_or_edit(request, unit)
        if action == "dw-license":
            return view_unit_license(request)
        if action == "dw-view":
            return view_unit_info(request)
        if action == "dw-members":
            return view_unit_people(request, "members")
        if action == "dw-sgz":
            return view_unit_people(request, "sgz")
        if action == "dw-pxz":
            return view_unit_people(request, "pxz")
        if action == "dw-add-man":
            if not _param(request, "dwid", "id"):
                return _bad("缺少单位ID")
            unit = _find_unit(_param(request, "dwid", "id"))
            if unit is None:
                return HttpResponseNotFound("单位不存在")
            return _view_person_add_for_unit(request, unit)
        return None
    # ---- 人员库管理 ----
    if key == "xhdwu_manGl":
        if action == "man-add":
            return view_person_add_or_edit(request, None)
        if action == "man-edit":
            identifier = _param(request, "id", "pk")
            if not identifier:
                return _bad("缺少人员ID")
            man = _find_man(identifier)
            if man is None:
                return HttpResponseNotFound("人员不存在")
            return view_person_add_or_edit(request, man)
        if action == "man-detail":
            return view_man_detail(request)
        if action in ("man-pxz", "man-hgz"):
            return view_man_cert(request, "pxz" if action == "man-pxz" else "hgz")
        if action == "man-history":
            return view_man_history(request)
        if action == "km-lock-history":
            return view_km_lock_history(request)
        if action == "km-del-history":
            return view_km_del_history(request)
        if action in ("man-lock", "man-unlock"):
            if request.method == "POST":
                if action == "man-lock":
                    return view_km_lock(request)
                return view_km_del(request)
            uid = _param(request, "uid", "u_id", "id")
            if not uid:
                return _bad("缺少人员ID")
            man = _find_man(uid)
            if man is None:
                return HttpResponseNotFound("人员不存在")
            return view_km_page(request, man, "lock" if action == "man-lock" else "del")
        return None
    # ---- 会员单位管理 ----
    if key == "xhdwu_memberDwGl":
        if action == "member-export":
            return view_member_export(request)
        if action == "member-sync-all":
            return view_member_sync_all(request)
        if action == "member-valid-all":
            return view_member_valid_all(request)
        if action == "member-add":
            return view_member_add_or_edit(request, None)
        if action == "member-edit":
            mid = _param(request, "id", "pk")
            if not mid:
                return _bad("缺少会员单位ID")
            member = DwMember.objects.filter(pk=mid).exclude(del_flag="1").first()
            if member is None:
                return HttpResponseNotFound("会员单位不存在")
            return view_member_add_or_edit(request, member)
        if action == "member-sync-row":
            return view_member_row_action(request, "sync")
        if action == "member-valid-row":
            return view_member_row_action(request, "valid")
        if action == "member-delete-row":
            return view_member_row_action(request, "delete")
        return None
    # ---- 删除四类人 ----
    if key == "xhdwu_del4ClassMan":
        if action == "del4-calc":
            return view_del4_calc(request)
        if action == "del4-del":
            return view_del4_del(request)
        return None
    return None


def _view_person_add_for_unit(request, unit: Unit):
    """绑定单位添加人员（老 addManFromDw），避免把单位名做成可改文本。"""
    # 复用统一人员表单：把 dwid 作为固定单位传入
    original = _param(request, "dwid", "id")
    request.GET = request.GET.copy()
    request.GET["dwid"] = unit.dwid
    if request.method == "POST":
        request.POST = request.POST.copy()
        request.POST["dwid"] = unit.dwid
    # view_person_add_or_edit 会优先读取 dwid
    return view_person_add_or_edit(request, None)
