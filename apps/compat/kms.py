"""科目状态判定：与老生产 `soap_service/views.py` 的 `manPxzAndKmsInfo` 分支一一对应。

老逻辑写在 SOAP 方法里，逐科目读宜搭子表字段，按「承诺制 / 非承诺制」两套规则算
`km_status`，并在越权/失效情形下整段跳过。这里抽成纯函数，便于单测六个分支。
"""

from __future__ import annotations

INVALID_STATES = ("锁证", "隐证", "已撤证", "注销")
VALID_STATES = ("正常", "实操待考核", "实操待补考")
INVALID_EXAMS = ("补考不合格", "安全管理站抽查不合格")
PASSED_EXAMS = ("首考合格", "补考合格")

PROMISE = "承诺制"
NO_PROMISE = "非承诺制"
ASSESSED = "已考核"
NOT_ASSESSED = "未考核"
NO_DATE_STATUS = "-"

# 回包口径（2026-12-29 业务方确认）：
# - 「主体结构及装饰装修（室内环境）」老客户端不认，**整条过滤掉**，不能只截断名字；
# - 「主体结构及装饰装修（主体结构）」对外统一输出大类名「主体结构及装饰装修」。
# 两条都按「完整科目名比对」实现，不做字符串截断（避免把「…（主体结构）检测」之类误伤）。
INDOOR_ENV_NAMES = (
    "主体结构及装饰装修（室内环境）",
    "主体结构及装饰装修（室内环境）检测",
)
PARENT_STRUCTURE_NAMES = (
    "主体结构及装饰装修（主体结构）",
    "主体结构及装饰装修（主体结构）检测",
)
PARENT_STRUCTURE_NAME = "主体结构及装饰装修"

KMS_FIELDS = ("km_type", "km_status", "km_name")


def _text(row: dict, key: str) -> str:
    return (row.get(key) or "").strip()


def _km_type(row: dict) -> str:
    if _text(row, "selectField_lzqgth0l") == PROMISE or _text(row, "selectField_lzqgth0m") == PROMISE:
        return PROMISE
    return NO_PROMISE


def _skip_reason(row: dict) -> str:
    """补考不合格/撤证锁证等情形整段不输出；返回原因便于测试断言。"""
    exam_a, exam_b = _text(row, "selectField_lzqkbb35"), _text(row, "selectField_lzqrty1l")
    status_a, status_b = _text(row, "selectField_lzqrty1n"), _text(row, "selectField_lzqrty1o")

    a_bad, b_bad = exam_a in INVALID_EXAMS, exam_b in INVALID_EXAMS
    # 双无效，或一侧无效而另一侧为空 → 跳过（老代码三条 if 的等价合并）
    if a_bad and (b_bad or not exam_b) or b_bad and not exam_a:
        return f"exam:{exam_a}/{exam_b}"
    if status_a in INVALID_STATES and status_b in INVALID_STATES:
        return f"status:{status_a}/{status_b}"
    return ""


def _assessed(row: dict) -> bool:
    exam_a, exam_b = _text(row, "selectField_lzqkbb35"), _text(row, "selectField_lzqrty1l")
    status_a, status_b = _text(row, "selectField_lzqrty1n"), _text(row, "selectField_lzqrty1o")
    if exam_a in PASSED_EXAMS or exam_b in PASSED_EXAMS:
        return True
    return status_a == "正常" or status_b == "正常"


def build_kms(rows) -> list[dict]:
    """宜搭子表行 -> 报文里的 `kms` 列表（顺序即子表行序，不排序）。

    非承诺制且两侧日期都为空的老证：状态直接给 `-`，不再做过期/考核判断。
    """
    kms: list[dict] = []
    for row in rows or []:
        name = _text(row, "selectField_lolhb68x")
        if not name:
            continue
        km_type = _km_type(row)
        no_date = not row.get("dateField_lzqgth0q") and not row.get("dateField_lzqli2ga")

        if km_type == NO_PROMISE and no_date:
            status = NO_DATE_STATUS
        else:
            if _skip_reason(row):
                continue
            status = ASSESSED if _assessed(row) else NOT_ASSESSED

        if name in INDOOR_ENV_NAMES:
            continue  # 「…（室内环境）」老客户端不认，整条不出现在回包里
        if name in PARENT_STRUCTURE_NAMES:
            name = PARENT_STRUCTURE_NAME  # 只改名，不截断
        kms.append({"km_type": km_type, "km_status": status, "km_name": name})
    return kms
