"""培训报名数据导入：`PXBM_YYYY`（92）+ `PXBM`（127565）→ `pxbm_yyyy` / `pxbm`。

两段都在同一个命令里，因为批次是报名的父级口径（老表按 `YYYY`+`DJC` 字符串关联，
没有物理外键）：先落批次，培训管理那几栏才有年度可选，报名数据才挂得上去。

口径：
- 老表 53 列照抄 `pxbm`（模型本来就按 `SGZ2` 数据字典建的），`unit` /
  `practice_*` / `del_flag` 这些**新系统补列**不填，保持默认，不在这次改造结构；
- `PXBM` 没有 BLOB 列（`legacy_blob` 里也没有 PXBM 条目），不存在外置问题；
- 身份证不合法的行**照落不跳过**（老数据要查得到），只计数；
- 主键已在库里的行跳过（老 ID 撞了新系统自己的行才会发生），缺 ID 跳过；
- 文本超列宽按列宽截断，计入「字段超长」并打印具体列名。

幂等：主键即老 ID，按批 `bulk_create`，重复执行只统计跳过。

    python manage.py import_pxbm
    python manage.py import_pxbm --dry-run
    python manage.py import_pxbm --limit 500
    python manage.py import_pxbm --skip-batch
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import PxbmBatch, PxbmRegistration

from ._legacy_import import (
    ensure_rehearsal_db,
    model_kwargs,
    parse_dt,
    payloads,
    summary,
    text,
)

SOURCE_BATCH = "PXBM_YYYY"
SOURCE_TABLE = "PXBM"
BATCH_SIZE = 500


def _valid_sfzhm(value: str) -> bool:
    return (
        len(value) == 18
        and value[:17].isdigit()
        and (value[17].isdigit() or value[17].upper() == "X")
    )


class Command(BaseCommand):
    help = "从 legacy_row 导入培训报名批次与报名数据（1:1 兼容表，幂等）"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少条报名")
        parser.add_argument("--skip-batch", action="store_true", help="只导报名，不导 PXBM_YYYY")

    def handle(self, *args, **opts):
        db_name = ensure_rehearsal_db()
        dry_run = opts["dry_run"]

        if opts["skip_batch"]:
            batch_stats = {"读取": 0, "新建": 0, "跳过（已存在）": 0}
        else:
            batch_stats = self._import_batches(dry_run=dry_run)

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
        existing = set(PxbmRegistration.objects.values_list("id", flat=True))
        with transaction.atomic():
            pending: list[PxbmRegistration] = []
            for _rowid, payload in rows:
                stats["读取"] += 1
                self._import_one(
                    payload,
                    stats,
                    existing=existing,
                    long_cols=long_cols,
                    dry_run=dry_run,
                    pending=pending,
                )
                if len(pending) >= BATCH_SIZE:
                    PxbmRegistration.objects.bulk_create(pending)
                    pending.clear()
            if pending:
                PxbmRegistration.objects.bulk_create(pending)

        self.stdout.write(f"[{SOURCE_BATCH}] {summary(batch_stats)}")
        self.stdout.write(f"[{SOURCE_TABLE}] {summary(stats)}")
        if long_cols:
            self.stdout.write("超长被截断的列：" + "、".join(sorted(long_cols)))
        self.stdout.write(
            f"当前库 {db_name!r}，pxbm_yyyy 合计 {PxbmBatch.objects.count()} 条，"
            f"pxbm 合计 {PxbmRegistration.objects.count()} 条"
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            self.stdout.write(self.style.SUCCESS("培训报名数据导入完成"))

    # ------------------------------------------------------------------
    def _import_batches(self, *, dry_run: bool) -> dict:
        stats = {"读取": 0, "新建": 0, "跳过（已存在）": 0, "跳过（缺 ID）": 0}
        existing = set(PxbmBatch.objects.values_list("id", flat=True))
        with transaction.atomic():
            for _rowid, payload in payloads(SOURCE_BATCH):
                stats["读取"] += 1
                old_id = text(payload.get("ID"), 36)
                if not old_id:
                    stats["跳过（缺 ID）"] += 1
                    continue
                if old_id in existing:
                    stats["跳过（已存在）"] += 1
                    continue
                stats["新建"] += 1
                existing.add(old_id)
                if dry_run:
                    continue
                PxbmBatch.objects.create(
                    id=old_id,
                    yyyy=text(payload.get("YYYY"), 4),
                    djc=text(payload.get("DJC"), 2),
                    t1=parse_dt(payload.get("T1")),
                    t2=parse_dt(payload.get("T2")),
                    bz=text(payload.get("BZ"), 300),
                    addt=parse_dt(payload.get("ADDT")),
                    allow_pr=text(payload.get("ALLOW_PR"), 1),
                    allow_disp_kstz=text(payload.get("ALLOW_DISP_KSTZ"), 1),
                    move_n=_int(payload.get("MOVE_N")),
                )
        return stats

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

        kwargs, check = model_kwargs(PxbmRegistration, payload, skip=("unit",))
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
        pending.append(PxbmRegistration(**kwargs))


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
