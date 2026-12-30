"""证书地区码回填：按证书登记单位补 `area_code` / `area_name`。

口径（2026-12-30 业务给定）：
- 只补**空值**，已有地区码的证书一律不动；
- 证书挂了 `unit` 外键就用它，没有外键按 `dwid` 去 `Unit` / `UnitAlias` 解析；
- 单位不存在、或单位本身没有地区码 → 统一归「13 其它」。

幂等：重复执行只处理仍为空的证书；`--dry-run` 只统计不落库。

    python manage.py backfill_certificate_area
    python manage.py backfill_certificate_area --dry-run
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from apps.enrollment.models import Certificate, Unit, UnitAlias

# 单位缺失 / 无地区码时的兜底口径：13 其它
DEFAULT_AREA_CODE = "13"
DEFAULT_AREA_NAME = "其它"


class Command(BaseCommand):
    help = "按证书登记单位回填空白地区码，单位缺失或无地区码统一归 13/其它"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少条")

    def handle(self, *args, **opts):
        units = {unit.dwid: unit for unit in Unit.objects.all()}
        for alias in UnitAlias.objects.select_related("unit"):
            units.setdefault(alias.dwid, alias.unit)

        pending = (
            Certificate.objects.filter(Q(area_code="") | Q(area_code__isnull=True))
            .only("pk", "dwid", "area_code", "area_name", "unit")
            .order_by("pk")
        )
        if opts["limit"]:
            pending = pending[: opts["limit"]]

        stats = {"total": 0, "from_unit": 0, "fallback": 0, "linked_unit": 0}
        # (地区码, 地区名, 单位ID) → 证书主键，按组合批量 UPDATE，避免逐条写库
        groups: dict[tuple[str, str, str | None], list[str]] = {}
        for cert in pending.iterator(chunk_size=2000):
            stats["total"] += 1
            unit = cert.unit or units.get((cert.dwid or "").strip())
            unit_id = cert.unit_id
            if unit is not None:
                if not unit_id:
                    unit_id = unit.id
                    stats["linked_unit"] += 1
                area_code = (unit.area_code or "").strip()
                area_name = (unit.area_name or "").strip()
            else:
                area_code, area_name = "", ""
            if area_code:
                stats["from_unit"] += 1
            else:
                area_code, area_name = DEFAULT_AREA_CODE, DEFAULT_AREA_NAME
                stats["fallback"] += 1
            groups.setdefault((area_code, area_name, unit_id), []).append(cert.pk)

        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            with transaction.atomic():
                for (area_code, area_name, unit_id), pks in groups.items():
                    Certificate.objects.filter(pk__in=pks).update(
                        area_code=area_code, area_name=area_name, unit_id=unit_id
                    )

        self.stdout.write(
            f"空白地区码证书 {stats['total']} 条：按单位回填 {stats['from_unit']} 条、"
            f"归入 {DEFAULT_AREA_CODE}/{DEFAULT_AREA_NAME} {stats['fallback']} 条；"
            f"顺带补单位外键 {stats['linked_unit']} 条"
        )
        remaining = Certificate.objects.filter(
            Q(area_code="") | Q(area_code__isnull=True)
        ).count()
        if not opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(f"回填后仍为空 {remaining} 条"))
