"""老证书查询页面（仅后台管理员）。"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone

from apps.archive.models import LegacyCertificate
from apps.archive.services import (
    EXPORT_LIMIT,
    clean,
    filter_options,
    filtered_certs,
    mark_latest_generation,
    mark_shared_cert_numbers,
    shared_cert_keys,
)

PAGE_SIZE = 50
EXPORT_COLUMNS = [
    ("证书版本", "cert_generation_label", 12),
    ("证书编号", "cert_no", 16),
    ("证号共用", "shared_flag", 22),
    ("上岗证号", "work_cert_no", 12),
    ("地区", "region_name", 10),
    ("单位名称", "org_name", 34),
    ("姓名", "person_name", 12),
    ("性别", "gender", 6),
    ("身份证号", "id_card", 20),
    ("流水号", "serial_no", 9),
    ("年度次", "year_term", 10),
    ("发证日期", "issue_date", 12),
    ("换证日期", "renew_date", 12),
    ("专业类别", "subject_category", 26),
    ("变更类型", "change_type", 14),
    ("变更记录", "change_detail", 50),
    ("打印状态", "print_status", 10),
]


@staff_member_required
def cert_list(request):
    params = request.GET
    queryset = filtered_certs(params)
    page = Paginator(queryset, PAGE_SIZE).get_page(params.get("page") or 1)
    mark_latest_generation(queryset, page.object_list)
    mark_shared_cert_numbers(page.object_list)

    # 分页/导出链接要带上除 page 以外的全部筛选条件（gen 为多选）
    preserved = [
        (key, value)
        for key, value in params.items()
        if key != "page" and value
    ]
    base_query = urlencode(preserved)
    export_query = urlencode(preserved + [("split", "")])

    return render(
        request,
        "archive/cert_list.html",
        {
            "page": page,
            "total": page.paginator.count,
            "selected_gens": params.getlist("gen") or ["sgz", "pxz"],
            "filters": {
                "gen": params.getlist("gen"),
                "region": clean(params.get("region")),
                "year_term": clean(params.get("year_term")),
                "org": clean(params.get("org")),
                "name": clean(params.get("name")),
                "id_card": clean(params.get("id_card")),
                "serial_from": clean(params.get("serial_from")),
                "serial_to": clean(params.get("serial_to")),
                "change_type": clean(params.get("change_type")),
                "print_status": clean(params.get("print_status")),
            },
            **filter_options(),
            "base_query": base_query,
            "export_query": export_query,
            "has_filter": bool(preserved),
        },
    )


@staff_member_required
def cert_photo(request, pk: int):
    """照片通道：从 LEGACY_BLOB_DIR 读外置文件，不落库、不写盘（目前仅培训证有照片）。"""
    cert = get_object_or_404(LegacyCertificate, pk=pk)
    if not cert.photo_key:
        raise Http404("该记录无照片")

    root = Path(settings.LEGACY_BLOB_DIR).resolve()
    path = (root / cert.photo_key).resolve()
    # 防目录穿越：object_key 必须落在照片根目录内
    if root != path and root not in path.parents:
        raise Http404("非法照片路径")
    if not path.is_file():
        raise Http404("照片文件缺失")

    response = FileResponse(open(path, "rb"), content_type=cert.photo_mime or "image/jpeg")
    response["Cache-Control"] = "private, max-age=86400"
    return response


@staff_member_required
def cert_export(request):
    """按当前筛选条件导出 Excel；`split=region` 时按地区分表。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return HttpResponse(
            "缺少 openpyxl，请先执行 pip install -r requirements.txt", status=500
        )

    queryset = filtered_certs(request.GET)
    total = queryset.count()
    if total == 0:
        return render(
            request,
            "archive/export_empty.html",
            {"back_url": reverse("archive:cert-list")},
            status=400,
        )

    rows = queryset[:EXPORT_LIMIT].iterator(chunk_size=1000)
    split_by_region = clean(request.GET.get("split")) == "region"
    shared = shared_cert_keys(queryset)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "老证书"
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F3A5F")
    headers = [label for label, _, _ in EXPORT_COLUMNS]

    def write_header(target):
        target.append(headers)
        for index, (_, _, width) in enumerate(EXPORT_COLUMNS, start=1):
            cell = target.cell(row=1, column=index)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            target.column_dimensions[get_column_letter(index)].width = width
        target.freeze_panes = "A2"

    def row_values(cert):
        values = []
        for _, field, _ in EXPORT_COLUMNS:
            if field == "cert_generation_label":
                values.append(cert.get_cert_generation_display())
                continue
            if field == "shared_flag":
                values.append(
                    "该证号在源库存在多人共用"
                    if (cert.cert_generation, cert.cert_no) in shared
                    else ""
                )
                continue
            value = getattr(cert, field)
            if field in {"issue_date", "renew_date"}:
                value = value.strftime("%Y-%m-%d") if value else ""
            values.append(value)
        return values

    if split_by_region:
        sheet.title = "说明"
        sheet["A1"] = "按地区分表导出"
        sheet["A2"] = f"导出时间：{timezone.localtime():%Y-%m-%d %H:%M:%S}"
        sheet["A3"] = f"合计：{total} 条（含老库三代证书）"
        for cert in rows:
            title = (cert.region_name or "未标注")[:28]
            if title not in workbook.sheetnames:
                target = workbook.create_sheet(title)
                write_header(target)
            workbook[title].append(row_values(cert))
    else:
        write_header(sheet)
        for cert in rows:
            sheet.append(row_values(cert))

    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)

    filename = f"legacy_certificates_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
