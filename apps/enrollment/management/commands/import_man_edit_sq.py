"""人员修改/删除申请导入：`MAN_EDIT_SQ`（4503）+ `MAN_EDIT_SQ_FIELDS`（23382）。

两张老表 1:1 落到同名兼容表（`man_edit_sq` / `man_edit_sq_fields`）：

- `id` 沿用老 ID，`zt`（0 未批准 / 1 批准 / 2 不批准 / 3 批准但限制了某些字段）、
  `ty`（edit/del）、时间与意见原样照搬；字段明细的前后值、代码、是否批准一并照搬，
  `OLD_BLOB`/`NEW_BLOB` 按 ROWID 从 `legacy_blob` 外置文件读回（仅 234 条）。
- 新系统补列 `target_matched` / `target_note`：申请里的身份证能在 `pxbm` 里找到人
  记 `1`，找不到记 `0` 并在 `target_note` 写明原因（身份证缺失/不合法/pxbm 无此人）。
  **对不上也照样落库**，老申请要查得到，只是审批时会提示找不到人员。

幂等：主键即老 ID，已存在的行跳过；字段明细同理。

    python manage.py import_man_edit_sq
    python manage.py import_man_edit_sq --dry-run
    python manage.py import_man_edit_sq --limit 100
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import ManEditSq, ManEditSqField, PxbmRegistration

from ._legacy_import import (
    blob_bytes,
    ensure_rehearsal_db,
    parse_dt,
    payloads,
    summary,
    text,
)

SOURCE_TABLE = "MAN_EDIT_SQ"
SOURCE_FIELDS = "MAN_EDIT_SQ_FIELDS"
# 23382 条字段明细逐条 INSERT 走 SSH 隧道太慢，按批多值插入
BATCH_SIZE = 500


def _valid_sfzhm(value: str) -> bool:
    """18 位身份证：前 17 位数字、末位数字或 X。"""
    if len(value) != 18:
        return False
    return value[:17].isdigit() and (value[17].isdigit() or value[17] == "X")


class Command(BaseCommand):
    help = "从 legacy_row 导入人员修改/删除申请及字段明细，标注与 pxbm 的人员匹配情况"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少条申请")

    def handle(self, *args, **opts):
        db_name = ensure_rehearsal_db()
        dry_run = opts["dry_run"]
        sq_rows = payloads(SOURCE_TABLE)
        # 字段明细的父申请：按**源表**全部 ID 判断，`--limit` 截断不影响归属判断
        parent_ids = {text(payload.get("ID"), 36) for _rowid, payload in sq_rows}
        parent_ids.discard("")
        if opts["limit"]:
            sq_rows = sq_rows[: opts["limit"]]

        # pxbm 现有人员身份证（去空、统一大写），用于标注能否对上人
        pxbm_sfzhm = {
            (value or "").strip().upper()
            for value in PxbmRegistration.objects.exclude(sfzhm="").values_list("sfzhm", flat=True)
        }
        # 已存在的申请：只有「能否对上 pxbm」的标注需要跟着 pxbm 变化重算
        marks = dict(ManEditSq.objects.values_list("id", "target_matched"))
        sq_stats = {
            "读取": 0,
            "新建": 0,
            "跳过（已存在）": 0,
            "重标匹配": 0,
            "跳过（缺 ID）": 0,
            "对上 pxbm": 0,
            "对不上（身份证缺失）": 0,
            "对不上（身份证不合法）": 0,
            "对不上（pxbm 无此人）": 0,
        }
        with transaction.atomic():
            for _rowid, payload in sq_rows:
                sq_stats["读取"] += 1
                self._import_sq(
                    payload,
                    sq_stats,
                    pxbm_sfzhm=pxbm_sfzhm,
                    marks=marks,
                    dry_run=dry_run,
                )

        field_stats = self._import_fields(parent_ids, dry_run=dry_run)

        self.stdout.write(f"[{SOURCE_TABLE}] {summary(sq_stats)}")
        self.stdout.write(f"[{SOURCE_FIELDS}] {summary(field_stats)}")
        self.stdout.write(
            f"当前库 {db_name!r}，man_edit_sq 合计 {ManEditSq.objects.count()} 条，"
            f"字段明细 {ManEditSqField.objects.count()} 条"
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            self.stdout.write(self.style.SUCCESS("人员修改/删除申请导入完成"))

    # ------------------------------------------------------------------
    def _import_sq(
        self, payload: dict, stats: dict, *, pxbm_sfzhm: set[str], marks: dict, dry_run: bool
    ) -> None:
        old_id = text(payload.get("ID"), 36)
        if not old_id:
            stats["跳过（缺 ID）"] += 1
            return

        sfzhm = text(payload.get("SFZHM"), 18).upper()
        if not sfzhm:
            matched, note = "0", "身份证缺失"
            stats["对不上（身份证缺失）"] += 1
        elif not _valid_sfzhm(sfzhm):
            matched, note = "0", "身份证不合法"
            stats["对不上（身份证不合法）"] += 1
        elif sfzhm in pxbm_sfzhm:
            matched, note = "1", ""
            stats["对上 pxbm"] += 1
        else:
            matched, note = "0", "pxbm 无此人"
            stats["对不上（pxbm 无此人）"] += 1

        if old_id in marks:
            if marks[old_id] == matched:
                stats["跳过（已存在）"] += 1
                return
            # pxbm 后来补了人（或删了人）：只刷新标注，不覆盖新系统里已审批的状态
            stats["重标匹配"] += 1
            marks[old_id] = matched
            if not dry_run:
                ManEditSq.objects.filter(pk=old_id).update(
                    target_matched=matched, target_note=note
                )
            return

        stats["新建"] += 1
        if dry_run:
            return
        marks[old_id] = matched
        ManEditSq.objects.create(
            id=old_id,
            dwid=text(payload.get("DWID"), 36),
            dwm=text(payload.get("DWM"), 3000),
            sqr=text(payload.get("SQR"), 32),
            lxdh=text(payload.get("LXDH"), 32),
            ty=text(payload.get("TY"), 32) or ManEditSq.TY_EDIT,
            u_id=text(payload.get("U_ID"), 36),
            xm=text(payload.get("XM"), 32),
            sfzhm=sfzhm,
            yy=text(payload.get("YY"), 2000),
            addt=parse_dt(payload.get("ADDT")),
            zt=text(payload.get("ZT"), 1) or ManEditSq.ZT_PENDING,
            yy2=text(payload.get("YY2"), 1000),
            sh_t=parse_dt(payload.get("SH_T")),
            edited=text(payload.get("EDITED"), 1),
            edit_t=parse_dt(payload.get("EDIT_T")),
            mycx=text(payload.get("MYCX"), 1),
            target_matched=matched,
            target_note=note,
        )

    # ------------------------------------------------------------------
    def _import_fields(self, parent_ids: set[str], *, dry_run: bool) -> dict:
        stats = {
            "读取": 0,
            "新建": 0,
            "跳过（已存在）": 0,
            "跳过（缺 ID）": 0,
            "跳过（父申请缺失）": 0,
            "带回二进制": 0,
        }
        existing = set(ManEditSqField.objects.values_list("id", flat=True))
        pending: list[ManEditSqField] = []
        with transaction.atomic():
            for rowid, payload in payloads(SOURCE_FIELDS):
                stats["读取"] += 1
                old_id = text(payload.get("ID"), 36)
                fid = text(payload.get("FID"), 36)
                if not old_id:
                    stats["跳过（缺 ID）"] += 1
                    continue
                if old_id in existing:
                    stats["跳过（已存在）"] += 1
                    continue
                if fid not in parent_ids:
                    stats["跳过（父申请缺失）"] += 1
                    continue

                old_blob = (
                    blob_bytes(SOURCE_FIELDS, rowid, "OLD_BLOB")
                    if isinstance(payload.get("OLD_BLOB"), dict)
                    else None
                )
                new_blob = (
                    blob_bytes(SOURCE_FIELDS, rowid, "NEW_BLOB")
                    if isinstance(payload.get("NEW_BLOB"), dict)
                    else None
                )
                if old_blob or new_blob:
                    stats["带回二进制"] += 1

                stats["新建"] += 1
                existing.add(old_id)
                if dry_run:
                    continue
                pending.append(
                    ManEditSqField(
                        id=old_id,
                        fid=fid,
                        xh=payload.get("XH"),
                        field_name=text(payload.get("FIELD_NAME"), 100),
                        field_hz=text(payload.get("FIELD_HZ"), 100),
                        field_type=text(payload.get("FIELD_TYPE"), 1) or "c",
                        input_char_type=text(payload.get("INPUT_CHAR_TYPE"), 1) or "c",
                        is_drop_list=text(payload.get("IS_DROP_LIST"), 1) or "0",
                        max_len=payload.get("MAX_LEN") or 0,
                        old_value=text(payload.get("OLD_VALUE"), 1000),
                        old_code=text(payload.get("OLD_CODE"), 2),
                        old_blob=old_blob,
                        is_have_value_ob=text(payload.get("IS_HAVE_VALUE_OB"), 1) or "0",
                        new_value=text(payload.get("NEW_VALUE"), 1000),
                        new_code=text(payload.get("NEW_CODE"), 2),
                        new_blob=new_blob,
                        is_have_value_nb=text(payload.get("IS_HAVE_VALUE_NB"), 1) or "0",
                        is_ok=text(payload.get("IS_OK"), 1),
                    )
                )
                if len(pending) >= BATCH_SIZE:
                    ManEditSqField.objects.bulk_create(pending)
                    pending.clear()
            if pending:
                ManEditSqField.objects.bulk_create(pending)
        return stats
