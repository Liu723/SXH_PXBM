"""宜搭 8D65 从业机构字段 → 证书从业机构维度（权威来源，覆盖 MAN 反推值）。

口径（2026-12-30 业务定稿：从业机构地区才是人真实工作地区）：

- 数据来源：宜搭 `FORM-8D65B1A0…` 的「从业机构名称」`multiSelectField_logkj5y1`
  （空则用备用 `textareaField_m03ajeu9`）、「从业机构地区」`textField_lsafpv4k`，
  身份关联字段取「身份证号码」`textField_logkj5y4`，同一人多行时按「首次发证日期」
  `dateField_lolgjaqo` 取最新一行（历史行只代表当时的从业机构）。
- 只覆盖证书的**从业机构**三个字段；主体机构（`dwid/dwm/area_code/area_name`）不动。
- 宜搭两个字段都为空 → 保留 `backfill_certificate_area` 由老人员表 `MAN` 反推的值；
  从业字段本身也为空时用主体值兜底，并单独计数。
- 地区写法归一：`杭州市` / `01 杭州` / `杭州` 一律折算成现有地区码（`01 杭州`…`12 义乌`），
  认不出的（含 `--` 占位）记 `13 其它` 并打印原值，保证库里只有一套写法。
- 只写演练库；幂等（第二次改写 0 张）；支持 `--dry-run`。

报告：分片拉取与去重条数、覆盖证书数、与主体地区不一致数、仍靠 MAN 反推数、
宜搭字段为空而用主体兜底数、地区原值归一明细。

    python manage.py import_yida_practice_units --dry-run
    python manage.py import_yida_practice_units
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.enrollment.models import Certificate, Unit

D8D65 = {
    "xm": "textField_loghhv50",
    "sfzhm": "textField_logkj5y4",
    "issue_date": "dateField_lolgjaqo",
    "unit": "multiSelectField_logkj5y1",
    "unit_alt": "textareaField_m03ajeu9",
    "area": "textField_lsafpv4k",
}
DEFAULT_AREA_CODE = "13"
DEFAULT_AREA_NAME = "其它"
# 宜搭空值/占位写法，按「字段为空」处理，不当作地区名
AREA_PLACEHOLDERS = {"", "--", "-", "—", "无", "空", "未知"}
# 「01 杭州」「01-杭州」「01杭州」都折算成「杭州」
AREA_CODE_PREFIX = re.compile(r"^\s*\d{2}\s*[-－—、,，\s]?\s*")


def _text(value) -> str:
    """宜搭字段可能是字符串、选项对象或列表，统一取文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "label", "value", "name"):
            if value.get(key):
                return _text(value[key])
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(filter(None, (_text(v) for v in value)))
    return str(value).strip()


def _rows(path: Path):
    """支持分片目录（`shards/*/00001.json`）或单文件 NDJSON。"""
    if path.is_dir():
        for file in sorted(path.glob("*/*.json")):
            payload = json.loads(file.read_text(encoding="utf-8"))
            for row in payload.get("rows") or []:
                yield row
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def _issued_rank(value: str) -> str:
    """发证日期归一成可比较的 `YYYY-MM-DD`，解析不了排最前。"""
    text = (value or "").strip()[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


class Command(BaseCommand):
    help = "把宜搭 8D65 的从业机构名称/地区写入证书从业维度，覆盖 MAN 反推值（只写演练库）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dump",
            default="_legacy_tmp/yida/pages/8D65_UNIT/shards",
            help="8D65 本地分片目录（按从业机构地区分片拉取）",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--samples", type=int, default=6, help="无法归一的地区原值打印条数")

    def handle(self, *args, **options):
        if settings.DATABASES["default"]["NAME"] == "sxh_pxbm":
            raise CommandError("禁止对生产库 sxh_pxbm 写入，只能对演练库执行")

        path = Path(settings.BASE_DIR) / options["dump"]
        if not path.exists():
            raise CommandError(f"缺少本地分片 {path}，先跑 _legacy_tmp/yida/pull_8d65_unit.py")

        self.limit = options["samples"]
        index = self._area_index()
        self._area_raw: Counter = Counter()
        persons, stats = self._person_index(path)

        targets = self._plan(persons, index, stats)
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            with transaction.atomic():
                for chunk in self._chunks(targets, 500):
                    Certificate.objects.bulk_update(
                        chunk,
                        [
                            "practice_unit_name",
                            "practice_area_code",
                            "practice_area_name",
                        ],
                        batch_size=500,
                    )

        self._report(stats, options["dry_run"])

    # ------------------------------------------------------------------
    def _area_index(self) -> dict[str, tuple[str, str]]:
        """规范地区名 → (地区码, 地区名)，取自库内既有写法（证书/单位）。"""
        index: dict[str, tuple[str, str]] = {}
        for model in (Certificate, Unit):
            rows = model.objects.exclude(area_code="").exclude(area_name="").values_list(
                "area_code", "area_name"
            )
            for code, name in rows:
                index.setdefault(_text(name), (_text(code), _text(name)))
        return index

    def _normalize_area(self, raw: str, index: dict[str, tuple[str, str]]):
        """宜搭地区写法 → (地区码, 地区名)；认不出返回 None 并记原值。"""
        value = _text(raw)
        if value in AREA_PLACEHOLDERS:
            return None
        stripped = AREA_CODE_PREFIX.sub("", value).strip()
        for candidate in (value, stripped, stripped.rstrip("市"), stripped.rstrip("市") + "市"):
            if candidate and candidate in index:
                return index[candidate]
        # 「杭州市余杭区」这类带下级行政区的，按前缀最长匹配
        for name, target in index.items():
            if name and stripped.startswith(name.rstrip("市")):
                return target
        return None

    def _person_index(self, path: Path):
        """身份证 → 从业机构 (名称, 地区原值, 发证日期)，同人多行取最新发证日期。"""
        stats = Counter()
        chosen: dict[str, tuple[str, str, str, str]] = {}
        for row in _rows(path):
            stats["dump_rows"] += 1
            sfzhm = _text(row.get(D8D65["sfzhm"])).upper()
            if len(sfzhm) != 18:
                stats["bad_id"] += 1
                continue
            unit = _text(row.get(D8D65["unit"])) or _text(row.get(D8D65["unit_alt"]))
            area = _text(row.get(D8D65["area"]))
            issued = _issued_rank(_text(row.get(D8D65["issue_date"])))
            stats["valid_rows"] += 1
            current = chosen.get(sfzhm)
            if current is None or (issued, unit, area) > (current[2], current[0], current[1]):
                chosen[sfzhm] = (unit, area, issued, sfzhm)
        stats["unique_persons"] = len(chosen)
        return chosen, stats

    def _plan(self, persons: dict, index, stats: Counter) -> list[Certificate]:
        """逐张证书算目标从业字段；返回需要写库的证书（已赋新值）。"""
        queryset = Certificate.objects.only(
            "pk",
            "sfzhm",
            "dwm",
            "area_code",
            "area_name",
            "practice_unit_name",
            "practice_area_code",
            "practice_area_name",
        ).order_by("pk")

        targets: list[Certificate] = []
        for cert in queryset.iterator(chunk_size=2000):
            stats["cert_total"] += 1
            hit = persons.get((cert.sfzhm or "").strip().upper())
            if hit is None:
                # 8D65 里没有这个人：保留 MAN 反推值
                stats["keep_manual"] += 1
                if cert.practice_area_code:
                    self._count_mismatch(cert, cert.practice_area_code, stats)
                continue
            stats["covered"] += 1
            unit_raw, area_raw, _issued, _sfzhm = hit

            unit_name = unit_raw or cert.practice_unit_name or cert.dwm
            normalized = self._normalize_area(area_raw, index)
            if normalized is None:
                if _text(area_raw) not in AREA_PLACEHOLDERS:
                    # 宜搭有值但写法认不出：仍以宜搭为准，归 13 其它并记原值
                    stats["area_unknown"] += 1
                    self._area_raw[_text(area_raw)] += 1
                    area_code, area_name = DEFAULT_AREA_CODE, DEFAULT_AREA_NAME
                elif cert.practice_area_code:
                    # 宜搭地区为空：保留 MAN 反推值
                    area_code, area_name = cert.practice_area_code, cert.practice_area_name
                else:
                    # 宜搭空 + 无反推值：主体兜底
                    area_code, area_name = self._subject_fallback(cert)
                    stats["subject_fallback"] += 1
            else:
                area_code, area_name = normalized

            if not unit_raw and not area_raw:
                stats["both_empty"] += 1

            new_name = (unit_name or "")[:300]
            new_code = (area_code or "")[:2]
            new_area_name = (area_name or "")[:36]
            if (
                new_name == (cert.practice_unit_name or "")
                and new_code == (cert.practice_area_code or "")
                and new_area_name == (cert.practice_area_name or "")
            ):
                stats["unchanged"] += 1
            else:
                stats["updated"] += 1
                cert.practice_unit_name = new_name
                cert.practice_area_code = new_code
                cert.practice_area_name = new_area_name
                targets.append(cert)
            self._count_mismatch(cert, new_code, stats)
        return targets

    @staticmethod
    def _subject_fallback(cert: Certificate):
        if cert.area_code:
            return cert.area_code, cert.area_name
        return DEFAULT_AREA_CODE, DEFAULT_AREA_NAME

    @staticmethod
    def _count_mismatch(cert: Certificate, practice_code: str, stats: Counter) -> None:
        subject = (cert.area_code or "").strip()
        practice = (practice_code or "").strip()
        if subject and practice and subject != practice:
            stats["mismatch_subject"] += 1

    @staticmethod
    def _chunks(items: list, size: int):
        for index in range(0, len(items), size):
            yield items[index : index + size]

    # ------------------------------------------------------------------
    def _report(self, stats: Counter, dry_run: bool) -> None:
        suffix = "（预演，未落库）" if dry_run else ""
        self.stdout.write(
            f"8D65 分片拉取 {stats['dump_rows']} 行 → 有效 {stats['valid_rows']}、"
            f"身份证不合法 {stats['bad_id']}；按身份证去重 {stats['unique_persons']} 人"
        )
        self.stdout.write(
            f"证书 {stats['cert_total']} 张{suffix}：宜搭覆盖 {stats['covered']} 张，"
            f"改写 {stats['updated']} 张（未变 {stats['unchanged']}）；"
            f"与主体地区不一致 {stats['mismatch_subject']} 张；"
            f"仍靠 MAN 反推 {stats['keep_manual']} 张（8D65 无此人）"
        )
        self.stdout.write(
            f"宜搭从业字段两空 {stats['both_empty']} 张；地区为空且无反推值、用主体兜底 "
            f"{stats['subject_fallback']} 张；地区写法认不出 {stats['area_unknown']} 张"
        )
        if self._area_raw:
            limit = self.limit or None
            for value, count in self._area_raw.most_common(limit):
                self.stdout.write(f"    · 无法归一的地区原值 {value!r}：{count} 张")
