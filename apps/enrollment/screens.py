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

from django.utils.html import escape as esc

from .models import PxbmPhoto, Unit, UnitAccount

PAGE_SIZE = 10

AREA_TOKEN = "__areas__"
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


def _act(text: str, action: str = "", placeholder: bool = True) -> dict:
    return {"text": text, "action": action or text, "placeholder": placeholder}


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
def _data_new_dw(request, params):
    qs = Unit.objects.filter(is_active=True).order_by("-created_at")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    if params.get("state"):
        qs = qs.none()  # 老库注册审核状态没有搬过来，先不给假数据
    units, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(u.area_name or u.area_code or ""),
                esc(u.name),
                '<span class="muted">本次注册没有提交</span>',
                "",
                _fmt(u.created_at),
                "",
                "",
            ],
            "actions": [_act("注册信息", "new-dw-info")],
        }
        for u in units
    ]
    return rows, pg


def _data_old_dw(request, params):
    qs = Unit.objects.filter(is_active=True).order_by("-created_at")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    if params.get("state"):
        qs = qs.none()
    units, pg = _slice(request, qs)
    with_account = set(UnitAccount.objects.values_list("unit_id", flat=True))
    rows = [
        {
            "cells": [
                esc(u.area_name or u.area_code or ""),
                esc(u.name),
                '<span class="muted">本次注册没有提交</span>',
                "仅账号密码" if u.id in with_account else "",
                "",
                _fmt(u.created_at),
                "",
                "",
            ],
            "actions": [_act("前单位正式信息", "old-dw-former"), _act("本次注册信息", "old-dw-now")],
        }
        for u in units
    ]
    return rows, pg


def _data_dw_full(request, params):
    qs = Unit.objects.filter(is_active=True).order_by("-updated_at")
    if params.get("area"):
        qs = qs.filter(area_code=params["area"])
    if params.get("dw"):
        qs = qs.filter(name__icontains=params["dw"])
    if params.get("state"):
        qs = qs.none()
    units, pg = _slice(request, qs)
    rows = [
        {
            "cells": [
                esc(u.area_name or u.area_code or ""),
                esc(u.name),
                '<span class="muted">本次注册没有提交</span>',
                "",
                _fmt(u.updated_at),
                "",
                "",
            ],
            "actions": [_act("本次提交内容", "dw-full-content"), _act("审批", "dw-full-approve")],
        }
        for u in units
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
    cards = [
        {
            "name": p.xm or "",
            "sfzhm": p.sfzhm or "",
            "state": p.get_zt_display() if p.zt else "未审核",
            "when": _fmt(p.addt),
            "passed": p.zt == PxbmPhoto.ZT_PASSED,
            "rejected": p.zt == PxbmPhoto.ZT_REJECTED,
            "actions": [_act("设为通过", "photo-pass"), _act("设为不通过", "photo-reject")],
        }
        for p in photos
    ]
    return cards, pg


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
        "toolbar": [_act("查询", "search", placeholder=False), _act("关闭", "close")],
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
        "data": None,  # 老库申请表没搬，先空表
    },
}


def build(spec: dict, request, params: dict) -> dict:
    """把 spec + 查询参数拼成模板上下文（下拉回填、行、分页）。"""
    areas = _areas()
    query = []
    for field in spec["query"]:
        options = areas if field["options"] == AREA_TOKEN else field["options"]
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

    return {
        "spec": spec,
        "query": query,
        "rows": rows,
        "cards": cards,
        "pg": pg,
        "colspan": max(1, len(spec.get("columns") or [])),
        "toolbar": spec.get("toolbar", []),
        "notes": spec.get("notes", []),
    }


ACTION_LABELS = {
    "config-save": "保存单位注册信息审核配置",
    "new-dw-info": "查看新单位注册信息",
    "old-dw-former": "查看前单位正式信息",
    "old-dw-now": "查看本次注册信息",
    "dw-full-content": "查看本次提交内容",
    "dw-full-approve": "审批单位完善信息",
    "photo-pass": "把照片设为通过",
    "photo-reject": "把照片设为不通过",
}
