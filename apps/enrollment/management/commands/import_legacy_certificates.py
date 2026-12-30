"""老库三代老证 → 新证书模型（迁移演练第一步）。

口径（四代）：

| 老库代际 | 新科目代际 `kind` | 证号落点 | 参与换证 / 出证 |
|---|---|---|---|
| 旧合格证 `hgz_legacy` | `hgz_old` | `hgz_no` / `cert_no` | 否（只留档） |
| 上岗证 `sgz` | `sgz` | `hgz_no` / `cert_no` | 否（只留档） |
| 培训证 `pxz` | `prev` | `prev_cert_no`（老证号） | 是（继续教育候选） |
| 现行合格证（宜搭 8D65） | `cert` / `renew` | `hgz_no` | 是（第二步迁入） |

一个人只建一张 `Certificate`：取该人**最新一代**的非空证号作为 `hgz_no`；
每一代老证各落科目行（`kind` 区分代际、`source=legacy`），一个人可以同时有
旧合格证 / 上岗证 / 培训证三组科目。

只写演练库；`--dry-run` 只统计不落库。幂等：证书按身份证去重、科目按唯一约束去重。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.archive.models import LegacyCertificate
from apps.enrollment import legacy_major
from apps.enrollment.models import Certificate, CertificateSubject, new_id

GEN_KIND = {
    LegacyCertificate.GEN_HGZ_LEGACY: CertificateSubject.KIND_HGZ_OLD,
    LegacyCertificate.GEN_SGZ: CertificateSubject.KIND_SGZ,
    LegacyCertificate.GEN_PXZ: CertificateSubject.KIND_PREV,
}
GEN_LABEL = dict(LegacyCertificate.GENERATION_CHOICES)
GEN_ORDER = (
    LegacyCertificate.GEN_PXZ,
    LegacyCertificate.GEN_SGZ,
    LegacyCertificate.GEN_HGZ_LEGACY,
)

FIELDS = (
    "id",
    "cert_generation",
    "generation_rank",
    "cert_no",
    "person_name",
    "id_card",
    "unit_id",
    "org_name",
    "region_code",
    "region_name",
    "issue_date",
    "subject_category",
    "photo_key",
)


class Command(BaseCommand):
    help = "老库三代老证（旧合格证 / 上岗证 / 培训证）迁入新证书与科目模型（只写演练库）"

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=2000)
        parser.add_argument("--dry-run", action="store_true", help="只统计与核对，不落库")
        parser.add_argument("--samples", type=int, default=5, help="每类失败样本打印条数")

    def handle(self, *args, **options):
        if settings.DATABASES["default"]["NAME"] == "sxh_pxbm":
            raise CommandError("禁止对生产库 sxh_pxbm 写入，只能对演练库执行")

        batch_size = options["batch_size"]
        sample_limit = options["samples"]
        rows_by_gen: Counter = Counter()
        skip_by_gen: Counter = Counter()
        skip_reasons: Counter = Counter()
        samples: dict[str, list[str]] = defaultdict(list)

        def record_skip(reason: str, detail: str, gen: str = "") -> None:
            skip_reasons[reason] += 1
            if gen:
                skip_by_gen[gen] += 1
            bucket = samples[reason]
            if len(bucket) < sample_limit:
                bucket.append(detail)

        # ---------- 第一步：按人聚合（一次全量扫描，不再逐人回查） ----------
        persons: dict[str, dict] = {}
        photos = Counter()
        blob_dir = Path(settings.LEGACY_BLOB_DIR)

        queryset = (
            LegacyCertificate.objects.values(*FIELDS)
            .order_by("id_card", "-generation_rank", "cert_no")
            .iterator(chunk_size=5000)
        )
        for row in queryset:
            gen = row["cert_generation"]
            rows_by_gen[gen] += 1
            sfzhm = (row["id_card"] or "").strip().upper()
            cert_no = (row["cert_no"] or "").strip()
            if not sfzhm or len(sfzhm) != 18:
                record_skip(
                    "身份证不合法",
                    f"{GEN_LABEL.get(gen, gen)} {row['person_name']} {sfzhm!r}",
                    gen,
                )
                continue
            if not cert_no:
                record_skip("缺证号", f"{GEN_LABEL.get(gen, gen)} {row['person_name']} {sfzhm}", gen)
                continue
            if row["photo_key"]:
                photos["有照片引用"] += 1
                if (blob_dir / row["photo_key"]).exists():
                    photos["照片文件存在"] += 1

            person = persons.setdefault(
                sfzhm,
                {
                    "xm": row["person_name"] or "",
                    "dwid": row["unit_id"] or "",
                    "dwm": row["org_name"] or "",
                    "area_code": row["region_code"] or "",
                    "area_name": row["region_name"] or "",
                    "numbers": {},
                    "rows": [],
                    "issue_dates": [],
                },
            )
            if gen not in person["numbers"]:
                person["numbers"][gen] = cert_no
            person["rows"].append((gen, cert_no, row["subject_category"] or "", row["issue_date"]))
            if row["issue_date"]:
                person["issue_dates"].append(row["issue_date"])

        number_owner = dict(Certificate.objects.values_list("hgz_no", "sfzhm"))
        planned: list[dict] = []
        for sfzhm, person in persons.items():
            chosen = next(
                (person["numbers"][gen] for gen in GEN_ORDER if person["numbers"].get(gen)), ""
            )
            if not chosen:
                record_skip("无可用证号", sfzhm)
                continue
            owner = number_owner.get(chosen)
            if owner and owner != sfzhm:
                record_skip(
                    "证号已被占用（老库不同人共用同一证号）",
                    f"{sfzhm} {person['xm']} {chosen}",
                )
                continue
            number_owner[chosen] = sfzhm
            planned.append({"sfzhm": sfzhm, "hgz_no": chosen, **person})

        self.stdout.write(
            f"[去] 老库行数 {sum(rows_by_gen.values())}："
            + " / ".join(f"{GEN_LABEL.get(g, g)} {n}" for g, n in sorted(rows_by_gen.items()))
        )
        self.stdout.write(
            f"[聚合] 去重人员 {len(persons)}，可落证 {len(planned)}，跳过 {sum(skip_reasons.values())} 条"
        )

        if options["dry_run"]:
            self._dump_skips(skip_reasons, samples, skip_by_gen)
            self._dump_photos(photos)
            self.stdout.write(self.style.WARNING("[dry-run] 未写库"))
            return

        # ---------- 第二步：落证书 ----------
        existing = set(Certificate.objects.values_list("sfzhm", flat=True))
        to_create = [p for p in planned if p["sfzhm"] not in existing]
        for index in range(0, len(to_create), batch_size):
            chunk = to_create[index : index + batch_size]
            Certificate.objects.bulk_create(
                [
                    Certificate(
                        id=new_id(),
                        xm=(p["xm"] or "")[:32],
                        sfzhm=p["sfzhm"],
                        dwid=(p["dwid"] or "")[:36],
                        dwm=(p["dwm"] or "")[:300],
                        area_code=(p["area_code"] or "")[:2],
                        area_name=(p["area_name"] or "")[:36],
                        # 老库只有单一单位：主体与从业先取同值，从业侧待宜搭字段覆盖
                        practice_unit_name=(p["dwm"] or "")[:300],
                        practice_area_code=(p["area_code"] or "")[:2],
                        practice_area_name=(p["area_name"] or "")[:36],
                        hgz_no=p["hgz_no"][:32],
                        cert_no=p["hgz_no"][:32],
                        source=Certificate.SOURCE_LEGACY,
                        first_issued_at=self._as_dt(min(p["issue_dates"])) if p["issue_dates"] else None,
                        note="老库三代迁入",
                    )
                    for p in chunk
                ],
                ignore_conflicts=True,
                batch_size=batch_size,
            )

        cert_ids: dict[str, str] = {}
        for index in range(0, len(planned), batch_size):
            chunk = [p["sfzhm"] for p in planned[index : index + batch_size]]
            cert_ids.update(Certificate.objects.filter(sfzhm__in=chunk).values_list("sfzhm", "id"))

        counts_before = {
            kind: CertificateSubject.objects.filter(kind=kind).count() for kind in GEN_KIND.values()
        }

        # ---------- 第三步：落科目（批量，唯一约束去重） ----------
        pending: list[CertificateSubject] = []
        intended = Counter()
        rows_without_subject = 0
        for sfzhm, person in persons.items():
            cert_id = cert_ids.get(sfzhm)
            if not cert_id:
                continue
            for gen, row_cert_no, raw_category, issue_date in person["rows"]:
                names = legacy_major.split_majors(raw_category)
                if not names:
                    rows_without_subject += 1
                    record_skip("无专业名称", f"{GEN_LABEL.get(gen, gen)} {sfzhm} {row_cert_no}")
                    continue
                kind = GEN_KIND[gen]
                for name in names:
                    intended[kind] += 1
                    pending.append(
                        CertificateSubject(
                            certificate_id=cert_id,
                            kind=kind,
                            prev_cert_no=(
                                row_cert_no if kind == CertificateSubject.KIND_PREV else ""
                            ),
                            km_code="",
                            kmm=name[:60],
                            category="",
                            legacy_major=name[:60],
                            state=CertificateSubject.STATE_ISSUED,
                            source=CertificateSubject.SOURCE_LEGACY,
                            issued_at=self._as_dt(issue_date),
                            deprecated=(
                                legacy_major.is_deprecated(name)
                                if kind == CertificateSubject.KIND_PREV
                                else False
                            ),
                        )
                    )

        for index in range(0, len(pending), batch_size):
            CertificateSubject.objects.bulk_create(
                pending[index : index + batch_size], ignore_conflicts=True, batch_size=batch_size
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"[落地] 新证书 {len(to_create)}（库内合计 {Certificate.objects.count()}）"
                f" / 科目待落 {len(pending)}"
            )
        )
        for kind in GEN_KIND.values():
            after = CertificateSubject.objects.filter(kind=kind).count()
            created = after - counts_before[kind]
            self.stdout.write(
                f"    科目 {kind}：待落 {intended[kind]}，本次新增 {created}，"
                f"已存在或重复 {intended[kind] - created}（库内 {after}）"
            )
        self._dump_skips(skip_reasons, samples, skip_by_gen)
        self._dump_photos(photos)
        if rows_without_subject:
            self.stdout.write(
                f"[缺口] {rows_without_subject} 条老证没有专业名称，只落证书不落科目"
            )
        self._verify()

    # ------------------------------------------------------------------
    def _as_dt(self, value):
        if not value:
            return timezone.now()
        return timezone.make_aware(datetime.combine(value, datetime.min.time()))

    def _dump_skips(self, reasons: Counter, samples: dict, by_gen: Counter | None = None) -> None:
        if by_gen:
            self.stdout.write(
                "[跳过] 按代际："
                + " / ".join(f"{GEN_LABEL.get(g, g)} {n}" for g, n in sorted(by_gen.items()))
            )
        if not reasons:
            self.stdout.write("[跳过] 无")
            return
        for reason, count in reasons.most_common():
            self.stdout.write(f"[跳过] {reason}：{count} 条")
            for detail in samples.get(reason, []):
                self.stdout.write(f"    · {detail}")

    def _dump_photos(self, photos: Counter) -> None:
        self.stdout.write(
            f"[照片] 老证照片引用 {photos['有照片引用']} 条，文件存在 {photos['照片文件存在']} 条"
        )

    def _verify(self) -> None:
        self.stdout.write("[核对] 按代际比对（老库行数 → 新库科目数）：")
        for gen, kind in GEN_KIND.items():
            old_rows = LegacyCertificate.objects.filter(cert_generation=gen).count()
            new_rows = CertificateSubject.objects.filter(kind=kind).count()
            self.stdout.write(
                f"    {GEN_LABEL.get(gen, gen)}：{old_rows} → {new_rows}"
                + ("（一致或缺科目已单列）" if new_rows else "（缺口）")
            )
        self.stdout.write(
            f"    证书 {Certificate.objects.count()} / 人员去重 "
            f"{Certificate.objects.values('sfzhm').distinct().count()}"
        )
