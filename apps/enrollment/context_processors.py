"""模板上下文：角色、两级菜单（老系统 mainNav + secMenu）、顶栏标签。

角色只有三档（2026-12-30 收敛）：
- unit        机构（land_ty = 'jcdw'）：只看本单位数据，入口 /enroll/
- city        地市协会（land_ty = 'dq' 地区管理员）：按 area_code 看本市数据，只读
- province    省协会（后台管理账号）：看全省数据并办理全部业务
"""

from __future__ import annotations

from django.urls import NoReverseMatch, reverse

from . import services

# 机构菜单：对应老系统 framejc.jsp 的「继续教育报名 / 培训报名」
UNIT_MENU = [
    {"key": "bm", "label": "培训报名", "items": [
        ("my-list", "我的报名"),
        ("create", "新建报名"),
    ]},
    {"key": "op", "label": "实操管理", "items": [
        ("promise-list", "实操承诺"),
        ("op-scores", "实操成绩"),
        ("op-retakes", "待补考"),
    ]},
    # 机构只能查本单位持证人员（数据范围在 services.certificates_for 收敛）
    {"key": "zs", "label": "证书查询", "items": [
        ("cert-list", "本单位证书"),
        ("cert-changes", "变更记录"),
    ]},
]

# 协会菜单：对应老系统 framexh.jsp 的一级菜单（注册审核/培训管理/考试报名/…）
PROVINCE_MENU = [
    {"key": "sh", "label": "报名审核", "items": [
        ("review-list", "待审报名"),
    ]},
    {"key": "px", "label": "培训管理", "items": [
        ("class-list", "培训班级"),
    ]},
    {"key": "ks", "label": "考试报名", "items": [
        ("exam-list", "考试计划"),
    ]},
    {"key": "op", "label": "实操管理", "items": [
        ("promise-review-list", "承诺审批"),
        ("publicity-list", "人员公示"),
        ("op-review", "实操确认"),
        ("op-publicities", "实操公示"),
        ("op-recalls", "待撤证"),
    ]},
    {"key": "zs", "label": "证书管理", "items": [
        ("cert-list", "证书台账"),
        ("cert-changes", "变更记录"),
    ]},
    {"key": "jy", "label": "继续教育", "items": [
        ("edu-batches", "继续教育批次"),
    ]},
]

# 地市协会：只挂查询类页面（报名/培训/考试/证书），数据按本地区收敛且只读
CITY_MENU = [
    {"key": "sh", "label": "报名审核", "items": [
        ("review-list", "待审报名"),
    ]},
    {"key": "px", "label": "培训管理", "items": [
        ("class-list", "培训班级"),
    ]},
    {"key": "ks", "label": "考试报名", "items": [
        ("exam-list", "考试计划"),
    ]},
    {"key": "zs", "label": "证书管理", "items": [
        ("cert-list", "证书台账"),
        ("cert-changes", "变更记录"),
    ]},
]

MENUS = {
    "unit": UNIT_MENU,
    "city": CITY_MENU,
    "province": PROVINCE_MENU,
}

ROLE_LABELS = {
    "unit": "机构",
    "city": "地市协会",
    "province": "省协会",
    "anonymous": "未登录",
}

# 各角色的落点：权限不足时 403 页据此把人送回自己那一摊
ROLE_HOME = {
    "unit": "my-list",
    "city": "review-list",
    "province": "review-list",
}

ROLE_HINTS = {
    "unit": "机构账号在「我的报名」里填报本单位数据，审核台页面不对机构开放。",
    "city": "地市协会账号按绑定地区查看本市报名与证书，只读；写操作不对地市开放。",
    "province": "省协会（后台管理账号）可以看全省数据并办理全部业务。",
    "anonymous": "当前未登录，请先登录再访问。",
}

# 详情/动作页归到所属列表页，菜单才不会出现「没有高亮项」
ALIASES = {
    "detail": "my-list",
    "edit": "my-list",
    "submit": "my-list",
    "photo-upload": "my-list",
    "photo-file": "my-list",
    "material-upload": "my-list",
    "material-file": "my-list",
    "promise-create": "promise-list",
    "promise-detail": "promise-list",
    "promise-submit": "promise-list",
    "promise-material": "promise-list",
    "promise-material-file": "promise-list",
    "promise-decide": "promise-review-list",
    "review-detail": "review-list",
    "review-decide": "review-list",
    "review-material-decide": "review-list",
    "review-photo-decide": "review-list",
    "class-detail": "class-list",
    "class-assign": "class-list",
    "class-trained": "class-list",
    "exam-detail": "exam-list",
    "score-record": "exam-list",
    "publicity-detail": "publicity-list",
    "publicity-generate": "publicity-list",
    "publicity-start": "publicity-list",
    "publicity-confirm": "publicity-list",
    "publicity-export": "publicity-list",
    "op-publicity-detail": "op-publicities",
    "op-publicity-start": "op-publicities",
    "op-publicity-confirm": "op-publicities",
    "op-recall-execute": "op-recalls",
    "cert-detail": "cert-list",
    "cert-pre-issue": "cert-list",
    "cert-issue": "cert-list",
    "cert-renew": "cert-list",
    "cert-regenerate": "cert-list",
    "cert-revoke": "cert-list",
    "cert-pdf": "cert-list",
    "cert-change-create": "cert-changes",
    "cert-change-import": "cert-changes",
    "edu-batch-create": "edu-batches",
    "edu-batch-detail": "edu-batches",
    "edu-batch-state": "edu-batches",
    "edu-enroll": "edu-batches",
    "edu-result": "edu-batches",
    "edu-run": "edu-batches",
    "edu-task": "edu-batches",
    "edu-task-retry": "edu-batches",
}


def _url_name(request) -> str:
    match = getattr(request, "resolver_match", None)
    return getattr(match, "url_name", "") or ""


def _safe_reverse(url_name: str) -> str:
    try:
        return reverse(f"enrollment:{url_name}")
    except NoReverseMatch:
        return "#"


def enrollment_role(request):
    user = getattr(request, "user", None)
    role = services.role_for(user)
    groups = MENUS.get(role, [])

    active_group, active_item = None, None
    canonical = ALIASES.get(_url_name(request), _url_name(request))
    for group in groups:
        for url_name, _label in group["items"]:
            if url_name == canonical:
                active_group, active_item = group["key"], url_name
    if active_group is None and groups:
        active_group = groups[0]["key"]

    items = []
    for group in groups:
        if group["key"] == active_group:
            items = [
                {"label": label, "url": _safe_reverse(url_name), "active": url_name == active_item}
                for url_name, label in group["items"]
            ]

    return {
        "association": services.is_association(user),
        "role": role,
        "role_label": ROLE_LABELS.get(role, ""),
        "role_hint": ROLE_HINTS.get(role, ""),
        "role_home": _safe_reverse(ROLE_HOME.get(role, "my-list")),
        "menu": {
            "groups": [
                {
                    "key": group["key"],
                    "label": group["label"],
                    "url": _safe_reverse(group["items"][0][0]),
                    "active": group["key"] == active_group,
                }
                for group in groups
            ],
            "items": items,
            "active_group": active_group,
            "active_item": active_item,
        },
    }
