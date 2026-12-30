"""证书/报名人员两套机构维度的回填（主体机构 + 从业机构）。

口径（2026-12-30 业务定稿）：
- 老系统人员与单位单一绑定；宜搭把单位拆成四个字段——主体机构名称/地区、
  从业机构名称/地区，**从业机构地区才是人真实工作地区**，地市协会按它看人。
- 本命令只处理两套字段的落库，不改它们的语义边界：
  - 主体机构 = 证书/报名单挂靠的机构，`dwid`/`dwm`/`area_code`/`area_name`；
  - 从业机构 = 持证人真实工作单位，`practice_unit_name`/`practice_area_code`/
    `practice_area_name`。
- 从业机构：拿持有人身份证去演练库老库人员表 `legacy_row(MAN)` 查 `DWID`，再经
  `DW`（`Unit`/`UnitAlias`）取单位名与地区码，**覆盖**从业侧；一个人可能有多条历史
  记录，按 `ADDT` 取最新有效单位（跳过 `IS_MAY_DEL`/`IS_LOCK`），不取第一条。
- 主体机构：按证书/报名自身的 `dwid` 解析单位地区归位（老库单一单位口径）；
  解析不到的只在为空时兜底，主体地区空则取从业地区、再空归 `13 其它`。
- 无法确定从业机构（MAN 查不到 / 单位解析不到 / 单位没有地区码）→ 从业侧保留原值，
  原值为空则用主体值兜底，并单独计数。
- `13` 的地区名统一成「其它」；重复执行幂等（第二次改写 0 条）。

报告四组数（证书 / 报名人员各一套）：从业地区改写条数、主体地区纠正/补齐条数、
两套地区不一致条数（主体≠从业，分公司跨地区场景）、无法确定条数。

    python manage.py backfill_certificate_area
    python manage.py backfill_certificate_area --dry-run
    python manage.py backfill_certificate_area --limit 200
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count

from apps.enrollment.models import Certificate, PxbmRegistration, Unit, UnitAlias
from apps.legacy.models import LegacyRow

MAN_SOURCE = "MAN"
# 单位缺失 / 无地区码时的兜底口径：13 其它
DEFAULT_AREA_CODE = "13"
DEFAULT_AREA_NAME = "其它"


def _text(value, limit: int = 0) -> str:
    result = str(value or "").strip()
    return result[:limit] if limit else result


def _norm_area(area_code: str, area_name: str) -> tuple[str, str]:
    """地区归一到 (码, 名)：13 一律叫「其它」，空地区名回填空。"""
    code = _text(area_code, 2)
    name = _text(area_name, 36)
    if code == DEFAULT_AREA_CODE:
        return code, DEFAULT_AREA_NAME
    return code, name


class Command(BaseCommand):
    help = (
        "按老人员表(MAN)→DW 回填从业机构地区，按证书自身单位纠正主体机构地区；"
        "幂等、支持 --dry-run"
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="每类最多处理多少条")

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        units = self._unit_index()
        area_names = self._area_names(units)
        persons = self._person_index()
        limit = opts["limit"]

        cert_stats, cert_rows = self._collect_certificates(units, area_names, persons, limit)
        reg_stats, reg_rows = self._collect_registrations(units, area_names, persons, limit)

        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            with transaction.atomic():
                self._flush(Certificate, cert_rows, CERT_FIELDS)
                self._flush(PxbmRegistration, reg_rows, REG_FIELDS)

        self._report("证书", cert_stats, Certificate, opts["dry_run"])
        self._report("报名人员", reg_stats, PxbmRegistration, opts["dry_run"])

    # ------------------------------------------------------------------
    # 收集：算目标值 + 统计，不落库
    # ------------------------------------------------------------------
    def _collect_certificates(self, units, area_names, persons, limit):
        queryset = Certificate.objects.only(
            "pk",
            "sfzhm",
            "dwid",
            "dwm",
            "area_code",
            "area_name",
            "practice_unit_name",
            "practice_area_code",
            "practice_area_name",
        ).order_by("pk")
        if limit:
            queryset = queryset[:limit]

        stats = self._new_stats()
        rows: list[dict] = []
        for cert in queryset.iterator(chunk_size=2000):
            stats["total"] += 1
            target = self._target_fields(
                stats,
                subject_dwid=cert.dwid,
                subject_dwm=cert.dwm,
                subject_area_code=cert.area_code,
                subject_area_name=cert.area_name,
                practice_unit_name=cert.practice_unit_name,
                practice_area_code=cert.practice_area_code,
                practice_area_name=cert.practice_area_name,
                sfzhm=cert.sfzhm,
                units=units,
                area_names=area_names,
                persons=persons,
            )
            if target:
                rows.append({"pk": cert.pk, **target})
        return stats, rows

    def _collect_registrations(self, units, area_names, persons, limit):
        queryset = PxbmRegistration.objects.only(
            "pk",
            "sfzhm",
            "dwid",
            "dwm",
            "area_code",
            "area_name",
            "practice_unit_name",
            "practice_area_code",
            "practice_area_name",
        ).order_by("pk")
        if limit:
            queryset = queryset[:limit]

        stats = self._new_stats()
        rows: list[dict] = []
        for pxbm in queryset.iterator(chunk_size=2000):
            stats["total"] += 1
            target = self._target_fields(
                stats,
                subject_dwid=pxbm.dwid or "",
                subject_dwm=pxbm.dwm or "",
                subject_area_code=pxbm.area_code or "",
                subject_area_name=pxbm.area_name or "",
                practice_unit_name=pxbm.practice_unit_name or "",
                practice_area_code=pxbm.practice_area_code or "",
                practice_area_name=pxbm.practice_area_name or "",
                sfzhm=pxbm.sfzhm,
                units=units,
                area_names=area_names,
                persons=persons,
            )
            if target:
                rows.append({"pk": pxbm.pk, **target})
        return stats, rows

    @staticmethod
    def _new_stats() -> dict:
        return {
            "total": 0,
            "practice_known": 0,  # 从业机构能由 MAN 确定
            "practice_filled": 0,  # 从业地区原为空、本次首次填充
            "practice_rewritten": 0,  # 从业地区原有值被改写
            "subject_fixed": 0,  # 主体地区按自身单位归位
            "subject_filled": 0,  # 主体地区原为空、按从业/13 兜底
            "mismatch": 0,  # 改后两套地区都非空且不同（分公司场景）
            "unknown": 0,  # 无法确定从业机构
            "unknown_fallback": 0,  # 无法确定、用主体值兜底从业侧
            # 目标地区分布（dry-run 也能给出改后口径，不依赖落库）
            "subject_dist": {},
            "practice_dist": {},
        }

    def _target_fields(
        self,
        stats: dict,
        *,
        subject_dwid: str,
        subject_dwm: str,
        subject_area_code: str,
        subject_area_name: str,
        practice_unit_name: str,
        practice_area_code: str,
        practice_area_name: str,
        sfzhm: str,
        units: dict,
        area_names: dict,
        persons: dict,
    ) -> dict:
        """算一条记录的目标字段；与现值完全一致返回空 dict（不写库）。"""
        subject_code, subject_name = _norm_area(subject_area_code, subject_area_name)
        practice_code, practice_name = _norm_area(practice_area_code, practice_area_name)

        # 主体机构先归位：按自身单位（老库单一单位口径），有效单位才纠正；
        # 解析不到单位的只在为空时兜底，主体地区空则取从业地区、再空归 13 其它。
        unit = units.get(_text(subject_dwid, 36))
        subject_unit_code = _text(unit.area_code, 2) if unit is not None else ""
        if subject_unit_code:
            new_subject_code, new_subject_name = _norm_area(
                subject_unit_code, unit.area_name
            )
            if (new_subject_code, new_subject_name) != (subject_code, subject_name):
                stats["subject_fixed"] += 1
        elif not subject_code:
            new_subject_code, new_subject_name = practice_code, practice_name
            if new_subject_code:
                stats["subject_filled"] += 1
        else:
            new_subject_code, new_subject_name = subject_code, subject_name

        known = self._current_unit(sfzhm, persons, units, area_names)
        if known is None:
            stats["unknown"] += 1
            new_unit_name, new_code, new_name = practice_unit_name, practice_code, practice_name
            if not new_code:
                # 从业不确定且为空：用主体值兜底（历史单一单位口径）
                new_unit_name = practice_unit_name or subject_dwm
                new_code, new_name = new_subject_code, new_subject_name
                stats["unknown_fallback"] += 1
        else:
            stats["practice_known"] += 1
            new_unit_name, new_code, new_name = known
            if new_code != practice_code:
                if practice_code:
                    stats["practice_rewritten"] += 1
                else:
                    stats["practice_filled"] += 1

        if not new_code:
            new_code, new_name = DEFAULT_AREA_CODE, DEFAULT_AREA_NAME
        if not new_subject_code:
            # 主体为空且没有从业可兜（极端情况）：跟随从业落 13
            new_subject_code, new_subject_name = new_code, new_name
            stats["subject_filled"] += 1

        if new_subject_code and new_code and new_subject_code != new_code:
            stats["mismatch"] += 1
        stats["subject_dist"][(new_subject_code, new_subject_name)] = (
            stats["subject_dist"].get((new_subject_code, new_subject_name), 0) + 1
        )
        stats["practice_dist"][(new_code, new_name)] = (
            stats["practice_dist"].get((new_code, new_name), 0) + 1
        )

        target = {
            "practice_unit_name": (new_unit_name or "")[:300],
            "practice_area_code": new_code,
            "practice_area_name": new_name[:36],
            "area_code": new_subject_code,
            "area_name": new_subject_name[:36],
        }
        current = {
            "practice_unit_name": practice_unit_name or "",
            "practice_area_code": practice_code,
            "practice_area_name": practice_name,
            "area_code": subject_code,
            "area_name": subject_name,
        }
        return {} if target == current else target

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

    def _current_unit(
        self,
        sfzhm: str,
        persons: dict[str, list[tuple[str, str]]],
        units: dict[str, Unit],
        area_names: dict[str, str],
    ):
        """当前从业机构：(单位名, 地区码, 地区名)；无法确定返回 None。"""
        rows = persons.get((sfzhm or "").strip().upper())
        if not rows:
            return None
        for _addt, dwid in rows:
            unit = units.get(dwid)
            if unit is None:
                continue
            area_code = _text(unit.area_code, 2)
            if not area_code:
                continue
            code, name = _norm_area(area_code, unit.area_name)
            return (
                (unit.name or "")[:300],
                code,
                name or area_names.get(code, ""),
            )
        return None

    # ------------------------------------------------------------------
    def _flush(self, model, rows: list[dict], fields: tuple[str, ...]) -> None:
        if not rows:
            return
        objects = [model(pk=row["pk"], **{key: row[key] for key in fields}) for row in rows]
        model.objects.bulk_update(objects, list(fields), batch_size=500)

    def _report(self, label: str, stats: dict, model, dry_run: bool) -> None:
        suffix = "（预演，未落库）" if dry_run else ""
        self.stdout.write(
            f"{label} {stats['total']} 条：从业机构地区改写 "
            f"{stats['practice_rewritten']} 条、首次填充 {stats['practice_filled']} 条"
            f"（能由人员表确定从业机构 {stats['practice_known']} 条）；"
            f"主体机构地区纠正 {stats['subject_fixed']} 条、补齐 {stats['subject_filled']} 条；"
            f"两套地区不一致 {stats['mismatch']} 条（分公司/跨地区场景）；"
            f"无法确定从业机构 {stats['unknown']} 条"
            + (
                f"（其中用主体值兜底 {stats['unknown_fallback']} 条）"
                if stats["unknown_fallback"]
                else ""
            )
        )
        self.stdout.write(
            f"    {label}主体地区分布{suffix}："
            f"{self._format(self._rows(stats, 'subject_dist', model, 'area_code', 'area_name', dry_run))}"
        )
        self.stdout.write(
            f"    {label}从业地区分布{suffix}："
            f"{self._format(self._rows(stats, 'practice_dist', model, 'practice_area_code', 'practice_area_name', dry_run))}"
        )

    @staticmethod
    def _rows(stats: dict, key: str, model, code_field: str, name_field: str, dry_run: bool):
        """dry-run 用本次目标分布（内存），实跑用库内真实分布。"""
        if not dry_run:
            return [
                (row[code_field] or "", row[name_field] or "", row["n"])
                for row in model.objects.values(code_field, name_field)
                .annotate(n=Count("pk"))
                .order_by("-n", code_field)
            ]
        return [
            (code, name, count)
            for (code, name), count in sorted(
                stats[key].items(), key=lambda item: (-item[1], item[0][0])
            )
        ]

    @staticmethod
    def _format(rows) -> str:
        return "、".join(
            f"{code or '（空）'} {name or '（空）'} {count}" for code, name, count in rows
        ) or "（无）"


CERT_FIELDS = (
    "area_code",
    "area_name",
    "practice_unit_name",
    "practice_area_code",
    "practice_area_name",
)
REG_FIELDS = CERT_FIELDS
