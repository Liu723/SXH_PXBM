"""报名表单：只收机构侧要填的核心列，其余老表列由服务层补。"""

from __future__ import annotations

from django import forms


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
    photo = forms.FileField(label="报名照片")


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
    file = forms.FileField(label="材料文件")
    note = forms.CharField(max_length=200, required=False, label="备注")
