"""S1 预演：老账号 → 新账号的只读清单（不建账号、不动任何 `zh/mm`）。

口径（`docs/legacy_account_design.md` §2 / §7）：
- 权威源是 `MAN.ZH/MM`（只认 `land_ty` 非空的账号行）；
  `DW.PXZH/PXMM`、`DW.KSZH/KSMM` 是备用来源，账号名与 `MAN` 重叠的只记 alias；
- 分叉（同一账号两处老口令不同）取 `MAN` 的值，出清单交协会核对，不自动重置；
- 单位账号的 `dwid` 在单位主数据（`enroll_unit` / `enroll_unit_alias`）里找不到的，
  以及 `dwid`/地区码为空的，一律记孤儿，不建号；
- 账号**区分大小写**（`auth_user.username` 已改成 `utf8mb4_bin`，与老库二进制比较一致），
  所以大小写变体是不同账号、可以并存；只有「完全同名」才算重名，这类只标「落地时再定」，
  不阻塞迁移，也**不做**大小写不敏感兜底；
- 疑似测试号只出清单，不自动删。

数据源：档案库 `sxh_legacy`（老库 MySQL 快照，只读别名 `legacy_archive`）里的
`man` / `dw` 原表；对照的是当前库的 `auth_user`、单位主数据、`pxbm`。
当前库必须是演练库（生产库直接拒绝）。查档案库的每条语句都跑在
`START TRANSACTION READ ONLY` 里，连接侧也拿不到写权限。

    python manage.py import_legacy_accounts --dry-run
    python manage.py import_legacy_accounts --dry-run --out-dir docs/legacy_account_s1
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.db.models import Count

from apps.enrollment.models import (
    CityAccount,
    PxbmRegistration,
    Unit,
    UnitAccount,
    UnitAlias,
)

from ._legacy_import import ensure_rehearsal_db

ARCHIVE_ALIAS = "legacy_archive"
ARCHIVE_DB = "sxh_legacy"
# 档案库装载基线（2027-01-01 快照）：行数对不上说明大表还在灌，数字不可用
DW_BASELINE_ROWS = 3922
DW_BASELINE_PX = 2048
DW_BASELINE_KS = 11

ROLE_LABELS = {
    "unit": "单位（jcdw）",
    "city": "地市（dq）",
    "province": "省协会（xh）",
    "interface": "接口查看（di）",
}
LAND_TY_ROLE = {"jcdw": "unit", "dq": "city", "xh": "province", "di": "interface"}

# 疑似测试号：账号形态（不猜语义，只给规则命中）
TEST_ACCOUNT_RE = re.compile(r"test|demo|ceshi|yanshi|演示|测试", re.I)
CS_ACCOUNT_RE = re.compile(r"^cs(_|-)?\d*$", re.I)
PINYIN_123_RE = re.compile(r"^[a-z]{3,}123$", re.I)
TEST_NAME_RE = re.compile(r"测试|演示|^test", re.I)


class Command(BaseCommand):
    help = "S1 预演：从档案库 sxh_legacy 读老账号（只读），输出四张迁移清单"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="只输出清单，不写账号（本轮唯一允许的模式）"
        )
        parser.add_argument(
            "--out-dir",
            default=None,
            help="清单 CSV 输出目录（默认 docs/legacy_account_s1，docs 不入库）",
        )

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        if not opts["dry_run"]:
            raise CommandError(
                "S2 实跑尚未开放：本轮只允许 --dry-run（见 docs/legacy_account_design.md §3）"
            )
        db_name = ensure_rehearsal_db()
        archive_name = self._check_archive()
        out_dir = Path(opts["out_dir"] or settings.BASE_DIR / "docs" / "legacy_account_s1")
        out_dir.mkdir(parents=True, exist_ok=True)

        self.stdout.write(f"当前库 {db_name!r}；档案库 {archive_name!r}（只读）")

        man_rows = self._read_archive(
            "select id, zh, mm, land_ty, dwid, area_code, xm from man "
            "where land_ty is not null and land_ty <> '' and zh is not null and zh <> ''"
        )
        dw_rows = self._read_archive(
            "select id, name, area_code, pxzh, pxmm, kszh, ksmm from dw"
        )
        self._warn_if_archive_partial(dw_rows)

        # ---- 现有系统侧（只取判定需要的列，不碰任何口令列）----
        User = get_user_model()
        existing = {
            row["username"]: row
            for row in User.objects.values("id", "username", "is_staff", "is_superuser")
        }
        unit_index: dict[str, tuple[str, str]] = {}
        for unit in Unit.objects.values("dwid", "name", "area_code"):
            unit_index[unit["dwid"]] = (unit["name"], unit["area_code"])
        for alias in UnitAlias.objects.values("dwid", "unit__name", "unit__area_code"):
            unit_index.setdefault(alias["dwid"], (alias["unit__name"], alias["unit__area_code"]))
        area_codes = {unit["area_code"] for unit in Unit.objects.values("area_code") if unit["area_code"]}
        pxbm_counts = {
            row["dwid"]: row["n"]
            for row in PxbmRegistration.objects.values("dwid").annotate(n=Count("id"))
        }
        bound = set(UnitAccount.objects.values_list("user__username", flat=True)) | set(
            CityAccount.objects.values_list("user__username", flat=True)
        )

        # ---- 三个来源的索引 ----
        man_groups = self._group_rows(man_rows, "zh")
        px_rows = [row for row in dw_rows if (row["pxzh"] or "").strip()]
        ks_rows = [row for row in dw_rows if (row["kszh"] or "").strip()]
        px_groups = self._group_rows(px_rows, "pxzh")
        ks_groups = self._group_rows(ks_rows, "kszh")
        man_by_acc = self._representative(man_groups)
        px_by_acc = self._representative(px_groups)
        ks_by_acc = self._representative(ks_groups)

        diverged = self._diverged(man_groups, px_groups, ks_groups)
        case_stats = self._case_stats(man_groups, px_groups)

        # ---- 候选账号（三种来源合成一份）----
        candidates: list[dict] = []
        for key, row in man_by_acc.items():
            land_ty = (row["land_ty"] or "").strip()
            role = LAND_TY_ROLE.get(land_ty)
            if role is None:
                candidates.append(
                    self._candidate(
                        row["zh"], "未知角色", "MAN.ZH", row["id"],
                        note=f"land_ty={land_ty!r}",
                    )
                )
                continue
            candidates.append(
                self._candidate(
                    row["zh"], role, "MAN.ZH", row["id"],
                    dwid=(row["dwid"] or "").strip(),
                    area_code=(row["area_code"] or "").strip(),
                    xm=row["xm"], has_password=bool((row["mm"] or "").strip()),
                    unit_index=unit_index, area_codes=area_codes,
                    diverged=key in diverged,
                    note=self._same_name_note(man_groups[key], "dwid"),
                )
            )
        for key, row in px_by_acc.items():
            if key in man_by_acc:
                continue
            candidates.append(
                self._candidate(
                    row["pxzh"], "unit", "DW.PXZH", row["id"],
                    dwid=(row["id"] or "").strip(),
                    area_code=(row["area_code"] or "").strip(),
                    name=row["name"], has_password=bool((row["pxmm"] or "").strip()),
                    unit_index=unit_index, area_codes=area_codes,
                    diverged=key in diverged,
                    note=self._same_name_note(px_groups[key], "id"),
                )
            )
        for key, row in ks_by_acc.items():
            if key in man_by_acc or key in px_by_acc:
                continue
            candidates.append(
                self._candidate(
                    row["kszh"], "unit", "DW.KSZH", row["id"],
                    dwid=(row["id"] or "").strip(),
                    area_code=(row["area_code"] or "").strip(),
                    name=row["name"], has_password=bool((row["ksmm"] or "").strip()),
                    unit_index=unit_index, area_codes=area_codes,
                    diverged=key in diverged,
                    note="；".join(
                        item for item in (
                            self._same_name_note(ks_groups[key], "id"),
                            "考试账号，权限口径待定（D10）",
                        ) if item
                    ),
                )
            )

        # ---- 归类 ----
        for cand in candidates:
            if cand["orphan_reason"]:
                cand["bucket"] = "orphan"
            elif cand["account"] in existing:
                cand["bucket"] = "duplicate"
            else:
                cand["bucket"] = "new"
        new = [c for c in candidates if c["bucket"] == "new"]
        dup = [c for c in candidates if c["bucket"] == "duplicate"]
        orphan = [c for c in candidates if c["bucket"] == "orphan"]
        tests = [(c, self._test_hits(c, pxbm_counts)) for c in candidates]
        tests = [(c, hits) for c, hits in tests if hits]

        # ---- 输出 ----
        self._write_new(out_dir / "new_accounts.csv", new)
        self._write_dup(out_dir / "duplicates.csv", dup, existing, bound)
        self._write_diverged(out_dir / "diverged.csv", diverged, man_by_acc, px_by_acc, unit_index)
        self._write_orphans(out_dir / "orphans.csv", orphan)
        self._write_tests(out_dir / "test_accounts.csv", tests)

        self._report(
            man_rows=man_rows,
            px_rows=px_rows,
            ks_rows=ks_rows,
            man_by_acc=man_by_acc,
            px_by_acc=px_by_acc,
            ks_by_acc=ks_by_acc,
            candidates=candidates,
            new=new,
            dup=dup,
            orphan=orphan,
            diverged=diverged,
            case_stats=case_stats,
            tests=tests,
            existing=existing,
            pxbm_counts=pxbm_counts,
            out_dir=out_dir,
        )

    # ------------------------------------------------------------------
    # 读档案库（只读事务）
    # ------------------------------------------------------------------
    def _check_archive(self) -> str:
        if ARCHIVE_ALIAS not in connections:
            raise CommandError(f"缺少档案库连接别名 {ARCHIVE_ALIAS!r}（见 config/settings/base.py）")
        name = str(connections[ARCHIVE_ALIAS].settings_dict.get("NAME") or "")
        if name != ARCHIVE_DB:
            raise CommandError(f"档案库别名指向 {name!r}，只允许 {ARCHIVE_DB!r}")
        return name

    def _read_archive(self, sql: str) -> list[dict]:
        conn = connections[ARCHIVE_ALIAS]
        with conn.cursor() as cur:
            cur.execute("START TRANSACTION READ ONLY")
            try:
                cur.execute(sql)
                cols = [col[0].lower() for col in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
            finally:
                cur.execute("ROLLBACK")

    def _warn_if_archive_partial(self, dw_rows: list[dict]) -> None:
        px = sum(1 for row in dw_rows if (row["pxzh"] or "").strip())
        ks = sum(1 for row in dw_rows if (row["kszh"] or "").strip())
        if len(dw_rows) == DW_BASELINE_ROWS and px == DW_BASELINE_PX and ks == DW_BASELINE_KS:
            return
        self.stdout.write(
            self.style.WARNING(
                f"档案库 dw 与装载基线不一致（行 {len(dw_rows)}/{DW_BASELINE_ROWS}、"
                f"PXZH {px}/{DW_BASELINE_PX}、KSZH {ks}/{DW_BASELINE_KS}）："
                "大表可能仍在装载，本清单的 DW 侧数字与孤儿判定暂不可用"
            )
        )

    # ------------------------------------------------------------------
    # 组装
    # ------------------------------------------------------------------
    @staticmethod
    def _group_rows(rows: list[dict], key: str) -> dict[str, list[dict]]:
        """账号（**精确字符串**，区分大小写）→ 老行列表。

        表按二进制排序规则，与老库 Oracle 的比较口径一致，所以大小写变体是不同账号；
        只有完全同名的多行才归到一组，报告里标「落地时再定」。
        """
        grouped: dict[str, list[dict]] = {}
        for row in sorted(rows, key=lambda item: str(item.get("id") or "")):
            account = (row.get(key) or "").strip()
            if account:
                grouped.setdefault(account, []).append(row)
        return grouped

    @staticmethod
    def _representative(groups: dict[str, list[dict]]) -> dict[str, dict]:
        """每组取老 ID 最小的一行做代表（候选账号只需一条）。"""
        return {account: rows[0] for account, rows in groups.items()}

    def _candidate(
        self,
        account: str,
        role: str,
        source: str,
        old_id: str,
        *,
        dwid: str = "",
        area_code: str = "",
        xm: str = "",
        name: str = "",
        has_password: bool = True,
        unit_index: dict,
        area_codes: set[str],
        diverged: bool = False,
        note: str = "",
    ) -> dict:
        unit_name = ""
        orphan_reason = ""
        if role == "unit":
            if not dwid:
                orphan_reason = "账号无单位ID"
            elif dwid not in unit_index:
                orphan_reason = "单位已不存在（单位主数据无此 dwid）"
            else:
                unit_name = unit_index[dwid][0]
                area_code = area_code or unit_index[dwid][1]
        elif role == "city":
            if not area_code:
                orphan_reason = "地市账号无地区码"
            elif area_codes and area_code not in area_codes:
                orphan_reason = "地区码在单位主数据中不存在"
        elif role == "未知角色":
            orphan_reason = "land_ty 不在四类角色内"
        if not has_password:
            note = (note + "；" if note else "") + "老口令为空，迁移后需重置"
        return {
            "account": account.strip(),
            "role": role,
            "source": source,
            "old_id": old_id,
            "dwid": dwid,
            "area_code": area_code,
            "unit_name": unit_name or name,
            "xm": xm,
            "diverged": diverged,
            "orphan_reason": orphan_reason,
            "note": note,
            "bucket": "",
        }

    @staticmethod
    def _diverged(man_groups: dict, px_groups: dict, ks_groups: dict) -> dict[str, list[str]]:
        """同一账号在不同来源间老口令不一致（只比是否相等，不保留、不输出口令值）。

        判定按账号去重：该账号在任一侧有任意一行口令与其他来源不同即算分叉
        （老系统是二进制比较，大小写不同也算不同口令）。
        """
        result: dict[str, list[str]] = {}
        pairs = (
            ("MAN↔DW.PXZH", "mm", "pxmm"),
            ("MAN↔DW.KSZH", "mm", "ksmm"),
            ("DW.PXZH↔DW.KSZH", "pxmm", "ksmm"),
        )
        groups = {"mm": man_groups, "pxmm": px_groups, "ksmm": ks_groups}
        for account in set(man_groups) | set(px_groups) | set(ks_groups):
            directions = []
            for label, left, right in pairs:
                left_rows, right_rows = groups[left].get(account), groups[right].get(account)
                if not left_rows or not right_rows:
                    continue
                values = {row[left] for row in left_rows} | {row[right] for row in right_rows}
                if len(values) > 1:
                    directions.append(label)
            if directions:
                result[account] = directions
        return result

    @staticmethod
    def _case_stats(man_groups: dict, px_groups: dict) -> dict[str, int]:
        """大小写变体：现在**不再是冲突**（表是二进制比较，两边都能建号），只做统计。

        - `MAN` / `DW.PXZH` 内部各自有几组「只差大小写」的账号；
        - 跨来源有几组：`MAN` 与 `DW` 各有一份、但大小写不同 → 会变成两个独立账号。
        """

        def variant_groups(groups: dict[str, list[dict]]) -> int:
            folded: dict[str, set[str]] = {}
            for account in groups:
                folded.setdefault(account.lower(), set()).add(account)
            return sum(1 for names in folded.values() if len(names) > 1)

        man_lower = {account.lower(): account for account in man_groups}
        cross = sum(
            1 for account in px_groups
            if account.lower() in man_lower and man_lower[account.lower()] != account
        )
        return {
            "MAN": variant_groups(man_groups),
            "DW.PXZH": variant_groups(px_groups),
            "跨来源": cross,
        }

    @staticmethod
    def _same_name_note(rows: list[dict], unit_key: str) -> str:
        """老库完全同名的多行：新库只能建一个账号，绑定哪个单位「落地时再定」。"""
        if len(rows) < 2:
            return ""
        units = {str(row.get(unit_key) or "").strip() for row in rows}
        if len(units) > 1:
            return f"老库同名 {len(rows)} 行、跨 {len(units)} 个单位（落地时再定）"
        return f"老库同名 {len(rows)} 行（落地时再定）"

    def _test_hits(self, cand: dict, pxbm_counts: dict) -> list[str]:
        hits: list[str] = []
        account = cand["account"]
        if TEST_ACCOUNT_RE.search(account):
            hits.append("账号含 test/demo/演示/测试")
        if CS_ACCOUNT_RE.match(account):
            hits.append("账号形如 cs / cs+数字")
        if PINYIN_123_RE.match(account):
            hits.append("账号=拼音+123")
        if cand["xm"] and TEST_NAME_RE.search(cand["xm"]):
            hits.append("姓名为测试/演示")
        if cand["orphan_reason"]:
            hits.append(cand["orphan_reason"])
        if cand["role"] == "unit" and not cand["orphan_reason"]:
            if pxbm_counts.get(cand["dwid"], 0) == 0:
                hits.append("该单位无任何报名数据")
        return hits

    # ------------------------------------------------------------------
    # 写清单
    # ------------------------------------------------------------------
    @staticmethod
    def _write(path: Path, header: list[str], rows: list[list]) -> None:
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerows(rows)

    def _write_new(self, path: Path, rows: list[dict]) -> None:
        self._write(
            path,
            ["账号", "角色", "来源", "老行ID", "单位ID", "单位名称", "地区码", "分叉", "备注"],
            [
                [
                    r["account"], ROLE_LABELS.get(r["role"], r["role"]), r["source"], r["old_id"],
                    r["dwid"], r["unit_name"], r["area_code"], "1" if r["diverged"] else "", r["note"],
                ]
                for r in sorted(rows, key=lambda item: (item["role"], item["account"]))
            ],
        )

    def _write_dup(self, path: Path, rows: list[dict], existing: dict, bound: set) -> None:
        self._write(
            path,
            ["账号", "角色", "来源", "老行ID", "现有用户ID", "现有是否后台", "现有是否有单位/地市绑定"],
            [
                [
                    r["account"], ROLE_LABELS.get(r["role"], r["role"]), r["source"], r["old_id"],
                    existing[r["account"]]["id"],
                    "1" if existing[r["account"]]["is_staff"] else "",
                    "1" if r["account"] in bound else "",
                ]
                for r in rows
            ],
        )

    def _write_diverged(self, path: Path, diverged: dict, man_by_acc: dict, px_by_acc: dict, unit_index: dict) -> None:
        rows = []
        for account in sorted(diverged):
            man = man_by_acc.get(account) or {}
            px = px_by_acc.get(account) or {}
            dwid = (man.get("dwid") or px.get("id") or "").strip()
            unit = unit_index.get(dwid, ("", ""))
            rows.append(
                [
                    man.get("zh") or px.get("pxzh") or "",
                    "、".join(diverged[account]),
                    man.get("id") or "",
                    px.get("id") or "",
                    unit[0],
                    (man.get("area_code") or px.get("area_code") or "").strip(),
                    "MAN 为准",
                ]
            )
        self._write(
            path, ["账号", "分叉方向", "MAN行ID", "DW行ID", "单位名称", "地区码", "迁移取哪份"], rows
        )

    def _write_orphans(self, path: Path, rows: list[dict]) -> None:
        self._write(
            path,
            ["账号", "角色", "来源", "老行ID", "单位ID", "地区码", "原因"],
            [
                [r["account"], ROLE_LABELS.get(r["role"], r["role"]), r["source"], r["old_id"], r["dwid"], r["area_code"], r["orphan_reason"]]
                for r in sorted(rows, key=lambda item: (item["role"], item["account"]))
            ],
        )

    def _write_tests(self, path: Path, rows: list[tuple[dict, list[str]]]) -> None:
        bucket_label = {"new": "将新建", "duplicate": "已重复", "orphan": "孤儿不建"}
        self._write(
            path,
            ["账号", "角色", "来源", "单位名称", "命中规则", "迁移归类"],
            [
                [c["account"], ROLE_LABELS.get(c["role"], c["role"]), c["source"], c["unit_name"], "、".join(hits), bucket_label[c["bucket"]]]
                for c, hits in sorted(rows, key=lambda item: item[0]["account"])
            ],
        )

    # ------------------------------------------------------------------
    # 控制台摘要（不打印任何口令值）
    # ------------------------------------------------------------------
    def _report(self, **kw) -> None:
        man_rows = kw["man_rows"]
        px_rows = kw["px_rows"]
        ks_rows = kw["ks_rows"]
        man_by_acc = kw["man_by_acc"]
        px_by_acc = kw["px_by_acc"]
        ks_by_acc = kw["ks_by_acc"]
        candidates = kw["candidates"]
        new, dup, orphan, diverged, tests = kw["new"], kw["dup"], kw["orphan"], kw["diverged"], kw["tests"]
        existing = kw["existing"]
        pxbm_counts = kw["pxbm_counts"]
        case_stats = kw["case_stats"]
        out = self.stdout

        land_ty_counts: dict[str, int] = {}
        for row in man_rows:
            land_ty = (row["land_ty"] or "").strip()
            land_ty_counts[land_ty] = land_ty_counts.get(land_ty, 0) + 1
        role_counts: dict[str, int] = {}
        for cand in new:
            role_counts[cand["role"]] = role_counts.get(cand["role"], 0) + 1
        orphan_reasons: dict[str, int] = {}
        for cand in orphan:
            orphan_reasons[cand["orphan_reason"]] = orphan_reasons.get(cand["orphan_reason"], 0) + 1
        source_counts: dict[str, int] = {}
        for cand in candidates:
            source_counts[cand["source"]] = source_counts.get(cand["source"], 0) + 1

        out.write("")
        out.write(f"MAN 账号行 {len(man_rows)}：" + "、".join(f"{k} {v}" for k, v in sorted(land_ty_counts.items())))
        out.write(
            f"DW.PXZH {len(px_rows)} 组、DW.KSZH {len(ks_rows)} 组；"
            f"与 MAN 同名 {len(set(px_by_acc) & set(man_by_acc))}（PX）/ "
            f"{len(set(ks_by_acc) & set(man_by_acc))}（KS）；"
            f"仅 DW 新增 {source_counts.get('DW.PXZH', 0)}（PX）+ {source_counts.get('DW.KSZH', 0)}（KS）"
        )
        out.write(f"现有 auth_user {len(existing)} 个，其中与老账号同名 {len(dup)}")
        out.write("")
        out.write(f"1) 将新建账号 {len(new)} 个：" + "、".join(
            f"{ROLE_LABELS.get(role, role)} {count}" for role, count in sorted(role_counts.items(), key=lambda kv: -kv[1])
        ))
        out.write(f"2) 与现有账号重复 {len(dup)} 个")
        out.write(f"3) 分叉 {len(diverged)} 组（迁移取 MAN 的值）")
        out.write(
            f"4) 孤儿 {len(orphan)} 个：" + ("、".join(f"{k} {v}" for k, v in sorted(orphan_reasons.items())) or "无")
        )
        out.write(f"5) 疑似测试号 {len(tests)} 个（仅凭「无报名数据」命中 "
                  f"{sum(1 for _, hits in tests if hits == ['该单位无任何报名数据'])} 个）")
        out.write("")
        out.write("异常：")
        no_pwd = [c for c in candidates if "老口令为空，迁移后需重置" in c["note"]]
        out.write(f"  - 老口令为空 {len(no_pwd)} 个")
        for label, rows, key in (
            ("MAN.ZH", man_rows, "zh"),
            ("DW.PXZH", px_rows, "pxzh"),
            ("DW.KSZH", ks_rows, "kszh"),
        ):
            same = {acc: n for acc, n in self._count(
                (row[key] or "").strip() for row in rows if (row[key] or "").strip()
            ).items() if n > 1}
            if same:
                detail = ""
                if label != "MAN.ZH":
                    in_man = sum(1 for acc in same if acc in man_by_acc)
                    detail = (
                        f"（其中 {len(same) - in_man} 组是 DW 独有新号、"
                        f"{in_man} 组名与 MAN 重复、只留 alias）"
                    )
                out.write(
                    f"  - {label} 完全同名 {len(same)} 组 / {sum(same.values())} 行{detail}："
                    "新库只能建一个账号，绑定哪一行「落地时再定」，不阻塞迁移"
                )
        out.write(
            f"  - 大小写变体（不再是冲突）：MAN {case_stats['MAN']} 组、DW.PXZH "
            f"{case_stats['DW.PXZH']} 组、跨来源 {case_stats['跨来源']} 组；"
            "表是二进制比较、与老库一致，各自独立建号"
        )
        cities = [c for c in candidates if c["role"] == "city"]
        out.write(
            "  - 地市账号地区码：" + "、".join(
                f"{code or '(空)'}×{n}" for code, n in sorted(self._count(c["area_code"] for c in cities).items())
            )
            + "（浙江 11 个地市，多出的需人工指认，见 D9）"
        )
        no_biz = sum(1 for dwid, n in pxbm_counts.items() if n == 0)
        out.write(f"  - 单位主数据 {len(pxbm_counts)} 个单位有报名记录，{no_biz} 个单位 0 条")
        if source_counts.get("DW.KSZH"):
            out.write(f"  - DW.KSZH 独立账号 {source_counts['DW.KSZH']} 个按单位账号处理，角色口径待 D10 定")
        out.write("  - 疑似测试号命中规则：" + "、".join(
            f"{rule} {n}" for rule, n in sorted(
                self._count(hit for _cand, hits in tests for hit in hits).items(),
                key=lambda kv: -kv[1],
            )
        ))
        out.write("")
        out.write(f"清单目录：{kw['out_dir']}")
        for name in ("new_accounts.csv", "duplicates.csv", "diverged.csv", "orphans.csv", "test_accounts.csv"):
            out.write(f"  - {name}")
        out.write(self.style.WARNING("--dry-run：未建账号、未写任何 zh/mm"))

    @staticmethod
    def _count(values) -> dict:
        result: dict[str, int] = {}
        for value in values:
            result[value] = result.get(value, 0) + 1
        return result
