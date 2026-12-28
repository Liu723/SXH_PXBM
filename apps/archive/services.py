"""老证书读模型：三代合并构建（staging -> legacy_certificate）与查询筛选。

设计要点：
- 查询侧只碰 `legacy_certificate`（约 8 万行 + 索引），不在页面请求里扫 staging 的 JSON；
- 构建侧一次性扫三代来源（HGZ_INFO / SGZ_DY_HI+PAGE1~4 / PXZ_INFO）与两张台账，
  全部为只读 SELECT，只写本库读模型表；
- 三代证号号段互不相通，唯一键是 (cert_generation, cert_no, id_card)；
  老库存在不同人共用同一证号，故只在「同代+同证号+同身份证」时才去重；
- 日期、`null` 字面量等脏值统一在这里收敛，模板与导出不再做兼容。
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, QuerySet
from django.utils import timezone

from apps.archive.models import LegacyCertificate as Model

logger = logging.getLogger(__name__)

EMPTY_VALUES = {"", "null", "NULL", "None", "none"}
CN_DATE_FMT = "%Y年%m月%d日"

# Excel 单次导出行数上限：共享 RDS 上不做无上限导出
EXPORT_LIMIT = 50000

HGZ_SQL = "SELECT source_rowid, payload FROM legacy_row WHERE source_table = 'HGZ_INFO'"
SGZ_HI_SQL = "SELECT source_rowid, payload FROM legacy_row WHERE source_table = 'SGZ_DY_HI'"
SGZ_P1_SQL = "SELECT payload FROM legacy_row WHERE source_table = 'SGZ_DY_PAGE1'"
SGZ_P2_SQL = "SELECT payload FROM legacy_row WHERE source_table = 'SGZ_DY_PAGE2'"
SGZ_P3_SQL = "SELECT payload FROM legacy_row WHERE source_table = 'SGZ_DY_PAGE3'"
SGZ_P4_SQL = "SELECT payload FROM legacy_row WHERE source_table = 'SGZ_DY_PAGE4'"
MAN_SQL = (
    "SELECT payload->>'$.ID' AS person_id, payload->>'$.SGZ_BH' AS sgz_bh, "
    "payload->>'$.AREA_CODE' AS area_code FROM legacy_row WHERE source_table = 'MAN'"
)
AREA_SQL = (
    "SELECT DISTINCT payload->>'$.AREA_CODE' AS code, payload->>'$.AREA_NAME' AS name "
    "FROM legacy_row WHERE source_table = 'PXZ_INFO'"
)
PXZ_SQL = "SELECT source_rowid, payload FROM legacy_row WHERE source_table = 'PXZ_INFO'"
CHANGE_LEDGER_SQL = """
SELECT payload->>'$.PXZZH' AS cert_no,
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
    """解析 '2019年09月23日'，兼容 '2019-09-23' / '2019/09/23' / '2019-09-23 00:00:00'。"""
    text = clean(value)
    if not text:
        return None
    for fmt, cut in ((CN_DATE_FMT, 11), ("%Y-%m-%d", 10), ("%Y/%m/%d", 10)):
        try:
            return dt.datetime.strptime(text[:cut], fmt).date()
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


def _rows(sql: str):
    with connection.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


# ---------------------------------------------------------------------------
# 字典与台账装载
# ---------------------------------------------------------------------------
def load_area_names() -> dict[str, str]:
    """地区编码 -> 地区名（以培训证的 12 个地区为准）。"""
    names = {}
    for code, name in _rows(AREA_SQL):
        code, name = clean(code), clean(name)
        if code and name:
            names[code] = name
    return names


def load_man_index() -> dict[str, dict]:
    """人员 ID -> {sgz_bh, area_code}。MAN.U_ID 全为空，人员主键是 MAN.ID。"""
    index: dict[str, dict] = {}
    for person_id, sgz_bh, area_code in _rows(MAN_SQL):
        person_id = clean(person_id).upper()
        if not person_id:
            continue
        current = index.setdefault(person_id, {"sgz_bh": "", "area_code": ""})
        current["sgz_bh"] = current["sgz_bh"] or clean(sgz_bh)
        current["area_code"] = current["area_code"] or clean(area_code)
    return index


def load_change_ledger() -> dict[str, tuple[str, dt.datetime | None]]:
    """培训证号 -> (变更类型, 最近变更时间)。同一证多次变更取最新一条。"""
    code_to_label = dict(Model.CHANGE_ENUM)
    ledger: dict[str, tuple[str, dt.datetime | None]] = {}
    for cert_no, change_type, changed_at in _rows(CHANGE_LEDGER_SQL):
        cert_no = clean(cert_no)
        change_type = code_to_label.get(clean(change_type), clean(change_type))
        if not cert_no or not change_type:
            continue
        stamp = parse_datetime(changed_at)
        current = ledger.get(cert_no)
        if current is None or (stamp and (current[1] is None or stamp > current[1])):
            ledger[cert_no] = (change_type, stamp)
    return ledger


def load_print_ledger() -> dict[str, tuple[str, dt.datetime | None]]:
    """人员 U_ID -> (打印状态, 最近打印时间)。同一人多条记录时「已打印」优先。"""
    ledger: dict[str, tuple[str, dt.datetime | None]] = {}
    for uid, is_printed, printed_at in _rows(PRINT_LEDGER_SQL):
        uid = clean(uid)
        if not uid:
            continue
        stamp = parse_datetime(printed_at)
        done = clean(is_printed) == "1"
        current = ledger.get(uid)
        if current is None:
            ledger[uid] = (Model.PRINT_DONE if done else Model.PRINT_UNDONE, stamp)
            continue
        status = (
            Model.PRINT_DONE
            if (done or current[0] == Model.PRINT_DONE)
            else Model.PRINT_UNDONE
        )
        ledger[uid] = (status, max([d for d in (current[1], stamp) if d], default=None))
    return ledger


def load_photos() -> dict[str, dict]:
    """培训证源 ROWID -> 照片引用（外置文件 object_key）。"""
    photos: dict[str, dict] = {}
    for rowid, sha256, mime, object_key, size in _rows(PHOTO_SQL):
        photos[str(rowid)] = {
            "sha256": clean(sha256),
            "mime": clean(mime),
            "key": clean(object_key),
            "size": int(size) if size is not None else None,
        }
    return photos


# ---------------------------------------------------------------------------
# 三代构建
# ---------------------------------------------------------------------------
def _base_fields(gen: str, source_table: str, rowid: str, payload: dict) -> dict:
    """三代共用的基础字段。"""
    return {
        "cert_generation": gen,
        "generation_rank": Model.GENERATION_RANK[gen],
        "source_table": source_table,
        "source_rowid": rowid,
        "person_name": clean(payload.get("XM")),
        "gender": clean(payload.get("XB")),
        "id_card": clean(payload.get("SFZHM")),
        "person_uid": clean(payload.get("U_ID")),
        "unit_id": clean(payload.get("DWID2")) or clean(payload.get("DWID")),
        "org_name": clean(payload.get("DWM2")) or clean(payload.get("DWM"))
        or clean(payload.get("GZDW")),
        "region_code": clean(payload.get("AREA_CODE")),
        "region_name": clean(payload.get("AREA_NAME")),
    }


def build_hgz_legacy(area_names: dict[str, str]) -> list[Model]:
    """旧合格证：HGZ_INFO，证号 HGZ_BH（9 位），无培训证号、无照片、无换证日期。"""
    certs: list[Model] = []
    for rowid, payload in _rows(HGZ_SQL):
        p = _load_json(payload)
        fields = _base_fields(Model.GEN_HGZ_LEGACY, "HGZ_INFO", str(rowid), p)
        cert_no = clean(p.get("HGZ_BH")) or f"HGZ_INFO#{rowid}"
        if not fields["person_name"]:
            continue
        if not fields["region_name"]:
            fields["region_name"] = area_names.get(fields["region_code"], "")
        fields["region_name"] = fields["region_name"] or "未标注"

        hz_use = f"{clean(p.get('HZ_USE'))}/{clean(p.get('HZ_USE2'))}"
        detail = "" if hz_use in {"0/0", "/"} else f"换证用途/次数 {hz_use}"

        certs.append(
            Model(
                **fields,
                cert_no=cert_no,
                # HGZ_INFO 自带 SGZ_BH，可作该人上岗证号参考，但不是本代证号
                work_cert_no=clean(p.get("SGZ_BH")),
                serial_no=0,
                year_term=clean(p.get("YYYY")),
                issue_date=parse_cn_date(p.get("FZRQ")),
                renew_date=None,
                subject_category=clean(p.get("KMM")),
                change_type=Model.CHANGE_NONE,
                change_detail=detail,
                print_status=Model.PRINT_NONE,
            )
        )
    return certs


def _sgz_change_texts(p3: dict, p4: dict) -> list[str]:
    """上岗证变更/补办：PAGE3 四组变更记录 + PAGE4 八条事项，返回文本片段。"""
    texts: list[str] = []
    for i in range(1, 5):
        kind = clean(p3.get(f"BG{i}_1"))
        memo = clean(p3.get(f"BG{i}_2"))
        when = clean(p3.get(f"RQ{i}"))
        if kind or memo:
            texts.append(" ".join(x for x in (when, kind, memo) if x))
    for i in range(1, 9):
        text = clean(p4.get(f"SX{i}"))
        if text:
            texts.append(text)
    return texts


def _sgz_classify(texts: list[str]) -> tuple[str, str]:
    if any("补办" in t for t in texts):
        change_type = Model.CHANGE_REISSUE
    elif any("整体更名" in t or "单位整体变更" in t for t in texts):
        change_type = Model.CHANGE_WHOLE
    elif any("工作单位变更" in t for t in texts):
        change_type = Model.CHANGE_FLOW
    else:
        change_type = Model.CHANGE_NONE
    return change_type, "；".join(dict.fromkeys(texts))[:2000]


def build_sgz(area_names: dict[str, str], man_index: dict[str, dict]) -> list[Model]:
    """上岗证：SGZ_DY_HI + PAGE1~4，证号 MAN.SGZ_BH（回退 PAGE1.ZH）。

    注意：PAGE1 与 PAGE3/4 的 ID 分属不同的打印批次（两者与 HI.ID 的交集几乎不相交），
    所以证面取 PAGE1（按 HI.ID）、变更/科目页按「人」归并（PAGE*.ID -> HI.U_ID）。
    同一人可能有多条打印任务：证号唯一化时保留最新发证的一条，变更文本与打印状态按人归并。
    """
    hi_rows = [(_load_json(payload), str(rowid)) for rowid, payload in _rows(SGZ_HI_SQL)]
    id_to_person = {
        clean(hi.get("ID")).upper(): clean(hi.get("U_ID")).upper()
        for hi, _ in hi_rows
        if clean(hi.get("ID"))
    }

    def by_person(sql: str) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for (payload,) in _rows(sql):
            page = _load_json(payload)
            person = id_to_person.get(clean(page.get("ID")).upper())
            if person:
                grouped.setdefault(person, []).append(page)
        return grouped

    page1 = {clean(_load_json(p).get("ID")).upper(): _load_json(p) for (p,) in _rows(SGZ_P1_SQL)}
    page2_by_person = by_person(SGZ_P2_SQL)
    page3_by_person = by_person(SGZ_P3_SQL)
    page4_by_person = by_person(SGZ_P4_SQL)

    agg: dict[tuple[str, str], dict] = {}
    for hi, rowid in hi_rows:
        biz_id = clean(hi.get("ID")).upper()
        p1 = page1.get(biz_id)
        if not p1:
            continue
        person_id = clean(hi.get("U_ID")).upper()
        man = man_index.get(person_id, {})
        cert_no = man.get("sgz_bh") or clean(p1.get("ZH"))
        if not cert_no or not clean(p1.get("XM")):
            continue

        texts: list[str] = []
        for page in page3_by_person.get(person_id, []):
            texts.extend(_sgz_change_texts(page, {}))
        for page in page4_by_person.get(person_id, []):
            texts.extend(_sgz_change_texts({}, page))

        subject = ""
        for page in page2_by_person.get(person_id, []):
            subject = subject or clean(page.get("FD1"))

        printed = clean(hi.get("IS_DY")) == "1"
        stamp = parse_datetime(hi.get("DY_T")) if printed else None
        issue_date = parse_cn_date(p1.get("FZRQ"))

        # 老库存在不同人共用同一上岗证号：聚合键必须带身份证，否则会在这一步静默合并
        agg_key = (cert_no, clean(p1.get("SFZHM")))
        entry = agg.get(agg_key)
        if entry is None:
            entry = {"texts": [], "printed": False, "print_at": None, "cert": None, "subject": ""}
            agg[agg_key] = entry
        entry["texts"].extend(texts)
        entry["subject"] = entry["subject"] or subject
        if printed:
            entry["printed"] = True
            if stamp and (entry["print_at"] is None or stamp > entry["print_at"]):
                entry["print_at"] = stamp

        current = entry["cert"]
        if current is not None and (issue_date or dt.date.min) <= (
            current.issue_date or dt.date.min
        ):
            continue

        fields = _base_fields(Model.GEN_SGZ, "SGZ_DY_HI", rowid, p1)
        fields["person_uid"] = person_id
        fields["region_code"] = man.get("area_code", "")
        fields["region_name"] = area_names.get(fields["region_code"], "") or "未标注"
        entry["cert"] = Model(
            **fields,
            cert_no=cert_no,
            work_cert_no=cert_no,
            serial_no=0,
            year_term="",
            issue_date=issue_date,
            renew_date=parse_cn_date(p1.get("HZRQ")),
            subject_category=subject,
            print_status=Model.PRINT_NONE,
        )

    certs: list[Model] = []
    for entry in agg.values():
        model = entry["cert"]
        if model is None:
            continue
        model.change_type, model.change_detail = _sgz_classify(entry["texts"])
        model.subject_category = model.subject_category or entry["subject"]
        if entry["printed"]:
            model.print_status = Model.PRINT_DONE
            model.print_at = entry["print_at"]
        certs.append(model)
    return certs


def build_pxz(changes, prints, photos) -> list[Model]:
    """培训证：PXZ_INFO，证号 PXZZH，带照片、变更台账与打印台账。"""
    certs: list[Model] = []
    for rowid, payload in _rows(PXZ_SQL):
        rowid = str(rowid)
        p = _load_json(payload)
        cert_no = clean(p.get("PXZZH"))
        if not cert_no:
            continue

        fields = _base_fields(Model.GEN_PXZ, "PXZ_INFO", rowid, p)
        fields["region_name"] = fields["region_name"] or "未标注"

        change_detail = "；".join(
            text for text in (clean(p.get(f"CHANGE{i}")) for i in range(1, 7)) if text
        )
        ledger = changes.get(cert_no)
        if ledger:
            change_type = ledger[0]
        elif change_detail:
            change_type = _infer_change_type(change_detail)
        else:
            change_type = Model.CHANGE_NONE

        print_status, print_at = prints.get(
            fields["person_uid"], (Model.PRINT_NONE, None)
        )
        photo = photos.get(rowid, {})

        certs.append(
            Model(
                **fields,
                cert_no=cert_no,
                work_cert_no=clean(p.get("SGZ_BH")),
                serial_no=parse_int(p.get("XH")),
                year_term=clean(p.get("YYYY_DJC")),
                issue_date=parse_cn_date(p.get("FZRQ")),
                renew_date=parse_cn_date(p.get("HZRQ")),
                subject_category=clean(p.get("KMM1")),
                change_type=change_type,
                change_detail=change_detail,
                print_status=print_status,
                print_at=print_at,
                photo_sha256=photo.get("sha256", ""),
                photo_mime=photo.get("mime", ""),
                photo_key=photo.get("key", ""),
                photo_size=photo.get("size"),
            )
        )
    return certs


def _infer_change_type(detail: str) -> str:
    """按老系统口径从变更文本推定类型（仅用于台账缺记录的少数行）。"""
    if "整体更名" in detail or "整体变更" in detail:
        return Model.CHANGE_WHOLE
    return Model.CHANGE_FLOW


# ---------------------------------------------------------------------------
# 构建入口
# ---------------------------------------------------------------------------
def _dedupe(certs: list[Model], stats: dict) -> list[Model]:
    """同代同证号且同一人才去重：保留发证日期更新的一条（同日取源 ROWID 较大者）。

    老库 `HGZ_BH`/`SGZ_BH` 存在不同人共用同一证号的情况，这些必须保留，不能按证号压掉。
    """
    kept: dict[tuple[str, str, str], Model] = {}
    for cert in certs:
        key = (cert.cert_generation, cert.cert_no, cert.id_card)
        current = kept.get(key)
        if current is None:
            kept[key] = cert
            continue
        stats["skipped"] += 1
        new_key = (cert.issue_date or dt.date.min, cert.source_rowid)
        old_key = (current.issue_date or dt.date.min, current.source_rowid)
        if new_key > old_key:
            kept[key] = cert
    return list(kept.values())


def shared_cert_keys(queryset=None) -> set[tuple[str, str]]:
    """返回「同一代同一证号对应多个身份证」的 (cert_generation, cert_no) 集合。"""
    rows = (
        (queryset if queryset is not None else Model.objects.all())
        .order_by()
        .values("cert_generation", "cert_no")
        .annotate(person_count=Count("id_card", distinct=True))
        .filter(person_count__gt=1)
    )
    return {(row["cert_generation"], row["cert_no"]) for row in rows}


def mark_shared_cert_numbers(items) -> None:
    """给列表页当前页的记录标注 `is_shared`（证号在源库被多人共用）。"""
    items = list(items)
    if not items:
        return
    keys: set[tuple[str, str]] = set()
    for generation in {item.cert_generation for item in items}:
        numbers = [item.cert_no for item in items if item.cert_generation == generation]
        keys |= shared_cert_keys(
            Model.objects.filter(cert_generation=generation, cert_no__in=numbers)
        )
    for item in items:
        item.is_shared = (item.cert_generation, item.cert_no) in keys


def build(limit: int | None = None, batch_size: int = 500, progress=None) -> dict:
    """重建 legacy_certificate（三代合并）。返回统计字典。"""
    area_names = load_area_names()
    man_index = load_man_index()
    changes = load_change_ledger()
    prints = load_print_ledger()
    photos = load_photos()

    stats = {
        "rows": 0,
        "skipped": 0,
        "photos": 0,
        "generation": {},
        "region": {},
        "change_type": {},
        "print_status": {},
        "change_ledger": len(changes),
        "print_ledger": len(prints),
        "area_names": len(area_names),
    }

    certs = []
    certs += build_hgz_legacy(area_names)
    certs += build_sgz(area_names, man_index)
    certs += build_pxz(changes, prints, photos)
    if limit:
        certs = certs[:limit]
    certs = _dedupe(certs, stats)

    with transaction.atomic():
        Model.objects.all().delete()
        buffer: list[Model] = []
        for cert in certs:
            if cert.photo_key:
                stats["photos"] += 1
            stats["generation"][cert.cert_generation] = (
                stats["generation"].get(cert.cert_generation, 0) + 1
            )
            stats["region"][cert.region_name] = stats["region"].get(cert.region_name, 0) + 1
            stats["change_type"][cert.change_type] = (
                stats["change_type"].get(cert.change_type, 0) + 1
            )
            stats["print_status"][cert.print_status] = (
                stats["print_status"].get(cert.print_status, 0) + 1
            )
            buffer.append(cert)
            if len(buffer) >= batch_size:
                Model.objects.bulk_create(buffer, batch_size=batch_size)
                stats["rows"] += len(buffer)
                buffer.clear()
                if progress:
                    progress(stats["rows"])
        if buffer:
            Model.objects.bulk_create(buffer, batch_size=batch_size)
            stats["rows"] += len(buffer)

    return stats


# ---------------------------------------------------------------------------
# 查询筛选（页面与导出共用同一套条件，保证「看到的」=「导出的」）
# ---------------------------------------------------------------------------
CHANGE_TYPE_LABELS = [label for _, label in Model.CHANGE_ENUM]

PRINT_STATUS_CHOICES = [
    Model.PRINT_DONE,
    Model.PRINT_UNDONE,
    Model.PRINT_NONE,
]


DEFAULT_GENERATIONS = [Model.GEN_SGZ, Model.GEN_PXZ]  # 默认视图：上岗证 + 培训证
VALID_GENERATIONS = {code for code, _ in Model.GENERATION_CHOICES}


def filtered_certs(params) -> QuerySet:
    qs = Model.objects.all()

    # 证书版本：不选=默认（上岗证+培训证）；gen=all 或不选全部——见 DEFAULT_GENERATIONS
    raw_gens = [g for g in params.getlist("gen")] if hasattr(params, "getlist") else []
    raw_gens = [g for g in raw_gens if g in VALID_GENERATIONS or g == "all"]
    if "all" in raw_gens:
        pass  # 全部三代
    elif raw_gens:
        qs = qs.filter(cert_generation__in=raw_gens)
    else:
        qs = qs.filter(cert_generation__in=DEFAULT_GENERATIONS)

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


def filter_options() -> dict:
    """筛选项取值：地区/年度次从读模型取 distinct；变更类型按老枚举顺序只列有数据的值。"""
    regions = (
        Model.objects.order_by("region_name").values_list("region_name", flat=True).distinct()
    )
    year_terms = (
        Model.objects.exclude(year_term="")
        .order_by("-year_term")
        .values_list("year_term", flat=True)
        .distinct()
    )
    existing_change_types = set(Model.objects.values_list("change_type", flat=True).distinct())
    change_types = [label for label in CHANGE_TYPE_LABELS if label in existing_change_types]
    if Model.CHANGE_NONE in existing_change_types:
        change_types.append(Model.CHANGE_NONE)
    return {
        "regions": list(regions),
        "year_terms": list(year_terms),
        "change_types": change_types,
        "print_statuses": PRINT_STATUS_CHOICES,
        "generations": Model.GENERATION_CHOICES,
    }


def mark_latest_generation(queryset: QuerySet, certs) -> None:
    """给当前结果集的每行打 `is_latest`：同一身份证在结果里出现的最高代际即「最新一代」。"""
    from django.db.models import Max

    id_cards = [c.id_card for c in certs if c.id_card]
    if not id_cards:
        return
    latest = dict(
        queryset.filter(id_card__in=id_cards)
        .values_list("id_card")
        .annotate(top=Max("generation_rank"))
    )
    for cert in certs:
        cert.is_latest = cert.generation_rank == latest.get(cert.id_card)
