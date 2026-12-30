"""证书地区码回填：证书自身单位 → 老人员表（MAN）→ 13 其它。

口径（2026-12-30 业务指正后重做）：
- 处理范围：`area_code` 为空、或已归入 `13 其它` 的证书（已有其它地区码的不动）；
- 第一段：证书自身挂了 `unit` 外键（或 `dwid` 能解析到 `Unit`/`UnitAlias`）→ 用单位地区码；
- 第二段：拿持有人身份证去演练库老库人员表 `legacy_row(MAN)` 查 `DWID`，再经 `DW`
  取单位地区码。一个人可能有多条历史记录，按 `ADDT` **最新有效**的单位，
  不取第一条；标了 `IS_MAY_DEL` / `IS_LOCK` 的旧行视为无效；
- 第三段：`MAN` 查不到、或对应 `DW` 没有地区码 → 统一归 `13 其它`；
- 只补空值与 13，不覆盖任何已有其它地区码；重复执行幂等。

顺带做一次只读核对（不改数据）：有单位外键的证书里，证书地区与单位地区不一致的条数，
以及与人员表→DW 地区不一致的条数——这些差异是「老证发证地区」与「单位现地区」的口径差，
先暴露出来交业务确认，不在这里批量改写。

    python manage.py backfill_certificate_area
    python manage.py backfill_certificate_area --dry-run
    python manage.py backfill_certificate_area --limit 200
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from apps.enrollment.models import Certificate, Unit, UnitAlias
from apps.legacy.models import LegacyRow

MAN_SOURCE = "MAN"
# 单位缺失 / 无地区码时的兜底口径：13 其它
DEFAULT_AREA_CODE = "13"
DEFAULT_AREA_NAME = "其它"


def _text(value, limit: int = 0) -> str:
    result = str(value or "").strip()
    return result[:limit] if limit else result


class Command(BaseCommand):
    help = "按证书自身单位 → 老人员表(MAN)→DW → 13 其它的顺序回填空白/其它地区码"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少条")

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        units = self._unit_index()
        area_names = self._area_names(units)
        persons = self._person_index()

        pending = (
            Certificate.objects.filter(
                Q(area_code="") | Q(area_code__isnull=True) | Q(area_code=DEFAULT_AREA_CODE)
            )
            .only("pk", "sfzhm", "area_code", "area_name", "unit", "dwid")
            .order_by("pk")
        )
        if opts["limit"]:
            pending = pending[: opts["limit"]]

        stats = {
            "total": 0,
            "was_blank": 0,
            "was_other": 0,
            "from_unit": 0,
            "from_person": 0,
            "rescued": 0,  # 从 13 其它 救回
            "no_person": 0,
            "no_area": 0,
            "stay_other": 0,
        }
        # (地区码, 地区名) → 证书主键，按组合批量 UPDATE
        groups: dict[tuple[str, str], list[str]] = {}
        for cert in pending.iterator(chunk_size=2000):
            stats["total"] += 1
            was_other = (cert.area_code or "") == DEFAULT_AREA_CODE
            if was_other:
                stats["was_other"] += 1
            else:
                stats["was_blank"] += 1

            area_code, area_name = self._area_from_unit(cert, units)
            matched_by = "unit"
            if not area_code:
                area_code, area_name, reason = self._area_from_person(
                    cert.sfzhm, persons, units
                )
                matched_by = "person"
                if not area_code:
                    stats[reason] += 1
            if area_code and not area_name:
                area_name = area_names.get(area_code, "")
            if area_code == DEFAULT_AREA_CODE:
                # 13 就是「其它」，单位里写的别称（如「未标注」）统一成标准名
                area_name = DEFAULT_AREA_NAME
            if area_code and area_code != DEFAULT_AREA_CODE:
                stats["from_unit" if matched_by == "unit" else "from_person"] += 1

            if not area_code or area_code == DEFAULT_AREA_CODE:
                stats["stay_other"] += 1
                if was_other:
                    # 本来就是 13 的不重复写，地区名由最后的归一语句统一
                    continue
                area_code, area_name = DEFAULT_AREA_CODE, DEFAULT_AREA_NAME
            elif was_other:
                stats["rescued"] += 1
            groups.setdefault((area_code, area_name), []).append(cert.pk)

        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            with transaction.atomic():
                for (area_code, area_name), pks in groups.items():
                    Certificate.objects.filter(pk__in=pks).update(
                        area_code=area_code, area_name=area_name
                    )
                # 空值兜底：查不到任何单位/人员的，统一归 13 其它
                Certificate.objects.filter(
                    Q(area_code="") | Q(area_code__isnull=True)
                ).update(area_code=DEFAULT_AREA_CODE, area_name=DEFAULT_AREA_NAME)
                # 13 的地区名统一成「其它」，不保留单位里的别称
                Certificate.objects.filter(area_code=DEFAULT_AREA_CODE).exclude(
                    area_name=DEFAULT_AREA_NAME
                ).update(area_name=DEFAULT_AREA_NAME)

        self.stdout.write(
            f"待处理（空或 {DEFAULT_AREA_CODE}/{DEFAULT_AREA_NAME}）{stats['total']} 条："
            f"原本空 {stats['was_blank']} 条、原本 {DEFAULT_AREA_CODE} 其它 {stats['was_other']} 条"
        )
        self.stdout.write(
            f"按单位回填 {stats['from_unit']} 条；按人员表回填 {stats['from_person']} 条"
            f"（其中从 {DEFAULT_AREA_CODE} 其它救回 {stats['rescued']} 条）"
        )
        self.stdout.write(
            f"人员表查不到 {stats['no_person']} 条、对应单位无地区码 {stats['no_area']} 条；"
            f"仍归 {DEFAULT_AREA_CODE}/{DEFAULT_AREA_NAME} {stats['stay_other']} 条"
        )
        remaining = Certificate.objects.filter(area_code=DEFAULT_AREA_CODE).count()
        blank = Certificate.objects.filter(
            Q(area_code="") | Q(area_code__isnull=True)
        ).count()
        if not opts["dry_run"]:
            self.stdout.write(
                self.style.SUCCESS(
                    f"回填后：{DEFAULT_AREA_CODE}/{DEFAULT_AREA_NAME} {remaining} 条，仍为空 {blank} 条"
                )
            )
        self._audit(units, persons)

    # ------------------------------------------------------------------
    def _unit_index(self) -> dict[str, Unit]:
        units = {unit.dwid: unit for unit in Unit.objects.all()}
        for alias in UnitAlias.objects.select_related("unit"):
            units.setdefault(alias.dwid, alias.unit)
        return units

    def _area_names(self, units: dict[str, Unit]) -> dict[str, str]:
        names = {
            unit.area_code: unit.area_name
            for unit in units.values()
            if (unit.area_code or "").strip() and (unit.area_name or "").strip()
        }
        for code, name in Certificate.objects.exclude(area_name="").values_list(
            "area_code", "area_name"
        ):
            if code and name:
                names.setdefault(code, name)
        return names

    def _person_index(self) -> dict[str, list[tuple[str, str]]]:
        """身份证 → [(ADDT, DWID)]，按 ADDT 倒序；标了删除/锁定的旧行不参与。"""
        persons: dict[str, list[tuple[str, str]]] = {}
        rows = LegacyRow.objects.filter(source_table=MAN_SOURCE).values_list(
            "payload", flat=True
        )
        for payload in rows.iterator(chunk_size=2000):
            if not payload:
                continue
            sfzhm = _text(payload.get("SFZHM"), 18).upper()
            dwid = _text(payload.get("DWID"), 36)
            if not sfzhm or not dwid:
                continue
            if _text(payload.get("IS_MAY_DEL")) == "1" or _text(payload.get("IS_LOCK")) == "1":
                continue
            persons.setdefault(sfzhm, []).append((_text(payload.get("ADDT")), dwid))
        for items in persons.values():
            items.sort(reverse=True)
        return persons

    def _area_from_unit(self, cert: Certificate, units: dict[str, Unit]):
        """证书自身单位：优先 `unit` 外键，其次 `dwid` 解析。"""
        unit = cert.unit or units.get((cert.dwid or "").strip())
        if unit is None:
            return "", ""
        return (unit.area_code or "").strip(), (unit.area_name or "").strip()

    def _area_from_person(
        self, sfzhm: str, persons: dict[str, list[tuple[str, str]]], units: dict[str, Unit]
    ):
        """人员表链路：取**最新**一条能解析到单位的记录，返回 (地区码, 地区名, 未命中原因)。"""
        rows = persons.get((sfzhm or "").strip().upper())
        if not rows:
            return "", "", "no_person"
        for _addt, dwid in rows:
            unit = units.get(dwid)
            if unit is None:
                continue
            area_code = (unit.area_code or "").strip()
            if not area_code:
                return "", "", "no_area"
            return area_code, (unit.area_name or "").strip(), ""
        return "", "", "no_area"

    def _audit(self, units: dict[str, Unit], persons) -> None:
        """只读核对：证书地区与单位地区 / 人员表→DW 地区不一致的条数（不改数据）。"""
        with_unit = Certificate.objects.filter(unit__isnull=False).select_related("unit")
        total_with_unit = with_unit.count()
        mismatch_unit = 0
        mismatch_person = 0
        for cert in with_unit.only("pk", "sfzhm", "area_code", "unit__area_code").iterator(
            chunk_size=2000
        ):
            if (cert.area_code or "") != (cert.unit.area_code or ""):
                mismatch_unit += 1
        for cert in Certificate.objects.exclude(area_code="").exclude(
            area_code=DEFAULT_AREA_CODE
        ).only("pk", "sfzhm", "area_code").iterator(chunk_size=2000):
            rows = persons.get((cert.sfzhm or "").strip().upper())
            if not rows:
                continue
            for _addt, dwid in rows:
                unit = units.get(dwid)
                if unit is None:
                    continue
                if (unit.area_code or "").strip() and unit.area_code.strip() != cert.area_code:
                    mismatch_person += 1
                break
        self.stdout.write(
            f"核对（不改数据）：有单位外键 {total_with_unit} 条，证书地区与单位地区不一致 "
            f"{mismatch_unit} 条；与人员表→DW 地区不一致 {mismatch_person} 条"
            "（证书地区取老证发证地区，属口径差异，交业务确认）"
        )
