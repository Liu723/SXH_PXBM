"""人员库导入：`MAN`（64309 条）→ `man`（1:1 同名兼容表，一人多条原样保留）。

口径：
- 57 列照抄 `man` 模型（列名与老库一致，宽度见 `models.Man` 的说明）；
- **不去重**：同一个人有多条历史记录时原样落库，业务侧按身份证取最新有效一条；
- `MAN` 没有 BLOB 列（`legacy_blob` 里没有 MAN 条目），不存在照片/证件外置问题；
- 身份证不合法的行照落不跳过，只计数；
- 主键已在库里的行跳过，缺 ID 跳过；文本超列宽截断并计入「字段超长」。

幂等：主键即老 ID，按批 `bulk_create`，重复执行只统计跳过。

    python manage.py import_man
    python manage.py import_man --dry-run
    python manage.py import_man --limit 500
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import Man

from ._legacy_import import (
    ensure_rehearsal_db,
    model_kwargs,
    payloads,
    summary,
    text,
)

SOURCE_TABLE = "MAN"
BATCH_SIZE = 500


def _valid_sfzhm(value: str) -> bool:
    return (
        len(value) == 18
        and value[:17].isdigit()
        and (value[17].isdigit() or value[17].upper() == "X")
    )


class Command(BaseCommand):
    help = "从 legacy_row(MAN) 导入人员库（1:1 兼容表，一人多条不去重，幂等）"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少行")

    def handle(self, *args, **opts):
        db_name = ensure_rehearsal_db()
        rows = payloads(SOURCE_TABLE)
        if opts["limit"]:
            rows = rows[: opts["limit"]]

        stats = {
            "读取": 0,
            "新建": 0,
            "跳过（已存在）": 0,
            "跳过（缺 ID）": 0,
            "身份证不合法": 0,
            "字段超长": 0,
            "数值异常": 0,
        }
        long_cols: set[str] = set()
        existing = set(Man.objects.values_list("id", flat=True))
        with transaction.atomic():
            pending: list[Man] = []
            for _rowid, payload in rows:
                stats["读取"] += 1
                self._import_one(
                    payload,
                    stats,
                    existing=existing,
                    long_cols=long_cols,
                    dry_run=opts["dry_run"],
                    pending=pending,
                )
                if len(pending) >= BATCH_SIZE:
                    Man.objects.bulk_create(pending)
                    pending.clear()
            if pending:
                Man.objects.bulk_create(pending)

        self.stdout.write(f"[{SOURCE_TABLE}] {summary(stats)}")
        if long_cols:
            self.stdout.write("超长被截断的列：" + "、".join(sorted(long_cols)))
        self.stdout.write(f"当前库 {db_name!r}，man 合计 {Man.objects.count()} 条")
        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            self.stdout.write(self.style.SUCCESS("人员库导入完成"))

    # ------------------------------------------------------------------
    def _import_one(self, payload, stats, *, existing, long_cols, dry_run, pending) -> None:
        old_id = text(payload.get("ID"), 36)
        if not old_id:
            stats["跳过（缺 ID）"] += 1
            return
        if old_id in existing:
            stats["跳过（已存在）"] += 1
            return

        sfzhm = text(payload.get("SFZHM"), 18).upper()
        if sfzhm and not _valid_sfzhm(sfzhm):
            stats["身份证不合法"] += 1

        kwargs, check = model_kwargs(Man, payload)
        if check["截断行"]:
            stats["字段超长"] += 1
            long_cols.update(check["超长列"])
        if check["非数值"]:
            stats["数值异常"] += 1

        stats["新建"] += 1
        existing.add(old_id)
        if dry_run:
            return
        kwargs["id"] = old_id
        pending.append(Man(**kwargs))
