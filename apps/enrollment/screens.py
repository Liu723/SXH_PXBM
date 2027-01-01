"""按老系统截图逐栏复刻的页面规格（截图 → 栏目 → JSP）。

每栏一条 spec，字段顺序、列头顺序、按钮文字全部照截图；样式值仍取 css_px.css。
后端没有对应实现的动作一律走 placeholder=True，点进去是「后端未实现」说明页，
不删按钮、不假装能办。

第一批（注册审核 6 栏，对应截图 1—6）：
  xhsh_config     单位注册信息审核配置   ← xhsh/config.jsp       截图 1
  xhsh_newDwSh    新单位注册审核         ← xhsh/newDwSh.jsp      截图 2
  xhsh_oldDwSh    老单位注册账号         ← xhsh/oldDwSh.jsp      截图 3
  xhsh_dwFull     单位完善               ← xhsh/dwFull.jsp       截图 4
  xhsh_photoSh    照片审核               ← xhsh/photoSh.jsp      截图 5
  xhsh_uEditDelSq 人员修改删除申请审核   ← xhsh/uEditDelSq.jsp   截图 6
"""

from __future__ import annotations

import math

from urllib.parse import urlencode

from django.db.models import Count, Exists, OuterRef, Q
from django.urls import reverse
from django.utils.html import escape as esc

from . import unit_apply
from .models import (
    CertificateChange,
    DwMember,
    DwSubmit2,
    Man,
    ManBaseinfoEditHi,
    ManEditSq,
    ManEditSqField,
    PxbmBatch,
    PxbmPhoto,
    PxbmRegistration,
    Unit,
    UnitAccount,
)

PAGE_SIZE = 10

AREA_TOKEN = "__areas__"
YEAR_TOKEN = "__years__"
DJC_TOKEN = "__djcs__"
STATE_OPTIONS = [
    ("", "全部"),
    ("0", "未审核"),
    ("1", "审核通过"),
    ("2", "审核不通过"),
]
PHOTO_STATE_OPTIONS = [
    ("", "-全部-"),
    ("0", "未审核"),
    ("1", "已通过"),
    ("2", "未通过"),
]


def _q(label: str, name: str, options=None, kind: str = "select", width: str = "") -> dict:
    return {"label": label, "name": name, "options": options or [], "kind": kind, "width": width}


def _act(
    text: str,
    action: str = "",
    placeholder: bool = True,
    *,
    url: str = "",
    method: str = "get",
) -> dict:
    return {
        "text": text,
        "action": action or text,
        "placeholder": placeholder,
        "url": url,
        "method": method,
    }


def _action_url(key: str, action: str, **params) -> str:
    url = reverse("enrollment:screen-action", args=[key, action])
    if params:
        url += "?" + urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return url


def _real_link(key: str, action: str, text: str, **params) -> str:
    return f'<a href="{_action_url(key, action, **params)}">{text}</a>'


def _fmt(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


def _pager(request, total: int, size: int = PAGE_SIZE) -> dict:
    pages = max(1, math.ceil(total / size))
    try:
        page = int(request.GET.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    extra = request.GET.copy()
    extra.pop("page", None)
    encoded = extra.urlencode()
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "prev": page - 1 if page > 1 else pages,
        "next": page + 1 if page < pages else 1,
        "qs": f"{encoded}&" if encoded else "",
        "base": request.path,
    }


def _slice(request, queryset, size: int = PAGE_SIZE):
    total = queryset.count()
    pg = _pager(request, total, size)
    start = (pg["page"] - 1) * size
    return list(queryset[start : start + size]), pg


def _areas() -> list[tuple[str, str]]:
    return [("", "全部")] + [
        (row["area_code"], row["area_name"] or row["area_code"])
        for row in Unit.objects.exclude(area_code="")
        .values("area_code", "area_name")
        .distinct()
        .order_by("area_code")
    ]


# --------------------------------------------------------------------- 数据
def _state_cell(zt: str) -> str:
    """状态列：老系统是彩色文字，不摆色块。"""
    if zt == DwSubmit2.ZT_PASSED:
        return '<span class="badge badge-approved">审核通过</span>'
    if zt == DwSubmit2.ZT_REJECTED:
        return '<span class="badge badge-returned">退回</span>'
    return '<span class="badge badge-submitted">未审批</span>'


def _url(text: str, url: str, *, blank: bool = False) -> dict:
    """真实动作：直接给 URL（不再走「后端未实现」说明页）。"""
    return {"text": text, "url": url, "blank": blank, "placeholder": False}


def _license_cell(key: str, sub: DwSubmit2) -> str:
    """营业执照列：有 BLOB 就给图片通道链接，没有就明说没提交。"""
    if not sub.yyzz:
        return '<span class="muted">本次注册没有提交</span>'
    url = reverse("enrollment:registration-license", args=[key, sub.pk])
    return f'<a href="{url}" target="_blank">查看图片</a>'


def _review_url(key: str, sub: DwSubmit2) -> str:
    return reverse("enrollment:unit-registration-review", args=[key, sub.pk])


def _data_new_dw(request, params):
    qs = DwSubmit2.objects.filter(ty=DwSubmit2.TY_NEW).order_by("-addt")
    if params.get("state"):
        qs = qs.filter(zt=params["state"])
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    subs, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(sub.area_name or sub.area_code or ""),
                f"{esc(sub.name or '')}<br><span class=\"muted\">{esc(sub.tax_bh or '')}</span>",
                _license_cell("xhsh_newDwSh", sub),
                _state_cell(sub.zt),
                _fmt(sub.addt),
                _fmt(sub.sh_t),
                esc(sub.yj or ""),
            ],
            "actions": [_url("审批", _review_url("xhsh_newDwSh", sub))],
        }
        for sub in subs
    ]
    return rows, pg


def _data_old_dw(request, params):
    qs = DwSubmit2.objects.filter(ty__in=[DwSubmit2.TY_OLD, DwSubmit2.TY_OLD_FULL]).order_by("-addt")
    if params.get("state"):
        qs = qs.filter(zt=params["state"])
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    subs, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(sub.area_name or sub.area_code or ""),
                f"{esc(sub.name or '')}<br><span class=\"muted\">申请账号：{esc(sub.pxzh or '未填')}</span>",
                _license_cell("xhsh_oldDwSh", sub),
                esc(sub.get_ty_display()),
                _state_cell(sub.zt),
                _fmt(sub.addt),
                _fmt(sub.sh_t),
                esc(sub.yj or ""),
            ],
            "actions": [_url("本次注册信息", _review_url("xhsh_oldDwSh", sub))],
        }
        for sub in subs
    ]
    return rows, pg


def _data_dw_full(request, params):
    qs = DwSubmit2.objects.filter(ty=DwSubmit2.TY_FULL).order_by("-addt")
    if params.get("state"):
        qs = qs.filter(zt=params["state"])
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    subs, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(sub.area_name or sub.area_code or ""),
                esc(sub.name or ""),
                _license_cell("xhsh_dwFull", sub),
                _state_cell(sub.zt),
                _fmt(sub.addt),
                _fmt(sub.sh_t),
                esc(sub.yj or ""),
            ],
            "actions": [_url("审批", _review_url("xhsh_dwFull", sub))],
        }
        for sub in subs
    ]
    return rows, pg


def _data_photo(request, params):
    qs = PxbmPhoto.objects.all().order_by("-addt")
    if params.get("state"):
        qs = qs.filter(zt=params["state"])
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("xm"):
        qs = qs.filter(xm__icontains=params["xm"])
    if params.get("sfzhm"):
        qs = qs.filter(sfzhm__icontains=params["sfzhm"])
    if params.get("dw"):
        qs = qs.filter(dwm__icontains=params["dw"])
    photos, pg = _slice(request, qs)
    cards = []
    for photo in photos:
        found = unit_apply.photo_bytes(photo)
        decide = reverse("enrollment:photo-review-decide", args=["xhsh_photoSh", photo.pk, "pass"])
        reject = reverse("enrollment:photo-review-decide", args=["xhsh_photoSh", photo.pk, "reject"])
        cards.append(
            {
                "name": photo.xm or "",
                "sfzhm": photo.sfzhm or "",
                "dwm": photo.dwm or "",
                "state": photo.get_zt_display() if photo.zt else "未审核",
                "when": _fmt(photo.addt),
                "passed": photo.zt == PxbmPhoto.ZT_PASSED,
                "rejected": photo.zt == PxbmPhoto.ZT_REJECTED,
                "image_url": reverse("enrollment:photo-review-image", args=["xhsh_photoSh", photo.pk])
                if found is not None
                else "",
                "pass_url": decide,
                "reject_url": reject,
            }
        )
    return cards, pg


def _data_u_edit_del(request, params):
    qs = ManEditSq.objects.all().order_by("-addt")
    if params.get("state"):
        qs = qs.filter(zt=params["state"])
    if params.get("applyDw"):
        qs = qs.filter(dwm__icontains=params["applyDw"])
    if params.get("target"):
        qs = qs.filter(xm__icontains=params["target"])
    if params.get("applyUser"):
        qs = qs.filter(sqr__icontains=params["applyUser"])
    squares, pg = _slice(request, qs)
    rows = []
    for sq in squares:
        fields = list(ManEditSqField.objects.filter(fid=sq.id).order_by("xh"))
        changed = "；".join(
            f"{esc(f.field_hz or f.field_name)}：{esc(f.old_value or '空')}→{esc(f.new_value or '空')}"
            for f in fields
        )
        times = f"{_fmt(sq.addt)}<br>{_fmt(sq.sh_t)}<br>{_fmt(sq.edit_t)}"
        rows.append(
            {
                "cells": [
                    f"{esc(sq.dwm or sq.dwid or '')}<br><span class=\"muted\">{esc(sq.dwid or '')}</span>",
                    esc(sq.get_ty_display()),
                    f"{esc(sq.xm or '')}<br><span class=\"muted\">{esc(sq.sfzhm or '')}</span>",
                    f"{esc(sq.yy or '')}"
                    + (f"<br><span class=\"muted\">{changed}</span>" if changed else ""),
                    f"{esc(sq.sqr or '')}<br>{esc(sq.lxdh or '')}",
                    times,
                    esc(sq.yy2 or ""),
                    _state_cell(sq.zt),
                    "已修改/删除" if sq.edited == "1" else "未处理",
                ],
                "actions": [
                    _url(
                        "审批",
                        reverse("enrollment:person-change-review", args=["xhsh_uEditDelSq", sq.pk]),
                    )
                ],
            }
        )
    return rows, pg


SPECS = {
    "xhsh_config": {
        "step": "xhsh_config",
        "group": "注册审核",
        "label": "单位注册信息审核配置",
        "jsp": "xhsh/config.jsp",
        "title": "单位注册信息审核配置",
        "kind": "form",
        "query": [],
        "form": [
            {
                "label": "新单位注册信息是否要审核：",
                "name": "newDw",
                "options": [("1", "需要审核"), ("0", "不需要审核")],
                "value": "1",
            },
            {
                "label": "老单位注册信息是否要审核：",
                "name": "oldDw",
                "options": [("1", "需要审核"), ("0", "不需要审核")],
                "value": "0",
            },
            {
                "label": "重置的账号密码是否要审核：",
                "name": "resetPwd",
                "options": [("1", "需要审核"), ("0", "不需要审核")],
                "value": "0",
            },
        ],
        "notes": ["1、该配置是在检测机构注册时立即起作用;"],
        "values": unit_apply.config_snapshot,
        "extra": "zhmm_link",
    },
    "xhsh_newDwSh": {
        "step": "xhsh_newDwSh",
        "group": "注册审核",
        "label": "新单位注册审核",
        "jsp": "xhsh/newDwSh.jsp",
        "title": "新单位注册信息审核(基本信息+账号密码)",
        "kind": "list",
        "query": [
            _q("状态：", "state", STATE_OPTIONS),
            _q("地区：", "area", AREA_TOKEN),
            _q("单位：", "dw", kind="text"),
        ],
        "columns": ["地区", "单位", "营业执照(图片)", "状态", "注册时间", "审核时间", "审批意见", "审批"],
        "notes": [],
        "data": _data_new_dw,
    },
    "xhsh_oldDwSh": {
        "step": "xhsh_oldDwSh",
        "group": "注册审核",
        "label": "老单位注册账号",
        "jsp": "xhsh/oldDwSh.jsp",
        "title": "老单位注册信息审核",
        "kind": "list",
        "query": [
            _q("地区：", "area", AREA_TOKEN),
            _q("单位：", "dw", kind="text"),
            _q("状态：", "state", STATE_OPTIONS),
        ],
        "columns": ["地区", "单位", "营业执照", "注册类型", "状态", "注册时间", "审核时间", "审批意见", "审批"],
        "notes": [],
        "data": _data_old_dw,
    },
    "xhsh_dwFull": {
        "step": "xhsh_dwFull",
        "group": "注册审核",
        "label": "单位完善",
        "jsp": "xhsh/dwFull.jsp",
        "title": "单位完善信息审核",
        "kind": "list",
        "query": [
            _q("状态：", "state", STATE_OPTIONS),
            _q("地区：", "area", AREA_TOKEN),
            _q("单位：", "dw", kind="text"),
        ],
        "columns": ["地区", "单位", "营业执照(图片)", "状态", "完善时间", "审核时间", "审批意见", "审批"],
        "notes": [],
        "data": _data_dw_full,
    },
    "xhsh_photoSh": {
        "step": "xhsh_photoSh",
        "group": "注册审核",
        "label": "照片审核",
        "jsp": "xhsh/photoSh.jsp",
        "title": "人员照片审核",
        "kind": "photo",
        "query": [
            _q("审核状态：", "state", PHOTO_STATE_OPTIONS, width="w-70"),
            _q("地区：", "area", AREA_TOKEN, width="w-70"),
            _q("姓名：", "xm", kind="text", width="w-90"),
            _q("身份证号码：", "sfzhm", kind="text", width="w-150"),
            _q("单位：", "dw", kind="text", width="w-180"),
        ],
        "toolbar": [],
        "columns": [],
        "notes": [],
        "data": _data_photo,
    },
    "xhsh_uEditDelSq": {
        "step": "xhsh_uEditDelSq",
        "group": "注册审核",
        "label": "人员修改删除申请审核",
        "jsp": "xhsh/uEditDelSq.jsp",
        "title": "人员修改删除申请审核",
        "subtitle": "(也可以看作是修改历史来用,点查看修改结果链接)",
        "kind": "list",
        "query": [
            _q("状态：", "state", STATE_OPTIONS),
            _q("申请机构：", "applyDw", kind="text"),
            _q("被修改、删除人：", "target", kind="text"),
            _q("申请人：", "applyUser", kind="text"),
        ],
        "columns": [
            "申请机构",
            "类型",
            "被修改、<br>删除人员",
            "修改原因",
            "申请人<br>联系电话",
            "申请时间<br>审核时间<br>机构修改删除时间",
            "审批意见",
            "状态",
            "机构是否<br>已修改、删除",
            "操作",
        ],
        "notes": [],
        "data": _data_u_edit_del,
    },
}


def build(spec: dict, request, params: dict) -> dict:
    """把 spec + 查询参数拼成模板上下文（下拉回填、行、分页）。"""
    tokens = {AREA_TOKEN: _areas(), YEAR_TOKEN: _years(), DJC_TOKEN: _djcs()}
    query = []
    for field in spec["query"]:
        options = tokens[field["options"]] if isinstance(field["options"], str) else field["options"]
        query.append(
            {
                "label": field["label"],
                "name": field["name"],
                "kind": field["kind"],
                "width": field["width"],
                "value": params.get(field["name"], ""),
                "options": [
                    {"value": value, "label": label, "selected": value == params.get(field["name"], "")}
                    for value, label in options
                ],
            }
        )

    rows, pg, cards = [], None, []
    if spec.get("data"):
        data, pg = spec["data"](request, params)
        if spec["kind"] == "photo":
            cards = data
        else:
            rows = data
    else:
        pg = _pager(request, 0)

    # 表单页（目前只有配置栏）：取值来自 CONFIG_PARAS，提交即写库
    form = []
    values = spec["values"]() if spec.get("values") else {}
    for field in spec.get("form") or []:
        item = dict(field)
        if values:
            item["value"] = values.get(item["name"], item.get("value", ""))
        form.append(item)

    return {
        "spec": spec,
        "query": query,
        "form": form,
        "extra": _extra_html(spec),
        "rows": rows,
        "cards": cards,
        "pg": pg,
        "colspan": max(1, len(spec.get("columns") or [])),
        "toolbar": spec.get("toolbar", []),
        "notes": spec.get("notes", []),
        "last_action": spec.get("last_action", True),
    }


def _extra_html(spec: dict) -> str:
    """配置页下方的补充入口：待审的账号密码重置申请（老库无对应栏，挂在这里）。"""
    if spec.get("extra") != "zhmm_link":
        return ""
    from .models import DwZhmmSq2

    pending = DwZhmmSq2.objects.filter(zt=DwZhmmSq2.ZT_PENDING).count()
    url = reverse("enrollment:zhmm-review", args=[spec["step"]])
    return f'<p><a href="{url}">待审的账号密码重置申请（{pending} 条）</a></p>'


def _years() -> list[tuple[str, str]]:
    return [("", "全部")] + [
        (y, y)
        for y in PxbmBatch.objects.exclude(yyyy="").values_list("yyyy", flat=True).distinct().order_by("-yyyy")
    ]


def _djcs() -> list[tuple[str, str]]:
    return [("", "全部")] + [
        (d, d)
        for d in PxbmBatch.objects.exclude(djc="").values_list("djc", flat=True).distinct().order_by("djc")
    ]


def _link(key: str, action: str, text: str, to: str = "") -> str:
    url = reverse(to) if to else reverse("enrollment:screen-action", args=[key, action])
    title = "" if to else ' title="后端未实现"'
    return f'<a href="{url}"{title}>{text}</a>'


# ------------------------------------------------- 截图 7—20（批次 4—10）数据
def _data_dw_gl(request, params):
    qs = Unit.objects.filter(is_active=True).order_by("area_code", "name")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("member"):
        qs = qs.filter(is_member=params["member"])
    man_base = Man.objects.exclude(del_flag="1")
    if params.get("has_sgz") == "1":
        qs = qs.filter(
            Exists(
                man_base.exclude(Q(sgz_bh__isnull=True) | Q(sgz_bh="")).filter(
                    dwid=OuterRef("dwid")
                )
            )
        )
    elif params.get("has_sgz") == "0":
        qs = qs.exclude(
            Exists(
                man_base.exclude(Q(sgz_bh__isnull=True) | Q(sgz_bh="")).filter(
                    dwid=OuterRef("dwid")
                )
            )
        )
    if params.get("has_pxz") == "1":
        qs = qs.filter(
            Exists(
                man_base.filter(
                    is_jc="1", is_have_pxz="1", dwid=OuterRef("dwid")
                )
            )
        )
    elif params.get("has_pxz") == "0":
        qs = qs.exclude(
            Exists(
                man_base.filter(
                    is_jc="1", is_have_pxz="1", dwid=OuterRef("dwid")
                )
            )
        )
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    units, pg = _slice(request, qs)
    dwids = [u.dwid for u in units]
    c_all = dict(
        man_base.filter(dwid__in=dwids, is_jc="1")
        .values_list("dwid")
        .annotate(n=Count("id"))
        .values_list("dwid", "n")
    )
    c_sgz = dict(
        man_base.filter(dwid__in=dwids)
        .exclude(Q(sgz_bh__isnull=True) | Q(sgz_bh=""))
        .values_list("dwid")
        .annotate(n=Count("id"))
        .values_list("dwid", "n")
    )
    c_pxz = dict(
        man_base.filter(dwid__in=dwids, is_jc="1", is_have_pxz="1")
        .values_list("dwid")
        .annotate(n=Count("id"))
        .values_list("dwid", "n")
    )
    rows = []
    for u in units:
        n_all = c_all.get(u.dwid, 0)
        n_sgz = c_sgz.get(u.dwid, 0)
        n_pxz = c_pxz.get(u.dwid, 0)
        member_tag = (
            '<span style="color:red;">(会员)</span>' if u.is_member == "1" else ""
        )
        license_cell = _real_link("xhdwu_dwGl", "dw-license", "查看", id=u.dwid)
        # 老页面按 have_yyzz 决定显示「查看」还是「(无营业执照)」；
        # 老库影像是否在外置 blob 里，这里统一给「查看」，
        # 查不到时动作页返回可读的「该单位没有上传营业执照」。
        rows.append(
            {
                "cells": [
                    esc(u.area_name or u.area_code or ""),
                    f"{esc(u.name)}{member_tag}<br><span class=\"muted\">{esc(u.address)}</span>",
                    f"{'YES' if n_sgz else 'NO'}<br>{'YES' if n_pxz else 'NO'}",
                    f"{license_cell}<br>{esc(u.tax_no)}<br>{esc(u.post_code)}",
                    f"{esc(u.lxr)}<br>{esc(u.tel)}<br>{esc(u.tel_move)}",
                    f"{_real_link('xhdwu_dwGl', 'dw-members', f'查看( {n_all} )', id=u.dwid)}<br>"
                    f"{_real_link('xhdwu_dwGl', 'dw-sgz', f'查看( {n_sgz} )', id=u.dwid)}<br>"
                    f"{_real_link('xhdwu_dwGl', 'dw-pxz', f'查看( {n_pxz} )', id=u.dwid)}",
                ],
                "actions": [
                    _act(
                        "修改",
                        "dw-edit",
                        False,
                        url=_action_url("xhdwu_dwGl", "dw-edit", id=u.dwid),
                    ),
                    _act(
                        "添加人员",
                        "dw-add-man",
                        False,
                        url=_action_url("xhdwu_dwGl", "dw-add-man", dwid=u.dwid),
                    ),
                ],
            }
        )
    return rows, pg


def _data_man_gl(request, params):
    qs = Man.objects.exclude(del_flag="1").filter(is_jc="1").order_by("-addt", "id")
    if params.get("has_pxz") in ("0", "1"):
        qs = qs.filter(is_have_pxz=params["has_pxz"])
    if params.get("has_sgz") == "1":
        qs = qs.exclude(Q(sgz_bh__isnull=True) | Q(sgz_bh=""))
    elif params.get("has_sgz") == "0":
        qs = qs.filter(Q(sgz_bh__isnull=True) | Q(sgz_bh=""))
    if params.get("dw"):
        unit_ids = list(
            Unit.objects.filter(name__icontains=params["dw"]).values_list(
                "dwid", flat=True
            )
        )
        qs = qs.filter(dwid__in=unit_ids)
    if params.get("xm"):
        qs = qs.filter(xm__icontains=params["xm"])
    if params.get("sfzhm"):
        qs = qs.filter(sfzhm__icontains=params["sfzhm"])
    people, pg = _slice(request, qs)
    dwids = {p.dwid for p in people if p.dwid}
    unit_map = {
        u.dwid: u for u in Unit.objects.filter(dwid__in=dwids)
    }
    rows = []
    for p in people:
        unit = unit_map.get(p.dwid)
        dwm = unit.name if unit else ""
        area_name = (unit.area_name if unit else "") or p.area_code or ""
        pxzzh = f"浙质检{int(p.pxzxh):06d}" if p.pxzxh else ""
        cert_cell = ""
        if p.is_have_pxz == "1":
            cert_cell = (
                f"证号：{esc(pxzzh)}<br>"
                f"发证：{_fmt(p.px_fzrq)}<br>换证：{_fmt(p.px_hzrq)}"
            )
        actions = [
            _act(
                "修改",
                "man-edit",
                False,
                url=_action_url("xhdwu_manGl", "man-edit", id=p.id, dwid=p.dwid),
            )
        ]
        if p.is_have_pxz == "1":
            actions += [
                _act(
                    "显示培训证",
                    "man-pxz",
                    False,
                    url=_action_url("xhdwu_manGl", "man-pxz", id=p.id),
                ),
                _act(
                    "显示合格证",
                    "man-hgz",
                    False,
                    url=_action_url("xhdwu_manGl", "man-hgz", id=p.id),
                ),
                _act(
                    "锁定科目",
                    "man-lock",
                    False,
                    url=_action_url("xhdwu_manGl", "man-lock", uid=p.id),
                ),
                _act(
                    "撤销科目",
                    "man-unlock",
                    False,
                    url=_action_url("xhdwu_manGl", "man-unlock", uid=p.id),
                ),
            ]
        rows.append(
            {
                "cells": [
                    f"{esc(area_name)}<br>{esc(dwm)}",
                    _real_link(
                        'xhdwu_manGl',
                        'man-detail',
                        f"&lt;{esc(p.xm or '')}&gt;",
                        id=p.id,
                    )
                    + f"（{esc(p.xb or '')}）<br>{esc(p.sfzhm or '')}<br>"
                    f"{esc(p.tel_move or '')}<br>"
                    f"<span class=\"muted\">生日：{p.csrq.strftime('%Y-%m-%d') if p.csrq else ''}</span>",
                    f"{esc(p.xl or '')} {esc(p.xl_get_year or '')}<br>{esc(p.xl_zy or '')}",
                    f"{esc(p.zc or '')} {esc(p.zc_get_year or '')}<br>{esc(p.zc_zy or '')}",
                    esc(p.sgz_bh or ""),
                    cert_cell,
                ],
                "actions": actions,
            }
        )
    return rows, pg


def _data_member_dw_gl(request, params):
    qs = DwMember.objects.exclude(del_flag="1")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("m1") == "1":
        qs = qs.filter(n=1)
    elif params.get("m1") == "0":
        qs = qs.exclude(n=1)
    if params.get("m2") == "1":
        qs = qs.filter(n2=1)
    elif params.get("m2") == "0":
        qs = qs.exclude(n2=1)
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    qs = qs.order_by("area_code", "id")
    members, pg = _slice(request, qs)
    rows = []
    for m in members:
        dwid = m.dwid or ""
        view_cell = (
            f'<a href="{_action_url("xhdwu_dwGl", "dw-view", id=dwid)}">查看</a>'
            if dwid
            else ""
        )
        rows.append(
            {
                "cells": [
                    esc(m.area_name or m.area_code or ""),
                    esc(m.post_code or ""),
                    esc(m.name or ""),
                    esc("" if m.n is None else m.n),
                    esc("" if m.n2 is None else m.n2),
                    view_cell,
                    _fmt(m.addt),
                ],
                "actions": [
                    _act(
                        "同步",
                        "member-sync-row",
                        False,
                        url=_action_url("xhdwu_memberDwGl", "member-sync-row", id=m.id),
                        method="post",
                    ),
                    _act(
                        "生效",
                        "member-valid-row",
                        False,
                        url=_action_url("xhdwu_memberDwGl", "member-valid-row", id=m.id),
                        method="post",
                    ),
                    _act(
                        "修改",
                        "member-edit",
                        False,
                        url=_action_url("xhdwu_memberDwGl", "member-edit", id=m.id),
                    ),
                    _act(
                        "删除此会员",
                        "member-delete-row",
                        False,
                        url=_action_url("xhdwu_memberDwGl", "member-delete-row", id=m.id),
                        method="post",
                    ),
                ],
            }
        )
    return rows, pg


def _data_del4(request, params):
    qs = Man.objects.filter(is_jc="1", is_may_del="1").exclude(del_flag="1")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("xm"):
        qs = qs.filter(xm__icontains=params["xm"])
    if params.get("sfzhm"):
        qs = qs.filter(sfzhm__icontains=params["sfzhm"])
    if params.get("dw"):
        unit_ids = list(
            Unit.objects.filter(name__icontains=params["dw"]).values_list(
                "dwid", flat=True
            )
        )
        qs = qs.filter(dwid__in=unit_ids)
    qs = qs.order_by("area_code", "xm", "id")
    people, pg = _slice(request, qs)
    dwids = {p.dwid for p in people if p.dwid}
    unit_map = {u.dwid: u for u in Unit.objects.filter(dwid__in=dwids)}
    rows = []
    for p in people:
        unit = unit_map.get(p.dwid)
        rows.append(
            {
                "cells": [
                    esc((unit.area_name if unit else "") or p.area_code or ""),
                    esc(unit.name if unit else ""),
                    esc(p.xm or ""),
                    f'<input type="checkbox" name="uids" value="{esc(p.id)}">',
                    esc(p.xb or ""),
                    esc(p.sfzhm or ""),
                ],
                "actions": [],
            }
        )
    return rows, pg


def _data_batch(request, params, spec_key: str, extra_cells, extra_actions):
    """培训管理五栏共用：按年度/第几次列出批次，科目取报名里出现过的科目。"""
    qs = PxbmBatch.objects.order_by("-yyyy", "-djc")
    if params.get("yyyy"):
        qs = qs.filter(yyyy=params["yyyy"])
    if params.get("djc"):
        qs = qs.filter(djc=params["djc"])
    batches, pg = _slice(request, qs)
    rows = []
    for b in batches:
        pairs = list(
            PxbmRegistration.objects.filter(yyyy=b.yyyy, djc=b.djc)
            .exclude(kmm="")
            .values_list("km_code", "kmm")
            .distinct()
            .order_by("km_code")
        )
        subjects = "<br>".join(f"({esc(c)}) {esc(n)}" for c, n in pairs)
        rows.append(
            {
                "cells": _batch_base(b, subjects) + extra_cells(b, subjects, pairs),
                "actions": extra_actions(b, pairs),
            }
        )
    return rows, pg


def _batch_base(b, subjects):
    """培训类五栏共用单元格（顺序按各栏列头再调整）。"""
    return [
        f"{esc(b.yyyy)}年度，第{esc(b.djc)}次<br><span class=\"muted\">{esc(b.bz)}</span>",
        f"{_fmt(b.addt)}<br><span class=\"muted\">{esc(b.bz)}</span>",
        subjects,
    ]


def _data_create_year(request, params):
    def cells(b, subjects, pairs):
        return [
            f"{_fmt(b.addt)}<br><span class=\"muted\">—</span>",
            subjects,
            '<span class="muted">—</span><br><span class="muted">—</span>',
            _link("xhpx_createPxYear", "year-edit", "修改")
            + "<br>"
            + _link("xhpx_createPxYear", "year-allow-km", "设置允许报名的科目")
            + "<br>"
            + _link("xhpx_createPxYear", "year-km-area", "设置、查看[科目+地区]的启停")
            + "<br>"
            + _link("xhpx_createPxYear", "year-down-print", "下发打印"),
            _link("xhpx_createPxYear", "year-send-ks", "发送"),
        ]

    return _data_batch(request, params, "xhpx_createPxYear", cells, lambda b, pairs: [])


def _data_pxbm_data(request, params):
    """培训报名数据：批次行 + 该批次的报名人数与科目（数据来自 `pxbm`）。

    老页面这一栏是「批次 → 报名数据」的入口，「报名数据」列显示本次报名人数；
    这里按 `YYYY`+`DJC` 口径统计，一次聚合查完，不逐行 count。
    """
    qs = PxbmBatch.objects.order_by("-yyyy", "-djc")
    if params.get("yyyy"):
        qs = qs.filter(yyyy=params["yyyy"])
    if params.get("djc"):
        qs = qs.filter(djc=params["djc"])
    batches, pg = _slice(request, qs)

    totals = {(row["yyyy"], row["djc"]): row["n"] for row in PxbmRegistration.objects.values("yyyy", "djc").annotate(n=Count("id"))}
    rows = []
    for b in batches:
        pairs = list(
            PxbmRegistration.objects.filter(yyyy=b.yyyy, djc=b.djc)
            .exclude(kmm="")
            .values_list("km_code", "kmm")
            .distinct()
            .order_by("km_code")
        )
        subjects = "<br>".join(f"({esc(c)}) {esc(n)}" for c, n in pairs)
        rows.append(
            {
                "cells": [
                    f"{esc(b.yyyy)}年度，第{esc(b.djc)}次<br><span class=\"muted\">{esc(b.bz)}</span>",
                    f"{_fmt(b.addt)}<br><span class=\"muted\">{esc(b.bz)}</span>",
                    f"{_fmt(b.t1)}<br><span class=\"muted\">{_fmt(b.t2)}</span>",
                    subjects,
                    f"{totals.get((b.yyyy, b.djc), 0)} 人<br>"
                    f"<span class=\"muted\">{len(pairs)} 个科目</span>",
                ],
                "actions": [
                    {"text": "管理", "action": "manage", "placeholder": False, "to": "enrollment:review-list"},
                    _act("替机构报名", "bm-for-dw"),
                ],
            }
        )
    return rows, pg


def _data_pxbm_export(request, params):
    def cells(b, subjects, pairs):
        return [
            f"{_fmt(b.addt)}<br><span class=\"muted\">{esc(b.bz)}</span>",
            '<span class="muted">—</span><br><span class="muted">—</span>',
            subjects,
        ]

    return _data_batch(
        request,
        params,
        "xhpx_pxbmExport",
        cells,
        lambda b, pairs: [_act("下载(旧)", "export-old"), _act("下载(新)", "export-new")],
    )


def _data_input_result(request, params):
    def cells(b, subjects, pairs):
        return [
            f"{_fmt(b.addt)}<br><span class=\"muted\">—</span>",
            subjects,
            '<span class="muted">—</span>',
            esc(b.bz),
        ]

    return _data_batch(
        request, params, "xhpxin_inputPxResult", cells, lambda b, pairs: [_act("导入", "input-result")]
    )


def _data_export_names(request, params):
    def cells(b, subjects, pairs):
        return [
            f"{_fmt(b.addt)}<br><span class=\"muted\">—</span>",
            '<span class="muted">—</span>',
            subjects,
            esc(b.bz),
        ]

    def actions(b, pairs):
        return [
            {"text": f"下载（科目：{n}）", "action": f"export-name-{c}", "placeholder": True}
            for c, n in pairs
        ]

    return _data_batch(request, params, "xhpx_exportPxXm", cells, actions)


def _data_wts(request, params):
    qs = Unit.objects.filter(is_active=True).order_by("area_code", "name")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    units, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(u.area_name or u.area_code or ""),
                esc(u.name),
                "",
                "/",
                "",
                "<span class=\"muted\">NO</span>",
            ],
            "actions": [_act("查看", "wts-view")],
        }
        for u in units
    ]
    return rows, pg


def _data_changes(request, params):
    qs = CertificateChange.objects.select_related("certificate").order_by("-created_at")
    if params.get("type"):
        qs = qs.filter(change_type=params["type"])
    if params.get("xm"):
        qs = qs.filter(xm__icontains=params["xm"])
    if params.get("new_dw"):
        qs = qs.filter(new_unit__icontains=params["new_dw"])
    if params.get("old_dw"):
        qs = qs.filter(old_unit__icontains=params["old_dw"])
    changes, pg = _slice(request, qs)
    rows = []
    for ch in changes:
        unit_cell = esc(ch.new_unit or "")
        if ch.old_unit and ch.old_unit != ch.new_unit:
            unit_cell += f"<br><span class=\"muted\">{esc(ch.old_unit)}</span>"
        rows.append(
            {
                "cells": [
                    esc(ch.get_change_type_display()),
                    unit_cell,
                    "",
                    esc(ch.content),
                    "",
                    esc(ch.subjects or ch.edu_major or ""),
                    _fmt(ch.created_at),
                    "",
                ],
                "actions": [
                    _act("撤销盖章", "change-cancel-seal"),
                    _act("打印变更登记表", "change-print-form"),
                    _act("查看变更人员(1)", "change-view-men"),
                ],
            }
        )
    return rows, pg


def _data_print_pxz(request, params):
    qs = CertificateChange.objects.select_related("certificate").order_by("-created_at")
    if params.get("type"):
        qs = qs.filter(change_type=params["type"])
    if params.get("xm"):
        qs = qs.filter(xm__icontains=params["xm"])
    if params.get("dw"):
        qs = qs.filter(new_unit__icontains=params["dw"])
    changes, pg = _slice(request, qs)
    rows = []
    for ch in changes:
        cert = ch.certificate
        rows.append(
            {
                "cells": [
                    f"{esc(ch.get_change_type_display())}<br><span class=\"muted\">{_fmt(ch.created_at)}</span>",
                    f"{esc(cert.area_name or '')}<br>{esc(ch.new_unit or '')}",
                    f"{esc(ch.xm)}，{esc(cert.xb if hasattr(cert, 'xb') else '')}<br>{esc(ch.sfzhm)}",
                    esc(ch.cert_no or cert.hgz_no or ""),
                    "",
                    "<span class=\"muted\">未打</span>",
                ],
                "actions": [
                    _act("显示培训证完整信息", "pxz-show"),
                    _act("打印", "pxz-print"),
                    _act("设置已打", "pxz-mark"),
                ],
            }
        )
    return rows, pg


SPECS.update(
    {
        "xhdwu_dwGl": {
            "step": "xhdwu_dwGl",
            "group": "单位人员库",
            "label": "单位管理",
            "jsp": "xhdwu/dwGl.jsp",
            "title": "单位库管理",
            "kind": "list",
            "query": [
                _q("地区", "area", AREA_TOKEN),
                _q("是否为会员", "member", [("", "全部单位")]),
                _q("是否有上岗证", "has_sgz", [("", "全部单位")]),
                _q("是否有培训证", "has_pxz", [("", "全部单位")]),
                _q("单位：", "dw", kind="text", width="w-180"),
            ],
            "toolbar": [_act("添加单位", "dw-add", False)],
            "columns": [
                "地区",
                "单位<br>地址",
                "是否有上岗证<br>是否有培训证",
                "营业执照<br>税号<br>邮编",
                "联系人<br>电话(固)<br>移动电话",
                "单位全部人员<br>有上岗证的人员<br>有培训证的人员",
                "管理",
            ],
            "notes": [],
            "data": _data_dw_gl,
        },
        "xhdwu_manGl": {
            "step": "xhdwu_manGl",
            "group": "单位人员库",
            "label": "人员库管理",
            "jsp": "xhdwu/manGl.jsp",
            "title": "人员库管理",
            "kind": "list",
            "query": [
                _q("是否有培训证", "has_pxz", [("", "全部人员")]),
                _q("是否有上岗证", "has_sgz", [("", "全部人员")]),
                _q("单位", "dw", kind="text", width="w-150"),
                _q("姓名", "xm", kind="text", width="w-90"),
                _q("身份证号码", "sfzhm", kind="text", width="w-150"),
            ],
            "toolbar": [
                _act("添加人员", "man-add", False),
                _act("人员修改历史", "man-history", False),
                _act("科目锁定(解锁)历史", "km-lock-history", False),
                _act("科目撤销历史", "km-del-history", False),
            ],
            "columns": [
                "单位、地区",
                "人员信息",
                "学历、取得年度<br>学历专业",
                "职称、取得年度<br>职称专业",
                "上岗证编号",
                "培训证信息",
                "管理",
            ],
            "notes": [],
            "data": _data_man_gl,
        },
        "xhdwu_memberDwGl": {
            "step": "xhdwu_memberDwGl",
            "group": "单位人员库",
            "label": "会员单位管理",
            "jsp": "xhdwu/memberDwGl.jsp",
            "title": "会员单位管理",
            "kind": "list",
            "query": [
                _q("地区", "area", AREA_TOKEN),
                _q(
                    "是否匹配单位名称",
                    "m1",
                    [("", "全部"), ("1", "匹配"), ("0", "不匹配")],
                ),
                _q(
                    "是否匹配单位及地区",
                    "m2",
                    [("", "全部"), ("1", "匹配"), ("0", "不匹配")],
                ),
                _q("单位", "dw", kind="text", width="w-150"),
            ],
            "toolbar": [
                _act("导出", "member-export", False),
                _act("同步全部", "member-sync-all", False, method="post"),
                _act("生效全部", "member-valid-all", False, method="post"),
                _act("添加会员", "member-add", False),
            ],
            "columns": [
                "地区",
                "邮编",
                "单位",
                "按单位名称对比<br>真实单位库的数量<br>(0:真实库没有此单位)",
                "按单位、地区对比<br>真实单位库的数量<br>(0:表示名字与地区不匹配)",
                "查看对应的<br>真实单位信息",
                "添加时间",
                "操作",
            ],
            "notes": [],
            "data": _data_member_dw_gl,
        },
        "xhdwu_del4ClassMan": {
            "step": "xhdwu_del4ClassMan",
            "group": "单位人员库",
            "label": "删除四类人",
            "jsp": "xhdwu/del4ClassMan.jsp",
            "title": "删除四无人员",
            "kind": "list",
            "query": [
                _q("地区：", "area", AREA_TOKEN),
                _q("姓名：", "xm", kind="text", width="w-90"),
                _q("身份证号码：", "sfzhm", kind="text", width="w-150"),
                _q("单位：", "dw", kind="text", width="w-150"),
            ],
            "toolbar": [
                _act("计算全部删除的人", "del4-calc", False, method="post"),
                _act("删除", "del4-del", False, method="post"),
            ],
            "columns": ["地区", "机构名称", "姓名", "请选择<br>全选 全不选", "性别", "身份证号码"],
            "notes": [],
            "data": _data_del4,
            "last_action": False,
            "template": "enrollment/unit_del4.html",
        },
        "xhch_changeGl": {
            "step": "xhch_changeGl",
            "group": "变更管理",
            "label": "变更管理",
            "jsp": "xhchange/changeGl.jsp",
            "title": "变更管理",
            "kind": "list",
            "query": [
                _q("变更类型：", "type", [("", "全部")] + list(CertificateChange.TYPE_CHOICES)),
                _q("是否欠资料：", "q1", [("", "全部")]),
                _q("是否盖章：", "q2", [("", "全部")]),
                _q("新单位：", "new_dw", kind="text", width="w-110"),
                _q("旧单位：", "old_dw", kind="text", width="w-110"),
                _q("变更姓名：", "xm", kind="text", width="w-90"),
                _q("备注：", "bz", kind="text", width="w-90"),
            ],
            "toolbar": [_act("变更申请", "change-apply")],
            "columns": [
                "变更<br>类型",
                "(新)单位<br>(旧单位，仅载体变更时)",
                "经办人<br>联系电话",
                "变更内容",
                "审阅情况",
                "备注",
                "流程时效",
                "状态",
                "操作",
            ],
            "notes": [],
            "data": _data_changes,
        },
        "xhch_dyPxzForChange": {
            "step": "xhch_dyPxzForChange",
            "group": "变更管理",
            "label": "打印培训证",
            "jsp": "xhchange/dyPxzForChange.jsp",
            "title": "打印培训证",
            "kind": "list",
            "query": [
                _q("变更类型：", "type", [("", "全部")] + list(CertificateChange.TYPE_CHOICES)),
                _q("打印状态：", "print", [("", "全部")]),
                _q("姓名：", "xm", kind="text", width="w-90"),
                _q("单位：", "dw", kind="text", width="w-110"),
            ],
            "columns": [
                "变更类型<br>打印内容生成日期",
                "地区、单位",
                "人员信息",
                "培训证证号",
                "发证日期<br>换证日期",
                "打印状态",
                "操作",
            ],
            "notes": [],
            "data": _data_print_pxz,
        },
        "xhch_exportChangeMx": {
            "step": "xhch_exportChangeMx",
            "group": "变更管理",
            "label": "导出变更明细",
            "jsp": "xhchange/exportChangeMx.jsp",
            "title": "导出变更明细",
            "kind": "list",
            "query": [
                _q("开始日期：", "d1", kind="text", width="w-90"),
                _q("结束日期：", "d2", kind="text", width="w-90"),
            ],
            "toolbar": [_act("(1) 发布下载命令", "change-export-publish")],
            "columns": ["命令时间", "统计开始日期", "统计结束日期", "计算时间", "下载数", "过滤条件", "操作"],
            "notes": [
                "1、操作步骤：（1）发布下载命令；（2）计算,计算可以只做一次；（3）下载；",
            ],
            "data": None,
            "last_action": True,
        },
        "xhch_noPxzUFlow": {
            "step": "xhch_noPxzUFlow",
            "group": "变更管理",
            "label": "无证人员流动",
            "jsp": "xhchange/noPxzUFlow.jsp",
            "title": "无证人员流动",
            "kind": "list",
            "query": [
                _q("地区：", "area", AREA_TOKEN),
                _q("是否为会员单位：", "member", [("", "全部")]),
                _q("姓名：", "xm", kind="text", width="w-110"),
                _q("身份证号码：", "sfzhm", kind="text", width="w-150"),
                _q("单位：", "dw", kind="text", width="w-150"),
                _q("新单位：迁移时务必输入", "new_dw", kind="text", width="w-180"),
            ],
            "toolbar": [_act("迁移", "flow-move"), _act("查看历史", "flow-history")],
            "columns": ["地区", "机构名称", "姓名", "请选择<br>全选 全不选", "性别", "身份证号码", "人员存在原因"],
            "notes": [],
            "data": None,
            "last_action": False,
        },
        "xhpx_createPxYear": {
            "step": "xhpx_createPxYear",
            "group": "培训管理",
            "label": "创建一次培训",
            "jsp": "xhpx/createPxYear.jsp",
            "title": "创建培训年度",
            "kind": "list",
            "query": [
                _q("年度：", "yyyy", YEAR_TOKEN),
                _q("第几次：", "djc", DJC_TOKEN),
            ],
            "toolbar": [_act("创建培训年度", "year-create")],
            "columns": [
                "年度.次<br>备注",
                "创建时间<br>报名时段",
                "报名科目",
                "报名状态<br>下发状态",
                "配置操作",
                "发送到考试",
            ],
            "notes": [],
            "data": _data_create_year,
            "last_action": False,
        },
        "xhpx_pxbmData": {
            "step": "xhpx_pxbmData",
            "group": "培训管理",
            "label": "管理培训报名数据",
            "jsp": "xhpx/pxbmData.jsp",
            "title": "培训报名数据",
            "kind": "list",
            "query": [
                _q("年度：", "yyyy", YEAR_TOKEN),
                _q("第几次：", "djc", DJC_TOKEN),
            ],
            "columns": ["年度.次", "创建时间<br>备注", "报名时段<br>报名状态", "报名科目", "报名数据"],
            "notes": [],
            "data": _data_pxbm_data,
        },
        "xhpx_pxbmExport": {
            "step": "xhpx_pxbmExport",
            "group": "培训管理",
            "label": "报名数据导出",
            "jsp": "xhpx/pxbmExport.jsp",
            "title": "导出培训报名数据",
            "kind": "list",
            "query": [
                _q("年度：", "yyyy", YEAR_TOKEN),
                _q("第几次：", "djc", DJC_TOKEN),
            ],
            "columns": ["年度.次", "创建时间<br>备注", "报名时段<br>报名状态", "本次允许的科目", "操作"],
            "notes": [],
            "data": _data_pxbm_export,
        },
        "xhpxin_inputPxResult": {
            "step": "xhpxin_inputPxResult",
            "group": "培训管理",
            "label": "导入培训结果",
            "jsp": "xhpxin/inputPxResult.jsp",
            "title": "导入培训结果",
            "kind": "list",
            "query": [
                _q("年度：", "yyyy", YEAR_TOKEN),
                _q("第几次：", "djc", DJC_TOKEN),
            ],
            "columns": ["年度.次", "创建时间<br>报名时段", "允许报名的科目", "报名状态", "备注", "操作"],
            "notes": [],
            "data": _data_input_result,
        },
        "xhpx_exportPxXm": {
            "step": "xhpx_exportPxXm",
            "group": "培训管理",
            "label": "导出培训名单",
            "jsp": "xhpx/exportPxXm.jsp",
            "title": "导出培训名单",
            "kind": "list",
            "query": [
                _q("年度：", "yyyy", YEAR_TOKEN),
                _q("第几次：", "djc", DJC_TOKEN),
            ],
            "columns": [
                "年度.次",
                "培训创建时间<br>培训报名时段",
                "报名状态",
                "培训报名允许的科目",
                "备注",
                "下载",
            ],
            "notes": [],
            "data": _data_export_names,
        },
        "xhpx_dispPxWts": {
            "step": "xhpx_dispPxWts",
            "group": "培训管理",
            "label": "查看培训委托书",
            "jsp": "xhpx/dispPxWts.jsp",
            "title": "查看培训委托书",
            "kind": "list",
            "query": [
                _q("地区：", "area", AREA_TOKEN),
                _q("是否已提交培训委托书：", "wts", [("", "全部数据")]),
                _q("机构名称：", "dw", kind="text", width="w-150"),
            ],
            "columns": ["地区", "机构名称", "联系人", "电话", "email", "是否已提交<br>培训委托书", "查看委托书"],
            "notes": [],
            "data": _data_wts,
        },
    }
)


ACTION_LABELS = {}
ACTION_LABELS.update(
    {
        "dw-add": "添加单位",
        "dw-license": "查看营业执照",
        "dw-members": "查看单位全部人员",
        "dw-sgz": "查看有上岗证的人员",
        "dw-pxz": "查看有培训证的人员",
        "dw-edit": "修改单位",
        "dw-add-man": "给单位添加人员",
        "man-add": "添加人员",
        "man-history": "人员修改历史",
        "km-lock-history": "科目锁定(解锁)历史",
        "km-del-history": "科目撤销历史",
        "man-edit": "修改人员",
        "man-pxz": "显示培训证",
        "man-hgz": "显示合格证",
        "man-lock": "锁定科目",
        "man-unlock": "撤销科目",
        "member-export": "导出会员单位",
        "member-sync-all": "同步全部会员单位",
        "member-valid-all": "生效全部会员单位",
        "member-add": "添加会员单位",
        "del4-calc": "计算全部删除的人",
        "del4-del": "删除四无人员",
        "change-apply": "发起变更申请",
        "change-cancel-seal": "撤销盖章",
        "change-print-form": "打印变更登记表",
        "change-view-men": "查看变更人员",
        "pxz-show": "显示培训证完整信息",
        "pxz-print": "打印培训证",
        "pxz-mark": "设置已打",
        "change-export-publish": "发布下载命令",
        "flow-move": "无证人员迁移",
        "flow-history": "查看迁移历史",
        "year-create": "创建培训年度",
        "year-edit": "修改培训年度",
        "year-allow-km": "设置允许报名的科目",
        "year-km-area": "设置、查看[科目+地区]的启停",
        "year-down-print": "下发打印",
        "year-send-ks": "发送到考试",
        "bm-for-dw": "替机构报名",
        "export-old": "下载(旧)",
        "export-new": "下载(新)",
        "input-result": "导入培训结果",
        "wts-view": "查看培训委托书",
        "config-save": "保存单位注册信息审核配置",
        "new-dw-info": "查看新单位注册信息",
        "old-dw-former": "查看前单位正式信息",
        "old-dw-now": "查看本次注册信息",
        "dw-full-content": "查看本次提交内容",
        "dw-full-approve": "审批单位完善信息",
        "photo-pass": "把照片设为通过",
        "photo-reject": "把照片设为不通过",
    }
)
