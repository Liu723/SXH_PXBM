"""老证书（培训证）只读查询模型。

数据来源：staging 的 `legacy_row`（源表 PXZ_INFO）+ `legacy_blob`（照片外置文件）。
由 `manage.py legacy_cert_build` 一次性加工生成，业务侧只读，不回写老库、不回写 staging。

口径（与方案 §4.4 / 业务确认前先按此实现）：
- 流水号 = PXZ_INFO.XH（1..23375，培训证号 PXZZH 的后 6 位同号）
- 年度次 = PXZ_INFO.YYYY_DJC，形如 2019.01
- 专业类别 = PXZ_INFO.KMM1（KMM2..KMM5 在源库全为空）
- 变更类型 = 沿用老系统 `ks2/WEB-INF/jsp/xhchange/` 的枚举（changeSq.jsp / changeGl.jsp /
  dyPxzForChange.jsp）：man 人员流动、man2 人员流动（换证）、dw 单位整体变更、
  dw2 单位整体变更（换证）、bb 遗失补办、ps 破损换新；数据取自 CHANGE_EXPORT_SGZ.CTY
  （老系统写入的同一套中文标签），台账缺失但 PXZ_INFO.CHANGE1..6 有文本时按文本推定
- 打印状态 = SGZ_DY_HI.IS_DY（按人员 U_ID 归并，取最新 DY_T）——待业务确认
"""

from django.db import models


class LegacyCertificate(models.Model):
    """培训证老证书一行。"""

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

    # 打印状态取值
    PRINT_DONE = "已打印"
    PRINT_UNDONE = "未打印"
    PRINT_NONE = "无记录"

    source_table = models.CharField("源表", max_length=64, default="PXZ_INFO")
    # ROWID 大小写敏感，必须二进制排序规则（同 legacy_row 的教训）
    source_rowid = models.CharField(
        "源 ROWID", max_length=32, db_collation="utf8mb4_bin", unique=True
    )

    train_cert_no = models.CharField("培训证号", max_length=64, unique=True)
    work_cert_no = models.CharField("上岗证号", max_length=32, blank=True, default="")
    serial_no = models.PositiveIntegerField("培训证流水号", db_index=True)
    year_term = models.CharField("年度次", max_length=16, db_index=True)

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

    # 照片只存引用：文件在 LEGACY_BLOB_DIR/<object_key>
    photo_sha256 = models.CharField("照片 sha256", max_length=64, blank=True, default="")
    photo_mime = models.CharField("照片 MIME", max_length=32, blank=True, default="")
    photo_key = models.CharField("照片对象键", max_length=255, blank=True, default="")
    photo_size = models.PositiveIntegerField("照片字节数", null=True, blank=True)

    built_at = models.DateTimeField("生成时间", auto_now=True)

    class Meta:
        db_table = "legacy_certificate"
        verbose_name = "老证书（培训证）"
        verbose_name_plural = "老证书（培训证）"
        ordering = ["-serial_no"]
        indexes = [
            models.Index(fields=["region_name", "-serial_no"], name="idx_lc_region_serial"),
            models.Index(fields=["person_name", "region_name"], name="idx_lc_name_region"),
            models.Index(fields=["org_name"], name="idx_lc_org"),
            models.Index(fields=["issue_date"], name="idx_lc_issue"),
        ]

    def __str__(self):
        return f"{self.train_cert_no} {self.person_name}"
