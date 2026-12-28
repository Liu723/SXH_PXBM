"""构建老证书读模型：staging（legacy_row / legacy_blob） -> legacy_certificate。

用法：
    python manage.py legacy_cert_build              # 全量重建（先清空读模型）
    python manage.py legacy_cert_build --limit 200  # 小样本试跑
    python manage.py legacy_cert_build --dry-run    # 只统计来源行数，不写库

只读 staging、只写本库 legacy_certificate；不要在生产库 sxh_pxbm 上跑构建。
"""

from django.core.management.base import BaseCommand
from django.db import connection

from apps.archive.services import build

SOURCE_SQL = "SELECT COUNT(*) FROM legacy_row WHERE source_table = 'PXZ_INFO'"


class Command(BaseCommand):
    help = "由老库 staging 生成老证书读模型 legacy_certificate（可重复执行，全量重建）"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=None, help="只构建前 N 条（试跑）")
        parser.add_argument("--batch-size", type=int, default=500, help="每批写入行数")
        parser.add_argument("--dry-run", action="store_true", help="只统计来源行数，不写库")

    def handle(self, *args, **opts):
        database = connection.settings_dict["NAME"]
        self.stdout.write(f"目标库：{database}")

        with connection.cursor() as cur:
            cur.execute(SOURCE_SQL)
            source_rows = cur.fetchone()[0]

        self.stdout.write(f"staging PXZ_INFO 行数：{source_rows}")
        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run：未写入读模型"))
            return

        if database == "sxh_pxbm":
            raise SystemExit("拒绝在生产库 sxh_pxbm 上构建读模型，请改用演练库")

        def progress(done):
            self.stdout.write(f"  已写入 {done} 行…")

        stats = build(limit=opts["limit"], batch_size=opts["batch_size"], progress=progress)

        self.stdout.write(f"写入完成：{stats['rows']} 行（跳过 {stats['skipped']} 行）")
        self.stdout.write(f"带照片：{stats['photos']} 行")
        self.stdout.write(f"变更台账命中：{stats['change_ledger']} 个证号")
        self.stdout.write(f"打印台账覆盖：{stats['print_ledger']} 人")
        self.stdout.write("地区分布：" + "，".join(
            f"{k} {v}" for k, v in sorted(stats["region"].items(), key=lambda kv: -kv[1])
        ))
        self.stdout.write("变更类型：" + "，".join(
            f"{k} {v}" for k, v in sorted(stats["change_type"].items(), key=lambda kv: -kv[1])
        ))
        self.stdout.write("打印状态：" + "，".join(
            f"{k} {v}" for k, v in sorted(stats["print_status"].items(), key=lambda kv: -kv[1])
        ))
        self.stdout.write(self.style.SUCCESS("老证书读模型构建完成"))
