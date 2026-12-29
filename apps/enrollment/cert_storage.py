"""证书 PDF 的对象存储（M5 对外契约）。

现网固定写 OSS：`zjgcjs_org/practitioner/<身份证>/certificate.pdf`，
返回 600 秒预签名 URL。凭据只从环境变量（`OSS_ACCESS_KEY_ID` /
`OSS_ACCESS_KEY_SECRET`，oss2 官方 `EnvironmentVariableCredentialsProvider`）
读取，**不进仓库、不打印、不写日志**。

本地没有 OSS 凭据时自动降级到 `LocalCertificateStorage`：文件落
`MEDIA_ROOT/cert_pdfs/...`，URL 指向本系统的只读下载口（无签名、不过期），
用于把链路跑通；这一段不是正式口径，README 已标注。
"""

from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod
from pathlib import Path

from django.conf import settings
from django.urls import reverse

logger = logging.getLogger(__name__)


def pdf_key(sfzhm: str) -> str:
    """与现网一致的固定对象键。"""
    return f"zjgcjs_org/practitioner/{sfzhm}/certificate.pdf"


def oss_credentials_ready() -> bool:
    return bool(
        os.environ.get("OSS_ACCESS_KEY_ID") and os.environ.get("OSS_ACCESS_KEY_SECRET")
    )


class CertificateStorage(ABC):
    @abstractmethod
    def put(self, key: str, content: bytes) -> None: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def presign(self, key: str, expires: int = 600) -> str: ...

    @abstractmethod
    def exists(self, key: str) -> bool: ...


class OssCertificateStorage(CertificateStorage):
    """阿里云 OSS：与老系统同一个 bucket / cname，凭据走环境变量。"""

    def __init__(self) -> None:
        import oss2
        from oss2.credentials import EnvironmentVariableCredentialsProvider

        auth = oss2.ProviderAuth(EnvironmentVariableCredentialsProvider())
        self._bucket = oss2.Bucket(
            auth,
            settings.CERT_OSS_ENDPOINT,
            settings.CERT_OSS_BUCKET,
            is_cname=settings.CERT_OSS_IS_CNAME,
            connect_timeout=30,
        )

    def put(self, key: str, content: bytes) -> None:
        self._bucket.put_object(key, content)

    def delete(self, key: str) -> None:
        self._bucket.delete_object(key)

    def presign(self, key: str, expires: int = 600) -> str:
        return self._bucket.sign_url("GET", key, expires)

    def exists(self, key: str) -> bool:
        return bool(self._bucket.object_exists(key))


class LocalCertificateStorage(CertificateStorage):
    """本地演练后端：落在 MEDIA_ROOT/cert_pdfs 下，URL 由本系统只读下载口提供。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or (Path(settings.MEDIA_ROOT) / "cert_pdfs"))

    def _path(self, key: str) -> Path:
        return self.root / key

    def put(self, key: str, content: bytes) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def presign(self, key: str, expires: int = 600) -> str:
        # key = zjgcjs_org/practitioner/<身份证>/certificate.pdf
        sfzhm = Path(key).parts[-2]
        return reverse("enrollment:cert-pdf", args=[sfzhm])

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


def build_storage() -> CertificateStorage:
    backend = (settings.CERT_PDF_STORAGE or "auto").strip().lower()
    if backend == "oss":
        return OssCertificateStorage()
    if backend == "local":
        return LocalCertificateStorage()
    if oss_credentials_ready():
        return OssCertificateStorage()
    logger.info("证书 PDF 使用本地演练存储（未检测到 OSS 环境变量凭据）")
    return LocalCertificateStorage()


def get_storage() -> CertificateStorage:
    """每次现建：便于测试用 override_settings 切换后端与 MEDIA_ROOT。"""
    return build_storage()
