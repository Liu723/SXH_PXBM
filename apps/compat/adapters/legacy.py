"""老库数据适配器（只读 `legacy_row` staging，不写库、不碰生产 `sxh_pxbm`）。

覆盖的 SOAP 方法：
- `getMansByDwmWithXml`    按单位名称列人员（`MAN` + `DW.NAME` + `PXZ_INFO`）
- `getMansPage`            全量人员分页（按 `MAN.ID`）
- `getMansByPageIndex`     指定页人员（同上，带 `fzdw` 与 `dw/fz`）

未覆盖：
- `manPxzAndKmsInfo` 需要宜搭的承诺制/已考核、科目 A/B 类别、手机号，老库无对应字段 → 服务层占位。

性能：`legacy_row.payload` 是 JSON，没有可用索引，抽 6.4 万行 `MAN` 全扫实测约 11 秒。
兼容层 QPS 很低，这里用进程内 TTL 缓存（默认 300 秒）把首次成本摊掉；数据更新靠过期重载。
若后续调用量上来，再按 `legacy_cert_build` 的方式落物化表。
"""

from __future__ import annotations

import datetime as dt
import logging
import time

from django.conf import settings
from django.db import connection

from apps.compat import rules

logger = logging.getLogger(__name__)

CACHE_TTL = int(getattr(settings, "COMPAT_CACHE_TTL", 300))
_cache: dict[str, tuple[float, object]] = {}

MAN_SQL = """
SELECT payload->>'$.ID'     AS id,
       payload->>'$.XM'     AS xm,
       payload->>'$.XB'     AS xb,
       payload->>'$.CSRQ'   AS csrq,
       payload->>'$.SFZHM'  AS sfzhm,
       payload->>'$.SGZ_BH' AS sgz_bh,
       payload->>'$.DWID'   AS dwid
FROM legacy_row
WHERE source_table = 'MAN'
"""
DW_SQL = """
SELECT payload->>'$.ID'   AS id,
       payload->>'$.NAME' AS name
FROM legacy_row
WHERE source_table = 'DW'
"""
PXZ_SQL = """
SELECT payload->>'$.SFZHM' AS sfzhm,
       payload->>'$.KMM1'  AS kmm,
       payload->>'$.FZRQ'  AS fzrq
FROM legacy_row
WHERE source_table = 'PXZ_INFO'
"""


def _clean(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in {"", "null", "NULL", "None"} else text


def _parse_date(value) -> dt.date | None:
    text = _clean(value)
    if not text:
        return None
    for fmt, cut in (("%Y-%m-%d", 10), ("%Y/%m/%d", 10), ("%Y年%m月%d日", 11)):
        try:
            return dt.datetime.strptime(text[:cut], fmt).date()
        except ValueError:
            continue
    return None


def _age(csrq) -> str:
    born = _parse_date(csrq)
    if not born:
        return ""
    today = dt.date.today()
    return str(today.year - born.year - ((today.month, today.day) < (born.month, born.day)))


def _cached(key: str, loader):
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < CACHE_TTL:
        return cached[1]
    value = loader()
    _cache[key] = (now, value)
    return value


def clear_cache() -> None:
    _cache.clear()


def _load_man_rows() -> list[tuple]:
    with connection.cursor() as cur:
        cur.execute(MAN_SQL)
        return cur.fetchall()


def man_rows() -> list[tuple]:
    return _cached("man", _load_man_rows)


def _load_dw_index() -> dict[str, str]:
    with connection.cursor() as cur:
        cur.execute(DW_SQL)
        return {_clean(dwid): _clean(name) for dwid, name in cur.fetchall() if _clean(dwid)}


def dw_index() -> dict[str, str]:
    return _cached("dw", _load_dw_index)


def _load_pxz_index() -> dict[str, dict]:
    """身份证 -> {kms: [科目...], fz: 最近发证日期}（整表一次装载，约 2.3 万行）。"""
    index: dict[str, dict] = {}
    with connection.cursor() as cur:
        cur.execute(PXZ_SQL)
        for sfzhm, kmm, fzrq in cur.fetchall():
            sfzhm, kmm = _clean(sfzhm), _clean(kmm)
            if not sfzhm:
                continue
            item = index.setdefault(sfzhm, {"kms": [], "fz": ""})
            if kmm and kmm not in item["kms"]:
                item["kms"].append(kmm)
            issued = _clean(fzrq)[:10]
            if issued and issued > item["fz"]:
                item["fz"] = issued
    return index


def pxz_index() -> dict[str, dict]:
    return _cached("pxz", _load_pxz_index)


def _to_man(row, dw_map: dict[str, str], pxz_map: dict[str, dict], with_unit: bool = False) -> dict:
    sfzhm = _clean(row[4])
    pxz = pxz_map.get(sfzhm, {})
    man = {
        "xm": _clean(row[1]),
        "xb": _clean(row[2]),
        "age": _age(row[3]),
        "sgzBh": _clean(row[5]),
        "sfzhm": sfzhm,
        "kms": ",".join(pxz.get("kms", [])),
    }
    if with_unit:
        man["dw"] = dw_map.get(_clean(row[6]), "")
        man["fz"] = pxz.get("fz", "")
    return man


def list_mans_by_dwm(dwm: str) -> list[dict]:
    """按单位名称列人员；单位不存在或无人员时返回空列表（服务层转 `库中无此单位！`）。"""
    name = _clean(dwm)
    if not name:
        return []
    dw_map = dw_index()
    dwids = {dwid for dwid, value in dw_map.items() if value == name}
    if not dwids:
        return []
    rows = [row for row in man_rows() if _clean(row[6]) in dwids]
    if not rows:
        return []
    pxz_map = pxz_index()
    return [_to_man(row, dw_map, pxz_map) for row in rows]


def get_mans_page(page_index: int = 1, page_size: int | None = None) -> dict:
    """全量人员分页（按 `MAN.ID` 升序），返回 {fzdw, rec, total, mans}。"""
    size = page_size or rules.MANS_PAGE_SIZE
    index = max(1, int(page_index or 1))
    rows = sorted(man_rows(), key=lambda row: _clean(row[0]))
    window = rows[(index - 1) * size : index * size]
    dw_map = dw_index()
    pxz_map = pxz_index()
    mans = [_to_man(row, dw_map, pxz_map, with_unit=True) for row in window]
    return {
        "fzdw": rules.ISSUING_ORG,
        "rec": len(mans),
        "total": len(rows),
        "page_index": index,
        "page_size": size,
        "mans": mans,
    }


def get_mans_by_page_index(page_index: int = 1) -> dict:
    """指定页人员；与 `getMansPage` 同结构（老接口无 pageSize 入参，用固定页大小）。"""
    return get_mans_page(page_index=page_index)
