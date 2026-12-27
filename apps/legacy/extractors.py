"""Oracle 侧取数：连接、类型归一化、ROWID 键集分页。

为什么用 ROWID 而不是业务主键：
    SGZ2 的 221 张表里大量表没有单列主键（复合主键或以 ID/U_ID 逻辑关联），
    按 ROWID 排序分页可以覆盖所有表，且天然稳定（不依赖业务字段是否唯一）。
    代价：ROWID 在表重组（MOVE/EXPDP 重导入）后会变，届时需 `--restart` 重跑该表。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import oracledb

# ROWID 最小基址：字母表中 'A' 是最小字符，20 个 A 小于任何真实 ROWID
ROWID_MIN = "A" * 18

_ENV_FILE = Path(__file__).resolve().parents[2] / ".env.oracle"


@dataclass(frozen=True)
class OracleConfig:
    host: str
    port: int
    service: str
    user: str
    password: str
    client_lib: str = ""

    @property
    def dsn(self) -> str:
        return f"{self.host}:{self.port}/{self.service}"


def load_config() -> OracleConfig:
    """优先读环境变量，其次读 .env.oracle（该文件不入 Git）。"""
    values: dict[str, str] = {}
    if _ENV_FILE.exists():
        for raw in _ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip().strip('"').strip("'")

    def pick(env_name: str, file_key: str, default: str = "") -> str:
        return os.environ.get(env_name) or values.get(file_key) or default

    return OracleConfig(
        host=pick("ORACLE_HOST", "ORACLE_HOST"),
        port=int(pick("ORACLE_PORT", "ORACLE_PORT", "1521")),
        service=pick("ORACLE_SERVICE", "ORACLE_SERVICE"),
        user=pick("ORACLE_USER", "ORACLE_USER"),
        password=pick("ORACLE_PASSWORD", "ORACLE_PASSWORD"),
        client_lib=pick("ORACLE_CLIENT_LIB", "ORACLE_CLIENT_LIB"),
    )


_client_ready = False


def connect(cfg: OracleConfig | None = None) -> oracledb.Connection:
    """建立连接。11g 不支持 thin 模式，必须走 thick + Instant Client。"""
    global _client_ready
    cfg = cfg or load_config()
    if not _client_ready:
        if cfg.client_lib:
            oracledb.init_oracle_client(lib_dir=cfg.client_lib)
        # 直接返回 bytes/str，避免逐行 LOB 读取的额外往返
        oracledb.defaults.fetch_lobs = False
        _client_ready = True
    conn = oracledb.connect(
        user=cfg.user,
        password=cfg.password,
        host=cfg.host,
        port=cfg.port,
        service_name=cfg.service,
    )
    conn.cursor().call_timeout = 600_000
    return conn


def table_columns(conn: oracledb.Connection, table: str) -> list[tuple[str, str]]:
    """返回 [(列名, 数据类型)]，按列序。"""
    with conn.cursor() as cur:
        cur.execute(
            "select column_name, data_type from user_tab_columns "
            "where table_name = :t order by column_id",
            t=table.upper(),
        )
        return [(r[0], r[1]) for r in cur.fetchall()]


def count_rows(conn: oracledb.Connection, table: str) -> int:
    with conn.cursor() as cur:
        cur.execute(f'select count(*) from "{table.upper()}"')
        return int(cur.fetchone()[0])


def to_jsonable(value):
    """Oracle 值 -> JSON 可序列化值。规则固定，保证同一行每次 hash 一致。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, bytes):
        # 调用方应已把 BLOB 走 legacy_blob；这里兜底转 hex，避免静默丢数据
        return {"__bytes_hex__": value.hex()}
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return value
    return str(value)


def row_hash(payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


MIME_MAGIC = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
    (b"BM", "image/bmp"),
]


def sniff_mime(data: bytes) -> str:
    for magic, mime in MIME_MAGIC:
        if data.startswith(magic):
            return mime
    return "application/octet-stream"


def iter_batches(
    conn: oracledb.Connection,
    table: str,
    columns: list[str],
    start_rowid: str = ROWID_MIN,
    batch_size: int = 500,
    limit: int | None = None,
):
    """按 ROWID 键集分页，逐批 yield (批次号, [(rowid, {列: 值})])。

    批次号从 1 开始，用于断点与日志对齐。
    """
    table = table.upper()
    sel_cols = ", ".join(f'"{c}"' for c in sorted(columns))
    sql = (
        f'select * from (select rowid as rid, {sel_cols} from "{table}" '
        f"where rowid > :rid order by rowid) where rownum <= :n"
    )
    last = start_rowid or ROWID_MIN
    batch_no = 0
    emitted = 0
    while True:
        want = batch_size
        if limit is not None:
            remain = limit - emitted
            if remain <= 0:
                return
            want = min(want, remain)
        with conn.cursor() as cur:
            cur.arraysize = want
            cur.execute(sql, rid=last, n=want)
            rows = cur.fetchall()
        if not rows:
            return
        batch_no += 1
        last = rows[-1][0]
        items = []
        for row in rows:
            rid = row[0]
            payload = {}
            for name, val in zip(sorted(columns), row[1:]):
                # BLOB 原样保留 bytes，交给上层决定内联还是外置
                payload[name] = val if isinstance(val, bytes) else to_jsonable(val)
            items.append((str(rid), payload))
        emitted += len(items)
        yield batch_no, items, last
        if len(items) < want:
            return
