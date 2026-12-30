"""宜搭「证书变更记录」只读迁入（迁移演练第三步）。

数据来源：`_legacy_tmp/yida/pull_changes.py` 按「变更类型 × 日期区间」二级分片
拉下来的 NDJSON（本地不入库，不写宜搭）。本命令只写演练库。

落库口径：
- 一行宜搭记录 → 一行 `enroll_certificate_change`，`source=yida`；
- 按身份证挂到已有证书上，**没有证书的行跳过并计数**（不在本步补建证书）；
- 业务键 = 身份证 + 变更类型 + 变更日期 + 原/新单位 + 原/新场所 + 变更科目
  + 继续教育专业/学分 + 变更内容，重复键幂等跳过（重跑不新增）；
- 身份证非 18 位的行跳过并计数（与第二步口径一致）。
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.enrollment.models import Certificate, CertificateChange, new_id

FORM = {
    "xm": "textField_lu3njcur",
    "sfzhm": "selectField_lu0t3ilr",
    "change_type": "selectField_loli9d0f",
    "change_date": "dateField_loli9d0i",
    "cert_no": "textField_lolgjaqs",
    "subjects": "multiSelectField_loli9d0h",
    "edu_major": "selectField_ltnumuyo",
    "credit": "textField_mir5dj99",
    "old_place": "textField_ltnumuy8",
    "new_place": "textField_ltnumuyd",
    "old_unit": "textField_ltnumuyj",
    "new_unit": "textField_ltnumuyl",
    "content": "textareaField_ltnqcekx",
}
TYPE_BY_TEXT = {label: code for code, label in CertificateChange.TYPE_CHOICES}
# 表单里「单位整体变更」有 1 行写成简写「单位整体」，归入同一 code，不另造类型
TYPE_ALIASES = {"单位整体": CertificateChange.TYPE_UNIT_OVERALL}
CST = dt_timezone(timedelta(hours=8))
EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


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


def _date(value) -> date | None:
    """宜搭日期字段是毫秒时间戳；按东八区取日期（`..._id` 的纯日期串也兼容）。"""
    if isinstance(value, (int, float)):
        try:
            return (EPOCH + timedelta(milliseconds=float(value))).astimezone(CST).date()
        except (OverflowError, ValueError):
            return None
    text = _text(value)[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date() if text else None
    except ValueError:
        return None


def _content(row) -> str:
    """`textareaField_ltnqcekx` 存 `{date,type,content}` JSON，取其中的中文摘要。"""
    raw = _text(row.get(FORM["content"]))
    if not raw:
        return ""
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw[:300]
    if isinstance(payload, dict):
        return _text(payload.get("content"))[:300]
    return raw[:300]


def _rows(path: Path):
    """支持分片目录（`shards/*/*/00001.json`）或单文件 NDJSON。"""
    if path.is_dir():
        for file in sorted(path.glob("*/*/*.json")):
            payload = json.loads(file.read_text(encoding="utf-8"))
            for row in payload.get("rows") or []:
                yield row
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


class Command(BaseCommand):
    help = "宜搭「证书变更记录」只读迁入（只写演练库，按业务键幂等）"

    def add_arguments(self, parser):
        parser.add_argument("--path", default="_legacy_tmp/yida/pages/CHG/all.ndjson")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--samples", type=int, default=4)
        parser.add_argument("--batch-size", type=int, default=2000)

    def handle(self, *args, **options):
        if settings.DATABASES["default"]["NAME"] == "sxh_pxbm":
            raise CommandError("禁止对生产库 sxh_pxbm 写入，只能对演练库执行")

        path = Path(settings.BASE_DIR) / options["path"]
        if not path.exists():
            raise CommandError(f"缺少本地转储 {path}，先跑 _legacy_tmp/yida/pull_changes.py")

        self.limit = options["samples"]
        self.batch_size = options["batch_size"]
        self.stats: Counter = Counter()
        self.skips: dict[str, list[str]] = defaultdict(list)
        self.skip_counts: Counter = Counter()
        self.by_type: Counter = Counter()

        certs = dict(Certificate.objects.values_list("sfzhm", "id"))
        existing = {
            (row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9])
            for row in CertificateChange.objects.values_list(
                "certificate__sfzhm", "change_type", "change_date", "old_unit", "new_unit",
                "old_place", "new_place", "subjects", "edu_major", "credit",
            )
        }
        self.stats["库内已有变更记录"] = len(existing)

        seen: set[tuple] = set()
        plan: list[tuple[str, dict]] = []
        for row in _rows(path):
            self.stats["读入行"] += 1
            sfzhm = _text(row.get(FORM["sfzhm"])).upper()
            type_text = _text(row.get(FORM["change_type"]))
            change_date = _date(row.get(FORM["change_date"]))
            if len(sfzhm) != 18:
                self._skip("身份证非 18 位", f"{_text(row.get(FORM['xm']))} {sfzhm!r}")
                continue
            change_type = TYPE_BY_TEXT.get(type_text) or TYPE_ALIASES.get(type_text)
            if not change_type:
                self._skip("变更类型不在 18 种内", f"{sfzhm} {type_text!r}")
                continue
            if change_date is None:
                self._skip("无变更日期", f"{sfzhm} {type_text}")
                continue
            item = {
                "sfzhm": sfzhm,
                "xm": _text(row.get(FORM["xm"]))[:32],
                "change_type": change_type,
                "change_date": change_date,
                "cert_no": _text(row.get(FORM["cert_no"]))[:32],
                "subjects": _text(row.get(FORM["subjects"]))[:300],
                "edu_major": _text(row.get(FORM["edu_major"]))[:60],
                "credit": _text(row.get(FORM["credit"]))[:20],
                "old_place": _text(row.get(FORM["old_place"]))[:300],
                "new_place": _text(row.get(FORM["new_place"]))[:300],
                "old_unit": _text(row.get(FORM["old_unit"]))[:300],
                "new_unit": _text(row.get(FORM["new_unit"]))[:300],
                "content": _content(row),
            }
            key = (
                sfzhm, change_type, change_date, item["old_unit"], item["new_unit"],
                item["old_place"], item["new_place"], item["subjects"],
                item["edu_major"], item["credit"],
            )
            if key in seen:
                self._skip("重复键（分片重叠）", f"{sfzhm} {type_text} {change_date}")
                continue
            seen.add(key)
            if key in existing:
                self._skip("库内已有同键记录", f"{sfzhm} {type_text} {change_date}")
                continue
            if sfzhm not in certs:
                self._skip("该身份证无证书", f"{sfzhm} {item['xm']} {type_text}")
                continue
            self.stats["待落库"] += 1
            self.by_type[type_text] += 1
            plan.append((sfzhm, item))

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("[dry-run] 只统计，不写库"))
            self._report(0)
            return

        created = 0
        for index in range(0, len(plan), self.batch_size):
            chunk = plan[index : index + self.batch_size]
            CertificateChange.objects.bulk_create(
                [
                    CertificateChange(
                        id=new_id(),
                        certificate_id=certs[sfzhm],
                        sfzhm=item["sfzhm"],
                        xm=item["xm"],
                        change_type=item["change_type"],
                        change_date=item["change_date"],
                        cert_no=item["cert_no"],
                        old_unit=item["old_unit"],
                        new_unit=item["new_unit"],
                        old_place=item["old_place"],
                        new_place=item["new_place"],
                        subjects=item["subjects"],
                        edu_major=item["edu_major"],
                        credit=item["credit"],
                        content=item["content"],
                        source=CertificateChange.SOURCE_YIDA,
                    )
                    for sfzhm, item in chunk
                ],
                batch_size=self.batch_size,
            )
            created += len(chunk)
        self._report(created)

    # ------------------------------------------------------------------
    def _skip(self, reason: str, detail: str) -> None:
        self.skip_counts[reason] += 1
        bucket = self.skips[reason]
        if len(bucket) < self.limit:
            bucket.append(detail)

    def _report(self, created: int) -> None:
        self.stdout.write(
            f"[去] 读入 {self.stats.get('读入行', 0)} 行 / 库内已有 "
            f"{self.stats.get('库内已有变更记录', 0)} 条 / 待落库 {self.stats.get('待落库', 0)} 行"
        )
        self.stdout.write(f"[落地] 新增 {created} 条")
        for type_text, count in self.by_type.most_common():
            self.stdout.write(f"    · {type_text}：{count}")
        total_skips = sum(self.skip_counts.values())
        self.stdout.write(f"[跳过] 合计 {total_skips} 行")
        for reason, count in self.skip_counts.most_common():
            self.stdout.write(f"    · {reason}：{count}")
            for detail in self.skips[reason]:
                self.stdout.write(f"        - {detail}")
        self.stdout.write(
            f"[库内] 变更记录 {CertificateChange.objects.count()} 条"
            f"（source=yida {CertificateChange.objects.filter(source=CertificateChange.SOURCE_YIDA).count()}）"
        )
