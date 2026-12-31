"""左侧菜单：照老系统三套框架的 mainNav（主栏目）+ secMenu（子栏目）原样搬。

来源（GBK 原文，路径 D:\\Work\\run\\00sxh_pxbm\\ks2\\WEB-INF\\jsp\\comm\\）：
- 省协会：framexh.jsp
- 机构：framejc.jsp
- 地市：frameDq.jsp
- 另有接口用户框架 framedi.jsp（十个主栏目里九个被注释，只留「接口数据」），
  本期三档角色（机构/地市/省协会）不含接口用户，故未搬。

每项字段：
  step  老系统 fw2.wxg?step=<step> 的 step 名
  label 老系统菜单文字
  name  新系统 URL 名；None 表示本期未实现，菜单指向「本期未实现」占位页
  flag  "comment"：老系统 JSP 里已注释；"restore"：老已注释、按业务要求恢复

排序、增删一律以老 JSP 为准，不自行归类。
"""

from __future__ import annotations


def _i(step: str, label: str, name: str | None = None, flag: str = "") -> dict:
    return {"step": step, "label": label, "name": name, "flag": flag}


# 菜单项标记：老系统 JSP 里被注释的也要列出来，但不装作已实现
FLAG_NOTES = {
    "comment": "老系统已注释：老 JSP 里这一项被 <!-- --> 包住，本次照样列出，仅作对照",
    "restore": "老系统已注释、按业务要求恢复：老 JSP 里被 <!-- --> 包住，机构端需要这个入口",
}

FLAG_TAGS = {"comment": "老注释", "restore": "恢复"}


# ---------------------------------------------------------------- 机构（framejc.jsp）
UNIT_MENU = [
    # 老框架没有这个入口（老系统注册在登录页、完善/改密在别处），新系统补一组；
    # 主栏目名称后带「新增」标记，step 留空——老系统这几套框架里没有对应菜单
    {
        "key": "unit",
        "label": "单位信息",
        "source": "新系统补充（注册、完善、改密、人员修改申请的统一入口）",
        "tab_tag": "新增",
        "items": [
            _i("", "单位信息与申请", "unit-home"),
            _i("", "人员修改删除申请", "unit-person-change"),
        ],
    },
    {
        "key": "pxz",
        "label": "继续教育报名",
        "source": "framejc.jsp",
        "items": [
            _i("jcdwpxz_pxzBm", "继续教育培训报名"),
            _i("jcdwpxz_pxzDyBmb", "打印报名表"),
        ],
    },
    {
        "key": "px",
        "label": "培训报名",
        "source": "framejc.jsp",
        "items": [
            _i("jcdwpx_addU", "添加人员", "create"),
            # 老系统注释：培训报名分班设置 / 培训报名 / 管理报名数据 / 回复通知 / 打印培训名单
            _i("jcdwpx_setPxbmFp", "培训报名分班设置", flag="comment"),
            _i("jcdwpx_pxbm", "培训报名", flag="restore"),
            _i("jcdwpx_pxbmData", "报名管理", "my-list", flag="restore"),
            _i("jcdwpx_upPxWts", "提交培训委托书"),
            _i("jcdwpx_retNotify", "回复通知", flag="comment"),
            _i("jcdwpx_printPxU", "打印培训名单", flag="comment"),
        ],
    },
    # 老框架没有的入口：新系统按业务需要补的组，主栏目名称后带「新增」标记，
    # step 留空——老系统这几套框架里没有对应菜单，不编造 step
    {
        "key": "op",
        "label": "实操管理",
        "source": "新系统补充（老机构框架把「实操抽取」整组注释了，业务上是另一回事）",
        "tab_tag": "新增",
        "items": [
            _i("", "实操承诺", "promise-list"),
            _i("", "实操成绩", "op-scores"),
            _i("", "待补考", "op-retakes"),
        ],
    },
    {
        "key": "zs",
        "label": "证书查询",
        "source": "新系统补充（老机构框架没有证书菜单）",
        "tab_tag": "新增",
        "items": [
            _i("", "本单位证书", "cert-list"),
            _i("", "变更记录", "cert-changes"),
        ],
    },
]

# ---------------------------------------------------------------- 省协会（framexh.jsp）
PROVINCE_MENU = [
    {
        "key": "xhsh",
        "label": "注册审核",
        "source": "framexh.jsp",
        "items": [
            _i("xhsh_config", "单位注册信息审核配置", "screen"),
            _i("xhsh_newDwSh", "新单位注册审核", "screen"),
            _i("xhsh_oldDwSh", "老单位注册账号", "screen"),
            _i("xhsh_dwFull", "单位完善", "screen"),
            _i("xhsh_photoSh", "照片审核", "screen"),
            _i("xhsh_uEditDelSq", "人员修改删除申请审核", "screen"),
        ],
    },
    {
        "key": "xhpxz",
        "label": "继续教育",
        "source": "framexh.jsp",
        "items": [
            _i("xhpxz_pxzStart", "开始继续教育", "edu-batches"),
            _i("xhpxz_pxzPhotoSh", "报名数据"),
            _i("xhpxz_pxzDataInput", "培训结果导入"),
            _i("xhpxz_pxzCreatePxz", "生成培训证信息"),
            _i("xhpxz_pxzPrintFree", "打印培训证", "cert-list"),
            _i("xhpxz_pxzExportZ", "培训证数据导出"),
            _i("xhpxz_pxzDataTj", "数据统计"),
            _i("xhpxz_moveHgzToPxz", "合格证迁移到培训证"),
        ],
    },
    {
        "key": "xhpx",
        "label": "培训管理",
        "source": "framexh.jsp",
        "items": [
            _i("xhpx_createPxYear", "创建一次培训", "screen"),
            _i("xhpx_glDwPxbmFp", "管理单位分班设置"),
            _i("xhpx_pxbmData", "管理培训报名数据", "screen"),
            _i("xhpx_pxbmExport", "报名数据导出", "screen"),
            _i("xhpx_createPxClass", "创建培训班级", "class-list"),
            _i("xhpx_sendNotify", "给机构发通知"),
            _i("xhpx_shRet", "确认回复"),
            _i("xhpx_pxBdb", "培训报到表"),
            _i("xhpx_pxUAdjust", "培训人员调整"),
            _i("xhpx_inputPxResult", "导入培训结果", flag="comment"),
            _i("xhpxin_inputPxResult", "导入培训结果", "screen"),
            _i("xhpx_exportPxXm", "导出培训名单", "screen"),
            _i("xhpx_dispPxWts", "查看培训委托书", "screen"),
        ],
    },
    {
        "key": "xhks",
        "label": "考试报名",
        "source": "framexh.jsp",
        "items": [
            _i("xhks_ksbmDjcGl", "创建一次考试", "exam-list"),
            _i("xhks_ksbmZgSh", "考试报名资格审核"),
            _i("xhks_ksbmDataCx", "考试报名数据查询"),
            _i("xhks_noKsbmData", "未报名数据明细", flag="comment"),
            _i("xhks_noKsbmData2", "未报名数据统计", flag="comment"),
            _i("xhks_ksbmDataExport", "报名数据导出"),
            _i("xhks_ksbm", "管理员操作报名", flag="comment"),
        ],
    },
    {
        "key": "xhks_zkz",
        "label": "准考证",
        "source": "framexh.jsp",
        "items": [
            _i("xhks_createCc", "创建考场"),
            _i("xhks_moveuToCc", "分配场次人员"),
            _i("xhks_ccus", "场次人员及准考证"),
            _i("xhks_zkzInfoExport", "准考证数据导出"),
            _i("xhks_ccExportAndPrint", "考场导出打印"),
            _i("xhks_sendDownZkz", "下发准考证"),
            _i("xhks_createTableLabel", "打印桌签"),
        ],
    },
    {
        "key": "xhks_kscj",
        "label": "考试成绩",
        "source": "framexh.jsp",
        "items": [
            _i("xhks_inputCj", "成绩导入"),
            _i("xhks_ksResultGl", "考试成绩管理"),
            _i("xhks_ksResultExport", "考试结果导出"),
            _i("xhks_printToPxz", "打印到培训证"),
        ],
    },
    {
        "key": "change",
        "label": "变更管理",
        "source": "framexh.jsp",
        "items": [
            _i("xhch_changeGl", "变更管理", "screen"),
            _i("xhch_dyPxzForChange", "打印培训证", "screen"),
            _i("xhch_exportChangeMx", "导出变更明细", "screen"),
            _i("xhch_noPxzUFlow", "无证人员流动", "screen"),
        ],
    },
    {
        "key": "dwu",
        "label": "单位人员库",
        "source": "framexh.jsp",
        "items": [
            _i("xhdwu_dwGl", "单位管理", "screen"),
            _i("xhdwu_manGl", "人员库管理", "screen"),
            _i("xhdwu_memberDwGl", "会员单位管理", "screen"),
            _i("xhdwu_del4ClassMan", "删除四类人", "screen"),
        ],
    },
    {
        "key": "dataerr",
        "label": "数据纠错",
        "source": "framexh.jsp",
        "items": [
            _i("xherr_pxzUKm", "培训证及人员科目"),
            _i("xherr_dwHavePxz", "单位培训证标记"),
            _i("xherr_dwMember", "会员单位检测"),
            _i("xherr_u", "人员库检测"),
            _i("xherr_dw", "单位库检测"),
            _i("xherr_manyMan", "多表比较人员信息"),
            _i("xherr_bmData", "检测报名数据"),
            _i("xherr_pxzInfoHi", "检测PXZ_INFO_HI"),
            _i("xherr_chData", "变更数据检测"),
            _i("xherr_jaas", "登录用户及授权"),
            _i("xherr_setRightValue", "设置正确的值"),
        ],
    },
    {
        "key": "di",
        "label": "接口数据",
        "source": "framexh.jsp（这一组老地址是 fw.wxg，不是 fw2.wxg）",
        "wxg": "fw.wxg",
        "items": [
            _i("di_dwList", "单位数据"),
            _i("di_manList", "人员数据"),
        ],
    },
    {
        "key": "op",
        "label": "实操管理",
        "source": "新系统补充（老协会框架没有实操菜单）",
        "tab_tag": "新增",
        "items": [
            _i("", "承诺审批", "promise-review-list"),
            _i("", "人员公示", "publicity-list"),
            _i("", "实操确认", "op-review"),
            _i("", "实操公示", "op-publicities"),
            _i("", "待撤证", "op-recalls"),
        ],
    },
]

# ---------------------------------------------------------------- 地市（frameDq.jsp）
CITY_MENU = [
    {
        "key": "dqpx",
        "label": "培训报名",
        "source": "frameDq.jsp",
        "items": [
            _i("dq_queryPxbmData", "查询培训报名数据", "review-list"),
            _i("dq_downPxbmData", "下载培训报名数据"),
            _i("dq_setRealPxBj", "设置真培标记"),
        ],
    },
    {
        "key": "dqks",
        "label": "考试报名",
        "source": "frameDq.jsp",
        "items": [
            _i("dq_queryKsbmData", "查询考试报名数据", "exam-list"),
            _i("dq_downKsbmData", "下载考试报名数据"),
        ],
    },
]

MENUS = {
    "unit": UNIT_MENU,
    "city": CITY_MENU,
    "province": PROVINCE_MENU,
}


def groups_for(role: str) -> list[dict]:
    return MENUS.get(role, [])


def old_url(group: dict, item: dict) -> str:
    """老系统地址：默认 fw2.wxg，接口数据那组是 fw.wxg；新增组没有老地址。"""
    if not item["step"]:
        return "—"
    return "{}?step={}".format(group.get("wxg", "fw2.wxg"), item["step"])


def find(step: str) -> dict | None:
    """按老 step 找菜单项，占位页据此显示主栏目/子栏目/老地址。"""
    for role, groups in MENUS.items():
        for group in groups:
            for item in group["items"]:
                if item["step"] and item["step"] == step:
                    return {"role": role, "group": group, "item": item}
    return None
