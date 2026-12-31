"""模板上下文：角色、两级菜单（老系统 mainNav + secMenu）、顶栏标签。

角色只有三档（2026-12-30 收敛）：
- unit        机构（land_ty = 'jcdw'）：只看本单位数据，入口 /enroll/
- city        地市协会（land_ty = 'dq' 地区管理员）：按 area_code 看本市数据，只读
- province    省协会（后台管理账号）：看全省数据并办理全部业务

菜单树在 menus.py，逐项照老系统 comm/framexh.jsp（省协会）、comm/framejc.jsp
（机构）、comm/frameDq.jsp（地市）的 mainNav + secMenu 搬，顺序不动。
老系统有、新系统还没实现的项 URL 指向 /enroll/todo/<step>/ 占位页。
"""

from __future__ import annotations

from django.urls import NoReverseMatch, reverse

from . import menus, services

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
    "unit": "机构账号在「培训报名」里填报本单位数据，审核台页面不对机构开放。",
    "city": "地市协会账号按绑定地区查看本市报名，只读；写操作不对地市开放。",
    "province": "省协会（后台管理账号）可以看全省数据并办理全部业务。",
    "anonymous": "当前未登录，请先登录再访问。",
}

# 菜单项标记：文案与标签统一在 menus.py
FLAG_NOTES = menus.FLAG_NOTES
FLAG_TAGS = menus.FLAG_TAGS

# 详情/动作页归到所属列表页，菜单才不会出现「没有高亮项」
ALIASES = {
    "unit-register": "unit-home",
    "unit-password": "unit-home",
    "unit-person-change-new": "unit-person-change",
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
    "review-delete": "review-list",
    "review-material-decide": "review-list",
    "review-photo-decide": "review-list",
    "class-detail": "class-list",
    "class-assign": "class-list",
    "class-trained": "class-list",
    "class-delete": "class-list",
    "exam-detail": "exam-list",
    "exam-plan-delete": "exam-list",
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


def _item_url(item: dict) -> str:
    """已实现项指向真实页面，未实现项指向占位页。"""
    if item["name"] == "screen":
        try:
            return reverse("enrollment:screen", args=[item["step"]])
        except NoReverseMatch:
            return "#"
    if item["name"]:
        return _safe_reverse(item["name"])
    return _todo_url(item["step"])


def _todo_url(step: str) -> str:
    try:
        return reverse("enrollment:todo", args=[step])
    except NoReverseMatch:
        return "#"


def _active_position(request, role: str):
    """当前页面命中的 (主栏目 key, 老 step)。"""
    url_name = _url_name(request)
    if url_name in (
        "todo",
        "screen",
        "unit-registration-review",
        "person-change-review",
        "zhmm-review",
    ):
        step = (getattr(request.resolver_match, "kwargs", None) or {}).get("step") or (
            getattr(request.resolver_match, "kwargs", None) or {}
        ).get("key", "")
        found = menus.find(step)
        if found:
            return found["group"]["key"], step, found["role"] != role
        return None, None, False

    canonical = ALIASES.get(url_name, url_name)
    for group in menus.groups_for(role):
        for item in group["items"]:
            if item["name"] == canonical:
                return group["key"], item["step"], False
    return None, None, False


def enrollment_role(request):
    user = getattr(request, "user", None)
    role = services.role_for(user)
    groups = menus.groups_for(role)

    active_group, active_step, foreign = _active_position(request, role)
    if active_group is None and groups:
        active_group = groups[0]["key"]

    tabs, items = [], []
    for group in groups:
        is_active = group["key"] == active_group
        landing = next((i for i in group["items"] if i["name"]), group["items"][0])
        tabs.append(
            {
                "key": group["key"],
                "label": group["label"],
                "tag": group.get("tab_tag", ""),
                "url": _item_url(landing),
                "active": is_active,
            }
        )
        if is_active:
            items = [
                {
                    "label": item["label"],
                    "url": _item_url(item),
                    "step": item["step"],
                    "flag": item["flag"],
                    "tag": FLAG_TAGS.get(item["flag"], ""),
                    "note": FLAG_NOTES.get(item["flag"], ""),
                    "active": item["step"] == active_step,
                }
                for item in group["items"]
            ]

    return {
        "association": services.is_association(user),
        "role": role,
        "role_label": ROLE_LABELS.get(role, ""),
        "role_hint": ROLE_HINTS.get(role, ""),
        "role_home": _safe_reverse(ROLE_HOME.get(role, "my-list")),
        "menu": {
            "groups": tabs,
            "items": items,
            "active_group": active_group,
            "active_item": active_step,
            "foreign": foreign,
        },
    }
