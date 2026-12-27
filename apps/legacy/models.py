"""老库镜像/归档的 staging 模型。

只做"原样搬运"，不做业务清洗；带业务含义的落表（person / certificate /
certificate_subject 等）在 M2 由这些 staging 数据加工生成。
"""

from django.db import models


class LegacyRow(models.Model):
    """一行 Oracle 记录的 JSON 镜像，按源表 + ROWID 幂等。"""

    SRC_MAX = 64
    RID_MAX = 32

    source_table = models.CharField("源表", max_length=SRC_MAX)
    # ROWID 是大小写敏感的 base64 字母表（AaBb…），必须用二进制排序规则，
    # 否则 utf8mb4_0900_ai_ci 下 'AAd' 与 'AAD' 判为同一值，唯一键会把不同行吞掉。
    source_rowid = models.CharField("源 ROWID", max_length=RID_MAX, db_collation="utf8mb4_bin")
    row_hash = models.CharField("行内容 sha256", max_length=64)
    payload = models.JSONField("行数据")
    batch_no = models.PositiveIntegerField("批次号", default=0)
    extracted_at = models.DateTimeField("抽取时间", auto_now_add=True)

    class Meta:
        db_table = "legacy_row"
        verbose_name = "老库行镜像"
        verbose_name_plural = "老库行镜像"
        constraints = [
            models.UniqueConstraint(
                fields=["source_table", "source_rowid"], name="uniq_legacy_row"
            )
        ]
        indexes = [
            models.Index(fields=["source_table"], name="idx_legacy_row_table"),
        ]

    def __str__(self):
        return f"{self.source_table}@{self.source_rowid}"


class LegacyBlob(models.Model):
    """BLOB/大字段旁路存储。

    storage=db   -> data 列存原始字节（staging 与小表验证用）
    storage=oss  -> data 为空，object_key 指向 OSS（生产建议路线）
    storage=fs   -> data 为空，object_key 指向受控文件系统路径
    """

    STORAGE_DB = "db"
    STORAGE_OSS = "oss"
    STORAGE_FS = "fs"
    STORAGE_CHOICES = [
        (STORAGE_DB, "数据库内联"),
        (STORAGE_OSS, "对象存储 OSS"),
        (STORAGE_FS, "文件系统"),
    ]

    source_table = models.CharField("源表", max_length=64)
    source_rowid = models.CharField("源 ROWID", max_length=32, db_collation="utf8mb4_bin")
    column_name = models.CharField("源列", max_length=64)
    byte_size = models.PositiveIntegerField("字节数")
    sha256 = models.CharField("内容 sha256", max_length=64)
    mime = models.CharField("MIME", max_length=64, blank=True, default="")
    storage = models.CharField(
        "存储方式", max_length=8, choices=STORAGE_CHOICES, default=STORAGE_DB
    )
    object_key = models.CharField("对象键/路径", max_length=255, blank=True, default="")
    data = models.BinaryField("内容", null=True, blank=True)
    extracted_at = models.DateTimeField("抽取时间", auto_now_add=True)

    class Meta:
        db_table = "legacy_blob"
        verbose_name = "老库大字段"
        verbose_name_plural = "老库大字段"
        constraints = [
            models.UniqueConstraint(
                fields=["source_table", "source_rowid", "column_name"],
                name="uniq_legacy_blob",
            )
        ]
        indexes = [
            models.Index(fields=["source_table"], name="idx_legacy_blob_table"),
            models.Index(fields=["sha256"], name="idx_legacy_blob_sha"),
        ]

    def __str__(self):
        return f"{self.source_table}.{self.column_name}@{self.source_rowid} ({self.byte_size}B)"


class LegacyEtlState(models.Model):
    """断点表：每张源表一行。"""

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "待抽取"),
        (STATUS_RUNNING, "抽取中"),
        (STATUS_DONE, "已完成"),
        (STATUS_FAILED, "失败"),
    ]

    source_table = models.CharField("源表", max_length=64, unique=True)
    status = models.CharField(
        "状态", max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    last_rowid = models.CharField("已处理到的 ROWID", max_length=32, blank=True, default="")
    rows_total = models.PositiveIntegerField("源表总行数", null=True, blank=True)
    rows_done = models.PositiveIntegerField("已抽取行数", default=0)
    blobs_done = models.PositiveIntegerField("已抽取大字段数", default=0)
    blob_bytes = models.BigIntegerField("已抽取字节数", default=0)
    batch_count = models.PositiveIntegerField("已完成批次数", default=0)
    queued_total = models.BigIntegerField("预估待抽取字节", null=True, blank=True)
    started_at = models.DateTimeField("开始时间", null=True, blank=True)
    finished_at = models.DateTimeField("完成时间", null=True, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)
    note = models.CharField("备注", max_length=255, blank=True, default="")

    class Meta:
        db_table = "legacy_etl_state"
        verbose_name = "老库 ETL 断点"
        verbose_name_plural = "老库 ETL 断点"

    def __str__(self):
        return f"{self.source_table} [{self.status}] {self.rows_done}/{self.rows_total or '?'}"
