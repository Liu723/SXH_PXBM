"""三类老数据迁移命令的公共件（生产库护栏、取值、时间解析、外置二进制读取）。

文件名以 `_` 开头，Django 不会把它当命令加载。

数据源一律是演练库里的 `legacy_row` / `legacy_blob`（`apps.legacy`），
不连 Oracle：迁移只读 staging 数据，写的是新系统的同名兼容表。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone

# 生产库名（见 config/settings/base.py 的 DB_NAME 默认值）
PRODUCTION_DB = "sxh_pxbm"
# 演练库名里必须带这个词，否则认为是生产
REHEARSAL_HINT = "rehearsal"


def ensure_rehearsal_db() -> str:
    """检测到生产库直接拒绝：老数据只允许灌进演练库。"""
    name = str(connection.settings_dict.get("NAME") or "")
    if PRODUCTION_DB in name and REHEARSAL_HINT not in name:
        raise CommandError(
            f"当前连接的是生产库 {name!r}；老数据迁移只允许写演练库（库名需含 "
            f"{REHEARSAL_HINT!r}），已拒绝执行"
        )
    return name


def text(value, limit: int) -> str:
    """老库值 → 字符串并按目标列宽截断（None 变空串）。"""
    if value is None:
        return ""
    return str(value).strip()[:limit]


def parse_dt(value):
    """`YYYY-MM-DD HH:MM:SS` → 带时区时间；空值或解析不了给 None。"""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace("T", " ")
        if not raw:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw[:26], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def blob_dir() -> Path:
    return Path(settings.LEGACY_BLOB_DIR)


def blob_meta(source_table: str, column_name: str) -> dict[str, dict]:
    """按 ROWID 索引某列的外置二进制元信息（照片这类不能整块读进内存的场合）。"""
    from apps.legacy.models import LegacyBlob

    rows = LegacyBlob.objects.filter(
        source_table=source_table, column_name=column_name
    ).values("source_rowid", "object_key", "mime", "byte_size", "storage", "sha256")
    return {row["source_rowid"]: row for row in rows.iterator(chunk_size=2000)}


def blob_bytes(source_table: str, source_rowid: str, column_name: str) -> bytes | None:
    """按 ROWID + 列名读外置二进制内容（`storage=db` 直接读 data 列）。"""
    from apps.legacy.models import LegacyBlob

    blob = (
        LegacyBlob.objects.filter(
            source_table=source_table, source_rowid=source_rowid, column_name=column_name
        )
        .only("data", "object_key", "storage")
        .first()
    )
    if blob is None:
        return None
    if blob.data:
        return bytes(blob.data)
    if not blob.object_key:
        return None
    path = blob_dir() / blob.object_key
    return path.read_bytes() if path.is_file() else None


def payloads(source_table: str) -> list[tuple[str, dict]]:
    """取某张源表的全部行（ROWID + payload），按 ROWID 排序保证 `--limit` 可复现。"""
    from apps.legacy.models import LegacyRow

    return list(
        LegacyRow.objects.filter(source_table=source_table)
        .order_by("source_rowid")
        .values_list("source_rowid", "payload")
        .iterator(chunk_size=1000)
    )


def summary(stats: dict[str, int]) -> str:
    """`{"新建": 3, "跳过": 2}` → `新建 3、跳过 2`（顺序与传入一致）。"""
    return "、".join(f"{label} {count}" for label, count in stats.items())


def model_kwargs(model, payload: dict, *, skip: tuple[str, ...] = ()) -> tuple[dict, dict]:
    """老库 payload → 模型 kwargs（列名按字段名大写对齐，老库列名全大写）。

    - 日期走 `parse_dt`，整数/小数字段做数值转换（转不了给 None 并计数）；
    - 文本按列宽截断，发生截断记「字段超长」并记下列名；
    - `skip` 里的列不映射（外键、二进制等由调用方决定）。
    返回 `(kwargs, 体检结果)`，体检结果含 `截断行`、`超长列`、`非数值`。
    """
    from decimal import Decimal, InvalidOperation

    kwargs: dict = {}
    long_cols: list[str] = []
    bad_number = 0
    for field in model._meta.concrete_fields:
        name = field.name
        if name in skip or name in ("id",) or field.is_relation:
            continue
        kind = field.get_internal_type()
        value = payload.get(name.upper())
        if kind == "BinaryField":
            continue
        if value is None or value == "":
            continue
        if kind == "DateTimeField":
            parsed = parse_dt(value)
            if parsed is not None:
                kwargs[name] = parsed
            continue
        if kind == "IntegerField":
            try:
                kwargs[name] = int(value)
            except (TypeError, ValueError):
                bad_number += 1
            continue
        if kind == "DecimalField":
            try:
                number = Decimal(str(value)).quantize(Decimal("0.01"))
            except (InvalidOperation, TypeError, ValueError):
                bad_number += 1
                continue
            if abs(number) >= Decimal(10) ** (field.max_digits - field.decimal_places):
                bad_number += 1
                continue
            kwargs[name] = number
            continue
        raw = str(value).strip()
        limit = getattr(field, "max_length", None)
        if limit and len(raw) > limit:
            long_cols.append(f"{name}({len(raw)}>{limit})")
            raw = raw[:limit]
        kwargs[name] = raw
    return kwargs, {"截断行": 1 if long_cols else 0, "超长列": long_cols, "非数值": bad_number}
