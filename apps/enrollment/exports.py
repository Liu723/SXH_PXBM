"""报名数据导出（老系统 `xhpx_pxbmExport` 的新格式）。

规格来源：`docs/page_rebuild_matrix.md` §4.2 E1（不要在这里另立口径）。

- 输出：**预填 xlsx**，供「导入培训结果」（`xhpxin_inputPxResult`）回填；不是报表。
- 固定列：姓名、性别、身份证号码、单位、地区、科目。
- 可勾选列：是否真培、理论分数、理论结果、实操分数、实操结果（勾了才出列）。
- 筛选：年度 + 第几次、地区多选、科目多选、报名时段（可只填一端）、sheet 维度（地区 / 科目）。
- 权限：省协会看全部；地市按**从业机构地区**收敛（`services.practice_area_q`）；机构只看本单位。
- 数据量：`pxbm` 12.7 万行起，因此用 `write_only` + `iterator()` 边查边写，
  再把文件按 64KB 分块吐给响应，不把整表读进内存。
"""

from __future__ import annotations

from io import BytesIO
from typing import Iterable, Iterator

from django.db.models import Count, Q, Value
from django.db.models.functions import Coalesce, NullIf

from . import services
from .models import AuditLog, PxbmBatch, PxbmRegistration

# 固定列：(表头, 取值方式)
FIXED_COLUMNS = [
    ("姓名", "xm"),
    ("性别", "xb"),
    ("身份证号码", "sfzhm"),
    ("单位", "dwm"),
    ("地区", "_area_name"),
    ("科目", "kmm"),
]

# 可勾选列：key → (表头, 取值方式)。勾选的列追加在固定列之后。
OPTIONAL_COLUMNS = {
    "real_px": ("是否真培", "_real_px"),
    "fs": ("理论分数", "fs"),
    "jg": ("理论结果", "_jg"),
    "fs2": ("实操分数", "fs2"),
    "op_zt": ("实操结果", "_op_zt"),
}

# 从业机构地区优先、历史数据兜底到主体地区（与地市可见范围同一口径）
AREA_CODE_EXPR = Coalesce(NullIf("practice_area_code", Value("")), "area_code")
AREA_NAME_EXPR = Coalesce(NullIf("practice_area_name", Value("")), "area_name")

SHEET_AREA = "area"
SHEET_KM = "km"
SHEET_DIMS = {SHEET_AREA: "按地区分 sheet", SHEET_KM: "按科目分 sheet"}

MAX_SHEET_TITLE = 31


def scoped_queryset(user) -> "PxbmRegistration":
    """按角色收敛可见范围：省协会全部 / 地市按从业地区 / 机构按本单位。"""
    role = services.role_for(user)
    qs = PxbmRegistration.objects.all()
    if role == "province":
        return qs
    if role == "city":
        area_code, _area_name = services.city_area(user)
        return qs.filter(services.practice_area_q("", area_code))
    if role == "unit":
        account = services.unit_for(user)
        if account is None:
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied("当前账号没有绑定单位，不能导出报名数据")
        condition = Q(dwid=account.dwid)
        if account.unit_id:
            condition |= Q(unit_id=account.unit_id)
        return qs.filter(condition)
    from django.core.exceptions import PermissionDenied

    raise PermissionDenied("未登录不能导出报名数据")


def batch_rows(user) -> list[dict]:
    """老系统列表页口径：一条 `pxbm_yyyy` 一行，附该批次可见报名数。"""
    counts = {
        row["mid"]: row["n"]
        for row in scoped_queryset(user).values("mid").annotate(n=Count("id"))
    }
    rows = []
    for batch in PxbmBatch.objects.order_by("-yyyy", "-djc"):
        rows.append(
            {
                "batch": batch,
                "count": counts.get(batch.id, 0),
                "subjects": _batch_subjects(batch),
            }
        )
    return rows


def _batch_subjects(batch: PxbmBatch) -> str:
    names = (
        PxbmRegistration.objects.filter(mid=batch.id)
        .exclude(kmm="")
        .values_list("kmm", flat=True)
        .distinct()[:8]
    )
    return "、".join(names)


def filter_options(user) -> dict:
    """导出弹窗的下拉/多选项（只取可见范围内的真实值）。"""
    base = scoped_queryset(user).annotate(
        area_code_eff=AREA_CODE_EXPR, area_name_eff=AREA_NAME_EXPR
    )
    areas = (
        base.exclude(area_code_eff="")
        .values("area_code_eff", "area_name_eff")
        .annotate(n=Count("id"))
        .order_by("area_code_eff")
    )
    subjects = (
        base.exclude(km_code="")
        .values("km_code", "kmm")
        .annotate(n=Count("id"))
        .order_by("km_code")
    )
    return {
        "areas": [
            {"code": row["area_code_eff"], "name": row["area_name_eff"] or row["area_code_eff"], "count": row["n"]}
            for row in areas
        ],
        "subjects": [
            {"code": row["km_code"], "name": row["kmm"] or row["km_code"], "count": row["n"]}
            for row in subjects
        ],
    }


def apply_filters(
    qs,
    *,
    yyyy: str = "",
    djc: str = "",
    areas: Iterable[str] = (),
    subjects: Iterable[str] = (),
    t1=None,
    t2=None,
):
    """列表页/导出弹窗的筛选：年度、第几次、地区多选（从业地区优先）、科目多选、报名时段。"""
    if yyyy:
        qs = qs.filter(yyyy=yyyy)
    if djc:
        qs = qs.filter(djc=djc)
    area_codes = [code for code in areas if code]
    if area_codes:
        qs = qs.annotate(area_code_eff=AREA_CODE_EXPR).filter(area_code_eff__in=area_codes)
    km_codes = [code for code in subjects if code]
    if km_codes:
        qs = qs.filter(km_code__in=km_codes)
    if t1:
        qs = qs.filter(addt__gte=t1)
    if t2:
        qs = qs.filter(addt__lte=t2)
    return qs


# ---------------------------------------------------------------- 导出
def _cell(row: PxbmRegistration, key: str):
    if key == "_area_name":
        return row.practice_area_name or row.area_name or ""
    if key == "_real_px":
        return "Y" if (row.is_real_px or "") == "1" else "N"
    if key in ("_jg", "_op_zt"):
        value = (row.jg if key == "_jg" else row.op_zt) or ""
        return {"1": "合格", "0": "不合格"}.get(value, value)
    value = getattr(row, key, "")
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Y" if value else "N"
    return value


def _sheet_title(text: str, used: set[str]) -> str:
    """sheet 名：去非法字符、截 31 字、重名加序号。"""
    cleaned = "".join(ch for ch in str(text) if ch not in "[]:*?/\\").strip() or "未命名"
    cleaned = cleaned[:MAX_SHEET_TITLE]
    candidate, index = cleaned, 2
    while candidate in used:
        suffix = f"({index})"
        candidate = cleaned[: MAX_SHEET_TITLE - len(suffix)] + suffix
        index += 1
    used.add(candidate)
    return candidate


def build_workbook(
    qs,
    *,
    sheet_dim: str = SHEET_AREA,
    flags: Iterable[str] = (),
) -> BytesIO:
    """把 `qs` 写成预填 xlsx（write_only，逐行 iterator，不整表进内存）。"""
    from openpyxl import Workbook

    optional = [(key, label, field) for key, (label, field) in OPTIONAL_COLUMNS.items() if key in set(flags)]
    headers = [label for label, _ in FIXED_COLUMNS] + [label for _key, label, _f in optional]
    fields = [field for _label, field in FIXED_COLUMNS] + [field for _key, _label, field in optional]

    workbook = Workbook(write_only=True)
    base = qs.annotate(area_code_eff=AREA_CODE_EXPR, area_name_eff=AREA_NAME_EXPR)

    if sheet_dim == SHEET_KM:
        groups = list(
            base.exclude(km_code="").values_list("km_code", "kmm").distinct().order_by("km_code")
        )
        titles = [(f"{name or code}", {"km_code": code}) for code, name in groups]
    else:
        groups = list(
            base.exclude(area_code_eff="")
            .values_list("area_code_eff", "area_name_eff")
            .distinct()
            .order_by("area_code_eff")
        )
        titles = [(f"{name or code}", {"area_code_eff": code}) for code, name in groups]

    if not titles:
        titles = [("全部", {})]

    used: set[str] = set()
    for title, filters in titles:
        sheet = workbook.create_sheet(_sheet_title(title, used))
        sheet.append(headers)
        rows = base.filter(**filters).order_by("dwm", "km_code", "xm").iterator(chunk_size=2000)
        for row in rows:
            sheet.append([_cell(row, field) for field in fields])

    # write_only 模式下不能回头调列宽，只能在建 sheet 后按表头数写死宽
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def chunks(buffer: BytesIO, size: int = 64 * 1024) -> Iterator[bytes]:
    while True:
        chunk = buffer.read(size)
        if not chunk:
            return
        yield chunk


def audit_export(
    *,
    actor,
    batch: str,
    row_count: int,
    areas: Iterable[str] = (),
    subjects: Iterable[str] = (),
    flags: Iterable[str] = (),
    sheet_dim: str = SHEET_AREA,
    ip: str = "",
) -> None:
    """导出动作留痕（谁、何时、哪个批次、选了什么、多少行）。"""
    area_list = list(areas)
    subject_list = list(subjects)
    services._audit(  # noqa: SLF001 —— 与其它模块一致，走同一个审计入口
        application=None,
        actor=actor,
        action="export",
        object_type=AuditLog.OBJECT_APPLICATION,
        object_id=(batch or "")[:36],
        basis="报名数据导出（预填表）",
        detail={
            "批次": batch,
            "行数": row_count,
            "地区数": len(area_list),
            "科目数": len(subject_list),
            "勾选列": list(flags),
            "sheet维度": SHEET_DIMS.get(sheet_dim, sheet_dim),
        },
        ip=ip,
    )
