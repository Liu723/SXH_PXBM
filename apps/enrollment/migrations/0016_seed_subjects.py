"""科目主数据种子：合格证现行 10 科目 + 培训证 10 个老科目及映射。

口径来自业务给定顺序与 `apps/enrollment/legacy_major.py` 的权威映射表；
`05 建筑智能化系统工程质量检测` 标为已取消，不建立映射、不进换证候选。
"""

from __future__ import annotations

from django.db import migrations

# (代码, 科目名) —— 业务给定顺序，代码按 01–10
CERT_SUBJECTS = [
    ("01", "建筑材料及构配件"),
    ("02", "主体结构及装饰装修（主体结构）"),
    ("03", "主体结构及装饰装修（室内环境）"),
    ("04", "钢结构"),
    ("05", "地基基础"),
    ("06", "建筑节能"),
    ("07", "建筑幕墙"),
    ("08", "市政工程材料"),
    ("09", "道路工程"),
    ("10", "桥梁及地下工程"),
]

# (代码, 培训证科目, 可换成的合格证科目列表, 是否已取消)
TRAINING_MAJORS = [
    ("01", "见证取样检测（房建）", ["建筑材料及构配件"], False),
    ("02", "见证取样检测（通用）", ["建筑材料及构配件", "道路工程", "市政工程材料"], False),
    ("03", "地基基础工程检测", ["地基基础"], False),
    ("04", "室内环境质量检测", ["主体结构及装饰装修（室内环境）"], False),
    ("05", "建筑智能化系统工程质量检测", [], True),
    ("06", "建筑节能检测", ["建筑节能"], False),
    ("07", "钢结构工程检测", ["钢结构"], False),
    ("08", "主体结构工程现场检测", ["主体结构及装饰装修（主体结构）"], False),
    ("09", "建筑幕墙工程检测", ["建筑幕墙"], False),
    ("10", "市政桥梁检测", ["桥梁及地下工程"], False),
]


def seed(apps, schema_editor):
    Subject = apps.get_model("enrollment", "Subject")

    certs: dict[str, object] = {}
    for order, (code, name) in enumerate(CERT_SUBJECTS, start=1):
        subject, _ = Subject.objects.update_or_create(
            generation="cert",
            code=code,
            defaults={"name": name, "sort_order": order, "deprecated": False},
        )
        certs[name] = subject

    for order, (code, name, targets, deprecated) in enumerate(TRAINING_MAJORS, start=1):
        major, _ = Subject.objects.update_or_create(
            generation="training",
            code=code,
            defaults={"name": name, "sort_order": order, "deprecated": deprecated},
        )
        major.maps_to.set([certs[target] for target in targets])


def unseed(apps, schema_editor):
    Subject = apps.get_model("enrollment", "Subject")
    Subject.objects.filter(generation__in=("cert", "training")).delete()


class Migration(migrations.Migration):
    dependencies = [("enrollment", "0015_cityaccount_unit_certificate_unit_and_more")]

    operations = [migrations.RunPython(seed, unseed)]
