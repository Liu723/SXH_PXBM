"""证书 PDF 生成（M5 对外契约复刻）。

现网链路（老 `association_service/views.py:812 export_certificate_pdf`）：

    docx 模板渲染（docxtpl）→ soffice 转 PDF → 上传 OSS 固定路径
    `zjgcjs_org/practitioner/<身份证>/certificate.pdf` → 600 秒预签名 URL

本模块只负责「渲染 + 转换」，对象存储见 `cert_storage.py`。
五句失败文案是**对外硬契约**，原样保留在本模块常量里：

    未找到人员信息 / 查询出错 / 未找到人员照片 / 未找到合格证编号 / 渲染合格证数据时出错

数据来源与现网不同：现网从宜搭取人员/照片/编号，本系统从自己的
`pxbm` / `pxbm_photo` / `enroll_certificate` 取，**不读写宜搭**。
"""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string

from .models import Certificate, CertificateSubject, PxbmPhoto, PxbmRegistration

logger = logging.getLogger(__name__)

# ---- 对外硬契约文案（不要改字）----
PERSON_NOT_FOUND = "未找到人员信息"
QUERY_CONFLICT = "查询出错"
PHOTO_NOT_FOUND = "未找到人员照片"
CERT_NO_NOT_FOUND = "未找到合格证编号"
RENDER_ERROR = "渲染合格证数据时出错"
# 本地环境问题（不是业务文案），单独给一句，避免与上面五句混淆
CONVERT_ERROR = "生成 PDF 时出错"

# 老模板里「主体结构及装饰装修」两段要单独排在最上面，见老 Utils.process_certificate_array
SPECIAL_A = "主体结构及装饰装修（室内环境）"
SPECIAL_B = "主体结构及装饰装修（主体结构）"


class CertificateError(Exception):
    """`str(exc)` 就是对外返回的 message。"""


def active_subjects(cert: Certificate) -> list[CertificateSubject]:
    """证书 PDF 只渲染**当代科目**：新培训发证 + 继续教育换证。

    上一版培训证科目（`kind=prev`）不上证，留在培训证侧可查。
    换证科目没有 A/B 类别，`build_certificate_items` 会按「无类别」处理。
    """
    return list(
        cert.subjects.filter(
            prev_cert_no="",
            kind__in=(CertificateSubject.KIND_CERT, CertificateSubject.KIND_RENEW),
        )
        .exclude(state=CertificateSubject.STATE_REVOKED)
        .order_by("kmm", "category")
    )


def build_certificate_items(subjects: list[CertificateSubject]) -> list[str]:
    """专业类别文本：`科目 + A/B`，与现网 `selectField_lzqrty1n/1o` 的组合口径一致。"""
    grouped: dict[str, set[str]] = {}
    for subject in subjects:
        category = (subject.category or "").strip().upper()
        grouped.setdefault(subject.kmm, set()).add(category)

    items: list[str] = []
    for kmm, categories in grouped.items():
        has_a = "A" in categories
        has_b = "B" in categories
        if has_a and has_b:
            items.append(f"{kmm}A,B")
        elif has_a:
            items.append(f"{kmm}A")
        elif has_b:
            items.append(f"{kmm}B")
        else:
            # 老系统对没有 A/B 位的行去掉「检测」二字后直接上模板
            items.append(kmm.replace("检测", ""))
    return sorted(set(items))


def process_certificate_items(items: list[str]) -> tuple[list[str], list[str], list[str]]:
    """复刻老 `Utils.process_certificate_array`：≤5 条走顶部一行，>5 条分左右两列。"""
    arr = list(items)
    init_len = len(arr)
    has_a = any(SPECIAL_A in item for item in arr)
    has_b = any(SPECIAL_B in item for item in arr)
    element_a = next((item for item in arr if SPECIAL_A in item), None)
    element_b = next((item for item in arr if SPECIAL_B in item), None)

    if has_a:
        arr.remove(element_a)
    if has_b:
        arr.remove(element_b)

    if init_len <= 5:
        top: list[str] = []
        if has_a:
            top.append(element_a)
        if has_b:
            top.append(element_b)
        top.extend(arr)
        return top, [], []

    if not has_a and not has_b:
        return [], arr[:5], arr[5:]

    top = []
    if has_a:
        top.append(element_a)
    if has_b:
        top.append(element_b)
    offset = len(top)
    left = arr[:4]
    right = arr[4:]
    left = [""] * offset + left
    right = [""] * offset + right
    return top, left, right


def _person_snapshot(cert: Certificate) -> PxbmRegistration | None:
    """人员信息以报名老表为准；同一身份证出现互不相同的姓名视为脏数据。"""
    rows = list(PxbmRegistration.objects.filter(sfzhm=cert.sfzhm).order_by("-addt"))
    names = {row.xm for row in rows if row.xm}
    if cert.xm:
        names.add(cert.xm)
    if not names:
        raise CertificateError(PERSON_NOT_FOUND)
    if len(names) > 1:
        raise CertificateError(QUERY_CONFLICT)
    return rows[0] if rows else None


def _photo_stream(cert: Certificate):
    photo = (
        PxbmPhoto.objects.filter(sfzhm=cert.sfzhm)
        .exclude(photo=None)
        .order_by("-edit_t", "-addt")
        .first()
    )
    if photo is None or not photo.photo:
        raise CertificateError(PHOTO_NOT_FOUND)
    content = bytes(photo.photo)
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(content))
        if image.mode != "RGB":
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=92)
        buffer.seek(0)
        return buffer
    except Exception:  # noqa: BLE001 - 与现网一致：转码失败就原样塞进模板
        logger.warning("证书照片转码失败，按原始字节写入模板")
        buffer = io.BytesIO(content)
        buffer.seek(0)
        return buffer


def _qr_stream(text: str):
    import qrcode

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=0,
    )
    qr.add_data(text)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="transparent").convert("RGBA")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def _issuance_date(cert: Certificate, subjects: list[CertificateSubject]) -> str:
    stamps = [subject.issued_at for subject in subjects if subject.issued_at]
    moment = max(stamps) if stamps else cert.first_issued_at
    if moment is None:
        moment = timezone.now()
    return timezone.localtime(moment).strftime("%Y年%m月%d日")


def _sex_of(cert: Certificate) -> str:
    if len(cert.sfzhm) == 18 and cert.sfzhm[16].isdigit():
        return "男" if int(cert.sfzhm[16]) % 2 == 1 else "女"
    return ""


def mask_id_no(id_no: str) -> str:
    """与现网一致：前 6 位 + 8 个星号 + 后 4 位。"""
    return id_no[:6] + "********" + id_no[14:]


def render_docx(cert: Certificate, subjects: list[CertificateSubject]) -> bytes:
    """按现网顺序校验 → 渲染 docx，返回 docx 字节。"""
    from docxtpl import DocxTemplate, InlineImage
    from docx.shared import Mm

    latest = _person_snapshot(cert)
    if not cert.hgz_no:
        raise CertificateError(CERT_NO_NOT_FOUND)

    template = Path(settings.CERT_PDF_TEMPLATE)
    if not template.exists():
        raise CertificateError(CONVERT_ERROR + "：证书模板缺失")

    doc = DocxTemplate(str(template))
    photo = _photo_stream(cert)
    qr_text = settings.CERT_QR_URL.format(cert.hgz_no)
    items = build_certificate_items(subjects)
    top, left, right = process_certificate_items(items)

    context = {
        "certificate_code": cert.hgz_no,
        "company": (latest.dwm if latest else cert.dwm) or "待入职",
        "name": cert.xm,
        "sex": _sex_of(cert),
        "id_no": mask_id_no(cert.sfzhm),
        "issuance_date": _issuance_date(cert, subjects),
        "certificate_items": items,
        "certificate_items_t": top,
        "certificate_items_l": left,
        "certificate_items_r": right,
        "photo": InlineImage(doc, photo, width=Mm(25)),
        "qrcode": InlineImage(doc, _qr_stream(qr_text), width=Mm(25)),
    }
    try:
        doc.render(context)
    except Exception as exc:  # noqa: BLE001 - 文案必须原样对外
        logger.warning("证书模板渲染失败：%s", exc.__class__.__name__)
        raise CertificateError(RENDER_ERROR) from exc

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def soffice_convert(docx_bytes: bytes) -> bytes:
    """docx → PDF（LibreOffice）。生产默认走这里。"""
    binary = settings.CERT_SOFFICE_BIN or shutil.which("soffice") or shutil.which("libreoffice")
    if not binary:
        raise CertificateError(CONVERT_ERROR + "：未找到 soffice")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "certificate.docx"
        source.write_bytes(docx_bytes)
        subprocess.run(
            [binary, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=int(settings.CERT_SOFFICE_TIMEOUT),
            check=False,
        )
        target = Path(tmp) / "certificate.pdf"
        if not target.exists():
            raise CertificateError(CONVERT_ERROR + "：soffice 未产出 PDF")
        return target.read_bytes()


def placeholder_convert(docx_bytes: bytes) -> bytes:
    """本机没有 LibreOffice 时的演练后端：产出一页占位 PDF，明确不冒充正式证书。"""
    return _minimal_pdf(
        "Rehearsal placeholder PDF (LibreOffice not installed). "
        "Production must use soffice conversion."
    )


def _minimal_pdf(message: str) -> bytes:
    safe = message.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    stream = f"BT /F1 11 Tf 50 790 Td ({safe}) Tj ET".encode("latin-1", "replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def convert_docx(docx_bytes: bytes) -> bytes:
    return import_string(settings.CERT_PDF_CONVERTER)(docx_bytes)


def render_certificate_pdf(cert: Certificate) -> bytes:
    """完整渲染链路：校验 → docx → PDF 字节。"""
    subjects = active_subjects(cert)
    docx_bytes = render_docx(cert, subjects)
    logger.info("证书模板渲染完成，开始转 PDF：%s", cert.hgz_no)
    return convert_docx(docx_bytes)
