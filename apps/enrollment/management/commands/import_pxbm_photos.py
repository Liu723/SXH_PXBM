"""报名照片导入：`PXBM_PHOTO`（45368 条）→ `pxbm_photo`，照片外置不塞数据库。

为什么外置：老库这 45368 张照片合计约 486 MB（`legacy_blob` 实测
`Sum(byte_size)=509846849`，storage 全是 `fs`）。全部写进 `longblob` 只会让
演练库膨胀、备份变慢，而预览是一张一张读的——所以只把老照片的**文件键与 MIME**
写进新系统补列 `photo_key` / `photo_mime`，内容仍留在 `settings.LEGACY_BLOB_DIR`
（`legacy_blob.object_key`，形如 `33/3370c2….jpg`）。`unit_apply.photo_bytes()`
先读 BLOB、再按 `photo_key` 取文件，页面照旧能预览。

口径：
- `id` 沿用老 ID；`xm/sfzhm/area_*/dwid/dwm/zt/addt/ty/edit_t` 原样照搬；
- 已存在的行跳过；只有「行在但照片内容与 `photo_key` 都空」时才补 `photo_key`；
- 外置文件缺失的行仍然落库（元数据要查得到），计入「文件缺失」。

抽样：4.5 万张按单位抽样即可满足页面验收，命令支持两种收窄方式——
`--sample-units N` 自动挑 N 家人员最多的单位（按地区轮流取，覆盖不同地市），
`--unit 关键字` 手工指定单位（老 DWID 或单位名片段，可重复）。不带参数即全量，
迁移范围放开后一条命令跑完。

幂等：主键即老 ID。

    python manage.py import_pxbm_photos                        # 全量
    python manage.py import_pxbm_photos --dry-run
    python manage.py import_pxbm_photos --sample-units 15      # 抽样 15 家单位
    python manage.py import_pxbm_photos --unit 浙商检测 --unit 宁波
    python manage.py import_pxbm_photos --limit 100
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import PxbmPhoto

from ._legacy_import import (
    blob_dir,
    blob_meta,
    ensure_rehearsal_db,
    parse_dt,
    payloads,
    summary,
    text,
)

SOURCE_TABLE = "PXBM_PHOTO"
# 45368 行逐条 INSERT 走 SSH 隧道太慢，按批多值插入
BATCH_SIZE = 500


class Command(BaseCommand):
    help = "从 legacy_row(PXBM_PHOTO) 导入报名照片，照片内容外置只记文件键"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少行")
        parser.add_argument(
            "--sample-units",
            type=int,
            default=None,
            help="只迁 N 家人员最多的单位（按地区轮流挑，覆盖不同地市）",
        )
        parser.add_argument(
            "--unit",
            action="append",
            default=None,
            help="只迁这个单位（老 DWID 或单位名片段），可重复",
        )

    def handle(self, *args, **opts):
        db_name = ensure_rehearsal_db()
        all_rows = payloads(SOURCE_TABLE)
        rows, unit_filter = self._select(all_rows, opts)
        if opts["limit"]:
            rows = rows[: opts["limit"]]

        blobs = blob_meta(SOURCE_TABLE, "PHOTO")
        root = blob_dir()
        # 已存在的行：区分「有照片内容」与「只有行、没有照片」，后者补文件键
        has_content = {
            pk
            for pk, photo, key in PxbmPhoto.objects.values_list("id", "photo", "photo_key")
            if photo or key
        }
        existing = set(PxbmPhoto.objects.values_list("id", flat=True))
        # 每家的「源张数」（来自 unit_filter）与「实际有照片的张数」，用于算完整率
        unit_done: dict[str, int] = {}
        stats = {
            "读取": 0,
            "新建": 0,
            "补文件键": 0,
            "跳过（已存在）": 0,
            "跳过（缺 ID）": 0,
            "文件缺失": 0,
            "无外置键": 0,
        }
        with transaction.atomic():
            pending: list[PxbmPhoto] = []
            for rowid, payload in rows:
                stats["读取"] += 1
                self._import_one(
                    rowid,
                    payload,
                    stats,
                    blobs=blobs,
                    root=root,
                    existing=existing,
                    has_content=has_content,
                    dry_run=opts["dry_run"],
                    pending=pending,
                    unit_done=unit_done,
                )
                if len(pending) >= BATCH_SIZE:
                    PxbmPhoto.objects.bulk_create(pending)
                    pending.clear()
            if pending:
                PxbmPhoto.objects.bulk_create(pending)

        self.stdout.write(f"[{SOURCE_TABLE}] {summary(stats)}")
        if unit_filter:
            self._report_units(unit_filter, unit_done)
        self.stdout.write(f"当前库 {db_name!r}，pxbm_photo 合计 {PxbmPhoto.objects.count()} 条")
        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            self.stdout.write(self.style.SUCCESS("报名照片导入完成"))

    # ------------------------------------------------------------------
    def _select(self, all_rows, opts):
        """按 `--unit` / `--sample-units` 收窄范围，返回 (待处理行, 选中单位)。"""
        keys = [k.strip() for k in (opts.get("unit") or []) if k.strip()]
        if keys:
            unit_filter = self._collect_units(all_rows, lambda payload: self._unit_hit(payload, keys))
        elif opts.get("sample_units"):
            unit_filter = self._sample_units(all_rows, opts["sample_units"])
        else:
            return all_rows, {}
        rows = [
            (rowid, payload)
            for rowid, payload in all_rows
            if text(payload.get("DWID"), 36) in unit_filter
        ]
        return rows, unit_filter

    @staticmethod
    def _unit_hit(payload: dict, keys: list[str]) -> bool:
        dwid = text(payload.get("DWID"), 36)
        dwm = text(payload.get("DWM"), 300)
        return any(key == dwid or key in dwm for key in keys)

    @staticmethod
    def _collect_units(all_rows, match) -> dict[str, list]:
        units: dict[str, list] = {}
        for _rowid, payload in all_rows:
            dwid = text(payload.get("DWID"), 36)
            if not dwid or not match(payload):
                continue
            meta = units.setdefault(
                dwid, [text(payload.get("DWM"), 300), text(payload.get("AREA_NAME"), 32), 0]
            )
            meta[2] += 1
        return units

    def _sample_units(self, all_rows, limit: int) -> dict[str, list]:
        """挑 N 家：按地区轮流取该地区人员最多的单位，保证地市覆盖。"""
        units = self._collect_units(all_rows, lambda payload: True)
        buckets: dict[str, list] = {}
        for dwid, meta in units.items():
            buckets.setdefault(meta[1] or "未知", []).append((dwid, meta))
        for bucket in buckets.values():
            bucket.sort(key=lambda pair: (-pair[1][2], pair[0]))

        picked: dict[str, list] = {}
        # 地区先按「本区最大单位张数」排序，再轮流取，大单位优先且地市不重复
        areas = sorted(buckets, key=lambda area: (-buckets[area][0][1][2], area))
        while len(picked) < limit:
            added = False
            for area in areas:
                if len(picked) >= limit:
                    break
                if not buckets[area]:
                    continue
                dwid, meta = buckets[area].pop(0)
                picked[dwid] = meta
                added = True
            if not added:
                break
        return picked

    def _report_units(self, unit_filter: dict[str, list], unit_done: dict[str, int]) -> None:
        areas = {meta[1] for meta in unit_filter.values()}
        self.stdout.write(
            f"抽样 {len(unit_filter)} 家单位、覆盖 {len(areas)} 个地区（按照片张数排序）："
        )
        for dwid, (dwm, area, total) in sorted(
            unit_filter.items(), key=lambda pair: (-pair[1][2], pair[0])
        ):
            done = unit_done.get(dwid, 0)
            rate = done / total * 100 if total else 0.0
            self.stdout.write(
                f"  {dwm or dwid}（{area or '未知'}，{dwid}）：源 {total} 张，"
                f"有照片 {done} 张，完整率 {rate:.1f}%"
            )

    # ------------------------------------------------------------------
    def _import_one(
        self,
        rowid,
        payload,
        stats,
        *,
        blobs,
        root,
        existing,
        has_content,
        dry_run,
        pending,
        unit_done,
    ):
        old_id = text(payload.get("ID"), 36)
        if not old_id:
            stats["跳过（缺 ID）"] += 1
            return
        dwid = text(payload.get("DWID"), 36)
        if old_id in existing and old_id in has_content:
            # 已经有照片内容（BLOB 或文件键）就不再动它，审核状态也保持新系统里的值
            stats["跳过（已存在）"] += 1
            self._count_unit(unit_done, dwid)
            return

        blob = blobs.get(rowid) or {}
        key = text(blob.get("object_key"), 255)
        photo_meta = payload.get("PHOTO")
        fallback_mime = photo_meta.get("mime") if isinstance(photo_meta, dict) else ""
        mime = text(blob.get("mime") or fallback_mime, 60)
        if not key:
            stats["无外置键"] += 1
        elif not (root / key).is_file():
            stats["文件缺失"] += 1
            key = ""

        if old_id in existing:
            if not key:
                stats["跳过（已存在）"] += 1
                return
            stats["补文件键"] += 1
            self._count_unit(unit_done, dwid)
            if not dry_run:
                PxbmPhoto.objects.filter(pk=old_id).update(photo_key=key, photo_mime=mime)
            return

        stats["新建"] += 1
        if key:
            self._count_unit(unit_done, dwid)
        existing.add(old_id)
        if dry_run:
            return
        pending.append(
            PxbmPhoto(
                id=old_id,
                xm=text(payload.get("XM"), 32),
                sfzhm=text(payload.get("SFZHM"), 18),
                area_code=text(payload.get("AREA_CODE"), 2),
                area_name=text(payload.get("AREA_NAME"), 32),
                dwid=text(payload.get("DWID"), 36),
                dwm=text(payload.get("DWM"), 300),
                zt=text(payload.get("ZT"), 1) or PxbmPhoto.ZT_PENDING,
                addt=parse_dt(payload.get("ADDT")),
                ty=text(payload.get("TY"), 32) or PxbmPhoto.TY_PXBM,
                edit_t=parse_dt(payload.get("EDIT_T")),
                photo_key=key,
                photo_mime=mime,
            )
        )

    @staticmethod
    def _count_unit(unit_done: dict[str, int], dwid: str) -> None:
        if dwid:
            unit_done[dwid] = unit_done.get(dwid, 0) + 1
