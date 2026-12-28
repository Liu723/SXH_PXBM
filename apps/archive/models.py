"""老证书（老库三代）只读查询模型。

数据来源：staging 的 `legacy_row` / `legacy_blob`，由 `manage.py legacy_cert_build` 加工生成。
业务侧只读，不回写老库、不回写 staging。宜搭 2024 后新合格证（hgz_yida）不在本表。

三代定义（方案 §4.2.5）：
- `hgz_legacy` 旧合格证  2007–2017  `HGZ_INFO`，证号 `HGZ_BH`（9 位），无培训证号
- `sgz`        上岗证    2019 前    `SGZ_DY_HI` + `SGZ_DY_PAGE1~4`，证号 `MAN.SGZ_BH`（`PAGE1.ZH` 同步）
- `pxz`        培训证    2019–2024  `PXZ_INFO`，证号 `PXZZH`

证号三代号段互不相通，唯一约束为 `(cert_generation, cert_no)`，不能跨代唯一。

口径：
- 变更类型沿用老系统 `ks2/WEB-INF/jsp/xhchange/` 枚举：man 人员流动、man2 人员流动（换证）、
  dw 单位整体变更、dw2 单位整体变更（换证）、bb 遗失补办、ps 破损换新
- 打印状态：pxz 取 `SGZ_DY_HI.IS_DY`（按 U_ID 归并）、sgz 取自身 `IS_DY`、
  hgz_legacy 无打印台账 → 无记录（**整体口径待业务确认**）
"""

from django.db import models


class LegacyCertificate(models.Model):
    """老库证书一行（三代合并）。"""

    GEN_HGZ_LEGACY = "hgz_legacy"
    GEN_SGZ = "sgz"
    GEN_PXZ = "pxz"

    # 顺序即「代际新老」顺序，rank 用于排序与「同一人最新一代加粗」
    GENERATION_CHOICES = [
        (GEN_HGZ_LEGACY, "旧合格证"),
        (GEN_SGZ, "上岗证"),
        (GEN_PXZ, "培训证"),
    ]
    GENERATION_RANK = {GEN_HGZ_LEGACY: 1, GEN_SGZ: 2, GEN_PXZ: 3}

    # 变更类型：老系统 ks2/xhchange 枚举（码 -> 页面标签），顺序与 changeGl.jsp 一致
    CHANGE_ENUM = [
        ("man", "人员流动"),
        ("man2", "人员流动（换证）"),
        ("dw", "单位整体变更"),
        ("dw2", "单位整体变更（换证）"),
        ("bb", "遗失补办"),
        ("ps", "破损换新"),
    ]

    CHANGE_NONE = "无变更"
    CHANGE_FLOW = "人员流动"
    CHANGE_FLOW_RENEW = "人员流动（换证）"
    CHANGE_WHOLE = "单位整体变更"
    CHANGE_WHOLE_RENEW = "单位整体变更（换证）"
    CHANGE_REISSUE = "遗失补办"
    CHANGE_DAMAGED = "破损换新"

    PRINT_DONE = "已打印"
    PRINT_UNDONE = "未打印"
    PRINT_NONE = "无记录"

    cert_generation = models.CharField(
        "证书版本", max_length=16, choices=GENERATION_CHOICES, default=GEN_PXZ
    )
    generation_rank = models.PositiveSmallIntegerField("代际序", db_index=True, default=0)

    source_table = models.CharField("源表", max_length=64)
    # ROWID 大小写敏感，必须二进制排序规则
    source_rowid = models.CharField("源 ROWID", max_length=32, db_collation="utf8mb4_bin")

    # 本代证号：HGZ_BH / SGZ_BH / PXZZH；三代号段不互通，与 cert_generation 一起唯一
    cert_no = models.CharField("证书编号", max_length=64, default="")
    work_cert_no = models.CharField("上岗证号", max_length=32, blank=True, default="")
    serial_no = models.PositiveIntegerField("流水号", default=0, db_index=True)
    year_term = models.CharField("年度次", max_length=16, blank=True, default="", db_index=True)

    person_name = models.CharField("姓名", max_length=64)
    gender = models.CharField("性别", max_length=8, blank=True, default="")
    id_card = models.CharField("身份证号", max_length=32, db_index=True)
    person_uid = models.CharField("人员 U_ID", max_length=36, blank=True, default="")

    unit_id = models.CharField("单位 ID", max_length=36, blank=True, default="")
    org_name = models.CharField("单位名称", max_length=255, blank=True, default="")
    region_code = models.CharField("地区编码", max_length=8, blank=True, default="")
    region_name = models.CharField("地区", max_length=32, db_index=True)

    issue_date = models.DateField("发证日期", null=True, blank=True)
    renew_date = models.DateField("换证日期", null=True, blank=True)

    subject_category = models.CharField("专业类别", max_length=200, blank=True, default="")

    change_type = models.CharField("变更类型", max_length=32, db_index=True, default=CHANGE_NONE)
    change_detail = models.TextField("变更记录", blank=True, default="")
    print_status = models.CharField("打印状态", max_length=16, db_index=True, default=PRINT_NONE)
    print_at = models.DateTimeField("打印时间", null=True, blank=True)

    # 照片只存引用：文件在 LEGACY_BLOB_DIR/<object_key>（目前仅培训证有照片）
    photo_sha256 = models.CharField("照片 sha256", max_length=64, blank=True, default="")
    photo_mime = models.CharField("照片 MIME", max_length=32, blank=True, default="")
    photo_key = models.CharField("照片对象键", max_length=255, blank=True, default="")
    photo_size = models.PositiveIntegerField("照片字节数", null=True, blank=True)

    built_at = models.DateTimeField("生成时间", auto_now=True)

    class Meta:
        db_table = "legacy_certificate"
        verbose_name = "老证书（老库三代）"
        verbose_name_plural = "老证书（老库三代）"
        ordering = ["generation_rank", "-issue_date", "cert_no"]
        constraints = [
            # 三代号段不跨代唯一；老库存在「不同人共用同一证号」，故同一人同证号才唯一
            models.UniqueConstraint(
                fields=["cert_generation", "cert_no", "id_card"],
                name="uniq_legacy_cert_gen_no_person",
            ),
            models.UniqueConstraint(
                fields=["source_table", "source_rowid"], name="uniq_legacy_cert_source"
            ),
        ]
        indexes = [
            models.Index(fields=["generation_rank", "region_name"], name="idx_lc_gen_region"),
            models.Index(fields=["region_name", "cert_no"], name="idx_lc_region_certno"),
            models.Index(fields=["person_name", "region_name"], name="idx_lc_name_region"),
            models.Index(fields=["org_name"], name="idx_lc_org"),
            models.Index(fields=["issue_date"], name="idx_lc_issue"),
        ]

    def __str__(self):
        return f"{self.get_cert_generation_display()} {self.cert_no} {self.person_name}"
