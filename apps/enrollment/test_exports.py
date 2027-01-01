"""报名数据导出（E1）的测试：三端权限、筛选、列名列数、空数据、审计。

放在独立的 `test_exports.py` 而不是 `tests.py`，避免与其它分支正在改的 tests.py 冲突。
"""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .models import (
    AuditLog,
    CityAccount,
    PxbmBatch,
    PxbmRegistration,
    Unit,
    UnitAccount,
)

User = get_user_model()
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class RegistrationExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(yyyy="2026", djc="01", bz="第一次")
        cls.unit_a = Unit.objects.create(
            dwid="dw-a", name="甲检测有限公司", area_code="01", area_name="杭州"
        )
        cls.unit_b = Unit.objects.create(
            dwid="dw-b", name="乙检测有限公司", area_code="02", area_name="宁波"
        )

        def make(**kwargs):
            data = {
                "mid": cls.batch.id,
                "yyyy": "2026",
                "djc": "01",
                "addt": timezone.now(),
                "zt": PxbmRegistration.ZT_APPROVED,
            }
            data.update(kwargs)
            return PxbmRegistration.objects.create(**data)

        cls.row_a1 = make(
            dwid="dw-a",
            dwm="甲检测有限公司",
            area_code="01",
            area_name="杭州",
            practice_area_code="01",
            practice_area_name="杭州",
            km_code="01",
            kmm="建筑材料",
            xm="张三",
            xb="男",
            sfzhm="330101199001011234",
            is_real_px="1",
            fs=88,
            jg="1",
            fs2=77,
            op_zt="1",
        )
        cls.row_b1 = make(
            dwid="dw-b",
            dwm="乙检测有限公司",
            area_code="02",
            area_name="宁波",
            practice_area_code="02",
            practice_area_name="宁波",
            km_code="02",
            kmm="市政道路",
            xm="李四",
            xb="女",
            sfzhm="330201199002022345",
            is_real_px="0",
            fs=61,
            jg="0",
        )
        # 从业地区为空的存量行：按主体地区兜底（地市仍应看到）
        cls.row_a2 = make(
            dwid="dw-a",
            dwm="甲检测有限公司",
            area_code="01",
            area_name="杭州",
            practice_area_code="",
            practice_area_name="",
            km_code="01",
            kmm="建筑材料",
            xm="王五",
            xb="男",
            sfzhm="330101199003033456",
        )

        cls.province = User.objects.create_user("exp-prov", password="pw", is_staff=True)
        from django.contrib.auth.models import Group

        from .services import CITY_ASSOCIATION_GROUP

        city_group, _ = Group.objects.get_or_create(name=CITY_ASSOCIATION_GROUP)
        cls.city = User.objects.create_user("exp-city", password="pw")
        cls.city.groups.add(city_group)
        CityAccount.objects.create(user=cls.city, area_code="01", area_name="杭州")
        cls.city_unbound = User.objects.create_user("exp-city-none", password="pw")
        cls.city_unbound.groups.add(city_group)

        cls.unit_user = User.objects.create_user("exp-unit", password="pw")
        UnitAccount.objects.create(user=cls.unit_user, unit=cls.unit_a)

    # ------------------------------------------------------------------ 工具
    def _export(self, user, **payload):
        self.client.force_login(user)
        data = {"sheet_dim": "area"}
        data.update(payload)
        return self.client.post(reverse("enrollment:export-registration"), data)

    def _sheets(self, response):
        content = b"".join(response.streaming_content)
        workbook = load_workbook(BytesIO(content))
        return (
            {
                sheet.title: [list(row) for row in sheet.iter_rows(values_only=True)]
                for sheet in workbook.worksheets
            },
            workbook,
        )

    def _rows(self, response):
        """首个 sheet 的行（列名断言用）。"""
        sheets, _wb = self._sheets(response)
        return list(sheets.values())[0]

    def _names(self, response):
        """所有 sheet 的数据行姓名（sheet 维度会切多张）。"""
        sheets, _wb = self._sheets(response)
        return [row[0] for rows in sheets.values() for row in rows[1:]]

    def _count(self, response):
        sheets, _wb = self._sheets(response)
        return sum(len(rows) - 1 for rows in sheets.values())

    # ------------------------------------------------------------------ 列
    def test_fixed_columns(self):
        response = self._export(self.province)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX)
        rows = self._rows(response)
        self.assertEqual(
            rows[0], ["姓名", "性别", "身份证号码", "单位", "地区", "科目"]
        )

    def test_optional_columns_appended(self):
        response = self._export(self.province, flags=["real_px", "fs", "jg"])
        rows = self._rows(response)
        self.assertEqual(
            rows[0],
            ["姓名", "性别", "身份证号码", "单位", "地区", "科目", "是否真培", "理论分数", "理论结果"],
        )
        first = rows[1]
        self.assertEqual(first[6], "Y")
        self.assertEqual(first[7], 88)
        self.assertEqual(first[8], "合格")

    # ------------------------------------------------------------------ 权限
    def test_province_sees_all(self):
        self.assertEqual(self._count(self._export(self.province)), 3)

    def test_city_sees_only_own_area(self):
        self.assertEqual(set(self._names(self._export(self.city))), {"张三", "王五"})

    def test_city_area_filter_cannot_escape_scope(self):
        # 地市即便显式勾了别地区，也只能拿到本地区
        self.assertEqual(self._count(self._export(self.city, areas=["02"])), 0)

    def test_unit_sees_only_own_unit(self):
        self.assertEqual(set(self._names(self._export(self.unit_user))), {"张三", "王五"})

    def test_city_without_area_is_denied(self):
        response = self._export(self.city_unbound)
        self.assertEqual(response.status_code, 403)

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse("enrollment:export-registration"))
        self.assertEqual(response.status_code, 302)

    # ------------------------------------------------------------------ 筛选
    def test_subject_filter(self):
        self.assertEqual(self._names(self._export(self.province, subjects=["02"])), ["李四"])

    def test_year_djc_filter(self):
        self.assertEqual(self._count(self._export(self.province, yyyy="2025", djc="02")), 0)

    def test_time_range_one_sided(self):
        # 只填起始时间、且起止点在「明天之后」，应把今天的报名数据全部排除
        future = (timezone.localtime() + timedelta(days=3)).strftime("%Y-%m-%d")
        self.assertEqual(self._count(self._export(self.province, t1=future)), 0)

    def test_time_range_with_data(self):
        past = (timezone.localtime() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.assertEqual(self._count(self._export(self.province, t1=past)), 3)

    # ------------------------------------------------------------------ 空数据与维度
    def test_empty_dataset_keeps_header(self):
        response = self._export(self.province, subjects=["99"])
        self.assertEqual(response.status_code, 200)
        rows = self._rows(response)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "姓名")

    def test_sheet_dimension_by_subject(self):
        response = self._export(self.province, sheet_dim="km")
        _sheets, workbook = self._sheets(response)
        self.assertEqual(workbook.sheetnames, ["建筑材料", "市政道路"])

    def test_sheet_dimension_by_area(self):
        response = self._export(self.province, sheet_dim="area")
        _sheets, workbook = self._sheets(response)
        self.assertEqual(workbook.sheetnames, ["杭州", "宁波"])

    # ------------------------------------------------------------------ 审计
    def test_export_is_audited(self):
        before = AuditLog.objects.count()
        self._export(self.province, flags=["fs"])
        self.assertEqual(AuditLog.objects.count(), before + 1)
        log = AuditLog.objects.order_by("-id").first()
        self.assertEqual(log.action, "export")
        self.assertEqual(log.detail["行数"], 3)
        self.assertEqual(log.detail["勾选列"], ["fs"])

    # ------------------------------------------------------------------ 页面
    def test_page_lists_batches(self):
        self.client.force_login(self.province)
        response = self.client.get(reverse("enrollment:export-registration"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "2026.01")
        self.assertContains(response, "本次报名 3 人")

    def test_screen_action_redirects_to_export_page(self):
        self.client.force_login(self.province)
        response = self.client.get(
            reverse("enrollment:screen-action", args=["xhpx_pxbmExport", "export-new"]),
            {"yyyy": "2026", "djc": "01"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("exports/registration/", response["Location"])
