"""老证书读模型：构建（staging -> legacy_certificate）与查询筛选。

设计要点：
- 查询侧只碰 `legacy_certificate`（2.3 万行 + 索引），不在页面请求里扫 staging 的 JSON；
- 构建侧一次性扫 PXZ_INFO（2.3 万行）与两张台账（变更 6.9 万行 / 打印 3.3 万行），
  全部为只读 SELECT，只写本库读模型表；
- 日期、`null` 字面量等脏值统一在这里收敛，模板与导出不再做兼容。
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from django.conf import settings
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.archive.models import LegacyCertificate

logger = logging.getLogger(__name__)

EMPTY_VALUES = {"", "null", "NULL", "None", "none"}
CN_DATE_FMT = "%Y年%m月%d日"

CERT_SQL = """
SELECT source_rowid, payload
FROM legacy_row
WHERE source_table = 'PXZ_INFO'
ORDER BY source_rowid
"""

CHANGE_LEDGER_SQL = """
SELECT payload->>'$.PXZZH' AS train_cert_no,
       payload->>'$.CTY'   AS change_type,
       payload->>'$.BLT'   AS changed_at
FROM legacy_row
WHERE source_table = 'CHANGE_EXPORT_SGZ'
"""

PRINT_LEDGER_SQL = """
SELECT payload->>'$.U_ID' AS person_uid,
       payload->>'$.IS_DY' AS is_printed,
       payload->>'$.DY_T'  AS printed_at
FROM legacy_row
WHERE source_table = 'SGZ_DY_HI'
"""

PHOTO_SQL = """
SELECT source_rowid, sha256, mime, object_key, byte_size
FROM legacy_blob
WHERE source_table = 'PXZ_INFO' AND column_name = 'PHOTO'
"""

# Excel 单次导出行数上限：共享 RDS 上不做无上限导出
EXPORT_LIMIT = 50000


# ---------------------------------------------------------------------------
# 脏值归一
# ---------------------------------------------------------------------------
def clean(value) -> str:
    """把 None / '' / 字面量 'null' 统一成空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in EMPTY_VALUES else text


def parse_cn_date(value) -> dt.date | None:
    """解析 '2019年09月23日'，兼容 '2019-09-23' / '2019/09/23'；失败返回 None。"""
    text = clean(value)
    if not text:
        return None
    for fmt in (CN_DATE_FMT, "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(text[:11] if fmt == CN_DATE_FMT else text[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_datetime(value) -> dt.datetime | None:
    """解析台账时间戳；失败返回 None（不因脏值中断整批构建）。"""
    text = clean(value)
    if not text:
        return None
    text = text.replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        return timezone.make_aware(parsed) if settings.USE_TZ else parsed
    return None


def parse_int(value) -> int:
    text = clean(value)
    if not text:
        return 0
    digits = text.split(".")[0]
    return int(digits) if digits.isdigit() else 0


def _load_json(payload) -> dict:
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return {}
    return payload or {}


# ---------------------------------------------------------------------------
# 三张来源的装载
# ---------------------------------------------------------------------------
def load_change_ledger() -> dict[str, tuple[str, dt.datetime | None]]:
    """培训证号 -> (变更类型, 最近变更时间)。同一证多次变更取最新一条。

    台账 CTY 已是老系统页面标签（人员流动 / 单位整体变更 / 遗失补办）；
    兼容万一出现的枚举码（man/dw/bb/ps），统一转成标签。
    """
    code_to_label = dict(LegacyCertificate.CHANGE_ENUM)
    ledger: dict[str, tuple[str, dt.datetime | None]] = {}
    with connection.cursor() as cur:
        cur.execute(CHANGE_LEDGER_SQL)
        for train_no, change_type, changed_at in cur.fetchall():
            train_no = clean(train_no)
            change_type = code_to_label.get(clean(change_type), clean(change_type))
            if not train_no or not change_type:
                continue
            stamp = parse_datetime(changed_at)
            current = ledger.get(train_no)
            if current is None or (stamp and (current[1] is None or stamp > current[1])):
                ledger[train_no] = (change_type, stamp)
    return ledger


def load_print_ledger() -> dict[str, tuple[str, dt.datetime | None]]:
    """人员 U_ID -> (打印状态, 最近打印时间)。同人多条记录时「已打印」优先。"""
    ledger: dict[str, tuple[str, dt.datetime | None]] = {}
    with connection.cursor() as cur:
        cur.execute(PRINT_LEDGER_SQL)
        for uid, is_printed, printed_at in cur.fetchall():
            uid = clean(uid)
            if not uid:
                continue
            stamp = parse_datetime(printed_at)
            done = clean(is_printed) == "1"
            current = ledger.get(uid)
            if current is None:
                ledger[uid] = (
                    LegacyCertificate.PRINT_DONE if done else LegacyCertificate.PRINT_UNDONE,
                    stamp,
                )
                continue
            status = LegacyCertificate.PRINT_DONE if (done or current[0] == LegacyCertificate.PRINT_DONE) else LegacyCertificate.PRINT_UNDONE
            latest = max([d for d in (current[1], stamp) if d], default=None)
            ledger[uid] = (status, latest)
    return ledger


def load_photos() -> dict[str, dict]:
    """源 ROWID -> 照片引用（外置文件 object_key）。"""
    photos: dict[str, dict] = {}
    with connection.cursor() as cur:
        cur.execute(PHOTO_SQL)
        for rowid, sha256, mime, object_key, size in cur.fetchall():
            photos[str(rowid)] = {
                "sha256": clean(sha256),
                "mime": clean(mime),
                "key": clean(object_key),
                "size": int(size) if size is not None else None,
            }
    return photos


# ---------------------------------------------------------------------------
# 构建
# ---------------------------------------------------------------------------
def build(limit: int | None = None, batch_size: int = 500, progress=None) -> dict:
    """重建 legacy_certificate。返回统计字典。"""
    change_map = load_change_ledger()
    print_map = load_print_ledger()
    photos = load_photos()

    stats = {
        "rows": 0,
        "skipped": 0,
        "photos": 0,
        "change_ledger": len(change_map),
        "print_ledger": len(print_map),
        "region": {},
        "change_type": {},
        "print_status": {},
    }

    sql = CERT_SQL + (" LIMIT %s" if limit else "")
    buffer: list[LegacyCertificate] = []

    with transaction.atomic():
        LegacyCertificate.objects.all().delete()
        with connection.cursor() as cur:
            if limit:
                cur.execute(sql, [limit])
            else:
                cur.execute(sql)
            for rowid, payload in cur.fetchall():
                cert = _to_cert(str(rowid), _load_json(payload), change_map, print_map, photos)
                if cert is None:
                    stats["skipped"] += 1
                    continue
                if cert.photo_key:
                    stats["photos"] += 1
                stats["region"][cert.region_name] = stats["region"].get(cert.region_name, 0) + 1
                stats["change_type"][cert.change_type] = stats["change_type"].get(cert.change_type, 0) + 1
                stats["print_status"][cert.print_status] = stats["print_status"].get(cert.print_status, 0) + 1
                buffer.append(cert)
                if len(buffer) >= batch_size:
                    LegacyCertificate.objects.bulk_create(buffer, batch_size=batch_size)
                    stats["rows"] += len(buffer)
                    buffer.clear()
                    if progress:
                        progress(stats["rows"])
        if buffer:
            LegacyCertificate.objects.bulk_create(buffer, batch_size=batch_size)
            stats["rows"] += len(buffer)

    return stats


def _to_cert(rowid, payload, change_map, print_map, photos):
    train_no = clean(payload.get("PXZZH"))
    if not train_no:
        return None

    change_detail = "；".join(
        text for text in (clean(payload.get(f"CHANGE{i}")) for i in range(1, 7)) if text
    )
    ledger = change_map.get(train_no)
    if ledger:
        change_type = ledger[0]
    elif change_detail:
        # 台账无记录时按老系统口径推定：整体更名/整体变更 -> 单位整体变更，其余 -> 人员流动
        change_type = _infer_change_type(change_detail)
    else:
        change_type = LegacyCertificate.CHANGE_NONE

    uid = clean(payload.get("U_ID"))
    print_status, print_at = print_map.get(
        uid, (LegacyCertificate.PRINT_NONE, None)
    )
    photo = photos.get(rowid, {})

    return LegacyCertificate(
        source_table="PXZ_INFO",
        source_rowid=rowid,
        train_cert_no=train_no,
        work_cert_no=clean(payload.get("SGZ_BH")),
        serial_no=parse_int(payload.get("XH")),
        year_term=clean(payload.get("YYYY_DJC")),
        person_name=clean(payload.get("XM")),
        gender=clean(payload.get("XB")),
        id_card=clean(payload.get("SFZHM")),
        person_uid=uid,
        unit_id=clean(payload.get("DWID2")) or clean(payload.get("DWID")),
        org_name=clean(payload.get("DWM2")) or clean(payload.get("DWM")),
        region_code=clean(payload.get("AREA_CODE")),
        region_name=clean(payload.get("AREA_NAME")) or "未标注",
        issue_date=parse_cn_date(payload.get("FZRQ")),
        renew_date=parse_cn_date(payload.get("HZRQ")),
        subject_category=clean(payload.get("KMM1")),
        change_type=change_type,
        change_detail=change_detail,
        print_status=print_status,
        print_at=print_at,
        photo_sha256=photo.get("sha256", ""),
        photo_mime=photo.get("mime", ""),
        photo_key=photo.get("key", ""),
        photo_size=photo.get("size"),
    )


# ---------------------------------------------------------------------------
# 查询筛选（页面与导出共用同一套条件，保证「看到的」=「导出的」）
# ---------------------------------------------------------------------------
def filtered_certs(params) -> QuerySet:
    qs = LegacyCertificate.objects.all()

    region = clean(params.get("region"))
    if region:
        qs = qs.filter(region_name=region)

    year_term = clean(params.get("year_term"))
    if year_term:
        qs = qs.filter(year_term=year_term)

    org = clean(params.get("org"))
    if org:
        qs = qs.filter(org_name__icontains=org)

    name = clean(params.get("name"))
    if name:
        qs = qs.filter(person_name__icontains=name)

    id_card = clean(params.get("id_card"))
    if id_card:
        qs = qs.filter(id_card__icontains=id_card)

    serial_from = parse_int(params.get("serial_from")) if clean(params.get("serial_from")) else None
    serial_to = parse_int(params.get("serial_to")) if clean(params.get("serial_to")) else None
    if serial_from is not None:
        qs = qs.filter(serial_no__gte=serial_from)
    if serial_to is not None:
        qs = qs.filter(serial_no__lte=serial_to)

    change_type = clean(params.get("change_type"))
    if change_type:
        qs = qs.filter(change_type=change_type)

    print_status = clean(params.get("print_status"))
    if print_status:
        qs = qs.filter(print_status=print_status)

    return qs


CHANGE_TYPE_LABELS = [label for _, label in LegacyCertificate.CHANGE_ENUM]

PRINT_STATUS_CHOICES = [
    LegacyCertificate.PRINT_DONE,
    LegacyCertificate.PRINT_UNDONE,
    LegacyCertificate.PRINT_NONE,
]


def _infer_change_type(detail: str) -> str:
    """按老系统口径从变更文本推定类型（仅用于台账缺记录的少数行）。"""
    if "整体更名" in detail or "整体变更" in detail:
        return LegacyCertificate.CHANGE_WHOLE
    return LegacyCertificate.CHANGE_FLOW


def filter_options() -> dict:
    """筛选项取值：地区与年度次从读模型里取 distinct（数据量小，代价可忽略）。

    变更类型按老系统枚举顺序展示，只列出库中实际存在的取值，避免出现永远 0 结果的选项。
    """
    regions = (
        LegacyCertificate.objects.order_by("region_name")
        .values_list("region_name", flat=True)
        .distinct()
    )
    year_terms = (
        LegacyCertificate.objects.order_by("-year_term")
        .values_list("year_term", flat=True)
        .distinct()
    )
    existing_change_types = set(
        LegacyCertificate.objects.values_list("change_type", flat=True).distinct()
    )
    change_types = [label for label in CHANGE_TYPE_LABELS if label in existing_change_types]
    if LegacyCertificate.CHANGE_NONE in existing_change_types:
        change_types.append(LegacyCertificate.CHANGE_NONE)
    return {
        "regions": list(regions),
        "year_terms": list(year_terms),
        "change_types": change_types,
        "print_statuses": PRINT_STATUS_CHOICES,
    }
