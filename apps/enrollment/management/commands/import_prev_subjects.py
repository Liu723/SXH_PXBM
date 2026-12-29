"""把上一版培训证（老库 `pxz` 培训证）灌成继续教育候选科目行。

口径与宜搭 D943「证书编号」字段一致：该字段存的是上一版培训证编号，
一个单元格里可能塞多个专业（顿号分隔）。本命令读 `archive.legacy_certificate`
里 `cert_generation='pxz'` 的行，按 `services.import_prev_subjects` 落库：

- 老专业按 `legacy_major.normalize_major` 映射成现行专业名，原写法留在 `legacy_major`；
- 新标准已取消 / 识别不了的科目不入库、不进候选；
- 只写演练库/本地库时使用；正式切换按同一口径从宜搭 D943 迁入。

用法：
    python manage.py import_prev_subjects --limit 200
    python manage.py import_prev_subjects --limit 50 --dry-run
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.archive.models import LegacyCertificate
from apps.enrollment import legacy_major, services


class Command(BaseCommand):
    help = "从 archive.legacy_certificate（pxz 培训证）灌入上一版培训证科目行"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200, help="最多取多少条老培训证")
        parser.add_argument("--dry-run", action="store_true", help="只打印将要写入的科目，不落库")

    def handle(self, *args, **options):
        if settings.DATABASES["default"]["NAME"] == "sxh_pxbm":
            raise CommandError("禁止对生产库 sxh_pxbm 写入，只能对演练库执行")

        rows = list(
            LegacyCertificate.objects.filter(cert_generation=LegacyCertificate.GEN_PXZ)
            .exclude(cert_no="")
            .order_by("-issue_date")[: options["limit"]]
        )
        if not rows:
            self.stdout.write("没有可迁入的 pxz 培训证行（先跑 legacy_cert_build）")
            return

        persons = [
            {
                "sfzhm": row.id_card,
                "xm": row.person_name,
                "prev_cert_no": row.cert_no,
                "dwm": row.org_name,
                "dwid": row.unit_id,
                "area_code": row.region_code,
                "area_name": row.region_name,
                "issue_date": row.issue_date.isoformat() if row.issue_date else "",
                "subjects": row.subject_category,
            }
            for row in rows
        ]

        if options["dry_run"]:
            mapped = 0
            deprecated = 0
            skipped = 0
            for person in persons:
                for major in legacy_major.split_majors(person["subjects"]):
                    names = legacy_major.normalize_major(major)
                    if names:
                        mapped += 1  # 一条培训证科目一行，目标科目在报名时自选
                        self.stdout.write(
                            f"  {person['sfzhm']} {person['xm']} {person['prev_cert_no']} "
                            f"{major} → 目标可选：{'、'.join(names)}"
                        )
                    elif legacy_major.is_deprecated(major):
                        deprecated += 1
                        self.stdout.write(
                            f"  {person['sfzhm']} {person['xm']} {major} → 新标准已取消，"
                            "落库打标记、不进候选"
                        )
                    else:
                        skipped += 1
                        self.stdout.write(
                            f"  {person['sfzhm']} {person['xm']} {major} → （未识别，跳过）"
                        )
            self.stdout.write(
                self.style.WARNING(
                    f"[dry-run] 培训证 {len(persons)} 条，可迁入科目 {mapped} 行，"
                    f"已取消 {deprecated} 个（落库打标记、不进候选），未识别 {skipped} 个"
                )
            )
            return

        result = services.import_prev_subjects(persons)
        self.stdout.write(
            self.style.SUCCESS(
                f"迁入完成：人数 {result['people']}，新增科目 {result['created']}"
                f"（其中已取消 {result['deprecated']}），已存在 {result['existing']}，"
                f"跳过 {result['skipped']}"
            )
        )
        for error in result["errors"][:10]:
            self.stdout.write(self.style.WARNING(f"  {error}"))
