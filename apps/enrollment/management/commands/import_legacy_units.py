"""单位主数据导入：从演练库 `legacy_row` 的 `DW` 表装载，不连 Oracle。

口径：
- 一条 `DW` 行 = 一个单位，`ID` 作 `dwid`（老库标识，唯一）；
- 单位名 + 地区码唯一；老库同名同地区有两行时，保留 `ADDT` 较早的一行，
  另一个 `dwid` 记为 `UnitAlias`，报名与证书仍能解析到同一条主数据；
- 导入完成后把 `UnitAccount` / `PXBM` 报名 / 证书的 `unit` 外键补齐（只补空值）。

幂等：重复执行只更新字段与新增缺失的别名，不会重复建单位。

    python manage.py import_legacy_units
    python manage.py import_legacy_units --dry-run
    python manage.py import_legacy_units --skip-backfill
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import Certificate, PxbmRegistration, Unit, UnitAccount, UnitAlias
from apps.legacy.models import LegacyRow

SOURCE_TABLE = "DW"


def _text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


class Command(BaseCommand):
    help = "从 legacy_row(DW) 导入单位主数据，并回填报名/证书/机构账号的单位外键"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少行")
        parser.add_argument("--skip-backfill", action="store_true", help="只导单位，不回填外键")

    def handle(self, *args, **opts):
        payloads = list(
            LegacyRow.objects.filter(source_table=SOURCE_TABLE).values_list("payload", flat=True)
        )
        # 同一单位名 + 地区码出现多行时，ADDT 早的作为主记录，保证多次导入结果一致
        rows = sorted(
            (payload for payload in payloads if payload),
            key=lambda payload: (
                str(payload.get("ADDT") or ""),
                str(payload.get("ID") or ""),
            ),
        )
        if opts["limit"]:
            rows = rows[: opts["limit"]]

        stats = {
            "read": len(rows),
            "created": 0,
            "updated": 0,
            "alias": 0,
            "skipped": 0,
        }
        with transaction.atomic():
            for payload in rows:
                self._import_one(payload, stats, dry_run=opts["dry_run"])

        self.stdout.write(
            f"[{SOURCE_TABLE}] 读取 {stats['read']} 行：新建 {stats['created']}、"
            f"更新 {stats['updated']}、别名 {stats['alias']}、跳过 {stats['skipped']}"
        )
        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
            return

        if not opts["skip_backfill"]:
            self._backfill()
        self.stdout.write(
            self.style.SUCCESS(
                f"单位主数据合计 {Unit.objects.count()} 条，别名 {UnitAlias.objects.count()} 条"
            )
        )

    # ------------------------------------------------------------------
    def _import_one(self, payload: dict, stats: dict, *, dry_run: bool) -> None:
        dwid = _text(payload.get("ID"), 36)
        name = _text(payload.get("NAME"), 300)
        if not dwid or not name:
            stats["skipped"] += 1
            return
        area_code = _text(payload.get("AREA_CODE"), 2)
        area_name = _text(payload.get("AREA_NAME"), 36)
        values = {
            "name": name,
            "area_code": area_code,
            "area_name": area_name,
            "tax_no": _text(payload.get("TAX_BH"), 32),
            "address": _text(payload.get("ADDRESS"), 300),
        }

        unit = Unit.objects.filter(dwid=dwid).first()
        if unit is not None:
            stats["updated"] += 1
            if not dry_run:
                changed = [key for key, value in values.items() if getattr(unit, key) != value]
                if changed:
                    for key in changed:
                        setattr(unit, key, values[key])
                    unit.source = Unit.SOURCE_LEGACY
                    unit.save(update_fields=changed + ["source", "updated_at"])
            return

        # 同名同地区已有一条主数据 → 当前 dwid 记别名，不再新建
        canonical = Unit.objects.filter(name=name, area_code=area_code).first()
        if canonical is not None:
            stats["alias"] += 1
            if not dry_run:
                UnitAlias.objects.get_or_create(
                    dwid=dwid,
                    defaults={"unit": canonical, "note": "老库同名同地区重复行"},
                )
            return

        stats["created"] += 1
        if dry_run:
            return
        created = Unit.objects.create(dwid=dwid, source=Unit.SOURCE_LEGACY, **values)
        UnitAlias.objects.filter(dwid=dwid).exclude(unit=created).update(unit=created)

    # ------------------------------------------------------------------
    def _backfill(self) -> None:
        """把 `unit` 外键补齐（只补空值，人工绑定过的不覆盖）。"""
        units = {unit.dwid: unit for unit in Unit.objects.all()}
        for alias in UnitAlias.objects.select_related("unit"):
            units.setdefault(alias.dwid, alias.unit)

        accounts = 0
        for account in UnitAccount.objects.filter(unit__isnull=True):
            unit = units.get(account.dwid)
            if unit is None:
                continue
            account.unit = unit
            account.save(update_fields=["unit", "dwid", "dwm", "area_code", "area_name"])
            accounts += 1

        registrations = self._link(PxbmRegistration, units)
        certificates = self._link(Certificate, units)
        self.stdout.write(
            f"回填外键：机构账号 {accounts}、报名 {registrations}、证书 {certificates}"
        )

    def _link(self, model, units: dict[str, Unit]) -> int:
        pending: dict[str, list[str]] = {}
        for pk, dwid in model.objects.filter(unit__isnull=True).values_list("pk", "dwid"):
            unit = units.get((dwid or "").strip())
            if unit is not None:
                pending.setdefault(unit.id, []).append(pk)
        total = 0
        for unit_id, pks in pending.items():
            total += model.objects.filter(pk__in=pks).update(unit_id=unit_id)
        return total
