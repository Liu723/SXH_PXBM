"""报名表单：只收机构侧要填的核心列，其余老表列由服务层补。

科目一律从科目主数据（`enrollment.Subject`）下拉选择；历史报名里不在主数据的
自由文本仍作为「历史科目」选项保留，仅供原样回看，不再作为新填口径。
"""

from __future__ import annotations

from django import forms
from django.conf import settings
from django.core.validators import FileExtensionValidator

from .models import Subject


def _too_large(upload, limit: int) -> bool:
    return bool(upload) and upload.size > limit


def _mb(limit: int) -> str:
    return f"{limit // (1024 * 1024)} MB"


def _subject_choices(current_code: str = "", current_name: str = "") -> tuple[list, dict]:
    """现行科目选项 + 历史值兜底；返回 (choices, 代码→原名) 便于回填。"""
    rows = [(row.code, row.name) for row in Subject.cert_subjects()]
    names = dict(rows)
    choices = [(code, name) for code, name in rows]
    if current_name and not any(name == current_name for name in names.values()):
        code = current_code or ""
        # 同代码已对应现行科目时不追加，避免一个 value 两个选项
        if code not in names:
            choices.append((code, f"{current_name}（历史科目）"))
            names[code] = current_name
    return choices, names


class ApplicationForm(forms.Form):
    xm = forms.CharField(max_length=32, label="姓名")
    xb = forms.ChoiceField(choices=[("男", "男"), ("女", "女")], label="性别")
    sfzhm = forms.CharField(max_length=18, label="身份证号")
    xl = forms.CharField(max_length=60, required=False, label="学历")
    zc = forms.CharField(max_length=36, required=False, label="职称")
    zy = forms.CharField(max_length=60, required=False, label="专业")
    km_code = forms.ChoiceField(label="报考科目", choices=[])
    is_zs = forms.ChoiceField(
        choices=[("0", "不住宿"), ("1", "住宿")], initial="0", label="是否住宿"
    )
    bz = forms.CharField(max_length=200, required=False, label="备注")

    def __init__(self, *args, current_code: str = "", current_name: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        choices, self._subject_names = _subject_choices(current_code, current_name)
        self.fields["km_code"].choices = choices

    def as_payload(self) -> dict:
        code = self.cleaned_data["km_code"]
        return {
            "xm": self.cleaned_data["xm"],
            "xb": self.cleaned_data["xb"],
            "sfzhm": self.cleaned_data["sfzhm"],
            "xl": self.cleaned_data.get("xl", ""),
            "zc": self.cleaned_data.get("zc", ""),
            "zy": self.cleaned_data.get("zy", ""),
            "km_code": code,
            "kmm": self._subject_names.get(code, ""),
            "is_zs": self.cleaned_data.get("is_zs", "0"),
            "bz": self.cleaned_data.get("bz", ""),
        }


class PhotoForm(forms.Form):
    photo = forms.FileField(
        label="报名照片",
        validators=[FileExtensionValidator(settings.UPLOAD_PHOTO_EXTENSIONS)],
        error_messages={
            "invalid_extension": f"照片只支持 {'、'.join(settings.UPLOAD_PHOTO_EXTENSIONS)} 格式",
        },
    )

    def clean_photo(self):
        upload = self.cleaned_data["photo"]
        if _too_large(upload, settings.UPLOAD_PHOTO_MAX_BYTES):
            raise forms.ValidationError(f"照片不能超过 {_mb(settings.UPLOAD_PHOTO_MAX_BYTES)}")
        return upload


class MaterialForm(forms.Form):
    kind = forms.ChoiceField(
        choices=[
            ("education", "学历证明"),
            ("title", "职称证明"),
            ("work", "工作证明"),
            ("other", "其他材料"),
        ],
        label="材料类型",
    )
    file = forms.FileField(
        label="材料文件",
        validators=[FileExtensionValidator(settings.UPLOAD_MATERIAL_EXTENSIONS)],
        error_messages={
            "invalid_extension": (
                f"材料只支持 {'、'.join(settings.UPLOAD_MATERIAL_EXTENSIONS)} 格式"
            ),
        },
    )
    note = forms.CharField(max_length=200, required=False, label="备注")

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if _too_large(upload, settings.UPLOAD_MATERIAL_MAX_BYTES):
            raise forms.ValidationError(
                f"材料不能超过 {_mb(settings.UPLOAD_MATERIAL_MAX_BYTES)}"
            )
        return upload


class ClassForm(forms.Form):
    """新建培训班级（老表 `pxbm_class`）。科目同样取科目主数据。"""

    km_code = forms.ChoiceField(label="科目", choices=[])
    t1 = forms.DateTimeField(
        required=False,
        label="培训开始",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
    )
    t2 = forms.DateTimeField(
        required=False,
        label="培训结束",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
    )
    pxdd = forms.CharField(max_length=300, required=False, label="培训地点")
    djq = forms.CharField(max_length=2, required=False, label="期次（留空自动排）")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices, self._subject_names = _subject_choices()
        self.fields["km_code"].choices = choices

    def as_payload(self) -> dict:
        code = self.cleaned_data["km_code"]
        return {
            "km_code": code,
            "kmm": self._subject_names.get(code, ""),
            "t1": self.cleaned_data.get("t1"),
            "t2": self.cleaned_data.get("t2"),
            "pxdd": (self.cleaned_data.get("pxdd") or "").strip(),
            "djq": (self.cleaned_data.get("djq") or "").strip(),
        }


class ExamPlanForm(forms.Form):
    """新建考试计划（老表 `ksgl_kscc` + 新表 `enroll_exam_plan`）。"""

    class_id = forms.CharField(max_length=36, label="培训班级")
    t1 = forms.DateTimeField(
        required=False,
        label="考试开始",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
    )
    t2 = forms.DateTimeField(
        required=False,
        label="考试结束",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
    )
    ksdd = forms.CharField(max_length=300, required=False, label="考试地点")
    plan_size = forms.IntegerField(required=False, min_value=0, label="计划人数")
    note = forms.CharField(max_length=200, required=False, label="备注")

    def as_payload(self) -> dict:
        return {
            "t1": self.cleaned_data.get("t1"),
            "t2": self.cleaned_data.get("t2"),
            "ksdd": (self.cleaned_data.get("ksdd") or "").strip(),
            "plan_size": self.cleaned_data.get("plan_size") or 0,
            "note": (self.cleaned_data.get("note") or "").strip(),
        }


class PromiseForm(forms.Form):
    """实操承诺申请（机构侧）。人员勾选在视图里按 A/B 两列收集。

    科目取科目主数据里的**培训证 10 个老科目**，与报名、编班、换证三处同一套
    下拉与校验：已取消的科目（05 建筑智能化）带「（已取消）」标注，服务端直接拒绝。
    历史申请里的自由文本科目仍按原样存在 `kmm` 上，详情页可查，不回写不覆盖。
    """

    km_code = forms.ChoiceField(label="承诺科目", choices=[])
    category = forms.ChoiceField(
        choices=[("A", "A 类"), ("B", "B 类"), ("AB", "A 类 + B 类")], label="承诺类别"
    )
    note = forms.CharField(max_length=200, required=False, label="备注")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        rows = list(Subject.training_subjects())
        self._subjects = {row.code: row for row in rows}
        self.fields["km_code"].choices = [(row.code, row.label) for row in rows]

    def clean_km_code(self):
        code = self.cleaned_data["km_code"]
        row = self._subjects.get(code)
        if row is None:
            raise forms.ValidationError("承诺科目请从培训证科目主数据里选择")
        if row.deprecated:
            raise forms.ValidationError(f"科目「{row.name}」新标准已取消，不能选")
        return code

    def as_payload(self) -> dict:
        code = self.cleaned_data["km_code"]
        return {
            "km_code": code,
            "kmm": self._subjects[code].name,
            "category": self.cleaned_data["category"],
            "note": (self.cleaned_data.get("note") or "").strip(),
        }


class PromiseMaterialForm(forms.Form):
    file = forms.FileField(
        label="承诺材料",
        validators=[FileExtensionValidator(settings.UPLOAD_MATERIAL_EXTENSIONS)],
        error_messages={
            "invalid_extension": (
                f"材料只支持 {'、'.join(settings.UPLOAD_MATERIAL_EXTENSIONS)} 格式"
            ),
        },
    )
    note = forms.CharField(max_length=200, required=False, label="备注")

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if _too_large(upload, settings.UPLOAD_MATERIAL_MAX_BYTES):
            raise forms.ValidationError(
                f"材料不能超过 {_mb(settings.UPLOAD_MATERIAL_MAX_BYTES)}"
            )
        return upload
