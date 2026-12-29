"""宜搭 D943（科目）/ 8D65（合格证）只读迁入（迁移演练第二步）。

数据来源：`pull_dumps.py` 用 `yida data query form` 全量拉下来的 NDJSON（本地不入库）。
本命令只写演练库，幂等：证书按身份证、科目按唯一约束去重。

三类特征（D943）：
1. **培训证来源老科目**：`证书编号`(lolgjaqs) 非空 → `kind=prev`，`prev_cert_no` 记老证号
2. **换证科目**：`证书编号`/`合格证编号`/`专业类别` 皆空但 `专业名称` 有值 → `kind=renew`，无类别
3. **24 年后新规则发证**：`合格证编号`(lzqp9p9q) 与 `专业类别`(lzqkbb34) 皆非空 → `kind=cert`，带类别

8D65 是现行合格证主表（含 A/B 类子表），先落证书与 `kind=cert` 科目，D943 再按身份证挂科目。
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.enrollment import legacy_major
from apps.enrollment.models import Certificate, CertificateSubject, new_id

D943 = {
    "xm": "textField_loghhv50",
    "sfzhm": "textField_logkj5y4",
    "major": "textField_lol5numh",
    "cert_no": "textField_lolgjaqs",
    "hgz_no": "textField_lzqp9p9q",
    "category": "textField_lzqkbb34",
    "renew_date": "dateField_lubcg8sf",
    "issue_date": "dateField_lolgjaqo",
    "unit": "textField_logkj5xz",
    "area": "textField_logkj5y0",
}
D8D65 = {
    "xm": "textField_loghhv50",
    "sfzhm": "textField_logkj5y4",
    "hgz_no": "textField_ltn1dw0m",
    "cert_no": "textField_ltn1dw0l",
    "issue_date": "dateField_lolgjaqo",
    "state": "selectField_lolgjaqt",
    "unit": "textField_logkj5xz",
    "area": "textField_logkj5y0",
    "table": "tableField_lolhb68u",
}
SUB = {
    "major": "selectField_lolhb68x",
    "cat_a": "selectField_lzqrty1n",
    "cat_b": "selectField_lzqrty1o",
    "date_a": "dateField_lzqgth0q",
    "date_b": "dateField_lzqli2ga",
    "revoke_a": "dateField_lzqi57kb",
    "revoke_b": "dateField_lzqi57kc",
}
REVOKED_WORDS = ("撤", "作废", "注销")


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


def _category(value: str) -> str:
    """专业类别归一：`A`/`A类`/`a` 一律记 A，`B` 类同理，其他原样截短。"""
    text = (value or "").strip()
    for flag in ("A", "B"):
        if text.upper().startswith(flag):
            return flag
    return text[:8]


def _date(value):
    text = _text(value)[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date() if text else None
    except ValueError:
        return None


def _dt(value):
    return timezone.make_aware(datetime.combine(value, datetime.min.time())) if value else None


def _rows(path: Path):
    """支持两种本地转储：单文件 NDJSON，或分片目录（`shards/*/00001.json`）。"""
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


class Command(BaseCommand):
    help = "宜搭 D943 / 8D65 只读迁入证书科目（只写演练库）"

    def add_arguments(self, parser):
        parser.add_argument("--d943", default="_legacy_tmp/yida/pages/D943/shards")
        parser.add_argument("--d8d65", default="_legacy_tmp/yida/pages/8D65/shards")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--samples", type=int, default=4)
        parser.add_argument("--batch-size", type=int, default=2000)

    def handle(self, *args, **options):
        if settings.DATABASES["default"]["NAME"] == "sxh_pxbm":
            raise CommandError("禁止对生产库 sxh_pxbm 写入，只能对演练库执行")

        base = Path(settings.BASE_DIR)
        d943_path, d8d65_path = base / options["d943"], base / options["d8d65"]
        for path in (d943_path, d8d65_path):
            if not path.exists():
                raise CommandError(f"缺少本地转储 {path}，先跑 _legacy_tmp/yida/pull_dumps.py")

        self.batch_size = options["batch_size"]
        self.limit = options["samples"]
        self.skips: dict[str, list[str]] = defaultdict(list)
        self.skip_counts: Counter = Counter()
        self.stats: Counter = Counter()

        certs = self._load_certs()
        numbers = {value: key for key, (_, value) in certs.items() if value}
        seen: set[tuple] = set()

        # ---------- 8D65：现行合格证主表 ----------
        planned_certs: list[Certificate] = []
        pending: list[dict] = []
        for row in _rows(d8d65_path):
            self.stats["8D65 行"] += 1
            sfzhm = _text(row.get(D8D65["sfzhm"])).upper()
            hgz = _text(row.get(D8D65["hgz_no"]))
            if len(sfzhm) != 18:
                self._skip("8D65 身份证不合法", f"{_text(row.get(D8D65['xm']))} {sfzhm!r}")
                continue
            if not hgz:
                self._skip("8D65 缺合格证编号", sfzhm)
                continue
            key = ("8D65", sfzhm, hgz)
            if key in seen:
                self._skip("8D65 重复行（分片重叠）", f"{sfzhm} {hgz}")
                continue
            seen.add(key)
            self.stats["8D65 唯一行"] += 1
            owner = numbers.get(hgz)
            if owner and owner != sfzhm:
                self._skip("8D65 合格证编号与他人冲突", f"{sfzhm} {hgz}")
                continue
            if sfzhm in certs:
                current = certs[sfzhm][1]
                if hgz and current != hgz and not numbers.get(hgz):
                    self.stats["8D65 修正合格证编号"] += 1
                    planned_certs.append((sfzhm, hgz))
            else:
                planned_certs.append((sfzhm, hgz))
                certs[sfzhm] = ("", hgz)
            numbers[hgz] = sfzhm
            subjects = row.get(D8D65["table"]) or []
            if not isinstance(subjects, list):
                subjects = []
            for item in subjects:
                data = item.get("rowData") or item
                major = _text(data.get(SUB["major"]))
                if not major:
                    self._skip("8D65 子表无专业名称", f"{sfzhm} {hgz}")
                    continue
                for kind_cat, state_key, date_key, revoke_key in (
                    ("A", SUB["cat_a"], SUB["date_a"], SUB["revoke_a"]),
                    ("B", SUB["cat_b"], SUB["date_b"], SUB["revoke_b"]),
                ):
                    state = _text(data.get(state_key))
                    issued = _date(data.get(date_key)) or _date(row.get(D8D65["issue_date"]))
                    revoke = _date(data.get(revoke_key))
                    if not (state or issued or revoke):
                        continue
                    pending.append(
                        {
                            "sfzhm": sfzhm,
                            "kind": CertificateSubject.KIND_CERT,
                            "kmm": major,
                            "category": kind_cat,
                            "hgz_no": hgz,
                            "issued_at": _dt(issued),
                            "state": (
                                CertificateSubject.STATE_REVOKED
                                if revoke or any(w in state for w in REVOKED_WORDS)
                                else CertificateSubject.STATE_ISSUED
                            ),
                            "legacy_major": "",
                        }
                    )

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("[dry-run] 只统计 8D65，不写库"))
        else:
            self._apply_certs(planned_certs)
            certs = self._load_certs()
            self._apply_subjects(pending, certs)

        # ---------- D943：科目行 ----------
        d943_pending: list[dict] = []
        for row in _rows(d943_path):
            self.stats["D943 行"] += 1
            sfzhm = _text(row.get(D943["sfzhm"])).upper()
            major = _text(row.get(D943["major"]))
            cert_no = _text(row.get(D943["cert_no"]))
            hgz = _text(row.get(D943["hgz_no"]))
            category = _text(row.get(D943["category"]))
            if len(sfzhm) != 18:
                self._skip("D943 身份证不合法", f"{_text(row.get(D943['xm']))} {sfzhm!r}")
                continue
            if not major:
                self._skip("D943 无专业名称", f"{sfzhm} 证书编号={cert_no!r}")
                continue
            key = (
                "D943",
                sfzhm,
                major,
                cert_no,
                hgz,
                category,
                _text(row.get(D943["renew_date"])),
                _text(row.get(D943["issue_date"])),
            )
            if key in seen:
                self._skip("D943 重复行（分片重叠）", f"{sfzhm} {major}")
                continue
            seen.add(key)
            self.stats["D943 唯一行"] += 1
            if cert_no:
                kind, prev_no = CertificateSubject.KIND_PREV, cert_no
                if hgz and category:
                    self.stats["D943 老科目同时带新证编号"] += 1
            elif hgz and category:
                kind, prev_no = CertificateSubject.KIND_CERT, ""
            elif not hgz and not category:
                kind, prev_no = CertificateSubject.KIND_RENEW, ""
            else:
                self._skip(
                    "D943 特征不全（编号/类别只有其一）",
                    f"{sfzhm} {major} 合格证={hgz!r} 类别={category!r}",
                )
                continue
            if sfzhm not in certs:
                if hgz and not numbers.get(hgz):
                    d943_pending.append({"new_cert": True, "sfzhm": sfzhm, "hgz_no": hgz, "xm": _text(row.get(D943["xm"]))})
                    certs[sfzhm] = ("", hgz)
                    numbers[hgz] = sfzhm
                else:
                    self._skip("D943 无主证书且无可用合格证编号", f"{sfzhm} {major}")
                    continue
            d943_pending.append(
                {
                    "sfzhm": sfzhm,
                    "kind": kind,
                    "kmm": major,
                    "category": _category(category) if kind == CertificateSubject.KIND_CERT else "",                    "prev_cert_no": prev_no,
                    "hgz_no": hgz,
                    "issued_at": _dt(_date(row.get(D943["issue_date"])) or _date(row.get(D943["renew_date"]))),
                    "state": CertificateSubject.STATE_ISSUED,
                    "legacy_major": major if kind == CertificateSubject.KIND_PREV else "",
                }
            )

        if not options["dry_run"]:
            new_certs = [p for p in d943_pending if p.get("new_cert")]
            self._apply_certs([(p["sfzhm"], p["hgz_no"]) for p in new_certs])
            certs = self._load_certs()
            self._apply_subjects([p for p in d943_pending if not p.get("new_cert")], certs)

        self._report(options["dry_run"])

    # ------------------------------------------------------------------
    def _load_certs(self) -> dict[str, tuple[str, str]]:
        return {
            sfzhm: (pk, number)
            for sfzhm, pk, number in Certificate.objects.values_list("sfzhm", "id", "hgz_no")
        }

    def _apply_certs(self, planned) -> None:
        """新建证书；已有证书只允许把合格证编号改成宜搭口径。"""
        existing = set(Certificate.objects.values_list("sfzhm", flat=True))
        creates, updates = [], []
        for item in planned:
            sfzhm, hgz = item if isinstance(item, tuple) else (item["sfzhm"], item["hgz_no"])
            if sfzhm in existing:
                updates.append((sfzhm, hgz[:32]))
            else:
                existing.add(sfzhm)
                creates.append(
                    Certificate(
                        id=new_id(), sfzhm=sfzhm, hgz_no=hgz[:32], cert_no=hgz[:32],
                        source=Certificate.SOURCE_LEGACY, note="宜搭迁入",
                    )
                )
        for index in range(0, len(creates), self.batch_size):
            Certificate.objects.bulk_create(
                creates[index : index + self.batch_size], ignore_conflicts=True,
                batch_size=self.batch_size,
            )
        for sfzhm, hgz in updates:
            Certificate.objects.filter(sfzhm=sfzhm).exclude(hgz_no=hgz).update(hgz_no=hgz)

    def _apply_subjects(self, pending: list[dict], certs: dict) -> None:
        objects = []
        for item in pending:
            cert = certs.get(item["sfzhm"])
            if not cert:
                self._skip("科目无主证书", f"{item['sfzhm']} {item['kmm']}")
                continue
            self.stats[f"科目待落 {item['kind']}"] += 1
            objects.append(
                CertificateSubject(
                    certificate_id=cert[0],
                    kind=item["kind"],
                    prev_cert_no=(item.get("prev_cert_no") or "")[:32],
                    km_code="",
                    kmm=item["kmm"][:60],
                    category=(item.get("category") or "")[:8],
                    legacy_major=(item.get("legacy_major") or "")[:60],
                    state=item["state"],
                    source=CertificateSubject.SOURCE_LEGACY,
                    issued_at=item.get("issued_at") or timezone.now(),
                    deprecated=(
                        legacy_major.is_deprecated(item["kmm"])
                        if item["kind"] == CertificateSubject.KIND_PREV
                        else False
                    ),
                )
            )
        before = {k: CertificateSubject.objects.filter(kind=k).count() for k in ("cert", "prev", "renew")}
        for index in range(0, len(objects), self.batch_size):
            CertificateSubject.objects.bulk_create(
                objects[index : index + self.batch_size], ignore_conflicts=True,
                batch_size=self.batch_size,
            )
        for kind, count in before.items():
            after = CertificateSubject.objects.filter(kind=kind).count()
            self.stats[f"科目新增 {kind}"] += after - count

    def _skip(self, reason: str, detail: str) -> None:
        self.skip_counts[reason] += 1
        bucket = self.skips[reason]
        if len(bucket) < self.limit:
            bucket.append(detail)

    def _report(self, dry_run: bool) -> None:
        self.stdout.write("[去] " + " / ".join(f"{k} {v}" for k, v in self.stats.items() if "行" in k))
        self.stdout.write(
            f"[核对] 8D65 去重后 {self.stats.get('8D65 唯一行', 0)} 行（接口 totalCount 31,424）；"
            f"D943 去重后 {self.stats.get('D943 唯一行', 0)} 行（接口 totalCount 169,621）"
        )
        self.stdout.write("[落地] " + " / ".join(f"{k} {v}" for k, v in self.stats.items() if k.startswith("科目")))
        for kind in ("cert", "prev", "renew"):
            intended = self.stats.get(f"科目待落 {kind}", 0)
            created = self.stats.get(f"科目新增 {kind}", 0)
            self.stdout.write(
                f"    {kind}：待落 {intended}，新增 {created}，已存在或重复 {intended - created}"
            )
        for key, value in self.stats.items():
            if key.startswith("8D65 修正"):
                self.stdout.write(f"[修正] {key}：{value}")
        total_skips = sum(self.skip_counts.values())
        self.stdout.write(f"[跳过] 合计 {total_skips} 行")
        for reason, count in self.skip_counts.most_common():
            self.stdout.write(f"    · {reason}：{count}")
            for detail in self.skips[reason]:
                self.stdout.write(f"        - {detail}")
        if not dry_run:
            self.stdout.write(
                f"[库内] 证书 {Certificate.objects.count()} / 科目 "
                + " ".join(f"{k}={CertificateSubject.objects.filter(kind=k).count()}" for k in ("cert", "renew", "prev", "hgz_old", "sgz"))
            )
