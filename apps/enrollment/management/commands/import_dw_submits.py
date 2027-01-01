"""单位注册/完善申请导入：从演练库 `legacy_row(DW_SUBMIT2)` 装载 2739 条。

口径（老表列名照抄，中文说明见 `models.DwSubmit2`）：

- `id` 沿用老 ID，`ty`（0 新单位注册 / 1 老单位注册账号 / 2 单位完善 /
  3 老单位注册及完善）与 `zt`（0 未审批 / 1 通过 / 2 不通过）、`sh_t`、`yj`
  **原样照搬**，不做状态推算；
- `applicant_id` 是新系统补列：老表按「未登录也能填」设计，没有账号列。
  迁入时按 `PXZH`（报名账号）匹配 `auth_user.username`，匹配不到再按 `DWID`
  匹配 `UnitAccount`；都对不上就留空并计入统计（老数据仍可查、可审批）；
- 营业执照 `YYZZ`（1202 条，合计约 938 MB）不迁：老库二进制外置在
  `settings.LEGACY_BLOB_DIR`，塞进 `longblob` 只会让演练库膨胀，
  页面上按「无执照」显示；需要时按 `legacy_blob` 的 `object_key` 单独取。

幂等：主键即老 ID，已存在的行整条跳过（不覆盖新系统里已审批过的状态）。

    python manage.py import_dw_submits
    python manage.py import_dw_submits --dry-run
    python manage.py import_dw_submits --limit 100
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.enrollment.models import DwSubmit2, UnitAccount

from ._legacy_import import ensure_rehearsal_db, parse_dt, payloads, summary, text

SOURCE_TABLE = "DW_SUBMIT2"

User = get_user_model()


class Command(BaseCommand):
    help = "从 legacy_row(DW_SUBMIT2) 导入单位注册/完善申请，1:1 保留老状态与审核时间"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少行")

    def handle(self, *args, **opts):
        db_name = ensure_rehearsal_db()
        rows = payloads(SOURCE_TABLE)
        if opts["limit"]:
            rows = rows[: opts["limit"]]

        users = dict(User.objects.values_list("username", "id"))
        # 一个单位可能有多个账号，取 ID 最小的那个，保证多次导入结果一致
        dw_accounts: dict[str, int] = {}
        for dwid, user_id in UnitAccount.objects.order_by("id").values_list("dwid", "user_id"):
            dw_accounts.setdefault(dwid, user_id)
        existing = set(DwSubmit2.objects.values_list("id", flat=True))
        # 已存在的行：`applicant_id` 是补列，账号后来建起来时要能刷新
        applicants = dict(DwSubmit2.objects.values_list("id", "applicant_id"))

        stats = {
            "读取": 0,
            "新建": 0,
            "跳过（已存在）": 0,
            "重标账号": 0,
            "跳过（缺 ID）": 0,
            "对上账号": 0,
            "对不上账号": 0,
            "执照未迁": 0,
        }
        with transaction.atomic():
            for _rowid, payload in rows:
                stats["读取"] += 1
                self._import_one(
                    payload,
                    stats,
                    users=users,
                    dw_accounts=dw_accounts,
                    existing=existing,
                    applicants=applicants,
                    dry_run=opts["dry_run"],
                )

        self.stdout.write(f"[{SOURCE_TABLE}] {summary(stats)}")
        self.stdout.write(f"当前库 {db_name!r}，dw_submit2 合计 {DwSubmit2.objects.count()} 条")
        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写库"))
        else:
            self.stdout.write(self.style.SUCCESS("单位注册/完善申请导入完成"))

    # ------------------------------------------------------------------
    def _import_one(
        self, payload: dict, stats: dict, *, users, dw_accounts, existing, applicants, dry_run: bool
    ) -> None:
        old_id = text(payload.get("ID"), 36)
        if not old_id:
            stats["跳过（缺 ID）"] += 1
            return

        pxzh = text(payload.get("PXZH"), 60)
        dwid = text(payload.get("DWID"), 36)
        applicant_id = users.get(pxzh) if pxzh else None
        if applicant_id is None and dwid:
            applicant_id = dw_accounts.get(dwid)
        stats["对上账号" if applicant_id else "对不上账号"] += 1

        if old_id in existing:
            # 只补「能对上但当时没填」的账号，不动已绑定的，也不动审核状态
            current = applicants.get(old_id)
            if applicant_id and applicant_id != current:
                stats["重标账号"] += 1
                applicants[old_id] = applicant_id
                if not dry_run:
                    DwSubmit2.objects.filter(pk=old_id).update(applicant_id=applicant_id)
            else:
                stats["跳过（已存在）"] += 1
            return

        if payload.get("YYZZ"):
            stats["执照未迁"] += 1

        stats["新建"] += 1
        if dry_run:
            return
        existing.add(old_id)
        DwSubmit2.objects.create(
            id=old_id,
            ty=text(payload.get("TY"), 1) or DwSubmit2.TY_NEW,
            area_code=text(payload.get("AREA_CODE"), 2),
            area_name=text(payload.get("AREA_NAME"), 32),
            dwid=dwid,
            name=text(payload.get("NAME"), 300),
            dwty=text(payload.get("DWTY"), 32),
            tax_bh=text(payload.get("TAX_BH"), 60),
            address=text(payload.get("ADDRESS"), 300),
            lxr=text(payload.get("LXR"), 32),
            tel=text(payload.get("TEL"), 32),
            tel_move=text(payload.get("TEL_MOVE"), 32),
            email=text(payload.get("EMAIL"), 80),
            pxzh=pxzh,
            pxmm=text(payload.get("PXMM"), 60),
            kszh=text(payload.get("KSZH"), 60),
            ksmm=text(payload.get("KSMM"), 60),
            ip=text(payload.get("IP"), 32),
            addt=parse_dt(payload.get("ADDT")),
            zt=text(payload.get("ZT"), 1) or DwSubmit2.ZT_PENDING,
            sh_t=parse_dt(payload.get("SH_T")),
            yj=text(payload.get("YJ"), 100),
            is_auto_sh=text(payload.get("IS_AUTO_SH"), 1),
            applicant_id=applicant_id,
        )
