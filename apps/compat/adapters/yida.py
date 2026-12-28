"""宜搭（钉钉宜搭）只读适配器：`manPxzAndKmsInfo` 的数据源。

老服务直接查宜搭两张表单：
- 合格证 `FORM-8D65B1A0…DL62O`（按身份证 `textField_logkj5y4` 精确匹配）
- 报名信息 `FORM-DEB49A5A…SIFX`（按身份证 `textField_lqnh1kgd` 精确匹配，取手机号）

凭据（AppKey/AppSecret/SystemToken/AppType）全部来自环境变量，绝不入库；
没配齐时 `fetch_cert` 直接抛错，由服务层降级成老口径错误报文（HTTP 仍是 200）。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)

API_BASE = "https://api.dingtalk.com"
TOKEN_PATH = "/v1.0/oauth2/accessToken"
SEARCH_PATH = "/v1.0/yida/forms/instances/search"

CERT_ID_FIELD = "textField_logkj5y4"
PERSON_ID_FIELD = "textField_lqnh1kgd"

CACHE_TTL = int(getattr(settings, "COMPAT_CACHE_TTL", 300))

_token_cache: dict[str, tuple[float, str]] = {}
_result_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}


class YidaNotConfigured(RuntimeError):
    """缺凭据：宁可报错也不猜默认值。"""


def _config() -> dict:
    config = {
        "app_key": getattr(settings, "COMPAT_YIDA_APP_KEY", ""),
        "app_secret": getattr(settings, "COMPAT_YIDA_APP_SECRET", ""),
        "system_token": getattr(settings, "COMPAT_YIDA_SYSTEM_TOKEN", ""),
        "app_type": getattr(settings, "COMPAT_YIDA_APP_TYPE", ""),
        "admin_user_id": getattr(settings, "COMPAT_YIDA_ADMIN_USER_ID", ""),
        "form_cert": getattr(settings, "COMPAT_YIDA_FORM_CERT", ""),
        "form_person": getattr(settings, "COMPAT_YIDA_FORM_PERSON", ""),
    }
    missing = [key for key, value in config.items() if not value]
    if missing:
        raise YidaNotConfigured("缺少宜搭配置：" + ",".join(sorted(missing)))
    return config


def _post(path: str, payload: dict, token: str = "") -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    request = urllib.request.Request(
        API_BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:  # 4xx/5xx 都按失败处理，避免静默空结果
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"宜搭接口 {path} 返回 {exc.code}：{detail}") from exc


def access_token(force: bool = False) -> str:
    """企业内应用 access_token；进程内缓存到过期前 60 秒。"""
    cached = _token_cache.get("token")
    if cached and not force and cached[0] > time.monotonic():
        return cached[1]
    config = _config()
    body = _post(TOKEN_PATH, {"appKey": config["app_key"], "appSecret": config["app_secret"]})
    token = body.get("accessToken")
    if not token:
        raise RuntimeError("宜搭 accessToken 获取失败")
    expire = int(body.get("expireIn") or 7200)
    _token_cache["token"] = (time.monotonic() + max(expire - 60, 60), token)
    return token


def search_instances(form_uuid: str, field_key: str, value: str, page_size: int = 10) -> list[dict]:
    """按文本字段精确查一条表单实例，返回 `formData` 列表。"""
    config = _config()
    token = access_token()
    payload = {
        "appType": config["app_type"],
        "systemToken": config["system_token"],
        "userId": config["admin_user_id"],
        "language": "zh_CN",
        "formUuid": form_uuid,
        "searchFieldJson": json.dumps(
            [{"type": "TEXT", "operator": "eq", "componentName": "TextField", "key": field_key, "value": value}],
            ensure_ascii=False,
        ),
        "currentPage": 1,
        "pageSize": page_size,
    }
    body = _post(SEARCH_PATH, payload, token=token)
    # 钉钉原始响应是 {"data": [...], "currentPage": n, "totalCount": n}（SDK 里映射成 result.data）
    return [item.get("formData") or {} for item in body.get("data") or []]


def _cached(key: tuple[str, str], loader):
    now = time.monotonic()
    cached = _result_cache.get(key)
    if cached and now - cached[0] < CACHE_TTL:
        return cached[1]
    value = loader()
    _result_cache[key] = (now, value)
    return value


def fetch_cert(sfzhm: str) -> dict | None:
    """合格证主记录（无记录返回 None）。字段口径与老服务一致。"""
    sfzhm = (sfzhm or "").strip()
    if not sfzhm:
        return None

    def load():
        config = _config()
        rows = search_instances(config["form_cert"], CERT_ID_FIELD, sfzhm)
        if not rows:
            return None
        data = rows[0]
        return {
            "dwm": data.get("textField_logkj5xz"),
            "pxzbh": data.get("textField_ltn1dw0m"),
            "fzrq_ts": data.get("dateField_lolgjaqo"),
            "xm": data.get("textField_loghhv50"),
            "kms_rows": data.get("tableField_lolhb68u") or [],
        }

    return _cached(("cert", sfzhm), load)


def fetch_person(sfzhm: str) -> dict | None:
    """报名信息（取手机号）；无记录返回 None，由服务层回落 `-`。"""
    sfzhm = (sfzhm or "").strip()
    if not sfzhm:
        return None

    def load():
        config = _config()
        rows = search_instances(config["form_person"], PERSON_ID_FIELD, sfzhm)
        if not rows:
            return None
        return {"mtel": rows[0].get("textField_lq7eyi4y", "-")}

    return _cached(("person", sfzhm), load)


def clear_cache() -> None:
    _token_cache.clear()
    _result_cache.clear()
