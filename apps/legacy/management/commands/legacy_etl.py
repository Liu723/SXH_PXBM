"""老库镜像 ETL 命令。

用法示例：
    # 只看断点状态
    python manage.py legacy_etl --state

    # 抽两张小表验证通路
    python manage.py legacy_etl --table SGZ_DY_PAGE4 --table PXZ_DY_PHOTO

    # 分批断点续传（默认 500 行/批），中断后原样重跑即从断点继续
    python manage.py legacy_etl --table PXZ_INFO --batch-size 200

    # 只统计不落库
    python manage.py legacy_etl --table MAN --dry-run --limit 100

幂等性：
    同一 (source_table, source_rowid) 重复写入会被唯一键忽略，所以"不确定跑到哪"
    时直接重跑即可；只有源表被重建（ROWID 变化）才需要 --restart。
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from apps.legacy import extractors
from apps.legacy.models import LegacyBlob, LegacyEtlState, LegacyRow

BLOB_TYPES = {"BLOB"}
DEFAULT_BLOB_MAX_INLINE = 2 * 1024 * 1024


class Command(BaseCommand):
    help = "把 Oracle 老库表镜像到 legacy_row / legacy_blob（可重入、分批、断点续传）"

    def add_arguments(self, parser):
        parser.add_argument("--table", action="append", default=[], help="源表名，可重复")
        parser.add_argument("--batch-size", type=int, default=500, help="每批行数（默认 500）")
        parser.add_argument("--limit", type=int, default=None, help="本表最多抽取行数，用于试跑")
        parser.add_argument("--restart", action="store_true", help="清空该表断点后从头重抽")
        parser.add_argument("--dry-run", action="store_true", help="只读取与统计，不写目标库")
        parser.add_argument("--no-blob", action="store_true", help="跳过 BLOB 内容，只记大小与哈希")
        parser.add_argument("--state", action="store_true", help="打印断点状态后退出")
        parser.add_argument(
            "--blob-max-inline",
            type=int,
            default=DEFAULT_BLOB_MAX_INLINE,
            help="超过该字节数的 BLOB 只登记元数据不内联（默认 2MB）",
        )
        parser.add_argument(
            "--blob-dir",
            default="",
            help="BLOB 外置目录：超过内联阈值的字节写到该目录（按 sha256 分片），库里只留 object_key",
        )

    def handle(self, *args, **opts):
        if opts["state"]:
            self._print_state()
            return

        tables = [t.upper() for t in opts["table"]]
        if not tables:
            raise CommandError("至少指定一个 --table，或用 --state 查看断点")

        conn = extractors.connect()
        self.stdout.write(
            f"Oracle: {extractors.load_config().dsn} 目标库: {connection.settings_dict['NAME']}"
        )

        for table in tables:
            self._run_table(conn, table, opts)

        conn.close()

    # ------------------------------------------------------------------
    def _run_table(self, conn, table: str, opts):
        cols = extractors.table_columns(conn, table)
        if not cols:
            raise CommandError(f"源表不存在或无列：{table}")
        col_names = [c for c, _ in cols]
        blob_cols = {c for c, t in cols if t in BLOB_TYPES}
        if opts["no_blob"]:
            # 基线批次：BLOB 列不进 SELECT，避免把 6.4GB 大字段白读一遍；
            # 需要 BLOB 的表在后续批次用 --restart 重新完整抽取。
            col_names = [c for c in col_names if c not in blob_cols]
            blob_cols = set()

        state, _ = LegacyEtlState.objects.get_or_create(source_table=table)
        if opts["restart"] and not opts["dry_run"]:
            LegacyRow.objects.filter(source_table=table).delete()
            LegacyBlob.objects.filter(source_table=table).delete()
            state.last_rowid = ""
            state.rows_done = 0
            state.blobs_done = 0
            state.blob_bytes = 0
            state.batch_count = 0
            self.stdout.write(f"[{table}] --restart：已清空 staging 与断点")

        total = extractors.count_rows(conn, table)
        start = state.last_rowid or extractors.ROWID_MIN
        self.stdout.write(
            f"[{table}] 列={len(cols)} BLOB列={sorted(blob_cols) or '无'} "
            f"总行数={total} 断点={start[:8]}… 已抽={state.rows_done}"
        )
        if state.rows_done >= total and total > 0 and not opts["restart"]:
            self.stdout.write(self.style.SUCCESS(f"[{table}] 已是完成状态，跳过（如需重抽加 --restart）"))
            return

        if not opts["dry_run"]:
            state.status = LegacyEtlState.STATUS_RUNNING
            state.rows_total = total
            state.started_at = state.started_at or timezone.now()
            state.note = ""
            state.save()

        t0 = time.time()
        rows_done = 0
        blobs_done = 0
        blob_bytes = 0
        oversize = 0

        for batch_no, items, last_rid in extractors.iter_batches(
            conn, table, col_names, start_rowid=start,
            batch_size=opts["batch_size"], limit=opts["limit"],
        ):
            row_objs, blob_objs = [], []
            for rid, payload in items:
                for col in blob_cols:
                    raw = payload.get(col)
                    if not isinstance(raw, bytes):
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    size = len(raw)
                    mime = extractors.sniff_mime(raw)
                    blob_bytes += size
                    blobs_done += 1
                    if size > opts["blob_max_inline"]:
                        oversize += 1
                    if opts["no_blob"] or size > opts["blob_max_inline"]:
                        key = ""
                        storage = LegacyBlob.STORAGE_FS
                        if opts["blob_dir"] and not opts["dry_run"]:
                            # 外置落盘：同内容只写一份（按 sha256 分片），重跑天然幂等
                            key = self._dump_blob(opts["blob_dir"], digest, mime, raw)
                        blob_objs.append(
                            LegacyBlob(
                                source_table=table, source_rowid=rid, column_name=col,
                                byte_size=size, sha256=digest, mime=mime,
                                storage=storage, object_key=key, data=None,
                            )
                        )
                    else:
                        blob_objs.append(
                            LegacyBlob(
                                source_table=table, source_rowid=rid, column_name=col,
                                byte_size=size, sha256=digest,
                                mime=mime,
                                storage=LegacyBlob.STORAGE_DB, object_key="",
                                data=raw,
                            )
                        )
                    payload[col] = {"__blob__": digest, "size": size, "mime": mime}
                row_objs.append(
                    LegacyRow(
                        source_table=table, source_rowid=rid,
                        row_hash=extractors.row_hash(payload),
                        payload=payload, batch_no=batch_no,
                    )
                )

            if not opts["dry_run"]:
                with transaction.atomic():
                    LegacyRow.objects.bulk_create(row_objs, ignore_conflicts=True, batch_size=200)
                    if blob_objs:
                        LegacyBlob.objects.bulk_create(blob_objs, ignore_conflicts=True, batch_size=50)
                    state.last_rowid = last_rid
                    state.rows_done = state.rows_done + len(row_objs)
                    state.blobs_done = state.blobs_done + len(blob_objs)
                    state.blob_bytes = state.blob_bytes + sum(b.byte_size for b in blob_objs)
                    state.batch_count = batch_no
                    state.save()

            rows_done += len(row_objs)
            elapsed = time.time() - t0
            speed = rows_done / elapsed if elapsed else 0
            self.stdout.write(
                f"[{table}] 批 {batch_no:>3} 累计 {rows_done}/{total} 行 "
                f"BLOB {blobs_done} 个 {blob_bytes/1024/1024:.1f}MB "
                f"{speed:.0f} 行/秒"
            )

        elapsed = time.time() - t0
        if not opts["dry_run"]:
            # 只有真正抽完（未设 --limit）才算完成；试跑一律留在 running，等续传
            finished = total > 0 and state.rows_done >= total
            state.status = (
                LegacyEtlState.STATUS_DONE if finished else LegacyEtlState.STATUS_RUNNING
            )
            state.finished_at = timezone.now() if finished else None
            state.rows_total = total
            notes = []
            if not finished:
                notes.append(f"试跑未跑完，断点续传可继续（{state.rows_done}/{total}）")
            if oversize:
                notes.append(f"{oversize} 个 BLOB 超内联阈值，仅登记元数据")
            state.note = "；".join(notes)[:255]
            state.save()

        self.stdout.write(
            self.style.SUCCESS(
                f"[{table}] 完成：{rows_done} 行 / {blobs_done} 个 BLOB / "
                f"{blob_bytes/1024/1024:.1f}MB / {elapsed:.1f}s"
                + (f"（超阈值 {oversize} 个）" if oversize else "")
                + ("  [dry-run 未落库]" if opts["dry_run"] else "")
            )
        )

    # ------------------------------------------------------------------
    MIME_EXT = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
        "application/pdf": ".pdf",
        "application/zip": ".zip",
    }

    def _dump_blob(self, blob_dir: str, digest: str, mime: str, raw: bytes) -> str:
        """把 BLOB 字节写到外置目录，返回相对 object_key。

        按内容 sha256 命名并分片，因此同一张照片被多人引用时只落一份，
        重复抽取也不会产生新文件（幂等）。
        """
        rel = os.path.join(digest[:2], digest + self.MIME_EXT.get(mime, ".bin"))
        path = Path(blob_dir) / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
        return rel.replace(os.sep, "/")

    # ------------------------------------------------------------------
    def _print_state(self):
        qs = LegacyEtlState.objects.order_by("source_table")
        if not qs:
            self.stdout.write("尚无断点记录")
            return
        self.stdout.write(f"{'表':28s}{'状态':10s}{'已抽':>10s}{'总数':>10s}{'BLOB':>8s}{'MB':>9s}{'批次':>6s}")
        for s in qs:
            self.stdout.write(
                f"{s.source_table:28s}{s.status:10s}{s.rows_done:>10d}"
                f"{(s.rows_total or 0):>10d}{s.blobs_done:>8d}"
                f"{s.blob_bytes/1024/1024:>9.1f}{s.batch_count:>6d}"
            )
