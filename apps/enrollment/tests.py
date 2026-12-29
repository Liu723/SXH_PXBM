"""M4 第一段（报名 → 审核）最小用例。

覆盖：完整闭环、审核前置校验、退回后改再提交、跨单位越权、机构越权进审核台。
"""

from __future__ import annotations

import shutil
import tempfile
from datetime import date

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import (
    Application,
    AuditLog,
    Material,
    PxbmBatch,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    UnitAccount,
)

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
# 18 位身份证：1980-01-01 出生，男
ID_MALE_1980 = "330101198001011230"
ID_FEMALE_1980 = "330101198001011242"


class EnrollmentFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(
            id="batch-0001", yyyy="2026", djc="01", t1="2026-01-01T00:00:00+08:00"
        )
        cls.org_user = User.objects.create_user("org1", password="pw-org1")
        UnitAccount.objects.create(
            user=cls.org_user, dwid="dw-001", dwm="杭州某检测有限公司", area_code="01", area_name="杭州"
        )
        cls.org2_user = User.objects.create_user("org2", password="pw-org2")
        UnitAccount.objects.create(
            user=cls.org2_user, dwid="dw-002", dwm="宁波某检测有限公司", area_code="02", area_name="宁波"
        )
        cls.assoc_user = User.objects.create_user("assoc", password="pw-assoc", is_staff=True)

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.client.force_login(self.org_user)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _create(self, name="张三", sfzhm=ID_MALE_1980, gender="男", km_code="01", kmm="材料检测"):
        return self.client.post(
            reverse("enrollment:create"),
            {
                "batch_id": self.batch.id,
                "xm": name,
                "xb": gender,
                "sfzhm": sfzhm,
                "xl": "本科",
                "zc": "工程师",
                "zy": "土木",
                "km_code": km_code,
                "kmm": kmm,
                "is_zs": "0",
                "bz": "",
            },
            follow=True,
        )

    def _upload_photo(self, application):
        self.client.post(
            reverse("enrollment:photo-upload", args=[application.id]),
            {"photo": SimpleUploadedFile("p.jpg", JPEG, content_type="image/jpeg")},
            follow=True,
        )
        # 照片主键是上传后才生成的人员 u_id，这里按身份证回查，避免用到缓存里的旧 u_id
        return PxbmPhoto.objects.get(sfzhm=application.pxbm.sfzhm)

    def _upload_material(self, application, name="学历证明.pdf"):
        self.client.post(
            reverse("enrollment:material-upload", args=[application.id]),
            {"kind": "education", "file": SimpleUploadedFile(name, b"pdf-bytes"), "note": ""},
            follow=True,
        )
        return application.materials.get(file_name=name)

    def _submit(self, application):
        return self.client.post(reverse("enrollment:submit", args=[application.id]), follow=True)

    # -- 闭环 ------------------------------------------------------------
    def test_full_flow_draft_to_approved(self):
        resp = self._create()
        application = Application.objects.get()
        self.assertEqual(application.state, Application.STATE_DRAFT)
        self.assertContains(resp, "报名已保存为草稿")
        # 老表 zt 同步为已报名
        self.assertEqual(application.pxbm.zt, PxbmRegistration.ZT_REGISTERED)
        # 年龄按身份证算出（2026 年时 46 岁）
        self.assertEqual(application.pxbm.age2, date.today().year - 1980)
        self.assertEqual(application.pxbm.dwid, "dw-001")

        photo = self._upload_photo(application)
        self.assertEqual(photo.zt, PxbmPhoto.ZT_PENDING)
        material = self._upload_material(application)
        self.assertEqual(material.state, Material.STATE_PENDING)

        self._submit(application)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_SUBMITTED)
        self.assertEqual(application.pxbm.zt, PxbmRegistration.ZT_UNIT_REPLIED)

        # 协会：照片通过 → 材料通过 → 核定通过
        self.client.force_login(self.assoc_user)
        self.client.post(
            reverse("enrollment:review-photo-decide", args=[application.id]),
            {"decision": "pass"},
            follow=True,
        )
        self.client.post(
            reverse("enrollment:review-material-decide", args=[application.id, material.id]),
            {"decision": "pass"},
            follow=True,
        )
        resp = self.client.post(
            reverse("enrollment:review-decide", args=[application.id]),
            {"decision": "approve", "basis": "照片+学历证明；2026 年第 1 批公示"},
            follow=True,
        )
        self.assertContains(resp, "已核定通过")

        application.refresh_from_db()
        material.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_APPROVED)
        self.assertEqual(application.pxbm.zt, PxbmRegistration.ZT_APPROVED)
        self.assertEqual(material.state, Material.STATE_PASSED)
        self.assertEqual(ReviewRecord.objects.filter(application=application).count(), 3)
        # 审计：创建/上传照片/上传材料/提交/照片通过/材料通过/核定通过
        actions = list(
            AuditLog.objects.filter(application=application).values_list("action", flat=True)
        )
        self.assertIn(AuditLog.ACTION_SUBMIT, actions)
        self.assertIn(AuditLog.ACTION_APPROVE, actions)
        approved = AuditLog.objects.get(application=application, action=AuditLog.ACTION_APPROVE)
        self.assertEqual(approved.actor_name, "assoc")
        self.assertEqual(approved.from_state, Application.STATE_SUBMITTED)
        self.assertEqual(approved.to_state, Application.STATE_APPROVED)
        self.assertIn("第 1 批公示", approved.basis)

        # 机构侧能看到终态
        self.client.force_login(self.org_user)
        resp = self.client.get(reverse("enrollment:detail", args=[application.id]))
        self.assertContains(resp, "审核通过")

    # -- 审核前置 --------------------------------------------------------
    def test_approve_blocked_until_photo_and_materials_reviewed(self):
        self._create()
        application = Application.objects.get()
        self._upload_photo(application)
        material = self._upload_material(application)
        self._submit(application)

        self.client.force_login(self.assoc_user)
        resp = self.client.post(
            reverse("enrollment:review-decide", args=[application.id]),
            {"decision": "approve"},
            follow=True,
        )
        self.assertContains(resp, "份材料未审核")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_SUBMITTED)

        # 材料通过但照片没过 → 仍不允许核定
        self.client.post(
            reverse("enrollment:review-material-decide", args=[application.id, material.id]),
            {"decision": "pass"},
            follow=True,
        )
        resp = self.client.post(
            reverse("enrollment:review-decide", args=[application.id]),
            {"decision": "approve"},
            follow=True,
        )
        self.assertContains(resp, "照片尚未审核通过")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_SUBMITTED)

    def test_submit_requires_photo(self):
        self._create()
        application = Application.objects.get()
        resp = self._submit(application)
        self.assertContains(resp, "请先上传报名照片")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_DRAFT)

    # -- 退回后可改再提交 -------------------------------------------------
    def test_return_then_edit_then_resubmit(self):
        self._create()
        application = Application.objects.get()
        self._upload_photo(application)
        self._submit(application)

        self.client.force_login(self.assoc_user)
        # 退回必须写理由
        resp = self.client.post(
            reverse("enrollment:review-decide", args=[application.id]),
            {"decision": "return", "reason": ""},
            follow=True,
        )
        self.assertContains(resp, "退回必须填写理由")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_SUBMITTED)

        self.client.post(
            reverse("enrollment:review-decide", args=[application.id]),
            {"decision": "return", "reason": "身份证照片模糊", "basis": "照片"},
            follow=True,
        )
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_RETURNED)
        self.assertEqual(application.pxbm.zt, PxbmRegistration.ZT_REGISTERED)
        self.assertEqual(application.return_count, 1)

        # 机构改完再提交
        self.client.force_login(self.org_user)
        resp = self.client.post(
            reverse("enrollment:edit", args=[application.id]),
            {
                "xm": "张三改",
                "xb": "男",
                "sfzhm": ID_MALE_1980,
                "xl": "硕士",
                "zc": "高工",
                "zy": "土木",
                "km_code": "01",
                "kmm": "材料检测",
                "is_zs": "1",
                "bz": "",
            },
            follow=True,
        )
        self.assertContains(resp, "报名信息已更新")
        application.refresh_from_db()
        self.assertEqual(application.pxbm.xm, "张三改")
        self.assertEqual(application.pxbm.is_zs, "1")

        self._submit(application)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.STATE_SUBMITTED)
        self.assertEqual(
            AuditLog.objects.filter(
                application=application, action=AuditLog.ACTION_SUBMIT
            ).count(),
            2,
        )

    def test_submitted_application_cannot_be_edited(self):
        self._create()
        application = Application.objects.get()
        self._upload_photo(application)
        self._submit(application)
        resp = self.client.get(reverse("enrollment:edit", args=[application.id]), follow=True)
        self.assertContains(resp, "只有草稿或已退回的报名可以修改")

    # -- 越权 ------------------------------------------------------------
    def test_other_unit_cannot_see_or_submit(self):
        self._create()
        application = Application.objects.get()
        self.client.force_login(self.org2_user)
        self.assertEqual(
            self.client.get(reverse("enrollment:detail", args=[application.id])).status_code, 404
        )
        self.assertEqual(
            self.client.post(reverse("enrollment:submit", args=[application.id])).status_code, 404
        )
        # 列表里也看不到别单位数据
        resp = self.client.get(reverse("enrollment:my-list"))
        self.assertNotContains(resp, "张三")

    def test_org_cannot_open_review_desk(self):
        self.assertEqual(self.client.get(reverse("enrollment:review-list")).status_code, 403)
        self._create()
        application = Application.objects.get()
        self.assertEqual(
            self.client.get(reverse("enrollment:review-detail", args=[application.id])).status_code,
            403,
        )

    def test_user_without_unit_is_forbidden(self):
        lonely = User.objects.create_user("lonely", password="pw")
        self.client.force_login(lonely)
        self.assertEqual(self.client.get(reverse("enrollment:my-list")).status_code, 403)

    # -- 业务校验 --------------------------------------------------------
    def test_duplicate_registration_rejected(self):
        self._create()
        resp = self._create()
        self.assertContains(resp, "已报名，不能重复报名")
        self.assertEqual(Application.objects.count(), 1)

    def test_age_limit_follows_legacy_rule(self):
        # 男 65 岁达到上限（老口径「男 65 不能报名」）
        old_male = "330101196001011230"  # 1960-01-01
        resp = self._create(name="李四", sfzhm=old_male, gender="男")
        self.assertContains(resp, "报名年龄上限")
        self.assertEqual(Application.objects.count(), 0)

    def test_gender_must_match_id_card(self):
        resp = self._create(name="王五", sfzhm=ID_FEMALE_1980, gender="男")
        self.assertContains(resp, "身份证号与所选性别不一致")
        self.assertEqual(Application.objects.count(), 0)
