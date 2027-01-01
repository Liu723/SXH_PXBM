"""培训报名（M4 第一段：报名 → 审核）。

分两层：

1. **老表 1:1 兼容层**（`PXBM` / `PXBM_PHOTO` / `PXBM_YYYY`）
   列名、宽度、枚举全部照抄 Oracle `SGZ2` 数据字典（2026-12-29 只读导出
   `all_tab_columns` + `all_col_comments`），Django 侧只做类型映射，不改语义。
   这样老库数据可以直接灌进来，老系统的读写口径也不会踩空。

2. **新域外围表**（`enroll_*`）
   老表没有「退回」「材料明细」「审核依据」「操作审计」这些位，新增外围表承接；
   发证编号生成属 M5，这里只把 `cert_state` / `cert_no` 两个动作位留空占位。

枚举口径（来自老表列注释，实测分布见 docs）：
- `pxbm.zt`    0=已报名，1=单位已回复，2=协会已核定通过
- `pxbm_photo.zt` 0=未审核，1=审核通过，2=审核不通过
- 报名扩展状态机 draft → submitted →（returned → submitted）→ approved，
  与老 `zt` 的映射写在 `apps/enrollment/services.py`，不在模型里硬编。
"""

from __future__ import annotations

import json
import uuid

from django.conf import settings
from django.db import models


def new_id() -> str:
    """36 位主键，与老系统 ID 同宽（老系统用 GUID 字符串）。"""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# 老表 1:1 兼容层
# ---------------------------------------------------------------------------
class PxbmBatch(models.Model):
    """`PXBM_YYYY` 培训报名年（批次）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    yyyy = models.CharField("年度", max_length=4, null=True, blank=True, default="")
    djc = models.CharField("第几次：01,02,...", max_length=2, null=True, blank=True, default="")
    t1 = models.DateTimeField("培训报名时段1", null=True, blank=True)
    t2 = models.DateTimeField("培训报名时段2", null=True, blank=True)
    bz = models.CharField("备注", max_length=300, null=True, blank=True, default="")
    addt = models.DateTimeField("添加时间", null=True, blank=True)
    allow_pr = models.CharField("是否允许检测机构打印培训名单", max_length=1, null=True, blank=True, default="")
    ks_tz = models.BinaryField("考试通知内容（word）", null=True, blank=True)
    allow_disp_kstz = models.CharField("是否允许单位看到考试通知", max_length=1, null=True, blank=True, default="")
    move_n = models.IntegerField("照片迁移次数", null=True, blank=True)

    class Meta:
        db_table = "pxbm_yyyy"
        verbose_name = "培训报名年"
        verbose_name_plural = "培训报名年"

    def __str__(self) -> str:
        return f"{self.yyyy or ''}-{self.djc or ''}"


class PxbmRegistration(models.Model):
    """`PXBM` 培训报名数据（每年一次，照片在 `PXBM_PHOTO`）。

    53 列全部保留：新系统只写入其中的报名核心列，其余列留给老库数据与后续阶段。
    `zt` 由状态机维护，不直接由页面改。
    """

    ZT_REGISTERED = "0"
    ZT_UNIT_REPLIED = "1"
    ZT_APPROVED = "2"
    ZT_CHOICES = [
        (ZT_REGISTERED, "已报名"),
        (ZT_UNIT_REPLIED, "单位已回复"),
        (ZT_APPROVED, "协会已核定通过"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    mid = models.CharField("pxbm_yyyy 的主键", max_length=36, null=True, blank=True, default="")
    yyyy = models.CharField("年度", max_length=4, null=True, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, null=True, blank=True, default="")
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, null=True, blank=True, default="")
    xb = models.CharField("性别", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    age2 = models.IntegerField("报名时年龄", null=True, blank=True)
    sgz_bh = models.CharField("上岗证编号", max_length=6, null=True, blank=True, default="")
    pxzzh = models.CharField("培训证证号", max_length=36, null=True, blank=True, default="")
    xl_code = models.CharField("学历代码", max_length=2, null=True, blank=True, default="")
    xl = models.CharField("学历", max_length=60, null=True, blank=True, default="")
    zc_code = models.CharField("职称代码", max_length=2, null=True, blank=True, default="")
    zc = models.CharField("职称", max_length=36, null=True, blank=True, default="")
    zy = models.CharField("专业", max_length=60, null=True, blank=True, default="")
    area_code = models.CharField("地区代码（报名时）", max_length=2, null=True, blank=True, default="")
    area_name = models.CharField("地区（报名时）", max_length=36, null=True, blank=True, default="")
    dwid = models.CharField("单位ID（报名时）", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名（报名时）", max_length=300, null=True, blank=True, default="")
    # 单位两套口径（老表没有的列，同 `unit` 外键一样属新系统补列）：
    # 上面 `dwid/dwm/area_*` 是**主体机构**（报名时的账号绑定单位），
    # 下面三个是**从业机构**（人员真实工作单位，宜搭 8D65 从业机构字段导入后覆盖）。
    # 地市协会看报名/编班/考试一律按 `practice_area_code` 收敛。
    practice_unit_name = models.CharField(
        "从业机构名称（报名时）", max_length=300, null=True, blank=True, default=""
    )
    practice_area_code = models.CharField(
        "从业机构地区代码（报名时）", max_length=2, null=True, blank=True, default=""
    )
    practice_area_name = models.CharField(
        "从业机构地区名称（报名时）", max_length=36, null=True, blank=True, default=""
    )
    unit = models.ForeignKey(
        "Unit",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="unit_id",
        related_name="registrations",
        verbose_name="主体机构主数据",
    )
    km_code = models.CharField("科目代码", max_length=2, null=True, blank=True, default="")
    kmm = models.CharField("科目名", max_length=60, null=True, blank=True, default="")
    is_fp = models.CharField("是否分批", max_length=1, null=True, blank=True, default="0")
    is_zs = models.CharField("是否住宿", max_length=1, null=True, blank=True, default="0")
    addt = models.DateTimeField("报名时间", null=True, blank=True)
    notify_id = models.CharField("通知ID", max_length=36, null=True, blank=True, default="")
    class_id = models.CharField("班级ID（协会核定后有值）", max_length=36, null=True, blank=True, default="")
    zt = models.CharField(
        "状态", max_length=1, choices=ZT_CHOICES, null=True, blank=True, default=ZT_REGISTERED
    )
    is_real_px = models.CharField("是否实际参加培训", max_length=1, null=True, blank=True, default="0")
    bz = models.CharField("备注", max_length=200, null=True, blank=True, default="")
    ks_yyyy = models.CharField("同科目同单位不及格考试年度", max_length=4, null=True, blank=True, default="")
    kscj_id = models.CharField("KSGL_KSCJ_PXZ.id", max_length=36, null=True, blank=True, default="")
    # 老列 NUMBER 未定精度，这里按 6 位整数 + 2 位小数落 DECIMAL(8,2)，够放分数
    fs = models.DecimalField("理论培训分数", max_digits=8, decimal_places=2, null=True, blank=True)
    fs2 = models.DecimalField("实际操作分数", max_digits=8, decimal_places=2, null=True, blank=True)
    kq = models.CharField("考勤", max_length=1, null=True, blank=True, default="0")
    jg = models.CharField("理论培训结果", max_length=1, null=True, blank=True, default="0")
    op_zt = models.CharField("实际操作结果", max_length=1, null=True, blank=True, default="0")
    real_op = models.CharField("实际操作内容", max_length=100, null=True, blank=True, default="")
    real_op_dwid = models.CharField("实际操作单位ID", max_length=36, null=True, blank=True, default="")
    real_op_t = models.DateTimeField("实际操作时间", null=True, blank=True)
    imp_ty = models.CharField("导入类型", max_length=1, null=True, blank=True, default="")
    is_cjtj = models.CharField("是否用于成绩统计", max_length=1, null=True, blank=True, default="")
    is_use = models.CharField("is_use", max_length=1, null=True, blank=True, default="")
    change_t = models.DateTimeField("变更时间", null=True, blank=True)
    bz2 = models.CharField("导入备注", max_length=300, null=True, blank=True, default="")
    down_n = models.IntegerField("down_n", null=True, blank=True)
    allow_deal_to_pxz = models.CharField("allow_deal_to_pxz", max_length=1, null=True, blank=True, default="")
    r_jg = models.CharField("地区协会抽验结果", max_length=1, null=True, blank=True, default="0")
    is_up = models.CharField("is_up", max_length=1, null=True, blank=True, default="")
    is_hit = models.CharField("is_hit", max_length=1, null=True, blank=True, default="")
    plan_id = models.CharField("plan_id", max_length=36, null=True, blank=True, default="")
    p_bj = models.CharField("p_bj", max_length=1, null=True, blank=True, default="")
    is_confirm = models.CharField("is_confirm", max_length=1, null=True, blank=True, default="")
    # 新系统补列（老表没有）：已批准的「人员删除申请」只打标记，不物理删，
    # 报名/成绩/证书的历史链路才能继续查。
    del_flag = models.CharField(
        "删除标记（新系统补列）", max_length=1, null=True, blank=True, default="0"
    )
    del_at = models.DateTimeField("删除时间（新系统补列）", null=True, blank=True)

    class Meta:
        db_table = "pxbm"
        verbose_name = "培训报名数据"
        verbose_name_plural = "培训报名数据"
        indexes = [
            models.Index(fields=["dwid", "yyyy"], name="idx_pxbm_dw_yyyy"),
            models.Index(fields=["sfzhm"], name="idx_pxbm_sfzhm"),
        ]

    def __str__(self) -> str:
        return f"{self.xm or ''} {self.kmm or ''}".strip()


class PxbmPhoto(models.Model):
    """`PXBM_PHOTO` 报名照片，主键即人员 `u_id`（同一次培训报名照片公用）。"""

    ZT_PENDING = "0"
    ZT_PASSED = "1"
    ZT_REJECTED = "2"
    ZT_CHOICES = [
        (ZT_PENDING, "未审核"),
        (ZT_PASSED, "审核通过"),
        (ZT_REJECTED, "审核不通过"),
    ]

    TY_ADDU_PX = "addu_px"
    TY_ADDU_KS = "addu_ks"
    TY_PXBM = "pxbm"
    TY_KSBM = "ksbm"

    id = models.CharField("主键（人员ID）", max_length=36, primary_key=True, default=new_id)
    xm = models.CharField("姓名", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    area_code = models.CharField("地区代码（报名时）", max_length=2, null=True, blank=True, default="")
    area_name = models.CharField("地区名称（报名时）", max_length=32, null=True, blank=True, default="")
    dwid = models.CharField("单位id（报名时）", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名称（报名时）", max_length=300, null=True, blank=True, default="")
    photo = models.BinaryField("照片内容", null=True, blank=True)
    # 新系统补列（老表没有）：老库 45368 张照片合计约 486 MB，全部塞进 BLOB 列
    # 会让演练库膨胀且备份变慢，故迁入时外置——只记 `photo_key`（指向
    # `settings.LEGACY_BLOB_DIR` 下 `LegacyBlob.object_key` 的相对路径）与 MIME。
    # `photo` 列保留：小图/新上传仍可直接入库，读取时 BLOB 优先、其次按 key 取文件。
    photo_key = models.CharField(
        "照片文件键（新系统补列）", max_length=255, null=True, blank=True, default=""
    )
    photo_mime = models.CharField(
        "照片MIME（新系统补列）", max_length=60, null=True, blank=True, default=""
    )
    zt = models.CharField(
        "照片审核状态", max_length=1, choices=ZT_CHOICES, null=True, blank=True, default=ZT_PENDING
    )
    addt = models.DateTimeField("照片提交时间", null=True, blank=True)
    ty = models.CharField("类型", max_length=32, null=True, blank=True, default=TY_PXBM)
    edit_t = models.DateTimeField("修改时间", null=True, blank=True)

    class Meta:
        db_table = "pxbm_photo"
        verbose_name = "培训报名照片"
        verbose_name_plural = "培训报名照片"

    def __str__(self) -> str:
        return f"{self.xm or ''} 照片"


class Man(models.Model):
    """`MAN` 人员库（57 列 1:1 兼容层，一人多条历史原样保留，不去重）。

    列名与枚举照老库；**宽度**说明：staging 只导了列名没导出 `all_tab_columns`，
    所以共用列（与 `pxbm` 同名）沿用 `pxbm` 的字典宽度（`xm/xb/xl/zc/zy/sfzhm`
    等），MAN 独有列按 `legacy_row(MAN)` 6.4 万行实测最大值向上取档，宁宽不窄，
    避免截断；类型按实测判定（`YYYY-MM-DD` 走日期、纯数字走整数）。

    这张表是人（不是报名）：同一个人可以有多条（历史/重入），导入命令不做去重，
    业务侧按身份证取「最新有效」一条（`import_yida_practice_units` 即如此）。
    没有 BLOB 列，无需外置。
    """

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    mid = models.CharField("单位人员序号ID", max_length=36, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    xh = models.IntegerField("序号", null=True, blank=True)
    xm = models.CharField("姓名", max_length=32, null=True, blank=True, default="")
    xb = models.CharField("性别", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    csrq = models.DateTimeField("出生日期", null=True, blank=True)
    area_code = models.CharField("地区代码", max_length=2, null=True, blank=True, default="")
    tel_move = models.CharField("移动电话", max_length=32, null=True, blank=True, default="")
    xl = models.CharField("学历", max_length=60, null=True, blank=True, default="")
    xl_code = models.CharField("学历代码", max_length=2, null=True, blank=True, default="")
    xl_get_year = models.CharField("学历取得年度", max_length=4, null=True, blank=True, default="")
    xl_zy = models.CharField("学历专业", max_length=32, null=True, blank=True, default="")
    zc = models.CharField("职称", max_length=36, null=True, blank=True, default="")
    zc_code = models.CharField("职称代码", max_length=2, null=True, blank=True, default="")
    zc_get_year = models.CharField("职称取得年度", max_length=4, null=True, blank=True, default="")
    zc_zy = models.CharField("职称专业", max_length=32, null=True, blank=True, default="")
    zc_zsh = models.CharField("职称证书号", max_length=32, null=True, blank=True, default="")
    zy = models.CharField("专业", max_length=60, null=True, blank=True, default="")
    zy_code = models.CharField("专业代码", max_length=2, null=True, blank=True, default="")
    gzx = models.CharField("工作岗位", max_length=16, null=True, blank=True, default="")
    gznx = models.IntegerField("工作年限", null=True, blank=True)
    byxx = models.CharField("毕业学校", max_length=16, null=True, blank=True, default="")
    by_t = models.DateTimeField("毕业时间", null=True, blank=True)
    from_f = models.CharField("数据来源", max_length=64, null=True, blank=True, default="")
    add_ty = models.CharField("添加类型", max_length=8, null=True, blank=True, default="")
    addt = models.DateTimeField("添加时间", null=True, blank=True)
    add_self = models.CharField("是否自己添加", max_length=2, null=True, blank=True, default="0")
    zh = models.CharField("登录账号", max_length=32, null=True, blank=True, default="")
    mm = models.CharField("登录密码", max_length=32, null=True, blank=True, default="")
    sgz_bh = models.CharField("上岗证编号", max_length=6, null=True, blank=True, default="")
    sgz_n = models.IntegerField("上岗证次数", null=True, blank=True)
    fzrq = models.DateTimeField("发证日期", null=True, blank=True)
    hzrq = models.DateTimeField("换证日期", null=True, blank=True)
    hzrq2 = models.DateTimeField("换证日期2", null=True, blank=True)
    pxzxh = models.IntegerField("培训证序号", null=True, blank=True)
    px_fzrq = models.DateTimeField("培训证发证日期", null=True, blank=True)
    px_hzrq = models.DateTimeField("培训证换证日期", null=True, blank=True)
    px_hzrq2 = models.DateTimeField("培训证换证日期2", null=True, blank=True)
    play_hzrq1 = models.CharField("换证年月1", max_length=8, null=True, blank=True, default="")
    play_hzrq2 = models.CharField("换证年月2", max_length=8, null=True, blank=True, default="")
    is_have_pxz = models.CharField("是否有培训证", max_length=2, null=True, blank=True, default="0")
    is_jc = models.CharField("是否检测人员", max_length=2, null=True, blank=True, default="0")
    is_lock = models.CharField("是否锁定", max_length=2, null=True, blank=True, default="0")
    is_may_del = models.CharField("是否可删", max_length=2, null=True, blank=True, default="0")
    is_edit = models.CharField("是否可改", max_length=2, null=True, blank=True, default="0")
    is_member = models.CharField("是否会员", max_length=2, null=True, blank=True, default="0")
    is_sub_com = models.CharField("是否分包单位", max_length=2, null=True, blank=True, default="0")
    is_zj_sl = models.CharField("是否直接受理", max_length=2, null=True, blank=True, default="0")
    ksbm_mp = models.CharField("考试报名密码标记", max_length=2, null=True, blank=True, default="0")
    ksbm_mp2 = models.CharField("考试报名密码标记2", max_length=8, null=True, blank=True, default="")
    land_ty = models.CharField("登录类型", max_length=4, null=True, blank=True, default="")
    mycx = models.CharField("mycx", max_length=2, null=True, blank=True, default="")
    sh_result = models.CharField("审核结果", max_length=2, null=True, blank=True, default="0")
    not_sl_hgz = models.CharField("不发合格证", max_length=2, null=True, blank=True, default="0")
    change_n = models.IntegerField("变更次数", null=True, blank=True)
    # 新系统补列：删除只打标记不物理删（与 pxbm.del_flag 同口径）
    del_flag = models.CharField(
        "删除标记（新系统补列）", max_length=1, null=True, blank=True, default="0"
    )
    del_at = models.DateTimeField("删除时间（新系统补列）", null=True, blank=True)

    class Meta:
        db_table = "man"
        verbose_name = "人员库"
        verbose_name_plural = "人员库"
        indexes = [
            models.Index(fields=["sfzhm"], name="idx_man_sfzhm"),
            models.Index(fields=["dwid"], name="idx_man_dwid"),
        ]

    def __str__(self) -> str:
        return f"{self.xm or ''} {self.sfzhm or ''}".strip()


class ManKm(models.Model):
    """`MAN_KM` 人员-科目关系（15 列 1:1 兼容，老库 54,026 行）。

    老系统锁定/解锁/撤销科目都改这张表，并另写 `MAN_LOCK_KM_HI` / `MAN_DEL_KM_HI`。
    新系统补 `del_flag` / `del_at`：撤销科目只打标记，不物理删（老系统是 delete）。
    """

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    kmcode = models.CharField("科目代码", max_length=2, null=True, blank=True, default="")
    km_from = models.CharField("科目来源", max_length=32, null=True, blank=True, default="")
    sgz_bh = models.CharField("上岗证编号", max_length=32, null=True, blank=True, default="")
    sgz_km_id = models.CharField("上岗证科目ID", max_length=36, null=True, blank=True, default="")
    hgz_bh = models.CharField("合格证编号", max_length=32, null=True, blank=True, default="")
    hgz_id = models.CharField("合格证ID", max_length=36, null=True, blank=True, default="")
    addt = models.DateTimeField("生成时间", null=True, blank=True)
    ty = models.CharField("类型", max_length=32, null=True, blank=True, default="pxz")
    mid = models.CharField("mid", max_length=36, null=True, blank=True, default="")
    xh = models.IntegerField("序号", null=True, blank=True)
    cudwid = models.CharField("cudwid", max_length=36, null=True, blank=True, default="")
    is_lock = models.CharField("是否锁定", max_length=1, null=True, blank=True, default="0")
    del_flag = models.CharField(
        "撤销标记（新系统补列）", max_length=1, null=True, blank=True, default="0"
    )
    del_at = models.DateTimeField("撤销时间（新系统补列）", null=True, blank=True)

    class Meta:
        db_table = "man_km"
        verbose_name = "人员科目"
        verbose_name_plural = "人员科目"
        indexes = [
            models.Index(fields=["u_id"], name="idx_mankm_uid"),
        ]

    def __str__(self) -> str:
        return f"{self.u_id} {self.kmcode}"


class ManLockKmHi(models.Model):
    """`MAN_LOCK_KM_HI` 人员科目锁定/解锁历史（列/宽度照 SGZ2 数据字典）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=36, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, null=True, blank=True, default="")
    yy = models.CharField("原因", max_length=300, null=True, blank=True, default="")
    kms = models.CharField("科目", max_length=300, null=True, blank=True, default="")
    addt = models.DateTimeField("操作时间", null=True, blank=True)
    ty = models.CharField("类型：0解锁 1锁定", max_length=1, null=True, blank=True, default="")

    class Meta:
        db_table = "man_lock_km_hi"
        verbose_name = "人员科目锁定解锁历史"
        verbose_name_plural = "人员科目锁定解锁历史"


class ManDelKmHi(models.Model):
    """`MAN_DEL_KM_HI` 人员科目撤销历史（列/宽度照 SGZ2 数据字典）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=36, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, null=True, blank=True, default="")
    yy = models.CharField("原因", max_length=300, null=True, blank=True, default="")
    kms = models.CharField("科目", max_length=300, null=True, blank=True, default="")
    addt = models.DateTimeField("撤销时间", null=True, blank=True)

    class Meta:
        db_table = "man_del_km_hi"
        verbose_name = "人员科目撤销历史"
        verbose_name_plural = "人员科目撤销历史"


class ManBaseinfoEditHi(models.Model):
    """`MAN_BASEINFO_EDIT_HI` 人员基本信息修改历史（列/宽度照 SGZ2 数据字典）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=36, null=True, blank=True, default="")
    xb = models.CharField("性别", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    addt = models.DateTimeField("修改时间", null=True, blank=True)
    old_nr = models.CharField("修改前内容", max_length=1000, null=True, blank=True, default="")

    class Meta:
        db_table = "man_baseinfo_edit_hi"
        verbose_name = "人员基本信息修改历史"
        verbose_name_plural = "人员基本信息修改历史"


class DwMember(models.Model):
    """`DW_MEMBER` 会员单位（列/宽度照 SGZ2 数据字典，老库 362 行）。

    新系统补 `del_flag` / `del_at`：删除此会员只打标记，不物理删。
    """

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    name = models.CharField("单位名称", max_length=300, null=True, blank=True, default="")
    post_code = models.CharField("邮编", max_length=32, null=True, blank=True, default="")
    area_code = models.CharField("地区代码", max_length=2, null=True, blank=True, default="")
    area_name = models.CharField("地区名称", max_length=36, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    xh = models.IntegerField("excel行号", null=True, blank=True)
    n = models.IntegerField("用name查的数量", null=True, blank=True)
    n2 = models.IntegerField("用name+area_code查的数量", null=True, blank=True)
    addt = models.DateTimeField("添加时间", null=True, blank=True)
    del_flag = models.CharField(
        "删除标记（新系统补列）", max_length=1, null=True, blank=True, default="0"
    )
    del_at = models.DateTimeField("删除时间（新系统补列）", null=True, blank=True)

    class Meta:
        db_table = "dw_member"
        verbose_name = "会员单位"
        verbose_name_plural = "会员单位"


# ---------------------------------------------------------------------------
# 新域外围表
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 主数据：科目 / 单位 / 地市账号地区
# ---------------------------------------------------------------------------
class Subject(models.Model):
    """科目主数据（报名、编班、换证的下拉都取这里）。

    两代科目同一张表：
    - `cert`：现行合格证 10 个科目，`sort_order` 按业务给定顺序 1–10；
    - `training`：上一版培训证 10 个老科目，`maps_to` 指向可换成的合格证科目；
      `deprecated=True`（05 建筑智能化系统工程质量检测）已取消，不进换证候选。

    历史自由文本仍保留在 `pxbm.kmm` 与证书科目行里，本表只约束**新填**的选项。
    """

    GEN_CERT = "cert"
    GEN_TRAINING = "training"
    GEN_CHOICES = [(GEN_CERT, "合格证科目"), (GEN_TRAINING, "培训证科目")]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    code = models.CharField("科目代码", max_length=2)
    name = models.CharField("科目名称", max_length=60)
    generation = models.CharField(
        "科目代际", max_length=8, choices=GEN_CHOICES, default=GEN_CERT
    )
    sort_order = models.PositiveSmallIntegerField("排序", default=0)
    deprecated = models.BooleanField("新标准已取消", default=False)
    maps_to = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="mapped_from",
        verbose_name="可换成的合格证科目",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_subject"
        verbose_name = "科目主数据"
        verbose_name_plural = "科目主数据"
        ordering = ["generation", "sort_order", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["generation", "code"], name="uniq_subject_gen_code"
            )
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def label(self) -> str:
        return f"{self.name}（已取消）" if self.deprecated else self.name

    @classmethod
    def cert_subjects(cls):
        """现行合格证科目（按业务顺序，排除已取消）。"""
        return cls.objects.filter(generation=cls.GEN_CERT, deprecated=False).order_by(
            "sort_order", "code"
        )

    @classmethod
    def training_subjects(cls):
        return cls.objects.filter(generation=cls.GEN_TRAINING).order_by("sort_order", "code")

    @classmethod
    def cert_choices(cls, current_code: str = "", current_name: str = "") -> list[tuple[str, str]]:
        """下拉选项：现行 10 科目；历史自由文本附在末尾供原样回看。"""
        choices = [(row.code, row.name) for row in cls.cert_subjects()]
        if current_name and all(name != current_name for _code, name in choices):
            choices.append((current_code or "", f"{current_name}（历史科目）"))
        return choices

    @classmethod
    def name_of(cls, code: str) -> str:
        row = cls.objects.filter(generation=cls.GEN_CERT, code=code).first()
        return row.name if row else ""

    @classmethod
    def training_choices(cls) -> list[tuple[str, str]]:
        """换证继续教育专业下拉：培训证 10 个老科目（已取消的标注但不可选）。"""
        return [(row.name, row.label) for row in cls.training_subjects()]


class Unit(models.Model):
    """单位主数据（来源：演练库 `legacy_row` 的 `DW` 表，不连 Oracle）。

    唯一口径：`dwid` 唯一（老库标识）；`(name, area_code)` 唯一（单位名 + 地区码）。
    老库同名同地区若有两行，导入保留较早的一行，另一个 dwid 记入 `UnitAlias`，
    报名与证书按别名仍解析到同一条主数据。
    """

    SOURCE_LEGACY = "legacy"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = [(SOURCE_LEGACY, "老库导入"), (SOURCE_MANUAL, "人工新增")]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    dwid = models.CharField("单位ID（老库 DW.ID）", max_length=36, unique=True)
    name = models.CharField("单位名称", max_length=300)
    area_code = models.CharField("地区代码", max_length=2, blank=True, default="")
    area_name = models.CharField("地区名称", max_length=36, blank=True, default="")
    tax_no = models.CharField("统一社会信用代码", max_length=32, blank=True, default="")
    address = models.CharField("地址", max_length=300, blank=True, default="")
    # 以下为「单位人员库」栏接后端时补的列（老 DW 表有、原 enroll_unit 未建）：
    lxr = models.CharField("联系人", max_length=100, blank=True, default="")
    tel = models.CharField("固定电话", max_length=50, blank=True, default="")
    tel_move = models.CharField("移动电话", max_length=50, blank=True, default="")
    email = models.CharField("E-mail", max_length=100, blank=True, default="")
    post_code = models.CharField("邮编", max_length=32, blank=True, default="")
    yyzz = models.BinaryField("营业执照影印件（新系统补列）", null=True, blank=True)
    is_member = models.CharField("是否会员", max_length=1, blank=True, default="0")
    is_active = models.BooleanField("有效", default=True)
    source = models.CharField(
        "来源", max_length=8, choices=SOURCE_CHOICES, default=SOURCE_LEGACY
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_unit"
        verbose_name = "单位主数据"
        verbose_name_plural = "单位主数据"
        ordering = ["area_code", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "area_code"], name="uniq_unit_name_area"
            )
        ]
        indexes = [models.Index(fields=["area_code"], name="idx_eunit_area")]

    def __str__(self) -> str:
        return f"{self.name}（{self.area_name or self.area_code}）"


class UnitAlias(models.Model):
    """单位主数据的旧标识别名：同名同地区的老库重复行指向同一条主数据。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    unit = models.ForeignKey(
        Unit,
        on_delete=models.CASCADE,
        db_column="unit_id",
        related_name="aliases",
        verbose_name="单位主数据",
    )
    dwid = models.CharField("旧单位ID", max_length=36, unique=True)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_unit_alias"
        verbose_name = "单位旧标识"
        verbose_name_plural = "单位旧标识"

    def __str__(self) -> str:
        return f"{self.dwid} → {self.unit.name}"


class CityAccount(models.Model):
    """地市协会账号 → 地区绑定（对应老系统 `MAN.land_ty='dq'` 的地区管理员）。

    未绑定地区的地市账号一律拒绝进入业务页，不允许退化成全省可见。
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="enroll_city",
        verbose_name="登录账号",
    )
    area_code = models.CharField("地区代码", max_length=2)
    area_name = models.CharField("地区名称", max_length=36, blank=True, default="")
    note = models.CharField("备注", max_length=200, blank=True, default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_city_account"
        verbose_name = "地市协会绑定"
        verbose_name_plural = "地市协会绑定"

    def __str__(self) -> str:
        return f"{self.user} → {self.area_name or self.area_code}"


class UnitAccount(models.Model):
    """机构账号 → 单位绑定。

    老系统用 `DW` 表 + 账号口令字段，新系统一个登录账号对应一个单位。
    `unit` 指向单位主数据（`Unit`），`dwid/dwm/area_*` 是落库时的快照，
    保存时自动从主数据同步，不再由人工自由填写。
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="enroll_unit",
        verbose_name="登录账号",
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        db_column="unit_id",
        related_name="accounts",
        verbose_name="单位主数据",
    )
    dwid = models.CharField("单位ID", max_length=36)
    dwm = models.CharField("单位名称", max_length=300)
    area_code = models.CharField("地区代码", max_length=2, blank=True, default="")
    area_name = models.CharField("地区名称", max_length=36, blank=True, default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_unit_account"
        verbose_name = "机构账号绑定"
        verbose_name_plural = "机构账号绑定"

    def __str__(self) -> str:
        return f"{self.user} → {self.dwm}"

    def save(self, *args, **kwargs):
        # 绑定了主数据就以主数据为准，快照列只读
        if self.unit is not None:
            self.dwid = self.unit.dwid
            self.dwm = self.unit.name
            self.area_code = self.unit.area_code
            self.area_name = self.unit.area_name
        super().save(*args, **kwargs)


class AccountAlias(models.Model):
    """老账号 → 新账号的对照（三源收敛凭据，**不含任何口令列**）。

    老系统同一批单位账号在 `MAN.ZH`（权威源）、`DW.PXZH`、`DW.KSZH` 三处并存，
    新系统只建一个 `auth_user`，三个来源各记一行 alias 说明「这个账号从哪来」。
    `diverged=1`：该账号在不同来源间的老口令已经不一致（迁移取 `MAN` 的值，
    清单交协会核对，不自动重置）。`user` 允许为空——无单位归属的孤儿账号只留档不建号。
    """

    SOURCE_MAN = "MAN.ZH"
    SOURCE_DW_PX = "DW.PXZH"
    SOURCE_DW_KS = "DW.KSZH"
    SOURCE_CHOICES = [
        (SOURCE_MAN, "MAN 账号（权威源）"),
        (SOURCE_DW_PX, "DW 培训报名账号"),
        (SOURCE_DW_KS, "DW 考试报名账号"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="enroll_aliases",
        verbose_name="新账号",
    )
    source = models.CharField("来源", max_length=8, choices=SOURCE_CHOICES)
    old_id = models.CharField("老行主键", max_length=36)
    old_account = models.CharField("老账号", max_length=60)
    diverged = models.BooleanField("多来源口令不一致", default=False)
    imported_at = models.DateTimeField("导入时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_account_alias"
        verbose_name = "老账号对照"
        verbose_name_plural = "老账号对照"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "old_id"], name="uniq_account_alias_source_row"
            )
        ]
        indexes = [
            models.Index(fields=["old_account"], name="idx_eacct_alias_account"),
        ]

    def __str__(self) -> str:
        return f"{self.get_source_display()} {self.old_account}"


class AccountState(models.Model):
    """账号运行态（`auth_user` 加不了列的位都放这里，**不含口令**）。

    `auth_user` 是身份与哈希的唯一出处；强制改密、失败计数、锁定、老库来源
    这些位可以随账号重建，所以单独一张表，删账号时一并 CASCADE。
    """

    LEGACY_MAN = "MAN"
    LEGACY_DW_PX = "DW_PX"
    LEGACY_DW_KS = "DW_KS"
    LEGACY_NEW = "NEW"
    LEGACY_CHOICES = [
        (LEGACY_MAN, "MAN 账号"),
        (LEGACY_DW_PX, "DW 培训账号"),
        (LEGACY_DW_KS, "DW 考试账号"),
        (LEGACY_NEW, "新系统自建"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        db_column="user_id",
        related_name="enroll_state",
        verbose_name="登录账号",
    )
    must_change_password = models.BooleanField("强制改密", default=False)
    password_updated_at = models.DateTimeField("最近一次改密时间", null=True, blank=True)
    failed_count = models.IntegerField("连续失败次数", default=0)
    locked_until = models.DateTimeField("锁定截止", null=True, blank=True)
    last_login_ip = models.CharField("最近登录IP", max_length=64, blank=True, default="")
    legacy_source = models.CharField(
        "账号来源", max_length=8, choices=LEGACY_CHOICES, default=LEGACY_NEW
    )
    legacy_migrated_at = models.DateTimeField("老库导入时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_account_state"
        verbose_name = "账号运行态"
        verbose_name_plural = "账号运行态"

    def __str__(self) -> str:
        return f"{self.user_id} {self.get_legacy_source_display()}"


class Application(models.Model):
    """报名扩展：老表放不下的状态与动作位。

    与 `pxbm` 一行 1:1（一人一科目一条报名），状态机与老 `zt` 的映射见 services。
    公示只是**状态字段**，系统不做 7 天时间卡点；一键发证/撤证属 M5，这里只留位。
    """

    STATE_DRAFT = "draft"
    STATE_SUBMITTED = "submitted"
    STATE_RETURNED = "returned"
    STATE_APPROVED = "approved"
    STATE_CHOICES = [
        (STATE_DRAFT, "草稿"),
        (STATE_SUBMITTED, "已提交待审核"),
        (STATE_RETURNED, "已退回"),
        (STATE_APPROVED, "审核通过"),
    ]

    PUBLICITY_NONE = "none"
    PUBLICITY_PUBLISHED = "published"
    PUBLICITY_WITHDRAWN = "withdrawn"
    PUBLICITY_CHOICES = [
        (PUBLICITY_NONE, "未公示"),
        (PUBLICITY_PUBLISHED, "已公示"),
        (PUBLICITY_WITHDRAWN, "已撤下公示"),
    ]

    CERT_NOT_ISSUED = "not_issued"
    CERT_ISSUED = "issued"
    CERT_REVOKED = "revoked"
    CERT_CHOICES = [
        (CERT_NOT_ISSUED, "未发证"),
        (CERT_ISSUED, "已发证"),
        (CERT_REVOKED, "已撤证"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    pxbm = models.OneToOneField(
        PxbmRegistration,
        on_delete=models.CASCADE,
        db_column="pxbm_id",
        related_name="application",
        verbose_name="报名记录",
    )
    batch = models.ForeignKey(
        PxbmBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="batch_id",
        related_name="applications",
        verbose_name="报名批次",
    )
    state = models.CharField(
        "报名状态", max_length=16, choices=STATE_CHOICES, default=STATE_DRAFT
    )
    submitted_at = models.DateTimeField("提交时间", null=True, blank=True)
    reviewed_at = models.DateTimeField("最近审核时间", null=True, blank=True)
    return_count = models.PositiveSmallIntegerField("退回次数", default=0)

    # 主链后续阶段（审核通过之后才推进，全部是协会人工动作，不做时间卡点）
    STAGE_NONE = ""
    STAGE_ASSIGNED = "assigned"
    STAGE_TRAINED = "trained"
    STAGE_EXAMINED = "examined"
    STAGE_PRACTICAL = "practical"
    STAGE_CHOICES = [
        (STAGE_NONE, "未编班"),
        (STAGE_ASSIGNED, "已编班"),
        (STAGE_TRAINED, "已培训"),
        (STAGE_EXAMINED, "已考试"),
        (STAGE_PRACTICAL, "实操已考核"),
    ]
    stage = models.CharField(
        "培训阶段", max_length=16, choices=STAGE_CHOICES, blank=True, default=STAGE_NONE
    )

    publicity_state = models.CharField(
        "公示状态", max_length=16, choices=PUBLICITY_CHOICES, default=PUBLICITY_NONE
    )
    publicity_batch = models.CharField("公示批次", max_length=64, blank=True, default="")
    # M5 预留的人工动作位：本段不生成证号，字段保持空
    cert_state = models.CharField(
        "发证状态", max_length=16, choices=CERT_CHOICES, default=CERT_NOT_ISSUED
    )
    cert_no = models.CharField("证书编号（M5 生成）", max_length=64, blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="created_by_id",
        related_name="enroll_created",
        verbose_name="创建人",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_application"
        verbose_name = "报名扩展"
        verbose_name_plural = "报名扩展"
        indexes = [
            models.Index(fields=["state"], name="idx_enroll_app_state"),
        ]

    def __str__(self) -> str:
        return f"{self.pxbm_id} [{self.state}]"


class Material(models.Model):
    """报名材料（照片以外的证明材料）。

    照片沿用老 `PXBM_PHOTO`（一人一张），这里放学历/职称/工作证明等附件，
    协会逐件审核通过/不通过，审核结论进 `ReviewRecord` 与 `AuditLog`。
    """

    KIND_PHOTO = "photo"
    KIND_EDUCATION = "education"
    KIND_TITLE = "title"
    KIND_WORK = "work"
    KIND_OTHER = "other"
    KIND_CHOICES = [
        (KIND_PHOTO, "证件照"),
        (KIND_EDUCATION, "学历证明"),
        (KIND_TITLE, "职称证明"),
        (KIND_WORK, "工作证明"),
        (KIND_OTHER, "其他材料"),
    ]

    STATE_PENDING = "pending"
    STATE_PASSED = "passed"
    STATE_REJECTED = "rejected"
    STATE_CHOICES = [
        (STATE_PENDING, "待审核"),
        (STATE_PASSED, "已通过"),
        (STATE_REJECTED, "不通过"),
    ]

    STORAGE_FS = "fs"
    STORAGE_DB = "db"
    STORAGE_CHOICES = [(STORAGE_FS, "文件系统"), (STORAGE_DB, "数据库内联")]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    application = models.ForeignKey(
        Application,
        on_delete=models.CASCADE,
        db_column="application_id",
        related_name="materials",
        verbose_name="报名记录",
    )
    kind = models.CharField("材料类型", max_length=16, choices=KIND_CHOICES, default=KIND_OTHER)
    file_name = models.CharField("文件名", max_length=255)
    mime = models.CharField("MIME", max_length=64, blank=True, default="")
    byte_size = models.PositiveIntegerField("字节数", default=0)
    sha256 = models.CharField("内容 sha256", max_length=64, blank=True, default="")
    storage = models.CharField(
        "存储方式", max_length=8, choices=STORAGE_CHOICES, default=STORAGE_FS
    )
    object_key = models.CharField("对象键/路径", max_length=255, blank=True, default="")
    state = models.CharField(
        "材料状态", max_length=16, choices=STATE_CHOICES, default=STATE_PENDING
    )
    note = models.CharField("备注", max_length=200, blank=True, default="")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="uploaded_by_id",
        related_name="enroll_materials",
        verbose_name="上传人",
    )
    uploaded_at = models.DateTimeField("上传时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_material"
        verbose_name = "报名材料"
        verbose_name_plural = "报名材料"
        indexes = [models.Index(fields=["application", "state"], name="idx_enroll_mat_app")]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.file_name}"


class ReviewRecord(models.Model):
    """审核记录：一次审核动作一行（报名单 / 材料 / 照片）。"""

    TARGET_APPLICATION = "application"
    TARGET_MATERIAL = "material"
    TARGET_PHOTO = "photo"
    TARGET_CHOICES = [
        (TARGET_APPLICATION, "报名单"),
        (TARGET_MATERIAL, "材料"),
        (TARGET_PHOTO, "照片"),
    ]

    DECISION_APPROVE = "approve"
    DECISION_RETURN = "return"
    DECISION_CHOICES = [
        (DECISION_APPROVE, "通过"),
        (DECISION_RETURN, "退回/不通过"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    application = models.ForeignKey(
        Application,
        on_delete=models.CASCADE,
        db_column="application_id",
        related_name="reviews",
        verbose_name="报名记录",
    )
    target_type = models.CharField(
        "审核对象", max_length=16, choices=TARGET_CHOICES, default=TARGET_APPLICATION
    )
    material = models.ForeignKey(
        Material,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="material_id",
        related_name="reviews",
        verbose_name="材料",
    )
    decision = models.CharField("结论", max_length=16, choices=DECISION_CHOICES)
    reason = models.TextField("理由", blank=True, default="")
    # 依据：哪几份材料 / 哪批公示。一键发证时的「依据材料或公示批次」从这里取
    basis = models.CharField("审核依据", max_length=200, blank=True, default="")
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="reviewer_id",
        related_name="enroll_reviews",
        verbose_name="审核人",
    )
    reviewed_at = models.DateTimeField("审核时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_review"
        verbose_name = "审核记录"
        verbose_name_plural = "审核记录"
        indexes = [models.Index(fields=["application", "target_type"], name="idx_enroll_rev_app")]

    def __str__(self) -> str:
        return f"{self.get_target_type_display()} {self.get_decision_display()}"


class AuditLog(models.Model):
    """操作审计：谁、何时、做了什么、依据什么、状态从哪到哪。

    状态流转（提交/通过/退回）就记在这张表的 `from_state`→`to_state` 上，
    不再单独建一张流转表，避免同一次动作写两处。
    """

    ACTION_CREATE = "create"
    ACTION_EDIT = "edit"
    ACTION_SUBMIT = "submit"
    ACTION_APPROVE = "approve"
    ACTION_RETURN = "return"
    ACTION_MATERIAL_UPLOAD = "material_upload"
    ACTION_PHOTO_UPLOAD = "photo_upload"
    ACTION_MATERIAL_PASS = "material_pass"
    ACTION_MATERIAL_REJECT = "material_reject"
    ACTION_PHOTO_PASS = "photo_pass"
    ACTION_PHOTO_REJECT = "photo_reject"
    ACTION_CLASS_CREATE = "class_create"
    ACTION_CLASS_ASSIGN = "class_assign"
    ACTION_TRAIN_MARK = "train_mark"
    ACTION_EXAM_PLAN_CREATE = "exam_plan_create"
    ACTION_SCORE_RECORD = "score_record"
    ACTION_PROMISE_CREATE = "promise_create"
    ACTION_PROMISE_SUBMIT = "promise_submit"
    ACTION_PROMISE_APPROVE = "promise_approve"
    ACTION_PROMISE_RETURN = "promise_return"
    ACTION_PROMISE_MATERIAL = "promise_material"
    ACTION_PUBLICITY_GENERATE = "publicity_generate"
    ACTION_PUBLICITY_START = "publicity_start"
    ACTION_PUBLICITY_CONFIRM = "publicity_confirm"
    ACTION_PUBLICITY_EXPORT = "publicity_export"
    ACTION_CERT_PRE_ISSUE = "cert_pre_issue"
    ACTION_CERT_ISSUE = "cert_issue"
    ACTION_CERT_RENEW = "cert_renew"
    ACTION_CERT_CHANGE = "cert_change"
    ACTION_CERT_NUMBER = "cert_number"
    ACTION_CERT_PDF = "cert_pdf"
    ACTION_CERT_REVOKE = "cert_revoke"
    ACTION_OP_SCORE_RECORD = "op_score_record"
    ACTION_OP_SCORE_CONFIRM = "op_score_confirm"
    ACTION_OP_PUBLICITY_GENERATE = "op_publicity_generate"
    ACTION_OP_PUBLICITY_START = "op_publicity_start"
    ACTION_OP_PUBLICITY_CONFIRM = "op_publicity_confirm"
    ACTION_OP_RECALL = "op_recall"
    ACTION_EDU_BATCH_CREATE = "edu_batch_create"
    ACTION_EDU_BATCH_STATE = "edu_batch_state"
    ACTION_EDU_ENROLL = "edu_enroll"
    ACTION_EDU_RESULT = "edu_result"
    ACTION_EDU_TASK_RUN = "edu_task_run"
    ACTION_EDU_TASK_RETRY = "edu_task_retry"
    ACTION_LEGACY_IMPORT = "legacy_import"
    ACTION_UNIT_CREATE = "unit_create"
    ACTION_UNIT_EDIT = "unit_edit"
    ACTION_MAN_CREATE = "man_create"
    ACTION_MAN_EDIT = "man_edit"
    ACTION_KM_LOCK = "km_lock"
    ACTION_KM_UNLOCK = "km_unlock"
    ACTION_KM_DEL = "km_del"
    ACTION_MEMBER_ADD = "member_add"
    ACTION_MEMBER_EDIT = "member_edit"
    ACTION_MEMBER_DEL = "member_del"
    ACTION_MEMBER_SYNC = "member_sync"
    ACTION_MEMBER_VALID = "member_valid"
    ACTION_DEL4_CALC = "del4_calc"
    ACTION_DEL4_DEL = "del4_del"
    ACTION_CHOICES = [
        (ACTION_CREATE, "创建报名"),
        (ACTION_EDIT, "修改报名"),
        (ACTION_SUBMIT, "提交审核"),
        (ACTION_APPROVE, "审核通过"),
        (ACTION_RETURN, "退回"),
        (ACTION_MATERIAL_UPLOAD, "上传材料"),
        (ACTION_PHOTO_UPLOAD, "上传照片"),
        (ACTION_MATERIAL_PASS, "材料通过"),
        (ACTION_MATERIAL_REJECT, "材料不通过"),
        (ACTION_PHOTO_PASS, "照片通过"),
        (ACTION_PHOTO_REJECT, "照片不通过"),
        (ACTION_CLASS_CREATE, "新建培训班级"),
        (ACTION_CLASS_ASSIGN, "编入班级"),
        (ACTION_TRAIN_MARK, "登记培训情况"),
        (ACTION_EXAM_PLAN_CREATE, "新建考试计划"),
        (ACTION_SCORE_RECORD, "录入成绩"),
        (ACTION_PROMISE_CREATE, "新建承诺申请"),
        (ACTION_PROMISE_SUBMIT, "提交承诺申请"),
        (ACTION_PROMISE_APPROVE, "承诺审批通过"),
        (ACTION_PROMISE_RETURN, "承诺申请退回"),
        (ACTION_PROMISE_MATERIAL, "上传承诺材料"),
        (ACTION_PUBLICITY_GENERATE, "生成公示名单"),
        (ACTION_PUBLICITY_START, "开始公示"),
        (ACTION_PUBLICITY_CONFIRM, "公示确认"),
        (ACTION_PUBLICITY_EXPORT, "导出公示名单"),
        (ACTION_CERT_PRE_ISSUE, "证书预发"),
        (ACTION_CERT_ISSUE, "证书发放"),
        (ACTION_CERT_RENEW, "继续教育换证"),
        (ACTION_CERT_CHANGE, "证书变更"),
        (ACTION_CERT_NUMBER, "证书编号取号"),
        (ACTION_CERT_PDF, "生成证书 PDF"),
        (ACTION_CERT_REVOKE, "证书撤证"),
        (ACTION_OP_SCORE_RECORD, "录入实操成绩"),
        (ACTION_OP_SCORE_CONFIRM, "实操成绩确认"),
        (ACTION_OP_PUBLICITY_GENERATE, "生成实操结果公示"),
        (ACTION_OP_PUBLICITY_START, "实操结果开始公示"),
        (ACTION_OP_PUBLICITY_CONFIRM, "实操结果公示确认"),
        (ACTION_OP_RECALL, "实操不合格撤证"),
        (ACTION_EDU_BATCH_CREATE, "新建继续教育批次"),
        (ACTION_EDU_BATCH_STATE, "继续教育批次状态"),
        (ACTION_EDU_ENROLL, "继续教育报名"),
        (ACTION_EDU_RESULT, "登记继续教育结果"),
        (ACTION_EDU_TASK_RUN, "一键批量换证"),
        (ACTION_EDU_TASK_RETRY, "换证失败重试"),
        (ACTION_LEGACY_IMPORT, "上一版培训证科目迁入"),
        (ACTION_UNIT_CREATE, "添加单位"),
        (ACTION_UNIT_EDIT, "修改单位"),
        (ACTION_MAN_CREATE, "添加人员"),
        (ACTION_MAN_EDIT, "修改人员"),
        (ACTION_KM_LOCK, "锁定人员科目"),
        (ACTION_KM_UNLOCK, "解锁人员科目"),
        (ACTION_KM_DEL, "撤销人员科目"),
        (ACTION_MEMBER_ADD, "添加会员单位"),
        (ACTION_MEMBER_EDIT, "修改会员单位"),
        (ACTION_MEMBER_DEL, "删除会员单位"),
        (ACTION_MEMBER_SYNC, "同步会员单位"),
        (ACTION_MEMBER_VALID, "生效会员单位"),
        (ACTION_DEL4_CALC, "计算可删除四类人"),
        (ACTION_DEL4_DEL, "删除四类人"),
    ]

    OBJECT_APPLICATION = "application"
    OBJECT_MATERIAL = "material"
    OBJECT_PHOTO = "photo"
    OBJECT_CLASS = "class"
    OBJECT_EXAM_PLAN = "exam_plan"
    OBJECT_PROMISE = "promise"
    OBJECT_PUBLICITY = "publicity"
    OBJECT_CERTIFICATE = "certificate"
    OBJECT_CERT_CHANGE = "cert_change"
    OBJECT_OP_SCORE = "op_score"
    OBJECT_OP_PUBLICITY = "op_publicity"
    OBJECT_OP_RECALL = "op_recall"
    OBJECT_EDU_BATCH = "edu_batch"
    OBJECT_EDU_TASK = "edu_task"
    OBJECT_UNIT_REGISTER = "unit_register"
    OBJECT_UNIT_ACCOUNT = "unit_account"
    OBJECT_PERSON_CHANGE = "person_change"
    OBJECT_UNIT = "unit"
    OBJECT_MAN = "man"
    OBJECT_DW_MEMBER = "dw_member"
    OBJECT_CHOICES = [
        (OBJECT_APPLICATION, "报名单"),
        (OBJECT_MATERIAL, "材料"),
        (OBJECT_PHOTO, "照片"),
        (OBJECT_CLASS, "培训班级"),
        (OBJECT_EXAM_PLAN, "考试计划"),
        (OBJECT_PROMISE, "承诺申请"),
        (OBJECT_PUBLICITY, "公示名单"),
        (OBJECT_CERTIFICATE, "证书"),
        (OBJECT_CERT_CHANGE, "证书变更记录"),
        (OBJECT_OP_SCORE, "实操成绩"),
        (OBJECT_OP_PUBLICITY, "实操结果公示"),
        (OBJECT_OP_RECALL, "待撤证清单"),
        (OBJECT_EDU_BATCH, "继续教育批次"),
        (OBJECT_EDU_TASK, "批量换证任务"),
        (OBJECT_UNIT_REGISTER, "单位注册/完善申请"),
        (OBJECT_UNIT_ACCOUNT, "单位账号"),
        (OBJECT_PERSON_CHANGE, "人员修改删除申请"),
        (OBJECT_UNIT, "单位主数据"),
        (OBJECT_MAN, "人员库"),
        (OBJECT_DW_MEMBER, "会员单位"),
    ]

    id = models.BigAutoField(primary_key=True)
    application = models.ForeignKey(
        Application,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_column="application_id",
        related_name="audits",
        verbose_name="报名记录",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="actor_id",
        related_name="enroll_audits",
        verbose_name="操作人",
    )
    actor_name = models.CharField("操作人快照", max_length=150, blank=True, default="")
    actor_unit = models.CharField("操作人单位快照", max_length=300, blank=True, default="")
    action = models.CharField("动作", max_length=24, choices=ACTION_CHOICES)
    object_type = models.CharField(
        "对象类型", max_length=16, choices=OBJECT_CHOICES, default=OBJECT_APPLICATION
    )
    object_id = models.CharField("对象ID", max_length=36, blank=True, default="")
    from_state = models.CharField("变更前状态", max_length=16, blank=True, default="")
    to_state = models.CharField("变更后状态", max_length=16, blank=True, default="")
    basis = models.CharField("依据（材料/公示批次）", max_length=200, blank=True, default="")
    detail = models.JSONField("详情", default=dict, blank=True)
    ip = models.CharField("来源 IP", max_length=45, blank=True, default="")
    created_at = models.DateTimeField("操作时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_audit"
        verbose_name = "报名操作审计"
        verbose_name_plural = "报名操作审计"
        indexes = [
            models.Index(fields=["application", "created_at"], name="idx_enroll_audit_app"),
            models.Index(fields=["action"], name="idx_enroll_audit_action"),
        ]

    def __str__(self) -> str:
        return f"{self.actor_name or '匿名'} {self.get_action_display()}"


# ---------------------------------------------------------------------------
# 培训编班 / 考试计划 / 成绩（M4 第二段，老表 1:1 兼容）
# ---------------------------------------------------------------------------
class PxbmClass(models.Model):
    """`PXBM_CLASS` 培训班级（老系统的培训计划：科目、期次、人数、时间、地点）。

    存量库只有 1 行且 `PXBM.CLASS_ID` 全为空，说明老系统这一环几乎没启用；
    新系统按列注释语义正常使用，`u_n` 由编班动作实时重算。
    """

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    mid = models.CharField("哪次的培训主键", max_length=36, null=True, blank=True, default="")
    yyyy = models.CharField("年度", max_length=4, null=True, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, null=True, blank=True, default="")
    name = models.CharField("班级名称", max_length=500, null=True, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, null=True, blank=True, default="")
    kmm = models.CharField("科目名", max_length=100, null=True, blank=True, default="")
    u_n = models.IntegerField("班级人数", null=True, blank=True, default=0)
    t1 = models.DateTimeField("培训时间开始日期", null=True, blank=True)
    t2 = models.DateTimeField("培训时间截至日期", null=True, blank=True)
    pxdd = models.CharField("培训地点", max_length=300, null=True, blank=True, default="")
    djq = models.CharField("科目第几期", max_length=2, null=True, blank=True, default="")
    addt = models.DateTimeField("创建时间", null=True, blank=True)
    edit_t = models.DateTimeField("最后一次修改时间", null=True, blank=True)
    is_down = models.CharField("培训报到表是否已下载", max_length=1, null=True, blank=True, default="0")
    down_n = models.IntegerField("下载次数", null=True, blank=True, default=0)

    class Meta:
        db_table = "pxbm_class"
        verbose_name = "培训班级"
        verbose_name_plural = "培训班级"
        indexes = [models.Index(fields=["yyyy", "djc", "km_code"], name="idx_pxbm_class_km")]

    def __str__(self) -> str:
        return self.name or f"{self.yyyy}-{self.djc} {self.kmm}"


class KsglKscc(models.Model):
    """`KSGL_KSCC` 考试场次（新系统里就是「考试计划」的权威表）。

    `cc_bh` 是老规则：三位编号、每个科目从 001 起；`px_class_id` 挂培训班级，
    `un` 是场次实际人数，计划人数等老表放不下的位在 `ExamPlan` 扩展表。
    """

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    mid = models.CharField("考试报名历史ID", max_length=36, null=True, blank=True, default="")
    yyyy = models.CharField("年度", max_length=4, null=True, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, null=True, blank=True, default="")
    cc_bh = models.CharField("考场编号", max_length=32, null=True, blank=True, default="")
    t1 = models.DateTimeField("考试开始时间", null=True, blank=True)
    t2 = models.DateTimeField("考试结束时间", null=True, blank=True)
    ksdd = models.CharField("考试地点", max_length=300, null=True, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, null=True, blank=True, default="")
    addt = models.DateTimeField("生成时间", null=True, blank=True)
    add_ty = models.CharField("添加类型：0=系统计算，man=手工", max_length=32, null=True, blank=True, default="man")
    px_class_id = models.CharField("培训班级ID", max_length=36, null=True, blank=True, default="")
    px_class_name = models.CharField("培训班级名称", max_length=300, null=True, blank=True, default="")
    add_ksbm_u = models.CharField("是否把考试报名人员也加入", max_length=1, null=True, blank=True, default="0")
    px_un = models.IntegerField("对应培训班级人数", null=True, blank=True)
    ks_un = models.IntegerField("可添加的考试报名人数", null=True, blank=True)
    create_zkz = models.CharField("是否已生成准考证", max_length=1, null=True, blank=True, default="0")
    un = models.IntegerField("本场次人数", null=True, blank=True, default=0)
    same_dwid = models.IntegerField("单位相邻人数", null=True, blank=True)

    class Meta:
        db_table = "ksgl_kscc"
        verbose_name = "考试场次"
        verbose_name_plural = "考试场次"
        indexes = [models.Index(fields=["yyyy", "djc", "km_code"], name="idx_kscc_km")]

    def __str__(self) -> str:
        return f"{self.yyyy}-{self.djc} {self.km_code}/{self.cc_bh}"


class KsglKscjPxz(models.Model):
    """`KSGL_KSCJ_PXZ` 培训考试成绩（RESULT 只有 合格 / 不合格）。

    口径（列注释 + 实测）：缺考记 `cj=0`、`nan='缺考'`、`result='不合格'`、
    `is_input='0'`；正常录分 `nan='其它'`、`is_input='1'`。
    """

    RESULT_PASS = "合格"
    RESULT_FAIL = "不合格"

    TY_NORMAL = "正常"
    TY_ABSENT = "缺考"

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    mid = models.CharField("ksgl_ksbm_hi 的 ID", max_length=36, null=True, blank=True, default="")
    logid = models.CharField("成绩导入日志ID", max_length=36, null=True, blank=True, default="")
    yyyy = models.CharField("年度", max_length=4, null=True, blank=True, default="")
    djc = models.CharField("第几次考试", max_length=2, null=True, blank=True, default="")
    u_id = models.CharField("人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=36, null=True, blank=True, default="")
    xb = models.CharField("性别", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=20, null=True, blank=True, default="")
    zc_code = models.CharField("职称代码", max_length=2, null=True, blank=True, default="")
    zc = models.CharField("职称", max_length=32, null=True, blank=True, default="")
    area_code = models.CharField("地区代码", max_length=2, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, null=True, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, null=True, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=100, null=True, blank=True, default="")
    zkz_bh = models.CharField("准考证编号", max_length=10, null=True, blank=True, default="")
    old_cj = models.CharField("原始成绩串", max_length=32, null=True, blank=True, default="")
    cj = models.DecimalField("转换后的成绩", max_digits=8, decimal_places=2, null=True, blank=True)
    nan = models.CharField("非数字成绩（缺考/作弊等）", max_length=32, null=True, blank=True, default="其它")
    result = models.CharField("结果：合格/不合格", max_length=32, null=True, blank=True, default="")
    ty = models.CharField("成绩归类", max_length=60, null=True, blank=True, default=TY_NORMAL)
    kscc_id = models.CharField("考试场次ID", max_length=36, null=True, blank=True, default="")
    is_lnbk = models.CharField("是否历年补考", max_length=1, null=True, blank=True, default="0")
    is_use_lnbk = models.CharField("历年补考机会是否已用", max_length=1, null=True, blank=True, default="0")
    addt = models.DateTimeField("导入时间", null=True, blank=True)
    edit_t = models.DateTimeField("最后一次修改时间", null=True, blank=True)
    tj_inuse = models.CharField("某次统计是否在用", max_length=1, null=True, blank=True, default="0")
    is_input = models.CharField("是否已从临时库迁移（0=缺考）", max_length=1, null=True, blank=True, default="1")
    is_tr_dw = models.CharField("是否转换过单位", max_length=1, null=True, blank=True, default="0")
    is_create_hgz = models.CharField("是否已生成合格证", max_length=1, null=True, blank=True, default="0")
    xh = models.IntegerField("导出排序标记", null=True, blank=True)

    class Meta:
        db_table = "ksgl_kscj_pxz"
        verbose_name = "考试成绩"
        verbose_name_plural = "考试成绩"
        indexes = [models.Index(fields=["mid", "u_id", "km_code"], name="idx_kscj_person")]

    def __str__(self) -> str:
        return f"{self.xm or ''} {self.kmm or ''} {self.result or ''}"


class ExamPlan(models.Model):
    """考试计划扩展（`KSGL_KSCC` 放不下的位：计划人数、状态、备注、发布信息）。"""

    STATE_DRAFT = "draft"
    STATE_PUBLISHED = "published"
    STATE_CLOSED = "closed"
    STATE_CHOICES = [
        (STATE_DRAFT, "草稿"),
        (STATE_PUBLISHED, "已发布"),
        (STATE_CLOSED, "已结束"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    kscc = models.OneToOneField(
        KsglKscc,
        on_delete=models.CASCADE,
        db_column="kscc_id",
        related_name="plan",
        verbose_name="考试场次",
    )
    class_obj = models.ForeignKey(
        PxbmClass,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="class_id",
        related_name="exam_plans",
        verbose_name="培训班级",
    )
    plan_size = models.PositiveIntegerField("计划人数", default=0)
    state = models.CharField("计划状态", max_length=16, choices=STATE_CHOICES, default=STATE_DRAFT)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="created_by_id",
        related_name="enroll_exam_plans",
        verbose_name="创建人",
    )
    published_at = models.DateTimeField("发布时间", null=True, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_exam_plan"
        verbose_name = "考试计划扩展"
        verbose_name_plural = "考试计划扩展"

    def __str__(self) -> str:
        return f"{self.kscc} {self.get_state_display()}"


# ---------------------------------------------------------------------------
# 实操承诺申请与承诺人员公示（M4 第三段）
#
# 老库结论（2026-12-29 只读探针 all_tables/all_tab_comments）：
# SGZ2 里**没有**实操承诺、承诺计划、承诺人员信息、公示名单这四类表；
# 唯一近似的是 `R_TR`「地区协会培训承诺和抽验结果-接口表」（13 列、0 行），
# 语义是地区协会抽验结果的对外接口，不是 2024 新流程的承诺申请，故**不套用**，
# 按新域建表（`enroll_promise*`）。承诺类别 / 公示状态的口径参考宜搭表单字段，
# 但只落在本系统自己的表里，不回写宜搭。
# ---------------------------------------------------------------------------
class PromisePublicity(models.Model):
    """承诺人员公示名单（一批 = 一个批次 × 一个科目 × 一个承诺类别）。

    `state` 只有三个位：未公示 → 公示期 → 已公示。
    7 天公示期是线下约定，系统**不存日期、不做时间卡点**，
    「开始公示」「公示确认」都是工作人员人工点的动作。
    """

    STATE_NONE = "none"
    STATE_PERIOD = "period"
    STATE_PUBLISHED = "published"
    STATE_CHOICES = [
        (STATE_NONE, "未公示"),
        (STATE_PERIOD, "公示期"),
        (STATE_PUBLISHED, "已公示"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch_no = models.CharField("公示批次号", max_length=64, unique=True)
    batch = models.ForeignKey(
        PxbmBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="batch_id",
        related_name="publicities",
        verbose_name="报名批次",
    )
    yyyy = models.CharField("年度", max_length=4, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    category = models.CharField("承诺类别", max_length=2, blank=True, default="")
    state = models.CharField(
        "公示状态", max_length=16, choices=STATE_CHOICES, default=STATE_NONE
    )
    person_count = models.PositiveIntegerField("人数", default=0)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    generated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="generated_by_id",
        related_name="enroll_publicities",
        verbose_name="生成人",
    )
    generated_at = models.DateTimeField("生成时间", auto_now_add=True)
    started_at = models.DateTimeField("开始公示时间", null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="confirmed_by_id",
        related_name="enroll_publicity_confirms",
        verbose_name="公示确认人",
    )
    confirmed_at = models.DateTimeField("公示确认时间", null=True, blank=True)
    export_count = models.PositiveIntegerField("导出次数", default=0)

    class Meta:
        db_table = "enroll_promise_publicity"
        verbose_name = "承诺人员公示名单"
        verbose_name_plural = "承诺人员公示名单"
        indexes = [
            models.Index(fields=["yyyy", "djc", "km_code"], name="idx_epub_km"),
            models.Index(fields=["state"], name="idx_epub_state"),
        ]

    def __str__(self) -> str:
        return f"{self.batch_no} {self.get_state_display()}"


class PromiseApplication(models.Model):
    """机构侧「实操承诺申请」（一个批次 × 一个科目 × 一个承诺类别）。

    状态机与报名一致：draft → submitted →（returned → submitted）→ approved。
    """

    CATEGORY_A = "A"
    CATEGORY_B = "B"
    CATEGORY_AB = "AB"
    CATEGORY_CHOICES = [
        (CATEGORY_A, "A类"),
        (CATEGORY_B, "B类"),
        (CATEGORY_AB, "A类+B类"),
    ]

    STATE_DRAFT = "draft"
    STATE_SUBMITTED = "submitted"
    STATE_RETURNED = "returned"
    STATE_APPROVED = "approved"
    STATE_CHOICES = [
        (STATE_DRAFT, "草稿"),
        (STATE_SUBMITTED, "已提交待审批"),
        (STATE_RETURNED, "已退回"),
        (STATE_APPROVED, "审批通过"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch = models.ForeignKey(
        PxbmBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="batch_id",
        related_name="promises",
        verbose_name="报名批次",
    )
    yyyy = models.CharField("年度", max_length=4, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, blank=True, default="")
    area_code = models.CharField("地区代码", max_length=2, blank=True, default="")
    area_name = models.CharField("地区名称", max_length=36, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2)
    kmm = models.CharField("科目名称", max_length=60)
    category = models.CharField(
        "承诺类别", max_length=2, choices=CATEGORY_CHOICES, default=CATEGORY_A
    )
    state = models.CharField(
        "审批状态", max_length=16, choices=STATE_CHOICES, default=STATE_DRAFT
    )
    note = models.CharField("备注", max_length=200, blank=True, default="")
    submitted_at = models.DateTimeField("提交时间", null=True, blank=True)
    reviewed_at = models.DateTimeField("最近审批时间", null=True, blank=True)
    return_count = models.PositiveSmallIntegerField("退回次数", default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="created_by_id",
        related_name="enroll_promises",
        verbose_name="创建人",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_promise"
        verbose_name = "实操承诺申请"
        verbose_name_plural = "实操承诺申请"
        indexes = [
            models.Index(fields=["dwid", "state"], name="idx_epromise_dw"),
            models.Index(fields=["yyyy", "djc", "km_code"], name="idx_epromise_km"),
        ]

    def __str__(self) -> str:
        return f"{self.dwm} {self.kmm} {self.category}"


class PromisePerson(models.Model):
    """承诺人员（一个人可以同时出现在 A 类与 B 类，所以粒度是「申请 × 人类别」）。"""

    CATEGORY_CHOICES = [(PromiseApplication.CATEGORY_A, "A类"), (PromiseApplication.CATEGORY_B, "B类")]

    PUBLICITY_NONE = PromisePublicity.STATE_NONE
    PUBLICITY_PERIOD = PromisePublicity.STATE_PERIOD
    PUBLICITY_PUBLISHED = PromisePublicity.STATE_PUBLISHED
    PUBLICITY_CHOICES = PromisePublicity.STATE_CHOICES

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    promise = models.ForeignKey(
        PromiseApplication,
        on_delete=models.CASCADE,
        db_column="promise_id",
        related_name="persons",
        verbose_name="承诺申请",
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="application_id",
        related_name="promise_persons",
        verbose_name="报名记录",
    )
    publicity = models.ForeignKey(
        PromisePublicity,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="publicity_id",
        related_name="persons",
        verbose_name="公示名单",
    )
    u_id = models.CharField("人员ID", max_length=36, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    xb = models.CharField("性别", max_length=32, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    category = models.CharField(
        "承诺类别", max_length=2, choices=CATEGORY_CHOICES, default=PromiseApplication.CATEGORY_A
    )
    publicity_state = models.CharField(
        "公示状态", max_length=16, choices=PUBLICITY_CHOICES, default=PUBLICITY_NONE
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_promise_person"
        verbose_name = "承诺人员"
        verbose_name_plural = "承诺人员"
        constraints = [
            models.UniqueConstraint(
                fields=["promise", "sfzhm", "category"], name="uniq_promise_person"
            )
        ]
        indexes = [
            models.Index(fields=["publicity", "publicity_state"], name="idx_epp_pub"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.kmm}{self.category}"


class PromiseMaterial(models.Model):
    """承诺材料（报名材料表挂的是报名单，承诺申请单独存附件）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    promise = models.ForeignKey(
        PromiseApplication,
        on_delete=models.CASCADE,
        db_column="promise_id",
        related_name="materials",
        verbose_name="承诺申请",
    )
    file_name = models.CharField("文件名", max_length=255)
    mime = models.CharField("MIME", max_length=64, blank=True, default="")
    byte_size = models.PositiveIntegerField("字节数", default=0)
    sha256 = models.CharField("内容 sha256", max_length=64, blank=True, default="")
    object_key = models.CharField("对象键/路径", max_length=255, blank=True, default="")
    note = models.CharField("备注", max_length=200, blank=True, default="")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="uploaded_by_id",
        related_name="enroll_promise_materials",
        verbose_name="上传人",
    )
    uploaded_at = models.DateTimeField("上传时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_promise_material"
        verbose_name = "承诺材料"
        verbose_name_plural = "承诺材料"

    def __str__(self) -> str:
        return self.file_name


# ---------------------------------------------------------------------------
# 实操考核与考核结果公示（M6）
#
# 老库结论（2026-12-29 只读探针 `_legacy_tmp/probe_op_tables.py` /
# `probe_op_values.py`）：SGZ2 的 221 张表里**没有**独立实操考核表；
# 实操结果只落在 `PXBM.OP_ZT`（0 未设置 / 1 通过 / 2 未通过，实测
# 91045 / 36469 / 51 行）与 `PXBM.FS2`（127565 行全空）；`R_TR`
# 「地区协会培训承诺和抽验结果-接口表」的 `OP` / `OP_CH` 也是三值
# （0/1/2，0 行），语义是抽验接口，不是考核录入。
#
# 六值结果（通过 / 未通过 / 缺考 / 违纪 / 弃考 / 参考）老表放不下，
# 按新域建 `enroll_op_*` 三张表，并按 1:1 回写 `PXBM.OP_ZT`：
# 通过 → 1、未通过 → 2，其余四值 → 0（保留「未设置」，老系统不会误判为通过）。
# ---------------------------------------------------------------------------
class OpScore(models.Model):
    """实操考核成绩：一人 × 一科目 × 一类别 × 首考/补考 一条。

    机构录入、协会确认；确认后不可再改（要改只能等下一轮考核录入补考）。
    """

    RESULT_PASS = "pass"
    RESULT_FAIL = "fail"
    RESULT_ABSENT = "absent"
    RESULT_CHEAT = "cheat"
    RESULT_QUIT = "quit"
    RESULT_ATTEND = "attend"
    RESULT_CHOICES = [
        (RESULT_PASS, "通过"),
        (RESULT_FAIL, "未通过"),
        (RESULT_ABSENT, "缺考"),
        (RESULT_CHEAT, "违纪"),
        (RESULT_QUIT, "弃考"),
        (RESULT_ATTEND, "参考"),
    ]
    # 只有「通过」算合格，其余五值都进待补考与待撤证清单
    PASS_RESULTS = {RESULT_PASS}

    ATTEMPT_FIRST = "first"
    ATTEMPT_RETAKE = "retake"
    ATTEMPT_CHOICES = [(ATTEMPT_FIRST, "首考"), (ATTEMPT_RETAKE, "补考")]

    STATE_RECORDED = "recorded"
    STATE_CONFIRMED = "confirmed"
    STATE_CHOICES = [
        (STATE_RECORDED, "已录入待确认"),
        (STATE_CONFIRMED, "协会已确认"),
    ]

    # 老 `PXBM.OP_ZT` 只有三值，六值结果按下面的映射回写
    RESULT_TO_OP_ZT = {
        RESULT_PASS: "1",
        RESULT_FAIL: "2",
        RESULT_ABSENT: "0",
        RESULT_CHEAT: "0",
        RESULT_QUIT: "0",
        RESULT_ATTEND: "0",
    }

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    application = models.ForeignKey(
        Application,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="application_id",
        related_name="op_scores",
        verbose_name="报名记录",
    )
    batch = models.ForeignKey(
        PxbmBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="batch_id",
        related_name="op_scores",
        verbose_name="报名批次",
    )
    publicity = models.ForeignKey(
        "OpPublicity",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="publicity_id",
        related_name="scores",
        verbose_name="结果公示",
    )
    yyyy = models.CharField("年度", max_length=4, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, blank=True, default="")
    area_code = models.CharField("地区代码", max_length=2, blank=True, default="")
    area_name = models.CharField("地区名称", max_length=36, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    xb = models.CharField("性别", max_length=32, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    category = models.CharField("承诺类别", max_length=2, blank=True, default="A")
    attempt = models.CharField(
        "考核轮次", max_length=8, choices=ATTEMPT_CHOICES, default=ATTEMPT_FIRST
    )
    result = models.CharField("考核结果", max_length=16, choices=RESULT_CHOICES)
    score = models.DecimalField(
        "实操分数（可空）", max_digits=8, decimal_places=2, null=True, blank=True
    )
    exam_date = models.DateField("考核日期", null=True, blank=True)
    exam_place = models.CharField("考核地点", max_length=300, blank=True, default="")
    state = models.CharField(
        "确认状态", max_length=16, choices=STATE_CHOICES, default=STATE_RECORDED
    )
    note = models.CharField("备注", max_length=200, blank=True, default="")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="recorded_by_id",
        related_name="enroll_op_scores",
        verbose_name="录入人",
    )
    recorded_at = models.DateTimeField("录入时间", auto_now_add=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="confirmed_by_id",
        related_name="enroll_op_confirms",
        verbose_name="确认人",
    )
    confirmed_at = models.DateTimeField("确认时间", null=True, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_op_score"
        verbose_name = "实操考核成绩"
        verbose_name_plural = "实操考核成绩"
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "sfzhm", "km_code", "category", "attempt"],
                name="uniq_op_score_person",
            )
        ]
        indexes = [
            models.Index(fields=["yyyy", "djc", "km_code"], name="idx_op_score_km"),
            models.Index(fields=["state"], name="idx_op_score_state"),
            models.Index(fields=["dwid"], name="idx_op_score_dw"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.kmm}{self.category} {self.get_attempt_display()}"

    @property
    def passed(self) -> bool:
        return self.result in self.PASS_RESULTS


class OpPublicity(models.Model):
    """实操考核结果公示（一批 = 一个批次 × 一个科目 × 一个承诺类别）。

    与承诺人员公示同口径：只有「未公示 → 公示期 → 已公示」三个状态位，
    公示天数不做时间卡点，「开始公示」「公示确认」都由工作人员人工点。
    """

    STATE_NONE = "none"
    STATE_PERIOD = "period"
    STATE_PUBLISHED = "published"
    STATE_CHOICES = [
        (STATE_NONE, "未公示"),
        (STATE_PERIOD, "公示期"),
        (STATE_PUBLISHED, "已公示"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch_no = models.CharField("公示批次号", max_length=64, unique=True)
    batch = models.ForeignKey(
        PxbmBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="batch_id",
        related_name="op_publicities",
        verbose_name="报名批次",
    )
    yyyy = models.CharField("年度", max_length=4, blank=True, default="")
    djc = models.CharField("第几次", max_length=2, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    category = models.CharField("承诺类别", max_length=2, blank=True, default="")
    state = models.CharField(
        "公示状态", max_length=16, choices=STATE_CHOICES, default=STATE_NONE
    )
    score_count = models.PositiveIntegerField("考核人数", default=0)
    pass_count = models.PositiveIntegerField("通过人数", default=0)
    fail_count = models.PositiveIntegerField("未通过人数", default=0)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    generated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="generated_by_id",
        related_name="enroll_op_publicities",
        verbose_name="生成人",
    )
    generated_at = models.DateTimeField("生成时间", auto_now_add=True)
    started_at = models.DateTimeField("开始公示时间", null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="confirmed_by_id",
        related_name="enroll_op_publicity_confirms",
        verbose_name="公示确认人",
    )
    confirmed_at = models.DateTimeField("公示确认时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_op_publicity"
        verbose_name = "实操结果公示"
        verbose_name_plural = "实操结果公示"
        indexes = [
            models.Index(fields=["yyyy", "djc", "km_code", "category"], name="idx_op_pub_km"),
            models.Index(fields=["state"], name="idx_op_pub_state"),
        ]

    def __str__(self) -> str:
        return f"{self.batch_no} {self.get_state_display()}"


class OpRecallItem(models.Model):
    """待撤证清单：实操公示确认时按 科目 × 类别 生成，由省协会逐项执行撤证。

    - `pending` 待撤证：该人有有效证书科目；
    - `revoked` 已撤证：已调用撤证服务（按类别撤销，同证书同类别其余项一起落定）；
    - `skipped` 无需撤证：没有证书 / 该科目未发证 / 科目已撤过。
    """

    STATE_PENDING = "pending"
    STATE_REVOKED = "revoked"
    STATE_SKIPPED = "skipped"
    STATE_CHOICES = [
        (STATE_PENDING, "待撤证"),
        (STATE_REVOKED, "已撤证"),
        (STATE_SKIPPED, "无需撤证"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    publicity = models.ForeignKey(
        OpPublicity,
        on_delete=models.CASCADE,
        db_column="publicity_id",
        related_name="recall_items",
        verbose_name="结果公示",
    )
    score = models.ForeignKey(
        OpScore,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="score_id",
        related_name="recall_items",
        verbose_name="实操成绩",
    )
    certificate = models.ForeignKey(
        "Certificate",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="certificate_id",
        related_name="op_recall_items",
        verbose_name="证书",
    )
    subject = models.ForeignKey(
        "CertificateSubject",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="subject_id",
        related_name="op_recall_items",
        verbose_name="证书科目",
    )
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=300, blank=True, default="")
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    category = models.CharField("承诺类别", max_length=2, blank=True, default="A")
    attempt = models.CharField(
        "考核轮次", max_length=8, choices=OpScore.ATTEMPT_CHOICES, default=OpScore.ATTEMPT_FIRST
    )
    result = models.CharField(
        "考核结果", max_length=16, choices=OpScore.RESULT_CHOICES, default=OpScore.RESULT_FAIL
    )
    state = models.CharField(
        "处理状态", max_length=16, choices=STATE_CHOICES, default=STATE_PENDING
    )
    reason = models.CharField("处理说明", max_length=200, blank=True, default="")
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="revoked_by_id",
        related_name="enroll_op_recalls",
        verbose_name="撤证人",
    )
    revoked_at = models.DateTimeField("撤证时间", null=True, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_op_recall"
        verbose_name = "实操待撤证清单"
        verbose_name_plural = "实操待撤证清单"
        constraints = [
            models.UniqueConstraint(fields=["publicity", "score"], name="uniq_op_recall_score")
        ]
        indexes = [models.Index(fields=["state"], name="idx_op_recall_state")]

    def __str__(self) -> str:
        return f"{self.xm} {self.kmm}{self.category} {self.get_state_display()}"


# ---------------------------------------------------------------------------
# 证书与编号（M5 发证与编号）
#
# 与老库的对照（2026-12-29 只读探针 `_legacy_tmp/probe_cert_ddl.py` 已核实）：
# - `PXZ_INFO`（78 列）是「培训证」主表：`PXZZH` = 「浙质检 + 6 位流水」、
#   `XH` = 流水，另有 `KMM1..KMM11` 十一个科目位 → 一人一证、科目最多 11 个；
# - `HGZ_INFO`（27 列）是「合格证」但**按科目**存：`HGZ_BH` 是 9 位老编号
#   （地区码 + 年度 + 科目码 + 4 位流水）、`ZT` 0 未申领 / 1 已申领；
# - `MAN_KM`（15 列）人员-科目关系，`KM_FROM` 区分 sgz/hgz。
#
# 三张老表结构互相冲突（按人 vs 按科目、6 位 vs 9 位编号），无法 1:1 兼容，
# 故在新域重建：主表按人（`Certificate`）、科目行（`CertificateSubject`）、
# 变更记录（`CertificateChange`），外加取号台账（`CertificateNumberLedger`）。
# 1:1 兼容层留到「数据迁移」段，届时按人聚合 `PXZ_INFO` 的 11 个科目位灌入。
#
# 两个编号的分工（口径见 README「证书编号」一节）：
# - **合格证编号** `hgz_no`（老 Django `views.py` 取号、`get_certificate_info`
#   与 SOAP `pxzbh` 都用它）= 新系统唯一对外编号，本段按「最大 +1」取号；
# - **证书编号** `cert_no`（老 `PXZ_INFO.PXZZH`）= 历史回填序列，新系统不再取号，
#   只在老证迁移时写入，换证与增科都原样沿用。
# ---------------------------------------------------------------------------
class CertificateNumberLedger(models.Model):
    """编号台账：一条序列一行，取号必须在本行上加锁后 +1。

    不靠 Redis 锁也不靠自增主键，只用数据库行锁（`select_for_update`）保证
    并发下不重号——自增主键会在回滚时跳号，老系统的「最大 +1」口径也不允许跳号。
    """

    SERIES_HGZ = "hgz_no"

    id = models.BigAutoField(primary_key=True)
    series = models.CharField("序列名", max_length=32, unique=True)
    prefix = models.CharField("前缀", max_length=16, blank=True, default="浙质检")
    width = models.PositiveSmallIntegerField("流水位数", default=6)
    current = models.PositiveIntegerField("当前流水号", default=0)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_cert_number_ledger"
        verbose_name = "证书编号台账"
        verbose_name_plural = "证书编号台账"

    def __str__(self) -> str:
        return f"{self.series} {self.current}"

    def next_code(self) -> str:
        """按老口径补零：前缀 + 当前流水（宽度不足左补 0）。"""
        return f"{self.prefix}{self.current:0{self.width}d}"


class Certificate(models.Model):
    """证书主表：一人一张（按身份证唯一），科目明细在 `CertificateSubject`。

    `state` 只区分「有效 / 已撤」，发证进度看科目行的 `pre_issued → issued`。

    单位两套口径（2026-12-30 业务定稿，老系统只有单一单位，宜搭拆成四个字段）：

    - **主体机构**=`dwid/dwm/area_code/area_name`+`unit` 外键：证书挂在哪个机构名下，
      对应宜搭 8D65「主体机构名称」`textField_logkj5xz` /「主体机构地区」
      `textField_logkj5y0`；历史数据来自老库证书记录的单位与发证地区。
    - **从业机构**=`practice_unit_name/practice_area_code/practice_area_name`：
      持证人真实工作单位，对应宜搭「从业机构名称」`multiSelectField_logkj5y1`
      （备用 `textareaField_m03ajeu9`）/「从业机构地区」`textField_lsafpv4k`。
      地市协会可见范围按**从业机构地区**收敛（分公司跨地区场景听人的，不听证的）。

    两套字段各自独立，不相互覆盖：历史数据先取同一个值，等宜搭从业机构字段
    导进来后再由回填命令覆盖从业侧。
    """

    STATE_VALID = "valid"
    STATE_REVOKED = "revoked"
    STATE_CHOICES = [
        (STATE_VALID, "有效"),
        (STATE_REVOKED, "已撤证"),
    ]

    SOURCE_PUBLICITY = "publicity"
    SOURCE_API = "api"
    SOURCE_MANUAL = "manual"
    SOURCE_LEGACY = "legacy"
    SOURCE_CHOICES = [
        (SOURCE_PUBLICITY, "公示后发证"),
        (SOURCE_API, "按身份证触发"),
        (SOURCE_MANUAL, "人工发证"),
        (SOURCE_LEGACY, "老证迁移"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, unique=True)
    dwid = models.CharField("主体机构ID", max_length=36, blank=True, default="")
    dwm = models.CharField("主体机构名称", max_length=300, blank=True, default="")
    area_code = models.CharField("主体机构地区代码", max_length=2, blank=True, default="")
    area_name = models.CharField("主体机构地区名称", max_length=36, blank=True, default="")
    practice_unit_name = models.CharField("从业机构名称", max_length=300, blank=True, default="")
    practice_area_code = models.CharField("从业机构地区代码", max_length=2, blank=True, default="")
    practice_area_name = models.CharField("从业机构地区名称", max_length=36, blank=True, default="")
    unit = models.ForeignKey(
        Unit,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="unit_id",
        related_name="certificates",
        verbose_name="主体机构主数据",
    )
    # 合格证编号：对外唯一编号（二维码、SOAP pxzbh、换证都认它）
    hgz_no = models.CharField("合格证编号", max_length=32, unique=True)
    # 证书编号：老证历史号（如 浙质检017945），新系统只沿用不取号
    cert_no = models.CharField("证书编号", max_length=32, blank=True, default="")
    version = models.PositiveSmallIntegerField("证书版本", default=1)
    state = models.CharField(
        "证书状态", max_length=16, choices=STATE_CHOICES, default=STATE_VALID
    )
    source = models.CharField(
        "来源", max_length=16, choices=SOURCE_CHOICES, default=SOURCE_PUBLICITY
    )
    first_issued_at = models.DateTimeField("首次发证时间", null=True, blank=True)
    renew_count = models.PositiveSmallIntegerField("换证次数", default=0)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_certificate"
        verbose_name = "证书"
        verbose_name_plural = "证书"
        indexes = [
            models.Index(fields=["xm"], name="idx_ecert_xm"),
            models.Index(fields=["state"], name="idx_ecert_state"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.hgz_no}"


class CertificateSubject(models.Model):
    """证书科目行：一个人 × 一个科目 × 一个承诺类别一行。

    与老 `PXZ_INFO.KMM1..11` 的位宽表等价，但按行存，科目数不再受 11 个限制。
    `source` 记录这行怎么来的：首证 / 增科 / 换证 / 老证迁移。

    上一版培训证科目（M9）：`prev_cert_no` 非空的行表示「这行属于上一版培训证」，
    宜搭 D943「证书编号」字段就是它的来源。这类行只作为继续教育换证的**候选科目**，
    不参与证书 PDF 渲染；换证只转本批「完成」的科目，未完成科目继续留在培训证侧。
    转换完成后写 `converted_at` / `converted_batch`，行本身保留（历史可查）。
    """

    STATE_PRE_ISSUED = "pre_issued"
    STATE_ISSUED = "issued"
    STATE_REVOKED = "revoked"
    STATE_CHOICES = [
        (STATE_PRE_ISSUED, "待发证"),
        (STATE_ISSUED, "已发证"),
        (STATE_REVOKED, "已撤销"),
    ]

    SOURCE_FIRST = "first"
    SOURCE_ADD = "add"
    SOURCE_RENEW = "renew"
    SOURCE_LEGACY = "legacy"
    SOURCE_CHOICES = [
        (SOURCE_FIRST, "首次发证"),
        (SOURCE_ADD, "增科"),
        (SOURCE_RENEW, "换证"),
        (SOURCE_LEGACY, "老证迁移"),
    ]

    # 科目代际：新培训发证（分 A/B 类）/ 继续教育换证（无类别）/ 上一版培训证科目 /
    # 旧合格证（2007–2017）/ 上岗证 —— 后两代只做历史留存，不参与换证与出证
    KIND_CERT = "cert"
    KIND_RENEW = "renew"
    KIND_PREV = "prev"
    KIND_HGZ_OLD = "hgz_old"
    KIND_SGZ = "sgz"
    KIND_CHOICES = [
        (KIND_CERT, "新培训发证"),
        (KIND_RENEW, "继续教育换证"),
        (KIND_PREV, "上一版培训证科目"),
        (KIND_HGZ_OLD, "旧合格证科目"),
        (KIND_SGZ, "上岗证"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    certificate = models.ForeignKey(
        Certificate,
        on_delete=models.CASCADE,
        db_column="certificate_id",
        related_name="subjects",
        verbose_name="证书",
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="application_id",
        related_name="cert_subjects",
        verbose_name="报名记录",
    )
    km_code = models.CharField("科目代码", max_length=2, blank=True, default="")
    kmm = models.CharField("科目名称", max_length=60, blank=True, default="")
    # 只有新培训发证的科目才分 A/B；继续教育换证行与上一版培训证科目都没有类别，留空
    category = models.CharField("承诺类别", max_length=2, blank=True, default="")
    kind = models.CharField(
        "科目代际", max_length=8, choices=KIND_CHOICES, default=KIND_CERT
    )
    state = models.CharField(
        "发证状态", max_length=16, choices=STATE_CHOICES, default=STATE_PRE_ISSUED
    )
    source = models.CharField(
        "来源", max_length=8, choices=SOURCE_CHOICES, default=SOURCE_FIRST
    )
    practical_result = models.CharField("实操考核", max_length=24, blank=True, default="")
    issued_at = models.DateTimeField("发证时间", null=True, blank=True)
    # 上一版培训证编号：宜搭 D943「证书编号」字段的口径，非空即「旧科目」行
    prev_cert_no = models.CharField(
        "上一版培训证编号", max_length=32, blank=True, default="", db_index=True
    )
    # 上一版专业名称原写法（如「见证取样检测（通用）」），映射前的值
    legacy_major = models.CharField("上一版专业名称", max_length=60, blank=True, default="")
    converted_at = models.DateTimeField("科目转换时间", null=True, blank=True)
    converted_batch = models.ForeignKey(
        "EduBatch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="converted_batch_id",
        related_name="converted_subjects",
        verbose_name="转换批次",
    )
    # 来源链路：换证生成的新科目行指回被换掉的上一版科目行（老行原样保留）
    source_subject = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="source_subject_id",
        related_name="derived_subjects",
        verbose_name="来源上一版科目",
    )
    note = models.CharField("备注", max_length=200, blank=True, default="")
    # 新标准已取消的培训证科目（如 05 建筑智能化）：不换证，只打标记
    deprecated = models.BooleanField("新标准已取消", default=False)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_certificate_subject"
        verbose_name = "证书科目"
        verbose_name_plural = "证书科目"
        constraints = [
            # 代际不同即两行：换证行（无类别）与新发证行（A/B）可以并存，互不覆盖。
            models.UniqueConstraint(
                fields=["certificate", "kind", "prev_cert_no", "km_code", "kmm", "category"],
                name="uniq_cert_subject",
            )
        ]
        indexes = [
            models.Index(fields=["state"], name="idx_ecs_state"),
            models.Index(fields=["prev_cert_no", "converted_at"], name="idx_ecs_prev_conv"),
            models.Index(fields=["kind", "deprecated"], name="idx_ecs_kind_dep"),
        ]

    def __str__(self) -> str:
        return f"{self.display_name} [{self.get_state_display()}]"

    @property
    def has_category(self) -> bool:
        """只有新培训发证的科目才分 A/B；换证行与上一版科目没有类别。"""
        return self.kind == self.KIND_CERT and bool(self.category)

    @property
    def display_name(self) -> str:
        """台账/证书展示用：有类别才拼 A/B。"""
        return f"{self.kmm}{self.category}" if self.has_category else self.kmm


class CertificateChange(models.Model):
    """证书变更记录。

    字段照宜搭「证书变更记录」表单 `FORM-73E91A6EB357447E88501189E6CB0732Q9VA`
    的语义重建；`content` 存人类可读的一行摘要，`preview` 输出宜搭同形的
    `{date,type,content}` JSON（扫码页「预览」与台账都读它）。
    只读宜搭、不反向回写（宜搭侧仍由人工编辑后导入）。
    """

    # 变更类型：与宜搭 `selectField_loli9d0f` 的 18 个选项对应，
    # 中文即显示值（前 17 项顺序与表单配置顺序一致，第 18 项追加在后）。
    # 前 17 项来自表单 `dataSource` 与交接文档 §4.2；第 18 项「单位整体变更」由业务
    # 2026-12-30 确认（表单数据里 9 行用全称、1 行写简写「单位整体」，导入时归入同一 code）。
    TYPE_ADD_SUBJECT = "add_subject"
    TYPE_HIDE_CERT = "hide_cert"
    TYPE_PENDING_CHECK = "pending_check"
    TYPE_RECALL = "recall"
    TYPE_UNIT_CANCEL = "unit_cancel"
    TYPE_UNIT_MERGE = "unit_merge"
    TYPE_UNIT_SPLIT = "unit_split"
    TYPE_EDUCATION = "education"
    TYPE_TRANSFER = "transfer"
    TYPE_INSTITUTION_NAME = "institution_name"
    TYPE_PLACE = "place"
    TYPE_OP_RESULT = "op_result"
    TYPE_CERT_CONTENT = "cert_content"
    TYPE_AUTH_ITEM = "auth_item"
    TYPE_RESIGN = "resign"
    TYPE_HIDE_RECORD = "hide_record"
    TYPE_BUSINESS_PLACE = "business_place"
    TYPE_UNIT_OVERALL = "unit_overall"
    TYPE_CHOICES = [
        (TYPE_ADD_SUBJECT, "增加专业类别"),
        (TYPE_HIDE_CERT, "隐证"),
        (TYPE_PENDING_CHECK, "待核查"),
        (TYPE_RECALL, "收回"),
        (TYPE_UNIT_CANCEL, "单位注销"),
        (TYPE_UNIT_MERGE, "单位合并"),
        (TYPE_UNIT_SPLIT, "单位分立"),
        (TYPE_EDUCATION, "继续教育"),
        (TYPE_TRANSFER, "人员流动"),
        (TYPE_INSTITUTION_NAME, "机构名称变更"),
        (TYPE_PLACE, "从业场所变更"),
        (TYPE_OP_RESULT, "实操抽查考核结果"),
        (TYPE_CERT_CONTENT, "证书管理内容变更"),
        (TYPE_AUTH_ITEM, "从业授权项目"),
        (TYPE_RESIGN, "离职"),
        (TYPE_HIDE_RECORD, "变更记录隐藏"),
        (TYPE_BUSINESS_PLACE, "营业场所变更"),
        (TYPE_UNIT_OVERALL, "单位整体变更"),
    ]

    # 扫码页只把 4 种类型渲染成结构化区块，其余类型只进「预览」全量列表。
    # 值是 (目标列表, 页面显示的 type)。「单位整体变更」与「机构名称变更」同口径，
    # 都进机构分区、页面都显示「整体变更」（现网 4 分区里机构块的固定文案）。
    SECTION_INSTITUTION = "institution_records"
    SECTION_PLACE = "place_records"
    SECTION_EDUCATION = "next_education_records"
    SECTION_MAP = {
        TYPE_INSTITUTION_NAME: (SECTION_INSTITUTION, "整体变更"),
        TYPE_UNIT_OVERALL: (SECTION_INSTITUTION, "整体变更"),
        TYPE_TRANSFER: (SECTION_INSTITUTION, "人员流动"),
        TYPE_PLACE: (SECTION_PLACE, "从业场所变更"),
        TYPE_EDUCATION: (SECTION_EDUCATION, "继续教育"),
    }

    SOURCE_SYSTEM = "system"
    SOURCE_YIDA = "yida"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = [
        (SOURCE_SYSTEM, "系统生成"),
        (SOURCE_YIDA, "宜搭导入"),
        (SOURCE_MANUAL, "手工新增"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    certificate = models.ForeignKey(
        Certificate,
        on_delete=models.CASCADE,
        db_column="certificate_id",
        related_name="changes",
        verbose_name="证书",
    )
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    change_date = models.DateField("变更日期", null=True, blank=True)
    change_type = models.CharField(
        "变更类型", max_length=20, choices=TYPE_CHOICES, default=TYPE_CERT_CONTENT
    )
    cert_no = models.CharField("证书编号", max_length=32, blank=True, default="")
    old_unit = models.CharField("原单位", max_length=300, blank=True, default="")
    new_unit = models.CharField("新单位", max_length=300, blank=True, default="")
    old_place = models.CharField("原场所", max_length=300, blank=True, default="")
    new_place = models.CharField("新场所", max_length=300, blank=True, default="")
    subjects = models.CharField("变更科目", max_length=300, blank=True, default="")
    edu_major = models.CharField("继续教育专业", max_length=60, blank=True, default="")
    credit = models.CharField("继续教育学分", max_length=20, blank=True, default="")
    content = models.CharField("变更内容（扫码页展示）", max_length=300, blank=True, default="")
    source = models.CharField(
        "来源", max_length=8, choices=SOURCE_CHOICES, default=SOURCE_SYSTEM
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="created_by_id",
        related_name="enroll_cert_changes",
        verbose_name="记录人",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        db_table = "enroll_certificate_change"
        verbose_name = "证书变更记录"
        verbose_name_plural = "证书变更记录"
        indexes = [
            models.Index(fields=["certificate", "change_date"], name="idx_ecc_cert_date"),
            models.Index(fields=["sfzhm", "change_date"], name="idx_ecc_sfzhm_date"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.get_change_type_display()}"

    @property
    def date_text(self) -> str:
        """扫码页与预览统一的中文日期口径（无日期时留空）。"""
        return self.change_date.strftime("%Y年%m月%d日") if self.change_date else ""

    @property
    def preview(self) -> str:
        """宜搭 `textareaField_ltnqcekx` 同形的预览 JSON：`{date,type,content}`。"""
        return json.dumps(
            {
                "date": self.date_text,
                "type": self.get_change_type_display(),
                "content": self.content,
            },
            ensure_ascii=False,
        )


# ---------------------------------------------------------------------------
# 注册审核（M10）：老表 1:1 兼容层
#
# 六栏（省协会「注册审核」）原来只有页面没有后端，这次落到老库**已有的**四张表上，
# 列名、宽度、枚举全部照抄 Oracle `SGZ2` 数据字典（2027-01-01 只读导出
# `all_tab_columns` + `all_col_comments`），语义不动：
#   CONFIG_PARAS        单位注册/密码重置是否要审核的开关（老系统就用这张表）
#   DW_SUBMIT2          单位注册/完善申请（ty 区分新注册、老注册、完善）
#   DW_ZHMM_SQ2         单位账号密码重置申请
#   MAN_EDIT_SQ(+FIELDS) 机构申请修改/删除人员，逐字段记录修改前后值
# 行为差异只写在服务层（`unit_apply.py`），不在表上另造列。
# ---------------------------------------------------------------------------
class ConfigPara(models.Model):
    """`CONFIG_PARAS` 系统配置参数（老系统 key-value 表，这里只用注册审核三个开关）。"""

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    code = models.CharField("配置代码", max_length=60, unique=True)
    v = models.CharField("配置值", max_length=60, null=True, blank=True, default="")
    bz = models.CharField("配置参数意义", max_length=200, null=True, blank=True, default="")

    class Meta:
        db_table = "config_paras"
        verbose_name = "系统配置参数"
        verbose_name_plural = "系统配置参数"

    def __str__(self) -> str:
        return f"{self.code}={self.v}"


class DwSubmit2(models.Model):
    """`DW_SUBMIT2` 检测机构注册/完善申请（除考试外）。

    `ty`：0=新单位注册，1=旧单位注册，2=信息完善，3=旧单位注册及完善；
    `zt`：0=未审批，1=通过，2=未通过。营业执照片在 `yyzz`（BLOB）。
    """

    TY_NEW = "0"
    TY_OLD = "1"
    TY_FULL = "2"
    TY_OLD_FULL = "3"
    TY_CHOICES = [
        (TY_NEW, "新单位注册"),
        (TY_OLD, "老单位注册账号"),
        (TY_FULL, "单位完善"),
        (TY_OLD_FULL, "老单位注册及完善"),
    ]

    ZT_PENDING = "0"
    ZT_PASSED = "1"
    ZT_REJECTED = "2"
    ZT_CHOICES = [
        (ZT_PENDING, "未审批"),
        (ZT_PASSED, "审核通过"),
        (ZT_REJECTED, "审核不通过"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    ty = models.CharField("提交类型", max_length=1, choices=TY_CHOICES, default=TY_NEW)
    area_code = models.CharField("地区代码", max_length=2, null=True, blank=True, default="")
    area_name = models.CharField("地区", max_length=32, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    name = models.CharField("名称", max_length=300, null=True, blank=True, default="")
    dwty = models.CharField(
        "检测单位类型", max_length=32, null=True, blank=True, default="", 
    )
    tax_bh = models.CharField("税号", max_length=60, null=True, blank=True, default="")
    address = models.CharField("单位地址", max_length=300, null=True, blank=True, default="")
    lxr = models.CharField("单位联系人", max_length=32, null=True, blank=True, default="")
    tel = models.CharField("单位固定电话", max_length=32, null=True, blank=True, default="")
    tel_move = models.CharField("单位移动电话", max_length=32, null=True, blank=True, default="")
    email = models.CharField("单位E-mail", max_length=80, null=True, blank=True, default="")
    yyzz = models.BinaryField("营业执照影印件", null=True, blank=True)
    pxzh = models.CharField("培训报名账号", max_length=60, null=True, blank=True, default="")
    pxmm = models.CharField("培训报名密码", max_length=60, null=True, blank=True, default="")
    kszh = models.CharField("考试报名账号", max_length=60, null=True, blank=True, default="")
    ksmm = models.CharField("考试报名密码", max_length=60, null=True, blank=True, default="")
    ip = models.CharField("注册用户IP", max_length=32, null=True, blank=True, default="")
    addt = models.DateTimeField("提交时间", null=True, blank=True)
    zt = models.CharField(
        "数据状态", max_length=1, choices=ZT_CHOICES, null=True, blank=True, default=ZT_PENDING
    )
    sh_t = models.DateTimeField("审核时间", null=True, blank=True)
    yj = models.CharField("审批时意见，备注", max_length=100, null=True, blank=True, default="")
    is_auto_sh = models.CharField(
        "是否自动审核通过", max_length=1, null=True, blank=True, default=""
    )
    # 新系统补列（老表没有）：提交这条申请的登录账号，审批通过后按它绑定单位；
    # 老库这张表是按「未登录也能填」设计的，新系统要求先有账号，故补一列。
    applicant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="applicant_id",
        related_name="enroll_dw_submits",
        verbose_name="提交账号",
    )

    class Meta:
        db_table = "dw_submit2"
        verbose_name = "单位注册/完善申请"
        verbose_name_plural = "单位注册/完善申请"
        indexes = [
            models.Index(fields=["ty", "zt"], name="idx_dwsubmit2_ty_zt"),
            models.Index(fields=["dwid"], name="idx_dwsubmit2_dwid"),
        ]

    def __str__(self) -> str:
        return f"{self.name or self.dwid} {self.get_ty_display()} {self.get_zt_display()}"

    @property
    def is_pending(self) -> bool:
        return self.zt == self.ZT_PENDING

    @property
    def is_rejected(self) -> bool:
        return self.zt == self.ZT_REJECTED


class DwZhmmSq2(models.Model):
    """`DW_ZHMM_SQ2` 单位账号密码重置申请（除考试外）。"""

    ZT_PENDING = "0"
    ZT_PASSED = "1"
    ZT_REJECTED = "2"
    ZT_CHOICES = [
        (ZT_PENDING, "未审批"),
        (ZT_PASSED, "审批通过"),
        (ZT_REJECTED, "审批未通过"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    name = models.CharField("单位名", max_length=300, null=True, blank=True, default="")
    dwid = models.CharField("单位ID", max_length=36, null=True, blank=True, default="")
    zh = models.CharField("账号", max_length=60, null=True, blank=True, default="")
    mm = models.CharField("密码", max_length=60, null=True, blank=True, default="")
    addt = models.DateTimeField("申请时间", null=True, blank=True)
    zt = models.CharField(
        "状态", max_length=1, choices=ZT_CHOICES, null=True, blank=True, default=ZT_PENDING
    )
    sh_t = models.DateTimeField("审批时间", null=True, blank=True)
    yj = models.CharField("申请意见", max_length=300, null=True, blank=True, default="")
    ip = models.CharField("注册用户的IP", max_length=32, null=True, blank=True, default="")

    class Meta:
        db_table = "dw_zhmm_sq2"
        verbose_name = "单位账号密码重置申请"
        verbose_name_plural = "单位账号密码重置申请"
        indexes = [models.Index(fields=["dwid", "zt"], name="idx_dwzhmm2_dw_zt")]

    def __str__(self) -> str:
        return f"{self.name or self.dwid} 改账号密码"


class ManEditSq(models.Model):
    """`MAN_EDIT_SQ` 机构申请修改/删除人员。

    `ty`：edit=修改申请，del=删除请求；`zt`：0=未批准，1=批准，2=不批准，
    3=批准但限制了某些字段；`edited`=机构是否已经修改/删除（新系统批准时直接代执行，
    置 1 并写 `edit_t`）。
    """

    TY_EDIT = "edit"
    TY_DEL = "del"
    TY_CHOICES = [(TY_EDIT, "修改申请"), (TY_DEL, "删除申请")]

    ZT_PENDING = "0"
    ZT_PASSED = "1"
    ZT_REJECTED = "2"
    ZT_PARTIAL = "3"
    ZT_CHOICES = [
        (ZT_PENDING, "申请了未批准"),
        (ZT_PASSED, "批准"),
        (ZT_REJECTED, "不批准"),
        (ZT_PARTIAL, "批准但限制了某些字段"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    dwid = models.CharField("申请修改人员的单位ID", max_length=36, null=True, blank=True, default="")
    dwm = models.CharField("单位名称", max_length=3000, null=True, blank=True, default="")
    sqr = models.CharField("申请人", max_length=32, null=True, blank=True, default="")
    lxdh = models.CharField("申请人的联系电话", max_length=32, null=True, blank=True, default="")
    ty = models.CharField("类型", max_length=32, choices=TY_CHOICES, default=TY_EDIT)
    u_id = models.CharField("申请修改的人员ID", max_length=36, null=True, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, null=True, blank=True, default="")
    sfzhm = models.CharField("身份证号码", max_length=18, null=True, blank=True, default="")
    yy = models.CharField("修改原因", max_length=2000, null=True, blank=True, default="")
    addt = models.DateTimeField("申请时间", null=True, blank=True)
    zt = models.CharField(
        "状态", max_length=1, choices=ZT_CHOICES, null=True, blank=True, default=ZT_PENDING
    )
    yy2 = models.CharField("不批准时的理由", max_length=1000, null=True, blank=True, default="")
    sh_t = models.DateTimeField("审核时间", null=True, blank=True)
    edited = models.CharField(
        "机构是否已经修改、删除了", max_length=1, null=True, blank=True, default="0"
    )
    edit_t = models.DateTimeField("机构修改或删除时间", null=True, blank=True)
    mycx = models.CharField("mycx", max_length=1, null=True, blank=True, default="")
    # 新系统补列（老表没有）：申请里的人能否在 `pxbm` 按身份证对上。
    # 对不上也照样落库（老数据要查得到），只打标记，便于统计与人工核对。
    target_matched = models.CharField(
        "是否对上报名人员（新系统补列）", max_length=1, null=True, blank=True, default=""
    )
    target_note = models.CharField(
        "对不上原因（新系统补列）", max_length=100, null=True, blank=True, default=""
    )

    class Meta:
        db_table = "man_edit_sq"
        verbose_name = "人员修改删除申请"
        verbose_name_plural = "人员修改删除申请"
        indexes = [
            models.Index(fields=["dwid", "zt"], name="idx_maneditsq_dw_zt"),
            models.Index(fields=["u_id"], name="idx_maneditsq_uid"),
        ]

    def __str__(self) -> str:
        return f"{self.dwm or self.dwid} {self.get_ty_display()} {self.xm or ''}"

    @property
    def is_pending(self) -> bool:
        return self.zt == self.ZT_PENDING

    @property
    def is_approved(self) -> bool:
        return self.zt in (self.ZT_PASSED, self.ZT_PARTIAL)


class ManEditSqField(models.Model):
    """`MAN_EDIT_SQ_FIELDS` 修改申请逐字段的前后值（删除时保留删除前内容）。"""

    FIELD_TYPE_CHOICES = [("c", "串"), ("n", "数字"), ("t", "时间日期"), ("b", "二进制")]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    fid = models.CharField("父ID（MAN_EDIT_SQ.id）", max_length=36)
    xh = models.IntegerField("字段序号", null=True, blank=True)
    field_name = models.CharField("要修改的字段名称", max_length=100, null=True, blank=True, default="")
    field_hz = models.CharField("字段汉字解释", max_length=100, null=True, blank=True, default="")
    field_type = models.CharField(
        "字段类型标记", max_length=1, choices=FIELD_TYPE_CHOICES, null=True, blank=True, default="c"
    )
    input_char_type = models.CharField(
        "输入的字符类型", max_length=1, null=True, blank=True, default="c"
    )
    is_drop_list = models.CharField("是否为下拉框", max_length=1, null=True, blank=True, default="0")
    max_len = models.IntegerField("最大长度限制", null=True, blank=True, default=0)
    old_value = models.CharField("修改前值", max_length=1000, null=True, blank=True, default="")
    old_code = models.CharField("旧值的代码", max_length=2, null=True, blank=True, default="")
    old_blob = models.BinaryField("修改前二进制值", null=True, blank=True)
    is_have_value_ob = models.CharField(
        "OLD_VALUE是否有值", max_length=1, null=True, blank=True, default="0"
    )
    new_value = models.CharField("修改后值", max_length=1000, null=True, blank=True, default="")
    new_code = models.CharField("新值的代码", max_length=2, null=True, blank=True, default="")
    new_blob = models.BinaryField("修改后二进制值", null=True, blank=True)
    is_have_value_nb = models.CharField(
        "NEW_BLOB是否有值", max_length=1, null=True, blank=True, default="0"
    )
    is_ok = models.CharField("该字段协会是否批准修改", max_length=1, null=True, blank=True, default="")

    class Meta:
        db_table = "man_edit_sq_fields"
        verbose_name = "人员修改申请字段明细"
        verbose_name_plural = "人员修改申请字段明细"
        ordering = ["xh"]
        indexes = [models.Index(fields=["fid"], name="idx_maneditsqf_fid")]

    def __str__(self) -> str:
        return f"{self.field_hz or self.field_name}: {self.old_value} → {self.new_value}"


# ---------------------------------------------------------------------------
# 继续教育批次与一键批量换证（M8）
#
# 现网是「Excel 名单 + 脚本 + redis 队列」三段人工链路；新系统收敛成：
# 建批次（报名中）→ 从当前证书持有人里报名（可重复报名/重新培训）→
# 逐人登记培训结果（宜搭 `selectField_lol5numl` 五值）→ 一键批量换证任务
# （沿用编号与版本、换证次数 +1、写「继续教育」变更记录、重出 PDF），
# 任务有明细与失败重试。对外单条接口 `gen_single_certificate` 行为不变。
# ---------------------------------------------------------------------------
class EduBatch(models.Model):
    """继续教育批次：一个批次 = 一轮培训（可对应 2024 年那种没做完的补报轮次）。"""

    STATE_DRAFT = "draft"
    STATE_ENROLLING = "enrolling"
    STATE_CLOSED = "closed"
    STATE_CHOICES = [
        (STATE_DRAFT, "未开放报名"),
        (STATE_ENROLLING, "报名中"),
        (STATE_CLOSED, "已截止"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch_no = models.CharField("继续教育批次号", max_length=32, unique=True)
    yyyy = models.CharField("年度", max_length=4, blank=True, default="")
    title = models.CharField("批次名称", max_length=120, blank=True, default="")
    major = models.CharField("默认继续教育专业", max_length=60, blank=True, default="")
    state = models.CharField(
        "批次状态", max_length=16, choices=STATE_CHOICES, default=STATE_DRAFT
    )
    note = models.CharField("备注", max_length=200, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="created_by_id",
        related_name="enroll_edu_batches",
        verbose_name="创建人",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    opened_at = models.DateTimeField("开放报名时间", null=True, blank=True)
    closed_at = models.DateTimeField("截止报名时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_edu_batch"
        verbose_name = "继续教育批次"
        verbose_name_plural = "继续教育批次"
        indexes = [
            models.Index(fields=["state", "yyyy"], name="idx_edu_batch_state"),
        ]

    def __str__(self) -> str:
        return f"{self.batch_no} {self.get_state_display()}"


class EduEnrollment(models.Model):
    """继续教育报名：**一个科目一行**（上一版培训证的科目行 × 批次）。

    口径（M9 返工）：候选是「上一版培训证编号非空且尚未转换」的科目行，
    同一人只要还有未转换科目就必须在名单里；换证只转本批「完成」的科目，
    未完成科目继续留在培训证侧，不做整证换证。
    """

    RESULT_UNTRAINED = "untrained"
    RESULT_DONE = "done"
    RESULT_UNDONE = "undone"
    RESULT_ABSENT = "absent"
    RESULT_BREACH = "breach"
    # 与宜搭 `selectField_lol5numl`（继续教育培训结果）一致的五值
    RESULT_CHOICES = [
        (RESULT_UNTRAINED, "未培训"),
        (RESULT_DONE, "完成"),
        (RESULT_UNDONE, "未完成"),
        (RESULT_ABSENT, "缺堂"),
        (RESULT_BREACH, "违纪"),
    ]

    STATE_ENROLLED = "enrolled"
    STATE_TRAINED = "trained"
    STATE_CHOICES = [
        (STATE_ENROLLED, "已报名"),
        (STATE_TRAINED, "已登记结果"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch = models.ForeignKey(
        EduBatch,
        on_delete=models.CASCADE,
        db_column="batch_id",
        related_name="enrollments",
        verbose_name="继续教育批次",
    )
    certificate = models.ForeignKey(
        Certificate,
        on_delete=models.CASCADE,
        db_column="certificate_id",
        related_name="edu_enrollments",
        verbose_name="证书",
    )
    # 报名粒度 = 科目行（上一版培训证科目）；同一人同批可以有多条
    subject = models.ForeignKey(
        CertificateSubject,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_column="subject_id",
        related_name="edu_enrollments",
        verbose_name="证书科目",
    )
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    hgz_no = models.CharField("合格证编号", max_length=32, blank=True, default="")
    major = models.CharField("继续教育专业", max_length=60, blank=True, default="")
    # 目标专业：一对多的老科目在报名时由人自选（报 1 个或 3 个都行），换证只按它生成
    target_major = models.CharField("目标专业（换证后）", max_length=60, blank=True, default="")
    result = models.CharField(
        "培训结果", max_length=16, choices=RESULT_CHOICES, default=RESULT_UNTRAINED
    )
    credit = models.CharField("学分", max_length=20, blank=True, default="")
    state = models.CharField(
        "报名状态", max_length=16, choices=STATE_CHOICES, default=STATE_ENROLLED
    )
    trained_at = models.DateField("培训日期", null=True, blank=True)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    renewed_at = models.DateTimeField("最近换证时间", null=True, blank=True)
    renewed_task = models.ForeignKey(
        "EduTask",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="renewed_task_id",
        related_name="renewed_enrollments",
        verbose_name="最近换证任务",
    )
    enrolled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="enrolled_by_id",
        related_name="enroll_edu_enrollments",
        verbose_name="报名人",
    )
    enrolled_at = models.DateTimeField("报名时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        db_table = "enroll_edu_enrollment"
        verbose_name = "继续教育报名"
        verbose_name_plural = "继续教育报名"
        constraints = [
            # 一个老科目在一批里可以报多个目标专业（一对多自选），目标不同就是不同报名行
            models.UniqueConstraint(
                fields=["batch", "subject", "target_major"], name="uniq_edu_batch_subject"
            )
        ]
        indexes = [
            models.Index(fields=["sfzhm"], name="idx_edu_enroll_sfzhm"),
            models.Index(fields=["batch", "result"], name="idx_edu_enroll_result"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.batch.batch_no} {self.subject_name} {self.get_result_display()}"

    @property
    def subject_name(self) -> str:
        """上一版专业名称（原写法）优先，退回映射后的科目名。"""
        if self.subject_id:
            return self.subject.legacy_major or self.subject.kmm
        return self.major


class EduTask(models.Model):
    """一键批量换证任务：一次运行 = 一个任务，逐人明细在 `EduTaskItem`。"""

    STATE_RUNNING = "running"
    STATE_SUCCESS = "success"
    STATE_PARTIAL = "partial"
    STATE_FAILED = "failed"
    STATE_CHOICES = [
        (STATE_RUNNING, "执行中"),
        (STATE_SUCCESS, "全部成功"),
        (STATE_PARTIAL, "部分失败"),
        (STATE_FAILED, "全部失败"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    batch = models.ForeignKey(
        EduBatch,
        on_delete=models.CASCADE,
        db_column="batch_id",
        related_name="tasks",
        verbose_name="继续教育批次",
    )
    state = models.CharField(
        "任务状态", max_length=16, choices=STATE_CHOICES, default=STATE_RUNNING
    )
    total = models.PositiveIntegerField("目标人数", default=0)
    success = models.PositiveIntegerField("成功人数", default=0)
    failed = models.PositiveIntegerField("失败人数", default=0)
    note = models.CharField("备注", max_length=200, blank=True, default="")
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="started_by_id",
        related_name="enroll_edu_tasks",
        verbose_name="发起人",
    )
    started_at = models.DateTimeField("开始时间", auto_now_add=True)
    finished_at = models.DateTimeField("结束时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_edu_task"
        verbose_name = "批量换证任务"
        verbose_name_plural = "批量换证任务"
        indexes = [
            models.Index(fields=["batch", "state"], name="idx_edu_task_state"),
        ]

    def __str__(self) -> str:
        return f"{self.batch.batch_no} {self.get_state_display()} {self.success}/{self.total}"


class EduTaskItem(models.Model):
    """批量换证明细：一人一行，失败原因与重试次数都留在这里。"""

    STATE_PENDING = "pending"
    STATE_SUCCESS = "success"
    STATE_FAILED = "failed"
    STATE_CHOICES = [
        (STATE_PENDING, "待处理"),
        (STATE_SUCCESS, "换证成功"),
        (STATE_FAILED, "换证失败"),
    ]

    id = models.CharField("主键", max_length=36, primary_key=True, default=new_id)
    task = models.ForeignKey(
        EduTask,
        on_delete=models.CASCADE,
        db_column="task_id",
        related_name="items",
        verbose_name="任务",
    )
    enrollment = models.ForeignKey(
        EduEnrollment,
        on_delete=models.CASCADE,
        db_column="enrollment_id",
        related_name="task_items",
        verbose_name="报名记录",
    )
    certificate = models.ForeignKey(
        Certificate,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_column="certificate_id",
        related_name="edu_task_items",
        verbose_name="证书",
    )
    sfzhm = models.CharField("身份证号码", max_length=18, blank=True, default="")
    xm = models.CharField("姓名", max_length=32, blank=True, default="")
    major = models.CharField("继续教育专业", max_length=60, blank=True, default="")
    credit = models.CharField("学分", max_length=20, blank=True, default="")
    state = models.CharField(
        "明细状态", max_length=16, choices=STATE_CHOICES, default=STATE_PENDING
    )
    attempts = models.PositiveSmallIntegerField("尝试次数", default=0)
    error = models.CharField("失败原因", max_length=200, blank=True, default="")
    renewed_at = models.DateTimeField("换证时间", null=True, blank=True)

    class Meta:
        db_table = "enroll_edu_task_item"
        verbose_name = "批量换证明细"
        verbose_name_plural = "批量换证明细"
        constraints = [
            models.UniqueConstraint(fields=["task", "enrollment"], name="uniq_edu_task_item")
        ]
        indexes = [
            models.Index(fields=["state"], name="idx_edu_item_state"),
        ]

    def __str__(self) -> str:
        return f"{self.xm} {self.get_state_display()}"
