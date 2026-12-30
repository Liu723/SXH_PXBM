"""模板上下文：顶栏与导航要区分「机构填报 / 协会审核台」。

部分列表页渲染时没有显式传 `association`，顶栏就会错标成「机构填报」；
这里按账号角色统一兜底（视图自己传的值优先级更高）。
"""

from __future__ import annotations

from . import services


def enrollment_role(request):
    return {"association": services.is_association(getattr(request, "user", None))}