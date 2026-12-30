"""报名表单：只收机构侧要填的核心列，其余老表列由服务层补。"""

from __future__ import annotations

from django import forms
from django.conf import settings
from django.core.validators import FileExtensionValidator


def _too_large(upload, limit: int) -> bool:
    return bool(upload) and upload.size > limit


def _mb(limit: int) -> str:
    return f"{limit // (1024 * 1024)} MB"


class ApplicationForm(forms.Form):
    xm = forms.CharField(max_length=32, label="姓名")
    xb = forms.ChoiceField(choices=[("男", "男"), ("女", "女")], label="性别")
    sfzhm = forms.CharField(max_length=18, label="身份证号")
    xl = forms.CharField(max_length=60, required=False, label="学历")
    zc = forms.CharField(max_length=36, required=False, label="职称")
    zy = forms.CharField(max_length=60, required=False, label="专业")
    km_code = forms.CharField(max_length=2, label="科目代码")
    kmm = forms.CharField(max_length=60, label="科目名称")
    is_zs = forms.ChoiceField(
        choices=[("0", "不住宿"), ("1", "住宿")], initial="0", label="是否住宿"
    )
    bz = forms.CharField(max_length=200, required=False, label="备注")

    def as_payload(self) -> dict:
        return {
            "xm": self.cleaned_data["xm"],
            "xb": self.cleaned_data["xb"],
            "sfzhm": self.cleaned_data["sfzhm"],
            "xl": self.cleaned_data.get("xl", ""),
            "zc": self.cleaned_data.get("zc", ""),
            "zy": self.cleaned_data.get("zy", ""),
            "km_code": self.cleaned_data["km_code"],
            "kmm": self.cleaned_data["kmm"],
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
    """新建培训班级（老表 `pxbm_class`）。"""

    km_code = forms.CharField(max_length=2, label="科目代码")
    kmm = forms.CharField(max_length=100, label="科目名称")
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

    def as_payload(self) -> dict:
        return {
            "km_code": self.cleaned_data["km_code"].strip(),
            "kmm": self.cleaned_data["kmm"].strip(),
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
    """实操承诺申请（机构侧）。人员勾选在视图里按 A/B 两列收集。"""

    km_code = forms.CharField(max_length=2, label="科目代码")
    kmm = forms.CharField(max_length=60, label="科目名称")
    category = forms.ChoiceField(
        choices=[("A", "A 类"), ("B", "B 类"), ("AB", "A 类 + B 类")], label="承诺类别"
    )
    note = forms.CharField(max_length=200, required=False, label="备注")

    def as_payload(self) -> dict:
        return {
            "km_code": (self.cleaned_data["km_code"] or "").strip(),
            "kmm": (self.cleaned_data["kmm"] or "").strip(),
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
