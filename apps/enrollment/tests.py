"""M4 第一段（报名 → 审核）与第二段（编班 → 考试计划 → 成绩）最小用例。

覆盖：完整闭环、审核前置校验、退回后改再提交、跨单位越权、机构越权进审核台、
编班科目/批次校验、培训登记、考试计划编号、成绩结论落库与不可重复合格。
"""

from __future__ import annotations

import base64
import json
import shutil
import tempfile
from datetime import date
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.legacy.models import LegacyBlob, LegacyRow

from . import cert_pdf, legacy_major, services, unit_apply
from .forms import ApplicationForm, PromiseForm
from .models import (
    Application,
    AuditLog,
    Certificate,
    CertificateChange,
    CertificateNumberLedger,
    CertificateSubject,
    CityAccount,
    ConfigPara,
    DwMember,
    DwSubmit2,
    DwZhmmSq2,
    EduBatch,
    EduEnrollment,
    EduTask,
    EduTaskItem,
    ExamPlan,
    KsglKscjPxz,
    KsglKscc,
    Man,
    ManBaseinfoEditHi,
    ManDelKmHi,
    ManEditSq,
    ManKm,
    ManLockKmHi,
    ManEditSqField,
    Material,
    OpPublicity,
    OpRecallItem,
    OpScore,
    PromiseApplication,
    PromisePerson,
    PromisePublicity,
    PxbmBatch,
    PxbmClass,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    Subject,
    Unit,
    UnitAccount,
    UnitAlias,
    new_id,
)

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
# 1×1 透明 PNG：证书渲染要过 python-docx 的图片头校验，假 JPEG 头会被拒
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)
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

    # -- 上传限制与审计 IP -----------------------------------------------
    def test_upload_rejects_bad_type_and_oversize(self):
        self._create()
        application = Application.objects.get()
        resp = self.client.post(
            reverse("enrollment:photo-upload", args=[application.id]),
            {"photo": SimpleUploadedFile("p.gif", b"GIF89a", content_type="image/gif")},
            follow=True,
        )
        self.assertContains(resp, "照片只支持")
        self.assertFalse(PxbmPhoto.objects.exists())

        big = SimpleUploadedFile(
            "学历证明.pdf", b"%PDF-1.4" + b"0" * (3 * 1024 * 1024), content_type="application/pdf"
        )
        with self.settings(UPLOAD_MATERIAL_MAX_BYTES=2 * 1024 * 1024):
            resp = self.client.post(
                reverse("enrollment:material-upload", args=[application.id]),
                {"kind": "education", "file": big},
                follow=True,
            )
        self.assertContains(resp, "材料不能超过")
        self.assertFalse(application.materials.exists())

    def test_audit_ip_uses_x_forwarded_for(self):
        self._create()
        application = Application.objects.get()
        self.client.post(
            reverse("enrollment:photo-upload", args=[application.id]),
            {"photo": SimpleUploadedFile("p.jpg", JPEG, content_type="image/jpeg")},
            HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.2",
        )
        audit = AuditLog.objects.filter(action=AuditLog.ACTION_PHOTO_UPLOAD).latest("created_at")
        self.assertEqual(audit.ip, "203.0.113.9")


class TrainingAndScoreTests(TestCase):
    """M4 第二段：编班 → 考试计划 → 录成绩。"""

    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(id="batch-t1", yyyy="2026", djc="02")
        cls.org_user = User.objects.create_user("org-t", password="pw-org")
        UnitAccount.objects.create(
            user=cls.org_user, dwid="dw-t1", dwm="演练检测有限公司", area_code="01", area_name="杭州"
        )
        cls.assoc = User.objects.create_user("assoc-t", password="pw-assoc", is_staff=True)

    def setUp(self):
        self.client.force_login(self.assoc)

    # -- helpers ---------------------------------------------------------
    def _approved(self, name="张三", km_code="01", kmm="材料检测", state=Application.STATE_APPROVED):
        pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            mid=self.batch.id,
            yyyy="2026",
            djc="02",
            u_id=new_id(),
            xm=name,
            xb="男",
            sfzhm=ID_MALE_1980,
            km_code=km_code,
            kmm=kmm,
            dwid="dw-t1",
            dwm="演练检测有限公司",
            area_code="01",
            area_name="杭州",
            zt=PxbmRegistration.ZT_APPROVED,
        )
        return Application.objects.create(pxbm=pxbm, batch=self.batch, state=state)

    def _create_class(self, km_code="01", kmm="材料检测"):
        self.client.post(
            reverse("enrollment:class-list"),
            {
                "batch_id": self.batch.id,
                "km_code": km_code,
                "kmm": kmm,
                "t1": "2026-03-01T09:00",
                "t2": "2026-03-03T17:00",
                "pxdd": "杭州培训点",
                "djq": "",
            },
            follow=True,
        )
        return PxbmClass.objects.filter(km_code=km_code).order_by("-addt").first()

    def _assign(self, application, class_obj):
        return self.client.post(
            reverse("enrollment:class-assign", args=[class_obj.id]),
            {"application_id": application.id},
            follow=True,
        )

    def _mark_trained(self, application, class_obj, attended="1"):
        return self.client.post(
            reverse("enrollment:class-trained", args=[class_obj.id]),
            {"application_id": application.id, "attended": attended},
            follow=True,
        )

    def _create_plan(self, class_obj, plan_size=30):
        self.client.post(
            reverse("enrollment:exam-list"),
            {
                "class_id": class_obj.id,
                "t1": "2026-03-10T09:00",
                "t2": "2026-03-10T11:00",
                "ksdd": "杭州考试中心",
                "plan_size": plan_size,
                "note": "第一期",
            },
            follow=True,
        )
        return ExamPlan.objects.filter(class_obj=class_obj).order_by("-created_at").first()

    def _score(self, plan, application, result, score=""):
        return self.client.post(
            reverse("enrollment:score-record", args=[plan.id]),
            {"application_id": application.id, "result": result, "score": score},
            follow=True,
        )

    # -- 编班 ------------------------------------------------------------
    def test_assign_class_updates_pxbm_and_headcount(self):
        application = self._approved()
        class_obj = self._create_class()
        self.assertIsNotNone(class_obj)
        self.assertEqual(class_obj.djq, "01")
        self.assertEqual(class_obj.u_n, 0)

        resp = self._assign(application, class_obj)
        self.assertContains(resp, "已编入班级")
        application.refresh_from_db()
        class_obj.refresh_from_db()
        self.assertEqual(application.stage, Application.STAGE_ASSIGNED)
        self.assertEqual(application.pxbm.class_id, class_obj.id)
        self.assertEqual(class_obj.u_n, 1)

        # 换到同科目另一个班，旧班人数要回落
        other = self._create_class()
        self.assertEqual(other.djq, "02")
        self._assign(application, other)
        class_obj.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(class_obj.u_n, 0)
        self.assertEqual(other.u_n, 1)

    def test_assign_requires_approved_and_same_subject(self):
        draft = self._approved(state=Application.STATE_DRAFT)
        class_obj = self._create_class()
        resp = self._assign(draft, class_obj)
        self.assertContains(resp, "只有审核通过的报名可以编班")

        other_subject = self._approved(km_code="02", kmm="室内环境检测")
        resp = self._assign(other_subject, class_obj)
        self.assertContains(resp, "科目不一致")
        other_subject.refresh_from_db()
        self.assertEqual(other_subject.pxbm.class_id, "")

    # -- 培训登记 --------------------------------------------------------
    def test_mark_trained_needs_class_and_writes_pxbm(self):
        application = self._approved()
        class_obj = self._create_class()
        resp = self._mark_trained(application, class_obj)
        self.assertContains(resp, "先编班，再登记培训情况")

        self._assign(application, class_obj)
        self._mark_trained(application, class_obj, attended="1")
        application.refresh_from_db()
        self.assertEqual(application.stage, Application.STAGE_TRAINED)
        self.assertEqual(application.pxbm.is_real_px, "1")
        self.assertEqual(application.pxbm.kq, "1")

        # 未参加培训也要留痕
        self._mark_trained(application, class_obj, attended="0")
        application.refresh_from_db()
        self.assertEqual(application.pxbm.is_real_px, "2")
        self.assertEqual(application.pxbm.kq, "2")

    # -- 考试计划 --------------------------------------------------------
    def test_exam_plan_numbering_and_links(self):
        class_obj = self._create_class()
        plan1 = self._create_plan(class_obj, plan_size=30)
        plan2 = self._create_plan(class_obj, plan_size=25)
        self.assertEqual(plan1.kscc.cc_bh, "001")
        self.assertEqual(plan2.kscc.cc_bh, "002")
        self.assertEqual(plan1.kscc.px_class_id, class_obj.id)
        self.assertEqual(plan1.kscc.km_code, "01")
        self.assertEqual(plan1.kscc.ksdd, "杭州考试中心")
        self.assertEqual(plan1.plan_size, 30)
        self.assertEqual(KsglKscc.objects.count(), 2)

    # -- 成绩 ------------------------------------------------------------
    def test_score_pass_updates_kscj_and_pxbm(self):
        application = self._approved()
        class_obj = self._create_class()
        self._assign(application, class_obj)
        self._mark_trained(application, class_obj)
        plan = self._create_plan(class_obj)

        resp = self._score(plan, application, "pass", "88")
        self.assertContains(resp, "成绩已录入")

        application.refresh_from_db()
        record = KsglKscjPxz.objects.get(u_id=application.pxbm.u_id)
        self.assertEqual(record.result, KsglKscjPxz.RESULT_PASS)
        self.assertEqual(record.cj, 88)
        self.assertEqual(record.nan, "其它")
        self.assertEqual(record.ty, KsglKscjPxz.TY_NORMAL)
        self.assertEqual(record.is_input, "1")
        self.assertEqual(record.kscc_id, plan.kscc_id)
        self.assertEqual(application.pxbm.jg, "1")
        self.assertEqual(application.pxbm.fs, 88)
        self.assertEqual(application.pxbm.kscj_id, record.id)
        self.assertEqual(application.stage, Application.STAGE_EXAMINED)
        plan.kscc.refresh_from_db()
        self.assertEqual(plan.kscc.un, 1)

        # 机构侧可见成绩与阶段
        self.client.force_login(self.org_user)
        resp = self.client.get(reverse("enrollment:detail", args=[application.id]))
        self.assertContains(resp, "已考试")
        self.assertContains(resp, "合格")

    def test_score_absent_and_fail_map_to_legacy_jg(self):
        application = self._approved()
        class_obj = self._create_class()
        self._assign(application, class_obj)
        self._mark_trained(application, class_obj)
        plan = self._create_plan(class_obj)

        self._score(plan, application, "fail", "52")
        application.refresh_from_db()
        self.assertEqual(application.pxbm.jg, "2")
        fail = KsglKscjPxz.objects.get(u_id=application.pxbm.u_id)
        self.assertEqual(fail.result, KsglKscjPxz.RESULT_FAIL)

        # 补考缺考：再录一条，结论为缺考
        self._score(plan, application, "absent")
        application.refresh_from_db()
        self.assertEqual(application.pxbm.jg, "3")
        self.assertEqual(application.pxbm.fs, 0)
        absent = KsglKscjPxz.objects.filter(u_id=application.pxbm.u_id).order_by("-addt").first()
        self.assertEqual(absent.nan, "缺考")
        self.assertEqual(absent.ty, KsglKscjPxz.TY_ABSENT)
        self.assertEqual(absent.is_input, "0")
        self.assertEqual(absent.result, KsglKscjPxz.RESULT_FAIL)

    def test_score_requires_training_and_blocks_duplicate_pass(self):
        application = self._approved()
        class_obj = self._create_class()
        self._assign(application, class_obj)
        plan = self._create_plan(class_obj)

        resp = self._score(plan, application, "pass", "90")
        self.assertContains(resp, "先登记培训情况")

        self._mark_trained(application, class_obj)
        self._score(plan, application, "pass", "90")
        resp = self._score(plan, application, "pass", "95")
        self.assertContains(resp, "已有合格成绩")
        self.assertEqual(KsglKscjPxz.objects.filter(u_id=application.pxbm.u_id).count(), 1)

    def test_score_range_validated(self):
        application = self._approved()
        class_obj = self._create_class()
        self._assign(application, class_obj)
        self._mark_trained(application, class_obj)
        plan = self._create_plan(class_obj)
        resp = self._score(plan, application, "pass", "120")
        self.assertContains(resp, "0-100")
        self.assertEqual(KsglKscjPxz.objects.count(), 0)

    # -- 越权 ------------------------------------------------------------
    def test_org_cannot_open_class_or_exam_pages(self):
        self.client.force_login(self.org_user)
        self.assertEqual(self.client.get(reverse("enrollment:class-list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("enrollment:exam-list")).status_code, 403)
        class_obj = PxbmClass.objects.create(
            id="cls-1", yyyy="2026", djc="02", km_code="01", kmm="材料检测", u_n=0
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:class-detail", args=[class_obj.id])).status_code, 403
        )

    def test_class_and_score_actions_are_audited(self):
        application = self._approved()
        class_obj = self._create_class()
        self._assign(application, class_obj)
        self._mark_trained(application, class_obj)
        plan = self._create_plan(class_obj)
        self._score(plan, application, "pass", "77")

        actions = list(
            AuditLog.objects.filter(application=application).values_list("action", flat=True)
        )
        self.assertIn(AuditLog.ACTION_CLASS_ASSIGN, actions)
        self.assertIn(AuditLog.ACTION_TRAIN_MARK, actions)
        self.assertIn(AuditLog.ACTION_SCORE_RECORD, actions)
        # 班级/计划创建也留审计（不带 application）
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_CLASS_CREATE).exists())
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_EXAM_PLAN_CREATE).exists())


class PromiseAndPublicityTests(TestCase):
    """M4 第三段：实操承诺申请 → 协会审批 → 公示名单 → 导出 → 公示确认。"""

    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(id="batch-p1", yyyy="2026", djc="01")
        cls.org_user = User.objects.create_user("org-p", password="pw-org")
        UnitAccount.objects.create(
            user=cls.org_user, dwid="dw-p1", dwm="承诺检测有限公司", area_code="01", area_name="杭州"
        )
        cls.org2_user = User.objects.create_user("org-p2", password="pw-org2")
        UnitAccount.objects.create(
            user=cls.org2_user, dwid="dw-p2", dwm="另一家检测有限公司", area_code="02", area_name="宁波"
        )
        cls.assoc = User.objects.create_user("assoc-p", password="pw-assoc", is_staff=True)

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.app1 = self._application(name="张一", sfzhm="330101198001011230", dwid="dw-p1", dwm="承诺检测有限公司")
        self.app2 = self._application(name="李二", sfzhm="330101198203041234", dwid="dw-p1", dwm="承诺检测有限公司")
        self.client.force_login(self.org_user)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _application(
        self,
        *,
        name,
        sfzhm,
        dwid="dw-p1",
        dwm="承诺检测有限公司",
        km_code="01",
        kmm="材料检测",
        state=Application.STATE_APPROVED,
    ):
        pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            mid=self.batch.id,
            yyyy="2026",
            djc="01",
            u_id=new_id(),
            xm=name,
            xb="男",
            sfzhm=sfzhm,
            km_code=km_code,
            kmm=kmm,
            dwid=dwid,
            dwm=dwm,
            area_code="01",
            area_name="杭州",
            zt=PxbmRegistration.ZT_APPROVED,
        )
        return Application.objects.create(pxbm=pxbm, batch=self.batch, state=state)

    def _create_promise(self, *, category="A", ids_a=(), ids_b=(), km_code="01", kmm="材料检测"):
        return self.client.post(
            reverse("enrollment:promise-create"),
            {
                "batch_id": self.batch.id,
                "km_code": km_code,
                "kmm": kmm,
                "category": category,
                "note": "",
                "ids_a": list(ids_a),
                "ids_b": list(ids_b),
            },
            follow=True,
        )

    def _upload_material(self, promise, name="承诺书.pdf"):
        self.client.post(
            reverse("enrollment:promise-material", args=[promise.id]),
            {"file": SimpleUploadedFile(name, b"promise-bytes"), "note": ""},
            follow=True,
        )
        return promise.materials.get(file_name=name)

    # -- 闭环 ------------------------------------------------------------
    def test_promise_submit_approve_publicity_and_confirm(self):
        resp = self._create_promise(ids_a=[self.app1.id, self.app2.id])
        self.assertContains(resp, "承诺申请已保存为草稿")
        promise = PromiseApplication.objects.get()
        self.assertEqual(promise.state, PromiseApplication.STATE_DRAFT)
        self.assertEqual(promise.category, PromiseApplication.CATEGORY_A)
        self.assertEqual(PromisePerson.objects.filter(promise=promise, category="A").count(), 2)
        self.assertEqual(
            PromisePerson.objects.filter(promise=promise).first().publicity_state,
            PromisePerson.PUBLICITY_NONE,
        )

        # 没有材料不能提交
        resp = self.client.post(reverse("enrollment:promise-submit", args=[promise.id]), follow=True)
        self.assertContains(resp, "请先上传承诺材料")
        self._upload_material(promise)
        resp = self.client.post(reverse("enrollment:promise-submit", args=[promise.id]), follow=True)
        self.assertContains(resp, "承诺申请已提交")
        promise.refresh_from_db()
        self.assertEqual(promise.state, PromiseApplication.STATE_SUBMITTED)

        # 协会审批通过
        self.client.force_login(self.assoc)
        resp = self.client.post(
            reverse("enrollment:promise-decide", args=[promise.id]),
            {"decision": "approve", "basis": "承诺书齐全"},
            follow=True,
        )
        self.assertContains(resp, "承诺申请已审批通过")
        promise.refresh_from_db()
        self.assertEqual(promise.state, PromiseApplication.STATE_APPROVED)

        # 生成公示名单：科目 × 类别 一份
        resp = self.client.post(
            reverse("enrollment:publicity-generate"),
            {"batch_id": self.batch.id, "note": "2026 年第一批公示"},
            follow=True,
        )
        self.assertContains(resp, "已生成 1 份公示名单")
        publicity = PromisePublicity.objects.get()
        self.assertEqual(publicity.batch_no, "GS202601-01A-01")
        self.assertEqual(publicity.state, PromisePublicity.STATE_NONE)
        self.assertEqual(publicity.person_count, 2)
        self.assertEqual(PromisePerson.objects.filter(publicity=publicity).count(), 2)

        # 导出 xlsx 并留痕
        resp = self.client.get(reverse("enrollment:publicity-export", args=[publicity.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp.content.startswith(b"PK"))
        publicity.refresh_from_db()
        self.assertEqual(publicity.export_count, 1)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_PUBLICITY_EXPORT).exists())

        # 未开始公示不能直接确认
        resp = self.client.post(
            reverse("enrollment:publicity-confirm", args=[publicity.id]), {}, follow=True
        )
        self.assertContains(resp, "先点「开始公示」")

        resp = self.client.post(
            reverse("enrollment:publicity-start", args=[publicity.id]), {}, follow=True
        )
        self.assertContains(resp, "已进入公示期")
        publicity.refresh_from_db()
        self.assertEqual(publicity.state, PromisePublicity.STATE_PERIOD)
        self.assertEqual(
            PromisePerson.objects.filter(promise=promise, publicity_state="period").count(), 2
        )

        resp = self.client.post(
            reverse("enrollment:publicity-confirm", args=[publicity.id]),
            {"basis": "公示 7 天无异议"},
            follow=True,
        )
        self.assertContains(resp, "公示已确认")
        publicity.refresh_from_db()
        self.assertEqual(publicity.state, PromisePublicity.STATE_PUBLISHED)
        self.assertEqual(publicity.person_count, 2)
        self.assertIsNotNone(publicity.confirmed_at)
        self.assertEqual(
            PromisePerson.objects.filter(promise=promise, publicity_state="published").count(), 2
        )

        # 与报名链衔接：报名单公示状态已推进
        for app in (self.app1, self.app2):
            app.refresh_from_db()
            self.assertEqual(app.publicity_state, Application.PUBLICITY_PUBLISHED)
            self.assertEqual(app.publicity_batch, publicity.batch_no)

        # 机构侧能看到已公示
        self.client.force_login(self.org_user)
        resp = self.client.get(reverse("enrollment:promise-detail", args=[promise.id]))
        self.assertContains(resp, "已公示")

        actions = set(AuditLog.objects.values_list("action", flat=True))
        for action in (
            AuditLog.ACTION_PROMISE_CREATE,
            AuditLog.ACTION_PROMISE_MATERIAL,
            AuditLog.ACTION_PROMISE_SUBMIT,
            AuditLog.ACTION_PROMISE_APPROVE,
            AuditLog.ACTION_PUBLICITY_GENERATE,
            AuditLog.ACTION_PUBLICITY_START,
            AuditLog.ACTION_PUBLICITY_CONFIRM,
        ):
            self.assertIn(action, actions)

    def test_category_mismatch_and_scope_guards(self):
        resp = self._create_promise(category="A", ids_a=[self.app1.id], ids_b=[self.app2.id])
        self.assertContains(resp, "只能在 A 类列勾选人员")
        self.assertEqual(PromiseApplication.objects.count(), 0)

        other_unit = self._application(
            name="王三", sfzhm="330101197901011236", dwid="dw-p2", dwm="另一家检测有限公司"
        )
        resp = self._create_promise(ids_a=[other_unit.id])
        self.assertContains(resp, "不属于本单位")

        pending = self._application(
            name="赵四", sfzhm="330101197802021238", state=Application.STATE_SUBMITTED
        )
        resp = self._create_promise(ids_a=[pending.id])
        self.assertContains(resp, "尚未审核通过")

        other_km = self._application(name="钱五", sfzhm="33010119770303123X", km_code="02", kmm="室内环境")
        resp = self._create_promise(ids_a=[other_km.id])
        self.assertContains(resp, "报名科目与承诺科目不一致")
        self.assertEqual(PromiseApplication.objects.count(), 0)

    def test_ab_category_puts_same_person_in_both_groups(self):
        resp = self._create_promise(
            category="AB", ids_a=[self.app1.id], ids_b=[self.app1.id, self.app2.id]
        )
        self.assertContains(resp, "承诺申请已保存为草稿")
        promise = PromiseApplication.objects.get()
        self.assertEqual(promise.category, PromiseApplication.CATEGORY_AB)
        self.assertEqual(promise.persons.count(), 3)

        # 同一人同类别重复勾选要拦住
        self.assertEqual(
            PromisePerson.objects.filter(promise=promise, sfzhm=self.app1.pxbm.sfzhm).count(), 2
        )

    def test_deprecated_subject_is_rejected_by_view(self):
        resp = self._create_promise(ids_a=[self.app1.id], km_code="05")
        self.assertContains(resp, "新标准已取消")
        self.assertEqual(PromiseApplication.objects.count(), 0)

    def test_return_needs_reason_and_resubmit(self):
        self._create_promise(ids_a=[self.app1.id])
        promise = PromiseApplication.objects.get()
        self._upload_material(promise)
        self.client.post(reverse("enrollment:promise-submit", args=[promise.id]), follow=True)

        self.client.force_login(self.assoc)
        resp = self.client.post(
            reverse("enrollment:promise-decide", args=[promise.id]),
            {"decision": "return", "reason": ""},
            follow=True,
        )
        self.assertContains(resp, "退回必须填写理由")
        promise.refresh_from_db()
        self.assertEqual(promise.state, PromiseApplication.STATE_SUBMITTED)

        self.client.post(
            reverse("enrollment:promise-decide", args=[promise.id]),
            {"decision": "return", "reason": "承诺人员身份证过期", "basis": "材料"},
            follow=True,
        )
        promise.refresh_from_db()
        self.assertEqual(promise.state, PromiseApplication.STATE_RETURNED)
        self.assertEqual(promise.return_count, 1)

        # 退回后机构可再次提交
        self.client.force_login(self.org_user)
        resp = self.client.post(reverse("enrollment:promise-submit", args=[promise.id]), follow=True)
        self.assertContains(resp, "承诺申请已提交")
        promise.refresh_from_db()
        self.assertEqual(promise.state, PromiseApplication.STATE_SUBMITTED)

    def test_permissions_and_visibility(self):
        self._create_promise(ids_a=[self.app1.id])
        promise = PromiseApplication.objects.get()

        # 机构不能进审批台/公示台
        self.assertEqual(self.client.get(reverse("enrollment:promise-review-list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("enrollment:publicity-list")).status_code, 403)

        # 别单位看不到
        self.client.force_login(self.org2_user)
        self.assertEqual(
            self.client.get(reverse("enrollment:promise-detail", args=[promise.id])).status_code, 404
        )
        self.assertEqual(
            self.client.post(reverse("enrollment:promise-submit", args=[promise.id])).status_code, 404
        )

        # 协会能看全部
        self.client.force_login(self.assoc)
        self.assertEqual(
            self.client.get(reverse("enrollment:promise-detail", args=[promise.id])).status_code, 200
        )
        # 没审批通过时生成公示要报错
        resp = self.client.post(
            reverse("enrollment:publicity-generate"), {"batch_id": self.batch.id}, follow=True
        )
        self.assertContains(resp, "没有待公示的承诺人员")


class CertificateTests(TestCase):
    """M5：三种编号场景（首证取号 / 增科沿用 / 换证沿用）+ 取号唯一 + 对外接口。"""

    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(id="batch-c1", yyyy="2026", djc="03")
        cls.org_user = User.objects.create_user("org-c", password="pw-org")
        UnitAccount.objects.create(
            user=cls.org_user, dwid="dw-c1", dwm="证书检测有限公司", area_code="01", area_name="杭州"
        )
        cls.assoc = User.objects.create_user("assoc-c", password="pw-assoc", is_staff=True)
        cls.province = User.objects.create_user("prov-c", password="pw-prov", is_staff=True)
        group, _ = Group.objects.get_or_create(name="省协会")
        cls.province.groups.add(group)

    def setUp(self):
        self.client.force_login(self.assoc)
        self.media = tempfile.mkdtemp()
        self.media_override = override_settings(
            MEDIA_ROOT=self.media,
            CERT_PDF_STORAGE="local",
            CERT_PDF_CONVERTER="apps.enrollment.cert_pdf.placeholder_convert",
        )
        self.media_override.enable()

    def tearDown(self):
        self.media_override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _application(self, *, name, sfzhm, km_code="01", kmm="材料检测"):
        pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            mid=self.batch.id,
            yyyy="2026",
            djc="03",
            u_id=new_id(),
            xm=name,
            xb="男",
            sfzhm=sfzhm,
            km_code=km_code,
            kmm=kmm,
            dwid="dw-c1",
            dwm="证书检测有限公司",
            area_code="01",
            area_name="杭州",
            zt=PxbmRegistration.ZT_APPROVED,
        )
        return Application.objects.create(
            pxbm=pxbm, batch=self.batch, state=Application.STATE_APPROVED
        )

    def _publicity(self, people, *, km_code="01", kmm="材料检测", category="A", batch_no=""):
        """直接造一份「已公示」名单，省掉承诺审批链（那部分由上一组测试覆盖）。"""
        promise = PromiseApplication.objects.create(
            batch=self.batch,
            yyyy="2026",
            djc="03",
            dwid="dw-c1",
            dwm="证书检测有限公司",
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=PromiseApplication.STATE_APPROVED,
        )
        publicity = PromisePublicity.objects.create(
            batch_no=batch_no or f"GS202603-{km_code}{category}-01",
            batch=self.batch,
            yyyy="2026",
            djc="03",
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=PromisePublicity.STATE_NONE,
            person_count=len(people),
        )
        for name, sfzhm in people:
            application = self._application(name=name, sfzhm=sfzhm, km_code=km_code, kmm=kmm)
            PromisePerson.objects.create(
                promise=promise,
                application=application,
                xm=name,
                sfzhm=sfzhm,
                dwid="dw-c1",
                dwm="证书检测有限公司",
                km_code=km_code,
                kmm=kmm,
                category=category,
                publicity=publicity,
                publicity_state=PromisePublicity.STATE_NONE,
            )
        services.start_publicity(publicity, actor=self.assoc)
        services.confirm_publicity(publicity, actor=self.assoc)
        return publicity

    def _pre_issue(self, publicity):
        return self.client.post(
            reverse("enrollment:cert-pre-issue"),
            {"publicity_id": publicity.id},
            follow=True,
        )

    # -- 场景 1：首次发证按台账最大 +1 取号 -------------------------------
    @override_settings(CERT_HGZ_INITIAL=1000, CERT_HGZ_WIDTH=6)
    def test_first_issue_allocates_max_plus_one(self):
        publicity = self._publicity(
            [("王一", "330101198001011230"), ("李二", "330101198203041234")]
        )
        resp = self._pre_issue(publicity)
        self.assertContains(resp, "预发证完成")

        codes = list(Certificate.objects.order_by("hgz_no").values_list("hgz_no", flat=True))
        self.assertEqual(codes, ["浙质检001001", "浙质检001002"])
        ledger = CertificateNumberLedger.objects.get(series=CertificateNumberLedger.SERIES_HGZ)
        self.assertEqual(ledger.current, 1002)
        self.assertEqual(
            CertificateSubject.objects.filter(state=CertificateSubject.STATE_PRE_ISSUED).count(), 2
        )

        # 再点一次预发证：幂等，不重复取号
        resp = self._pre_issue(publicity)
        self.assertContains(resp, "跳过 2 条")
        self.assertEqual(CertificateNumberLedger.objects.get().current, 1002)
        self.assertEqual(Certificate.objects.count(), 2)

        # 一键发证：待发证 → 已发证，并回填报名单
        resp = self.client.post(
            reverse("enrollment:cert-issue"), {"publicity_id": publicity.id}, follow=True
        )
        self.assertContains(resp, "一键发证完成")
        self.assertEqual(
            CertificateSubject.objects.filter(state=CertificateSubject.STATE_ISSUED).count(), 2
        )
        for cert in Certificate.objects.all():
            self.assertIsNotNone(cert.first_issued_at)
        for application in Application.objects.all():
            self.assertEqual(application.cert_state, Application.CERT_ISSUED)
            self.assertTrue(application.cert_no.startswith("浙质检"))

        actions = set(AuditLog.objects.values_list("action", flat=True))
        self.assertIn(AuditLog.ACTION_CERT_NUMBER, actions)
        self.assertIn(AuditLog.ACTION_CERT_PRE_ISSUE, actions)
        self.assertIn(AuditLog.ACTION_CERT_ISSUE, actions)

    # -- 场景 2：已有证书再发新科目属增科，不换号 -------------------------
    @override_settings(CERT_HGZ_INITIAL=2000, CERT_HGZ_WIDTH=6)
    def test_add_subject_reuses_number(self):
        first = self._publicity([("王一", ID_MALE_1980)], km_code="01", kmm="材料检测")
        self._pre_issue(first)
        cert = Certificate.objects.get()
        self.assertEqual(cert.hgz_no, "浙质检002001")
        self.assertEqual(cert.subjects.count(), 1)

        second = self._publicity(
            [("王一", ID_MALE_1980)], km_code="02", kmm="主体结构", batch_no="GS202603-02A-01"
        )
        resp = self._pre_issue(second)
        self.assertContains(resp, "新增科目 1")

        cert.refresh_from_db()
        self.assertEqual(cert.hgz_no, "浙质检002001")  # 编号不变
        self.assertEqual(Certificate.objects.count(), 1)
        self.assertEqual(cert.subjects.count(), 2)
        self.assertEqual(CertificateNumberLedger.objects.get().current, 2001)  # 没有第二次取号
        change = CertificateChange.objects.get(change_type=CertificateChange.TYPE_ADD_SUBJECT)
        self.assertIn("主体结构", change.content)
        self.assertEqual(change.certificate_id, cert.id)

    # -- 场景 3：继续教育换证沿用编号与版本 -------------------------------
    @override_settings(CERT_HGZ_INITIAL=3000, CERT_HGZ_WIDTH=6)
    def test_renew_keeps_number_and_version(self):
        publicity = self._publicity([("王一", ID_MALE_1980)])
        self._pre_issue(publicity)
        self.client.post(reverse("enrollment:cert-issue"), {"publicity_id": publicity.id})
        cert = Certificate.objects.get()
        old_no, old_version = cert.hgz_no, cert.version
        ledger_after_issue = CertificateNumberLedger.objects.get().current

        resp = self.client.post(
            reverse("enrollment:cert-renew"),
            {"id_no": ID_MALE_1980, "edu_major": "主体结构工程现场检测"},
            follow=True,
        )
        self.assertContains(resp, "换证完成")

        cert.refresh_from_db()
        self.assertEqual(cert.hgz_no, old_no)
        self.assertEqual(cert.version, old_version)
        self.assertEqual(cert.renew_count, 1)
        self.assertEqual(CertificateNumberLedger.objects.get().current, ledger_after_issue)
        change = CertificateChange.objects.get(change_type=CertificateChange.TYPE_EDUCATION)
        self.assertEqual(change.edu_major, "主体结构工程现场检测")
        self.assertIn(old_no, change.content)
        self.assertIn(AuditLog.ACTION_CERT_RENEW, set(AuditLog.objects.values_list("action", flat=True)))

        # 没证的人不能换证
        resp = self.client.post(
            reverse("enrollment:cert-renew"), {"id_no": "330101199901011234"}, follow=True
        )
        self.assertContains(resp, "还没有证书")
        self.assertEqual(Certificate.objects.count(), 1)

    # -- 前置校验与权限 ---------------------------------------------------
    def test_pre_issue_requires_published_publicity(self):
        publicity = self._publicity([("王一", ID_MALE_1980)])
        PromisePublicity.objects.filter(pk=publicity.pk).update(
            state=PromisePublicity.STATE_NONE
        )
        resp = self._pre_issue(publicity)
        self.assertContains(resp, "请先完成公示确认")
        self.assertFalse(Certificate.objects.exists())

    def test_org_cert_desk_is_scoped_read_only(self):
        self.client.force_login(self.org_user)
        # 机构可以进台账，但数据范围只到本单位（详见 test_cert_list_scope_by_role）
        self.assertEqual(self.client.get(reverse("enrollment:cert-list")).status_code, 200)
        # 发证类写动作仍只对协会侧开放
        self.assertEqual(
            self.client.post(reverse("enrollment:cert-issue"), {}).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                reverse("enrollment:cert-regenerate"), {"id_no": ID_MALE_1980}
            ).status_code,
            403,
        )

    def test_cert_list_scope_by_role(self):
        """后台证书查询按角色收敛：机构只看本单位，协会看全量。"""
        self._application(name="王一", sfzhm=ID_MALE_1980)  # 报名过 dw-c1
        own = self._simple_cert(hgz_no="浙质检099011")
        other = Certificate.objects.create(
            sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099012", dwid="dw-other"
        )

        self.client.force_login(self.org_user)
        resp = self.client.get(reverse("enrollment:cert-list"))
        self.assertContains(resp, own.hgz_no)
        self.assertNotContains(resp, other.hgz_no)
        # 越权直接 404，不提示「存在但无权限」
        self.assertEqual(
            self.client.get(reverse("enrollment:cert-detail", args=[other.hgz_no])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:cert-detail", args=[own.hgz_no])).status_code,
            200,
        )

        self.client.force_login(self.assoc)
        resp = self.client.get(reverse("enrollment:cert-list"))
        self.assertContains(resp, own.hgz_no)
        self.assertContains(resp, other.hgz_no)

    def test_number_ledger_ignores_legacy_series(self):
        """台账起点只认同号段编号：上岗证/旧合格证的大数字不能抬高流水。"""
        Certificate.objects.create(sfzhm="330101199001011111", xm="老证一", hgz_no="999999999")
        Certificate.objects.create(sfzhm="330101199001011112", xm="老证二", hgz_no="019246")
        with override_settings(CERT_HGZ_INITIAL=1000, CERT_HGZ_WIDTH=6):
            self.assertEqual(services.next_hgz_no(), "浙质检001001")

    def test_pre_issue_rerun_keeps_revoked_subject(self):
        """预发证重跑只推进「待发证」行，已撤证原样保留。"""
        publicity = self._publicity([("王一", ID_MALE_1980)])
        self._pre_issue(publicity)
        cert = Certificate.objects.get()
        subject = cert.subjects.get()
        subject.state = CertificateSubject.STATE_REVOKED
        subject.save(update_fields=["state"])

        resp = self._pre_issue(publicity)
        self.assertContains(resp, "跳过 1 条")
        subject.refresh_from_db()
        self.assertEqual(subject.state, CertificateSubject.STATE_REVOKED)

    def test_single_renew_is_idempotent(self):
        """单证换证重复提交不叠加换证次数与变更记录。"""
        publicity = self._publicity([("王一", ID_MALE_1980)])
        self._pre_issue(publicity)
        self.client.post(reverse("enrollment:cert-issue"), {"publicity_id": publicity.id})

        payload = {"id_no": ID_MALE_1980, "edu_major": "主体结构工程现场检测"}
        self.client.post(reverse("enrollment:cert-renew"), payload, follow=True)
        self.client.post(reverse("enrollment:cert-renew"), payload, follow=True)

        cert = Certificate.objects.get()
        self.assertEqual(cert.renew_count, 1)
        self.assertEqual(
            CertificateChange.objects.filter(
                change_type=CertificateChange.TYPE_EDUCATION
            ).count(),
            1,
        )

    # -- 取号：事务内递增 + 唯一约束 --------------------------------------
    @override_settings(CERT_HGZ_INITIAL=7, CERT_HGZ_WIDTH=6)
    def test_number_ledger_increments_and_is_unique(self):
        self.assertEqual(services.next_hgz_no(), "浙质检000008")
        self.assertEqual(services.next_hgz_no(), "浙质检000009")
        self.assertEqual(CertificateNumberLedger.objects.get().current, 9)

        Certificate.objects.create(
            sfzhm="330101199001011234", xm="重复一", hgz_no="浙质检000009"
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Certificate.objects.create(
                    sfzhm="330101199001011235", xm="重复二", hgz_no="浙质检000009"
                )

    # -- 对外接口（路径与口径照老系统）------------------------------------
    @override_settings(CERT_HGZ_INITIAL=5000, CERT_HGZ_WIDTH=6)
    def test_gen_single_certificate_api(self):
        # 缺参数 → 400 分支，HTTP 状态仍是 200（老口径）
        resp = self.client.get("/api/v1/association/gen_single_certificate")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["code"], 400)

        publicity = self._publicity([("王一", ID_MALE_1980)])
        self._pre_issue(publicity)
        cert = Certificate.objects.get()
        self._add_photo(ID_MALE_1980, "王一")

        # 接口不需要登录
        self.client.logout()
        resp = self.client.get(
            "/api/v1/association/gen_single_certificate", {"id_no": ID_MALE_1980}
        )
        payload = resp.json()
        self.assertEqual(payload["code"], 200)
        self.assertIsNone(payload["message"])  # 老 ApiResponse.success 不带 message
        self.assertIn(f"/enroll/cert-pdf/{ID_MALE_1980}/", payload["data"])
        self.assertTrue(payload["data"].startswith("http://testserver/"))
        pdf = self._pdf_file(ID_MALE_1980)
        self.assertTrue(pdf.exists())
        self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
        self.assertEqual(
            CertificateSubject.objects.filter(state=CertificateSubject.STATE_ISSUED).count(), 1
        )

        # 幂等：再调一次不报错
        resp = self.client.get(
            "/api/v1/association/gen_single_certificate", {"id_no": ID_MALE_1980}
        )
        self.assertEqual(resp.json()["code"], 200)

        # 未登记的身份证 → 现网行为：success(null)，不报错
        resp = self.client.get(
            "/api/v1/association/gen_single_certificate", {"id_no": "330101199901011234"}
        )
        payload = resp.json()
        self.assertEqual(payload["code"], 200)
        self.assertIsNone(payload["data"])

    def test_verify_page_is_public(self):
        publicity = self._publicity([("王一", ID_MALE_1980)])
        self._pre_issue(publicity)
        cert = Certificate.objects.get()

        self.client.logout()
        resp = self.client.get(reverse("enrollment:cert-verify", args=[cert.hgz_no]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, cert.hgz_no)
        self.assertContains(resp, "变更记录预览")

    # -- PDF 渲染链路与五句硬契约 ----------------------------------------
    def _add_photo(self, sfzhm=ID_MALE_1980, xm="王一"):
        return PxbmPhoto.objects.create(
            id=new_id(),
            xm=xm,
            sfzhm=sfzhm,
            photo=PNG_1PX,
            zt=PxbmPhoto.ZT_PASSED,
            addt=timezone.now(),
        )

    def _pdf_file(self, sfzhm: str) -> Path:
        return (
            Path(settings.MEDIA_ROOT)
            / "cert_pdfs"
            / "zjgcjs_org"
            / "practitioner"
            / sfzhm
            / "certificate.pdf"
        )

    def _simple_cert(self, *, sfzhm=ID_MALE_1980, xm="王一", hgz_no="浙质检099001"):
        cert = Certificate.objects.create(sfzhm=sfzhm, xm=xm, hgz_no=hgz_no, dwm="证书检测有限公司")
        CertificateSubject.objects.create(
            certificate=cert,
            km_code="01",
            kmm="材料检测",
            category="A",
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )
        return cert

    def _api(self, id_no=ID_MALE_1980):
        self.client.logout()
        return self.client.get(
            "/api/v1/association/gen_single_certificate", {"id_no": id_no}
        ).json()

    def test_gen_api_pdf_pipeline_writes_and_signs(self):
        cert = self._simple_cert()
        self._add_photo()
        payload = self._api()
        self.assertEqual(payload["code"], 200, payload)
        self.assertIn(f"/enroll/cert-pdf/{cert.sfzhm}/", payload["data"])
        self.assertTrue(self._pdf_file(cert.sfzhm).exists())
        # 本地下载口要登录且限协会角色（匿名 302 去登录，机构 403，协会 200）
        url = reverse("enrollment:cert-pdf", args=[cert.sfzhm])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.org_user)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.assoc)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")

    def test_gen_api_empty_subjects_deletes_pdf(self):
        cert = self._simple_cert()
        self._add_photo()
        self._api()
        self.assertTrue(self._pdf_file(cert.sfzhm).exists())

        CertificateSubject.objects.filter(certificate=cert).update(
            state=CertificateSubject.STATE_REVOKED
        )
        payload = self._api()
        self.assertEqual(payload["code"], 200)
        self.assertEqual(payload["data"], "撤证成功")
        self.assertFalse(self._pdf_file(cert.sfzhm).exists())

    def test_gen_api_reports_person_not_found(self):
        self._simple_cert(xm="")
        self._add_photo()
        payload = self._api()
        self.assertEqual(payload["code"], 400)
        self.assertEqual(payload["message"], "未找到人员信息")

    def test_gen_api_reports_query_conflict(self):
        self._application(name="王一", sfzhm=ID_MALE_1980)
        self._application(name="王二", sfzhm=ID_MALE_1980)
        self._simple_cert()
        self._add_photo()
        payload = self._api()
        self.assertEqual(payload["code"], 400)
        self.assertEqual(payload["message"], "查询出错")

    def test_gen_api_reports_photo_not_found(self):
        self._simple_cert()
        payload = self._api()
        self.assertEqual(payload["code"], 400)
        self.assertEqual(payload["message"], "未找到人员照片")

    def test_gen_api_reports_cert_no_not_found(self):
        self._simple_cert(hgz_no="")
        self._add_photo()
        payload = self._api()
        self.assertEqual(payload["code"], 400)
        self.assertEqual(payload["message"], "未找到合格证编号")

    def test_gen_api_reports_render_error(self):
        self._simple_cert()
        self._add_photo()
        with mock.patch("docxtpl.DocxTemplate.render", side_effect=RuntimeError("boom")):
            payload = self._api()
        self.assertEqual(payload["code"], 400)
        self.assertEqual(payload["message"], "渲染合格证数据时出错")

    # -- 撤证（按类别，限省协会）------------------------------------------
    def _revoke(self, cert, categories, reason="实操抽查不合格"):
        return self.client.post(
            reverse("enrollment:cert-revoke", args=[cert.hgz_no]),
            {"category": categories, "reason": reason},
            follow=True,
        )

    def test_revoke_requires_province_role(self):
        cert = self._simple_cert()
        # 地市协会只读，不能撤证
        city = User.objects.create_user("city-r", password="pw-city")
        city.groups.add(Group.objects.get_or_create(name="地市协会")[0])
        CityAccount.objects.create(user=city, area_code="01", area_name="杭州")
        self.client.force_login(city)
        self.assertEqual(self._revoke(cert, ["A"]).status_code, 403)
        # 机构侧也不能
        self.client.force_login(self.org_user)
        self.assertEqual(self._revoke(cert, ["A"]).status_code, 403)
        cert.subjects.first().refresh_from_db()
        self.assertEqual(cert.subjects.first().state, CertificateSubject.STATE_ISSUED)

    def test_revoke_single_category_keeps_other_and_deletes_pdf(self):
        cert = self._simple_cert()
        CertificateSubject.objects.create(
            certificate=cert,
            km_code="02",
            kmm="主体结构",
            category="B",
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )
        self._add_photo()
        self._api()
        self.assertTrue(self._pdf_file(cert.sfzhm).exists())

        self.client.force_login(self.province)
        resp = self._revoke(cert, ["A"])
        self.assertContains(resp, "已撤证并删除证书 PDF")

        states = dict(cert.subjects.values_list("category", "state"))
        self.assertEqual(states["A"], CertificateSubject.STATE_REVOKED)
        self.assertEqual(states["B"], CertificateSubject.STATE_ISSUED)
        cert.refresh_from_db()
        self.assertEqual(cert.state, Certificate.STATE_VALID)
        self.assertFalse(self._pdf_file(cert.sfzhm).exists())

        change = CertificateChange.objects.get(change_type=CertificateChange.TYPE_RECALL)
        self.assertIn("收回证书", change.content)
        self.assertIn("材料检测A", change.content)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_CERT_REVOKE, object_id=cert.id
            ).exists()
        )

        # 再撤 B → 证书整体已撤证
        self._revoke(cert, ["B"])
        cert.refresh_from_db()
        self.assertEqual(cert.state, Certificate.STATE_REVOKED)
        self.assertFalse(
            cert.subjects.exclude(state=CertificateSubject.STATE_REVOKED).exists()
        )

    def test_revoke_requires_category_selection(self):
        cert = self._simple_cert()
        self.client.force_login(self.province)
        self.assertTrue(services.is_province(self.province))
        resp = self.client.post(
            reverse("enrollment:cert-revoke", args=[cert.hgz_no]), {"reason": "x"}, follow=True
        )
        self.assertContains(resp, "请选择要撤证的专业类别")
        cert.subjects.first().refresh_from_db()
        self.assertEqual(cert.subjects.first().state, CertificateSubject.STATE_ISSUED)


class OpAssessmentTests(TestCase):
    """M6：实操考核录入 → 协会确认 → 结果公示 → 待撤证清单 → 撤证。"""

    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(id="batch-op", yyyy="2026", djc="04")
        cls.org_user = User.objects.create_user("org-op", password="pw-org")
        UnitAccount.objects.create(
            user=cls.org_user, dwid="dw-op", dwm="实操甲机构", area_code="01", area_name="杭州"
        )
        cls.org2_user = User.objects.create_user("org-op2", password="pw-org2")
        UnitAccount.objects.create(
            user=cls.org2_user, dwid="dw-op2", dwm="实操乙机构", area_code="02", area_name="宁波"
        )
        cls.assoc = User.objects.create_user("assoc-op", password="pw-assoc", is_staff=True)
        cls.province = User.objects.create_user("prov-op", password="pw-prov", is_staff=True)
        group, _ = Group.objects.get_or_create(name="省协会")
        cls.province.groups.add(group)

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(
            MEDIA_ROOT=self.media,
            CERT_PDF_STORAGE="local",
            CERT_PDF_CONVERTER="apps.enrollment.cert_pdf.placeholder_convert",
        )
        self.override.enable()
        self.client.force_login(self.assoc)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _approved(self, name="张三", sfzhm=ID_MALE_1980, km_code="01", kmm="材料检测", dwid="dw-op"):
        pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            mid=self.batch.id,
            yyyy="2026",
            djc="04",
            u_id=new_id(),
            xm=name,
            xb="男",
            sfzhm=sfzhm,
            km_code=km_code,
            kmm=kmm,
            dwid=dwid,
            dwm="实操甲机构" if dwid == "dw-op" else "实操乙机构",
            area_code="01",
            area_name="杭州",
            zt=PxbmRegistration.ZT_APPROVED,
        )
        return Application.objects.create(
            pxbm=pxbm, batch=self.batch, state=Application.STATE_APPROVED
        )

    def _record(self, application, *, result="pass", attempt=OpScore.ATTEMPT_FIRST, category="A"):
        return services.record_op_score(
            actor=self.org_user,
            application=application,
            category=category,
            attempt=attempt,
            result=result,
            ip="127.0.0.1",
        )

    def _confirmed(self, application, *, result="pass", attempt=OpScore.ATTEMPT_FIRST, category="A"):
        self._record(application, result=result, attempt=attempt, category=category)
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        return OpScore.objects.get(sfzhm=application.pxbm.sfzhm, category=category, attempt=attempt)

    def _published(self, *, actor=None):
        created = services.generate_op_publicity(actor=actor or self.assoc, batch=self.batch)
        for publicity in created:
            services.start_op_publicity(publicity, actor=actor or self.assoc)
            services.confirm_op_publicity(publicity, actor=actor or self.assoc, basis="公示 7 天无异议")
        return created

    def _issued_cert(self, sfzhm, *, xm="张三", km_code="01", kmm="材料检测", category="A"):
        cert = Certificate.objects.create(
            xm=xm, sfzhm=sfzhm, dwid="dw-op", dwm="实操甲机构", hgz_no=f"浙质检9{sfzhm[-4:]}"
        )
        subject = CertificateSubject.objects.create(
            certificate=cert,
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=CertificateSubject.STATE_ISSUED,
        )
        return cert, subject

    # -- 录入 ------------------------------------------------------------
    def test_six_results_map_to_legacy_op_zt(self):
        expectations = {
            OpScore.RESULT_PASS: "1",
            OpScore.RESULT_FAIL: "2",
            OpScore.RESULT_ABSENT: "0",
            OpScore.RESULT_CHEAT: "0",
            OpScore.RESULT_QUIT: "0",
            OpScore.RESULT_ATTEND: "0",
        }
        for index, (result, op_zt) in enumerate(expectations.items()):
            sfzhm = f"3301011980010112{30 + index:02d}"
            application = self._approved(name=f"测试{index}", sfzhm=sfzhm)
            self._record(application, result=result)
            application.pxbm.refresh_from_db()
            self.assertEqual(application.pxbm.op_zt, op_zt, result)
            self.assertTrue(
                AuditLog.objects.filter(
                    action=AuditLog.ACTION_OP_SCORE_RECORD,
                    object_type=AuditLog.OBJECT_OP_SCORE,
                ).exists()
            )
        self.assertEqual(OpScore.objects.count(), 6)

    def test_record_is_upsert_before_confirm(self):
        application = self._approved()
        first = self._record(application, result="fail")
        again = self._record(application, result="pass")
        self.assertEqual(first.id, again.id)
        self.assertEqual(OpScore.objects.count(), 1)
        again.refresh_from_db()
        self.assertEqual(again.result, OpScore.RESULT_PASS)
        self.assertEqual(again.state, OpScore.STATE_RECORDED)

        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        with self.assertRaises(ValidationError):
            self._record(application, result="fail")

    def test_record_rejects_other_unit_and_unapproved(self):
        application = self._approved(sfzhm="330101198203041234")
        with self.assertRaises(PermissionDenied):
            services.record_op_score(
                actor=self.org2_user,
                application=application,
                category="A",
                attempt=OpScore.ATTEMPT_FIRST,
                result="pass",
            )

        draft = Application.objects.create(
            pxbm=PxbmRegistration.objects.create(
                id=new_id(),
                mid=self.batch.id,
                yyyy="2026",
                djc="04",
                xm="李四",
                sfzhm="330101199001011230",
                km_code="01",
                kmm="材料检测",
                dwid="dw-op",
            ),
            batch=self.batch,
            state=Application.STATE_DRAFT,
        )
        with self.assertRaises(ValidationError):
            self._record(draft)

    def test_record_rejects_bad_result_and_category(self):
        application = self._approved(sfzhm="330101198501011234")
        with self.assertRaises(ValidationError):
            self._record(application, result="unknown")
        with self.assertRaises(ValidationError):
            self._record(application, category="C")

    def test_first_and_retake_are_separate_rows(self):
        application = self._approved(sfzhm="330101198601011234")
        self._record(application, result="fail", attempt=OpScore.ATTEMPT_FIRST)
        self._record(application, result="pass", attempt=OpScore.ATTEMPT_RETAKE)
        self.assertEqual(OpScore.objects.filter(sfzhm="330101198601011234").count(), 2)

    # -- 协会确认 --------------------------------------------------------
    def test_confirm_advances_stage_and_audits(self):
        application = self._approved(sfzhm="330101198701011234")
        self._record(application)
        scores = services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self.assertEqual(len(scores), 1)
        scores[0].refresh_from_db()
        self.assertEqual(scores[0].state, OpScore.STATE_CONFIRMED)
        self.assertEqual(scores[0].confirmed_by, self.assoc)
        application.refresh_from_db()
        self.assertEqual(application.stage, Application.STAGE_PRACTICAL)
        self.assertTrue(
            AuditLog.objects.filter(action=AuditLog.ACTION_OP_SCORE_CONFIRM).exists()
        )
        # 没有待确认的成绩时不能再点
        with self.assertRaises(ValidationError):
            services.confirm_op_scores(actor=self.assoc, batch=self.batch)

    def test_publicity_requires_confirmed_scores(self):
        application = self._approved(sfzhm="330101198801011234")
        self._record(application)  # 只录入、未确认
        with self.assertRaises(ValidationError):
            services.generate_op_publicity(actor=self.assoc, batch=self.batch)

    # -- 公示三态 --------------------------------------------------------
    def test_publicity_state_machine(self):
        application = self._approved(sfzhm="330101198901011234")
        self._confirmed(application)
        publicity = services.generate_op_publicity(actor=self.assoc, batch=self.batch)[0]
        self.assertEqual(publicity.state, OpPublicity.STATE_NONE)
        self.assertEqual(publicity.score_count, 1)
        self.assertEqual(publicity.pass_count, 1)
        self.assertEqual(publicity.fail_count, 0)
        self.assertRegex(publicity.batch_no, r"^SJ202604-01A-01$")

        with self.assertRaises(ValidationError):
            services.confirm_op_publicity(publicity, actor=self.assoc)

        services.start_op_publicity(publicity, actor=self.assoc)
        publicity.refresh_from_db()
        self.assertEqual(publicity.state, OpPublicity.STATE_PERIOD)

        services.confirm_op_publicity(publicity, actor=self.assoc, basis="无异议")
        publicity.refresh_from_db()
        self.assertEqual(publicity.state, OpPublicity.STATE_PUBLISHED)
        self.assertEqual(publicity.confirmed_by, self.assoc)
        self.assertEqual(OpRecallItem.objects.filter(publicity=publicity).count(), 0)

        with self.assertRaises(ValidationError):
            services.start_op_publicity(publicity, actor=self.assoc)

    # -- 公示确认：证书科目 + 待撤证 + 待补考 ---------------------------
    def test_confirm_builds_recall_items_and_retakes(self):
        bad = self._approved(name="王一", sfzhm="330101199001011230")
        good = self._approved(name="李二", sfzhm="330101199001011242")
        cert, subject = self._issued_cert(bad.pxbm.sfzhm, xm="王一")
        cert2, subject2 = self._issued_cert(good.pxbm.sfzhm, xm="李二")

        self._record(bad, result="fail")
        self._record(good, result="pass")
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        publicity = self._published()[0]

        subject.refresh_from_db()
        subject2.refresh_from_db()
        self.assertEqual(subject.practical_result, "未通过")
        self.assertEqual(subject2.practical_result, "通过")

        item = OpRecallItem.objects.get(score__sfzhm=bad.pxbm.sfzhm)
        self.assertEqual(item.state, OpRecallItem.STATE_PENDING)
        self.assertEqual(item.certificate, cert)
        self.assertEqual(item.category, "A")

        retakes = services.op_retake_rows()
        self.assertEqual([row.sfzhm for row in retakes], [bad.pxbm.sfzhm])
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_OP_PUBLICITY_CONFIRM, object_id=publicity.id
            ).exists()
        )

    def test_recall_item_skipped_without_certificate(self):
        application = self._approved(name="无证者", sfzhm="330101199201011230")
        self._record(application, result="absent")
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self._published()
        item = OpRecallItem.objects.get(score__sfzhm="330101199201011230")
        self.assertEqual(item.state, OpRecallItem.STATE_SKIPPED)
        self.assertIn("没有有效证书科目", item.reason)

    def test_retake_disappears_after_pass(self):
        application = self._approved(name="补考者", sfzhm="330101199301011230")
        self._record(application, result="fail", attempt=OpScore.ATTEMPT_FIRST)
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self.assertEqual(len(services.op_retake_rows()), 1)
        self._record(application, result="pass", attempt=OpScore.ATTEMPT_RETAKE)
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self.assertEqual(services.op_retake_rows(), [])

    # -- 清单撤证（复用 revoke_subjects） --------------------------------
    def test_recall_execute_revokes_and_records_change(self):
        application = self._approved(name="撤证者", sfzhm="330101199401011230")
        cert, subject = self._issued_cert(application.pxbm.sfzhm, xm="撤证者")
        self._record(application, result="fail")
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self._published()
        item = OpRecallItem.objects.get(score__sfzhm=application.pxbm.sfzhm)
        self.assertEqual(item.state, OpRecallItem.STATE_PENDING)

        self.client.force_login(self.province)
        resp = self.client.post(
            reverse("enrollment:op-recall-execute", args=[item.id]),
            {"reason": "实操不合格"},
            follow=True,
        )
        self.assertContains(resp, "已按清单撤证")

        item.refresh_from_db()
        subject.refresh_from_db()
        cert.refresh_from_db()
        self.assertEqual(item.state, OpRecallItem.STATE_REVOKED)
        self.assertEqual(subject.state, CertificateSubject.STATE_REVOKED)
        self.assertEqual(cert.state, Certificate.STATE_REVOKED)
        change = CertificateChange.objects.filter(
            certificate=cert, change_type=CertificateChange.TYPE_RECALL
        ).first()
        self.assertIsNotNone(change)
        self.assertIn("实操不合格", change.content)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_OP_RECALL, object_type=AuditLog.OBJECT_OP_RECALL
            ).exists()
        )

        # 重复执行被拒
        with self.assertRaises(ValidationError):
            services.execute_op_recall(item, actor=self.province)

    # -- 权限 ------------------------------------------------------------
    def test_recall_execute_requires_province_role(self):
        application = self._approved(name="省协", sfzhm="330101199501011230")
        self._issued_cert(application.pxbm.sfzhm, xm="省协")
        self._record(application, result="fail")
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)
        self._published()
        item = OpRecallItem.objects.get(score__sfzhm=application.pxbm.sfzhm)
        # 地市协会只读，不能执行撤证
        city = User.objects.create_user("city-op", password="pw-city")
        city.groups.add(Group.objects.get_or_create(name="地市协会")[0])
        CityAccount.objects.create(user=city, area_code="01", area_name="杭州")
        self.client.force_login(city)
        resp = self.client.post(
            reverse("enrollment:op-recall-execute", args=[item.id]), {"reason": "x"}
        )
        self.assertEqual(resp.status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.state, OpRecallItem.STATE_PENDING)

    def test_org_cannot_open_op_review_or_recalls(self):
        self.client.force_login(self.org_user)
        for name in ("op-review", "op-publicities", "op-recalls"):
            resp = self.client.get(reverse(f"enrollment:{name}"))
            self.assertEqual(resp.status_code, 403, name)

    def test_org_records_score_through_page(self):
        application = self._approved(name="页面录入", sfzhm="330101199601011230")
        self.client.force_login(self.org_user)
        resp = self.client.get(reverse("enrollment:op-scores"))
        self.assertContains(resp, "实操成绩录入")

        resp = self.client.post(
            reverse("enrollment:op-scores"),
            {
                "application_id": application.id,
                "category": "A",
                "attempt": OpScore.ATTEMPT_FIRST,
                "result": OpScore.RESULT_PASS,
                "exam_date": "2026-04-10",
                "score": "88",
                "note": "现场实操",
            },
            follow=True,
        )
        self.assertContains(resp, "实操成绩已保存")
        score = OpScore.objects.get(sfzhm="330101199601011230")
        self.assertEqual(score.result, OpScore.RESULT_PASS)
        self.assertEqual(str(score.score), "88.00")
        self.assertEqual(str(score.exam_date), "2026-04-10")

    def test_op_scores_and_retakes_share_scope_across_roles(self):
        """实操成绩与待补考同口径：机构本单位、地市本市只读、省协会全省可操作。"""
        hz = self._approved(name="杭州人", sfzhm="330101199701011230")
        nb = self._approved(name="宁波人", sfzhm="330101199701011242", dwid="dw-op2")
        nb.pxbm.area_code, nb.pxbm.area_name = "02", "宁波"
        nb.pxbm.save(update_fields=["area_code", "area_name"])
        self._confirmed(hz, result="fail")
        # 宁波人属另一机构，由省协会代录后确认
        services.record_op_score(
            actor=self.province,
            application=nb,
            category="A",
            attempt=OpScore.ATTEMPT_FIRST,
            result=OpScore.RESULT_FAIL,
        )
        services.confirm_op_scores(actor=self.assoc, batch=self.batch)

        city = User.objects.create_user("city-op-scope", password="pw-city")
        city.groups.add(Group.objects.get_or_create(name="地市协会")[0])
        CityAccount.objects.create(user=city, area_code="01", area_name="杭州")

        # 读取范围：机构 1 / 地市（杭州）1 / 省协会 2
        for user, expected in ((self.org_user, 1), (city, 1), (self.province, 2)):
            self.client.force_login(user)
            resp = self.client.get(reverse("enrollment:op-scores"))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.context["rows"]), expected, user.username)
            resp = self.client.get(reverse("enrollment:op-retakes"))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.context["rows"]), expected, user.username)

        # 省协会可代录他单位人员：落库仍记报名单位
        self.client.force_login(self.province)
        resp = self.client.post(
            reverse("enrollment:op-scores"),
            {
                "application_id": nb.id,
                "category": "B",
                "attempt": OpScore.ATTEMPT_FIRST,
                "result": OpScore.RESULT_PASS,
            },
        )
        self.assertEqual(resp.status_code, 302)
        proxy = OpScore.objects.get(sfzhm=nb.pxbm.sfzhm, category="B")
        self.assertEqual(proxy.dwid, "dw-op2")

        # 地市协会只读：录入一律 403
        self.client.force_login(city)
        resp = self.client.post(
            reverse("enrollment:op-scores"),
            {
                "application_id": hz.id,
                "category": "B",
                "attempt": OpScore.ATTEMPT_FIRST,
                "result": OpScore.RESULT_PASS,
            },
        )
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(OpScore.objects.filter(sfzhm=hz.pxbm.sfzhm, category="B").exists())


class CertificateChangeTests(TestCase):
    """M7：变更记录 18 种枚举、手工新增/Excel 导入、扫码页四分区与冻结文案。"""

    @classmethod
    def setUpTestData(cls):
        cls.assoc = User.objects.create_user("assoc-m7", password="pw-assoc", is_staff=True)
        cls.province = User.objects.create_user("prov-m7", password="pw-prov", is_staff=True)
        group, _ = Group.objects.get_or_create(name="省协会")
        cls.province.groups.add(group)
        cls.org_user = User.objects.create_user("org-m7", password="pw-org")
        UnitAccount.objects.create(user=cls.org_user, dwid="dw-m7", dwm="变更检测有限公司")

    def setUp(self):
        self.client.force_login(self.province)

    # -- helpers ---------------------------------------------------------
    def _cert(self, *, sfzhm=ID_MALE_1980, xm="王一", hgz_no="浙质检099101", dwm="变更检测有限公司"):
        cert = Certificate.objects.create(sfzhm=sfzhm, xm=xm, hgz_no=hgz_no, dwm=dwm)
        CertificateSubject.objects.create(
            certificate=cert,
            km_code="01",
            kmm="材料检测",
            category="A",
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )
        return cert

    def _add(self, **kwargs):
        payload = {
            "sfzhm": ID_MALE_1980,
            "change_type": CertificateChange.TYPE_TRANSFER,
            "change_date": "2026-05-01",
            "old_unit": "变更检测有限公司",
            "new_unit": "新东家检测有限公司",
        }
        payload.update(kwargs)
        return self.client.post(reverse("enrollment:cert-change-create"), payload, follow=True)

    # -- 枚举与预览 ------------------------------------------------------
    def test_type_enum_matches_yida_form(self):
        values = [value for value, _ in CertificateChange.TYPE_CHOICES]
        labels = [label for _, label in CertificateChange.TYPE_CHOICES]
        self.assertEqual(len(values), 18)
        self.assertEqual(
            labels,
            [
                "增加专业类别",
                "隐证",
                "待核查",
                "收回",
                "单位注销",
                "单位合并",
                "单位分立",
                "继续教育",
                "人员流动",
                "机构名称变更",
                "从业场所变更",
                "实操抽查考核结果",
                "证书管理内容变更",
                "从业授权项目",
                "离职",
                "变更记录隐藏",
                "营业场所变更",
                "单位整体变更",
            ],
        )
        # 扫码页 5 种类型映射到 3 个分区；单位整体变更与机构名称变更同块、同文案
        self.assertEqual(len(CertificateChange.SECTION_MAP), 5)
        self.assertEqual(
            CertificateChange.SECTION_MAP[CertificateChange.TYPE_UNIT_OVERALL],
            (CertificateChange.SECTION_INSTITUTION, "整体变更"),
        )

    def test_manual_add_writes_preview_json_and_audit(self):
        cert = self._cert()
        resp = self._add()
        self.assertContains(resp, "已新增变更记录")

        change = CertificateChange.objects.get()
        self.assertEqual(change.certificate, cert)
        self.assertEqual(change.source, CertificateChange.SOURCE_MANUAL)
        self.assertEqual(change.content, "由 变更检测有限公司 变更为 新东家检测有限公司")
        self.assertEqual(change.change_date, date(2026, 5, 1))
        self.assertEqual(
            json.loads(change.preview),
            {
                "date": "2026年05月01日",
                "type": "人员流动",
                "content": "由 变更检测有限公司 变更为 新东家检测有限公司",
            },
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_CERT_CHANGE, object_id=change.id
            ).exists()
        )

    def test_manual_add_validates_type_fields_and_certificate(self):
        self._cert()
        # 场所变更缺「变更场所」
        resp = self._add(change_type=CertificateChange.TYPE_PLACE, new_unit="")
        self.assertContains(resp, "场所变更类记录必须填「变更场所」")
        # 继续教育缺专业
        resp = self._add(change_type=CertificateChange.TYPE_EDUCATION)
        self.assertContains(resp, "继续教育记录必须填「继续教育专业」")
        # 身份证格式
        resp = self._add(sfzhm="330101")
        self.assertContains(resp, "身份证号必须是 18 位")
        # 没有证书的人
        resp = self._add(sfzhm=ID_FEMALE_1980)
        self.assertContains(resp, "变更记录只能登记在已有证书上")
        self.assertEqual(CertificateChange.objects.count(), 0)

    def test_rows_are_sorted_by_change_date_ascending(self):
        self._cert()
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_PENDING_CHECK,
            change_date="2026-03-02",
            content="待核查：材料补正",
        )
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_RESIGN,
            change_date="2026-01-05",
        )
        rows = list(services.cert_change_rows(ID_MALE_1980))
        self.assertEqual([str(row.change_date) for row in rows], ["2026-01-05", "2026-03-02"])
        self.assertEqual(rows[0].content, "离职")
        # 台账页按身份证查询，顺序与 service 一致
        resp = self.client.get(reverse("enrollment:cert-changes"), {"sfzhm": ID_MALE_1980})
        self.assertContains(resp, "变更记录明细")
        self.assertEqual(resp.context["total"], 2)

    def test_excel_import_creates_rows_and_reports_bad_lines(self):
        from io import BytesIO

        from openpyxl import Workbook

        self._cert()
        book = Workbook()
        sheet = book.active
        sheet.append(["身份证号", "姓名", "变更类型", "变更日期", "原机构", "变更机构", "学分"])
        sheet.append([ID_MALE_1980, "王一", "机构名称变更", "2026-02-03", "老机构", "新机构", ""])
        sheet.append([ID_MALE_1980, "王一", "不存在的类型", "2026-02-04", "", "", ""])
        buffer = BytesIO()
        book.save(buffer)

        upload = SimpleUploadedFile(
            "changes.xlsx",
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp = self.client.post(
            reverse("enrollment:cert-change-import"), {"file": upload}, follow=True
        )
        html = resp.content.decode()
        self.assertIn("成功 1 条、失败 1 条", html)
        self.assertIn("第 3 行", html)

        change = CertificateChange.objects.get()
        self.assertEqual(change.source, CertificateChange.SOURCE_YIDA)
        self.assertEqual(change.change_type, CertificateChange.TYPE_INSTITUTION_NAME)
        self.assertEqual(change.content, "由 老机构 变更为 新机构")

    # -- 扫码页 ----------------------------------------------------------
    def _seed_all_sections(self):
        cert = self._cert()
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_INSTITUTION_NAME,
            change_date="2026-01-10",
            old_unit="老机构",
            new_unit="新机构",
        )
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_TRANSFER,
            change_date="2026-02-10",
            old_unit="新机构",
            new_unit="又一机构",
        )
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_PLACE,
            change_date="2026-03-10",
            old_place="旧址",
            new_place="新址",
        )
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_EDUCATION,
            change_date="2026-04-10",
            edu_major="主体结构工程现场检测",
            credit="24",
        )
        services.record_cert_change(
            ID_MALE_1980,
            actor=self.province,
            change_type=CertificateChange.TYPE_RESIGN,
            change_date="2026-05-10",
        )
        return cert

    def test_verify_page_renders_four_sections_only(self):
        cert = self._seed_all_sections()
        self.client.logout()
        resp = self.client.get(reverse("enrollment:cert-verify", args=[cert.hgz_no]))
        self.assertEqual(resp.status_code, 200)

        context = resp.context
        self.assertEqual(
            [row["type"] for row in context["institution_records"]], ["整体变更", "人员流动"]
        )
        self.assertEqual(context["institution_records"][0]["original"], "老机构")
        self.assertEqual(context["institution_records"][0]["current"], "新机构")
        self.assertEqual(len(context["place_records"]), 1)
        self.assertEqual(context["place_records"][0]["original"], "旧址")
        self.assertEqual(context["next_education_records"][0]["content"], "主体结构工程现场检测")
        self.assertEqual(context["next_education_records"][0]["credit"], "24")
        # type_records 恒空；预览是全量（含只进预览的「离职」）
        self.assertEqual(context["type_records"], [])
        self.assertEqual(len(context["modify_records"]), 5)
        self.assertEqual(context["modify_records"][-1]["type"], "离职")
        # 离职只出现在预览，不进机构/场所/继续教育任一区块
        for section in ("institution_records", "place_records", "next_education_records"):
            self.assertNotIn("离职", [row.get("type") for row in context[section]])
        self.assertContains(resp, "变更记录预览")
        self.assertContains(resp, "主体结构工程现场检测")

    def test_verify_masks_id_and_shows_pending_onboarding(self):
        cert = self._cert(dwm="")
        self.client.logout()
        resp = self.client.get(reverse("enrollment:cert-verify", args=[cert.hgz_no]))
        html = resp.content.decode()
        self.assertIn("330101********1230", html)
        self.assertNotIn(ID_MALE_1980, html)
        self.assertIn("待入职", html)

    def test_verify_unknown_code_renders_frozen_message(self):
        self.client.logout()
        resp = self.client.get(reverse("enrollment:cert-verify", args=["浙质检999999"]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "继续教育未完成，合格证已被冻结")

    def test_org_change_desk_is_scoped(self):
        own = self._cert()
        own.dwid = "dw-m7"
        own.save(update_fields=["dwid"])
        other = self._cert(sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099102")
        other.dwid = "dw-other"
        other.save(update_fields=["dwid"])
        for cert, new_unit in ((own, "本单位新东家"), (other, "外单位新东家")):
            services.record_cert_change(
                cert.sfzhm,
                actor=self.province,
                change_type=CertificateChange.TYPE_TRANSFER,
                change_date="2026-05-01",
                old_unit="变更检测有限公司",
                new_unit=new_unit,
            )

        self.client.force_login(self.org_user)
        self.assertEqual(self.client.get(reverse("enrollment:cert-changes")).status_code, 200)
        resp = self.client.get(reverse("enrollment:cert-changes"))
        self.assertContains(resp, "本单位新东家")
        self.assertNotContains(resp, "外单位新东家")

        # 省协会（后台账号）看全量，并可手工新增变更记录
        self.client.force_login(self.assoc)
        resp = self.client.get(reverse("enrollment:cert-changes"))
        self.assertContains(resp, "本单位新东家")
        self.assertContains(resp, "外单位新东家")
        self.assertContains(self._add(), "已新增变更记录")

    def test_city_change_desk_is_scoped_by_area(self):
        """地市协会按从业地区收敛，与证书台账同一套范围（杭州看不到宁波）。"""
        own = self._cert()
        own.area_code, own.area_name = "01", "杭州"
        own.save(update_fields=["area_code", "area_name"])
        other = self._cert(sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099103")
        other.area_code, other.area_name = "02", "宁波"
        other.save(update_fields=["area_code", "area_name"])
        for cert, new_unit in ((own, "本市新东家"), (other, "外市新东家")):
            services.record_cert_change(
                cert.sfzhm,
                actor=self.province,
                change_type=CertificateChange.TYPE_TRANSFER,
                change_date="2026-05-01",
                old_unit="变更检测有限公司",
                new_unit=new_unit,
            )

        city = User.objects.create_user("city-m7", password="pw-city")
        city.groups.add(Group.objects.get_or_create(name="地市协会")[0])
        CityAccount.objects.create(user=city, area_code="01", area_name="杭州")
        self.client.force_login(city)
        resp = self.client.get(reverse("enrollment:cert-changes"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "本市新东家")
        self.assertNotContains(resp, "外市新东家")
        # 地市只读：页面不出新增/导入入口
        self.assertNotContains(resp, "手工新增变更记录")


class EduRenewalTests(TestCase):
    """M8：继续教育批次报名 → 五值培训结果 → 一键批量换证任务（明细 + 重试）。"""

    @classmethod
    def setUpTestData(cls):
        cls.assoc = User.objects.create_user("assoc-m8", password="pw-assoc", is_staff=True)
        cls.org_user = User.objects.create_user("org-m8", password="pw-org")
        UnitAccount.objects.create(user=cls.org_user, dwid="dw-m8", dwm="继续教育检测有限公司")

    def setUp(self):
        self.client.force_login(self.assoc)
        self.media = tempfile.mkdtemp()
        self.media_override = override_settings(
            MEDIA_ROOT=self.media,
            CERT_PDF_STORAGE="local",
            CERT_PDF_CONVERTER="apps.enrollment.cert_pdf.placeholder_convert",
        )
        self.media_override.enable()

    def tearDown(self):
        self.media_override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _cert(
        self,
        sfzhm=ID_MALE_1980,
        xm="王一",
        hgz_no="浙质检099201",
        dwm="继续教育检测有限公司",
        *,
        legacy_major="见证取样检测（房建）",
        kmm="建筑材料及构配件",
    ):
        """上一版培训证持有人：证号同时作为科目行的 `prev_cert_no`。"""
        cert = Certificate.objects.create(sfzhm=sfzhm, xm=xm, hgz_no=hgz_no, dwm=dwm)
        CertificateSubject.objects.create(
            certificate=cert,
            km_code="",
            kmm=kmm,
            legacy_major=legacy_major,
            prev_cert_no=hgz_no,
            category="",
            kind=CertificateSubject.KIND_PREV,
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )
        return cert

    def _subject(self, cert, legacy_major=None):
        queryset = cert.subjects.all()
        if legacy_major:
            queryset = queryset.filter(legacy_major=legacy_major)
        return queryset.order_by("created_at").first()

    def _photo(self, sfzhm=ID_MALE_1980, xm="王一"):
        return PxbmPhoto.objects.create(
            id=new_id(),
            xm=xm,
            sfzhm=sfzhm,
            photo=PNG_1PX,
            zt=PxbmPhoto.ZT_PASSED,
            addt=timezone.now(),
        )

    def _batch(self, state=EduBatch.STATE_ENROLLING, major="主体结构工程现场检测"):
        batch = services.create_edu_batch(
            actor=self.assoc, title="2026 补报轮", yyyy="2026", major=major
        )
        if state != EduBatch.STATE_DRAFT:
            services.set_edu_batch_state(batch, EduBatch.STATE_ENROLLING, actor=self.assoc)
        return batch

    def _enroll(self, batch, cert, result=EduEnrollment.RESULT_UNTRAINED, credit="", subject=None):
        subject = subject or self._subject(cert)
        services.enroll_edu(batch, [subject.id], actor=self.assoc)
        enrollment = EduEnrollment.objects.get(batch=batch, subject=subject)
        if result != EduEnrollment.RESULT_UNTRAINED:
            services.record_edu_result(
                enrollment,
                actor=self.assoc,
                result=result,
                credit=credit,
                trained_at="2026-10-01",
            )
        return enrollment

    def _pdf_path(self, sfzhm=ID_MALE_1980) -> Path:
        return (
            Path(settings.MEDIA_ROOT)
            / "cert_pdfs"
            / "zjgcjs_org"
            / "practitioner"
            / sfzhm
            / "certificate.pdf"
        )

    # -- 枚举与批次 ------------------------------------------------------
    def test_result_enum_matches_yida(self):
        self.assertEqual(
            [label for _, label in EduEnrollment.RESULT_CHOICES],
            ["未培训", "完成", "未完成", "缺堂", "违纪"],
        )

    def test_batch_state_and_candidates(self):
        cert = self._cert()
        subject = self._subject(cert)
        batch = self._batch(state=EduBatch.STATE_DRAFT)
        self.assertEqual(batch.batch_no, "JXJY2026-01")
        self.assertEqual(batch.state, EduBatch.STATE_DRAFT)

        # 草稿态不能报名
        with self.assertRaises(ValidationError):
            services.enroll_edu(batch, [subject.id], actor=self.assoc)

        services.set_edu_batch_state(batch, EduBatch.STATE_ENROLLING, actor=self.assoc)
        self.assertEqual(
            [row["subject"].id for row in services.edu_candidates(batch)], [subject.id]
        )

        result = services.enroll_edu(batch, [subject.id], actor=self.assoc)
        self.assertEqual(len(result["created"]), 1)
        # 已报名的不再出现在候选里；重复勾选按跳过
        self.assertEqual(list(services.edu_candidates(batch)), [])
        again = services.enroll_edu(batch, [subject.id], actor=self.assoc)
        self.assertEqual(len(again["created"]), 0)
        self.assertEqual(again["skipped"], 1)

        # 换一个批次可以重新报名 / 重新培训（2024 年没做完的人补报）
        batch2 = self._batch(major="材料检测")
        self.assertEqual(batch2.batch_no, "JXJY2026-02")
        self.assertEqual(
            [row["subject"].id for row in services.edu_candidates(batch2)], [subject.id]
        )
        self.assertEqual(
            len(services.enroll_edu(batch2, [subject.id], actor=self.assoc)["created"]), 1
        )

    def test_candidates_exclude_revoked_certificates(self):
        valid = self._cert()
        revoked = self._cert(sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099202")
        revoked.state = Certificate.STATE_REVOKED
        revoked.save(update_fields=["state"])
        batch = self._batch()
        self.assertEqual(
            [row["subject"].id for row in services.edu_candidates(batch)],
            [self._subject(valid).id],
        )

    def test_record_result_validates_enum(self):
        cert = self._cert()
        batch = self._batch()
        enrollment = self._enroll(batch, cert)
        with self.assertRaises(ValidationError):
            services.record_edu_result(enrollment, actor=self.assoc, result="合格")
        record = services.record_edu_result(
            enrollment,
            actor=self.assoc,
            result=EduEnrollment.RESULT_ABSENT,
            trained_at="2026-10-02",
        )
        self.assertEqual(record.state, EduEnrollment.STATE_TRAINED)
        self.assertEqual(str(record.trained_at), "2026-10-02")
        # 改回未培训会清掉培训日期与「已登记结果」
        record = services.record_edu_result(
            enrollment, actor=self.assoc, result=EduEnrollment.RESULT_UNTRAINED
        )
        self.assertEqual(record.state, EduEnrollment.STATE_ENROLLED)
        self.assertIsNone(record.trained_at)

    # -- 一键批量换证 ----------------------------------------------------
    def test_run_renewal_only_completed_people(self):
        done_cert = self._cert()
        idle_cert = self._cert(sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099202")
        self._photo()
        batch = self._batch()
        self._enroll(batch, done_cert, result=EduEnrollment.RESULT_DONE, credit="24")
        self._enroll(batch, idle_cert, result=EduEnrollment.RESULT_UNDONE)

        task = services.run_edu_renewal(batch, actor=self.assoc)
        self.assertEqual(task.total, 1)
        self.assertEqual(task.success, 1)
        self.assertEqual(task.failed, 0)
        self.assertEqual(task.state, EduTask.STATE_SUCCESS)

        done_cert.refresh_from_db()
        self.assertEqual(done_cert.renew_count, 1)
        self.assertEqual(done_cert.hgz_no, "浙质检099201")
        change = CertificateChange.objects.get(change_type=CertificateChange.TYPE_EDUCATION)
        self.assertEqual(change.edu_major, "主体结构工程现场检测")
        self.assertEqual(change.credit, "24")
        self.assertIn("继续教育换证", change.content)
        self.assertTrue(self._pdf_path().exists())

        # 只转本批「完成」的科目：旧行留档、当代科目按映射生成
        legacy = done_cert.subjects.get(prev_cert_no="浙质检099201")
        self.assertIsNotNone(legacy.converted_at)
        self.assertEqual(legacy.converted_batch_id, batch.id)
        self.assertEqual(legacy.legacy_major, "见证取样检测（房建）")
        current = done_cert.subjects.get(prev_cert_no="")
        self.assertEqual(current.kmm, "建筑材料及构配件")
        self.assertEqual(current.source, CertificateSubject.SOURCE_RENEW)

        enrollment = EduEnrollment.objects.get(subject=legacy)
        self.assertIsNotNone(enrollment.renewed_at)
        self.assertEqual(enrollment.renewed_task_id, task.id)

        # 已换证的科目不会再次进入换证范围
        with self.assertRaises(ValidationError):
            services.run_edu_renewal(batch, actor=self.assoc)

    def test_failed_item_can_be_retried(self):
        cert = self._cert()  # 故意不建照片：PDF 渲染会报「未找到人员照片」
        batch = self._batch()
        self._enroll(batch, cert, result=EduEnrollment.RESULT_DONE, credit="12")

        task = services.run_edu_renewal(batch, actor=self.assoc)
        self.assertEqual(task.state, EduTask.STATE_FAILED)
        item = task.items.get()
        self.assertEqual(item.state, EduTaskItem.STATE_FAILED)
        self.assertIn("未找到人员照片", item.error)
        self.assertEqual(item.attempts, 1)
        cert.refresh_from_db()
        # 换证先落库、PDF 后出：PDF 失败不回滚换证，明细记失败后可重试
        self.assertEqual(cert.renew_count, 1)
        self.assertIn("换证已落库", item.error)

        # 补上照片后重试：只补 PDF，不重复换证
        self._photo()
        services.retry_edu_task(task, actor=self.assoc)
        item.refresh_from_db()
        self.assertEqual(item.state, EduTaskItem.STATE_SUCCESS)
        self.assertEqual(item.attempts, 2)
        self.assertEqual(task.state, EduTask.STATE_SUCCESS)
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 1)
        self.assertTrue(self._pdf_path().exists())

    def test_retry_requires_failed_task(self):
        cert = self._cert()
        self._photo()
        batch = self._batch()
        self._enroll(batch, cert, result=EduEnrollment.RESULT_DONE, credit="8")
        task = services.run_edu_renewal(batch, actor=self.assoc)
        with self.assertRaises(ValidationError):
            services.retry_edu_task(task, actor=self.assoc)

    # -- 页面与对外接口 --------------------------------------------------
    def test_pages_flow_and_permissions(self):
        cert = self._cert()
        self._photo()
        resp = self.client.post(
            reverse("enrollment:edu-batch-create"),
            {"title": "页面建批次", "yyyy": "2026", "major": "材料检测"},
            follow=True,
        )
        self.assertContains(resp, "已创建继续教育批次")
        batch = EduBatch.objects.get()
        resp = self.client.post(
            reverse("enrollment:edu-batch-state", args=[batch.id]),
            {"state": "enrolling"},
            follow=True,
        )
        self.assertContains(resp, "批次状态已改为「报名中」")
        subject = self._subject(cert)
        resp = self.client.post(
            reverse("enrollment:edu-enroll", args=[batch.id]),
            {"pick": [f"{subject.id}|建筑材料及构配件"], "major": "材料检测"},
            follow=True,
        )
        self.assertContains(resp, "报名完成：新增 1 个科目")
        enrollment = EduEnrollment.objects.get()
        resp = self.client.post(
            reverse("enrollment:edu-result", args=[batch.id]),
            {"enrollment_id": enrollment.id, "result": "done", "credit": "16", "trained_at": "2026-10-03"},
            follow=True,
        )
        self.assertContains(resp, "培训结果已登记为「完成」")
        resp = self.client.post(reverse("enrollment:edu-run", args=[batch.id]), {}, follow=True)
        self.assertContains(resp, "批量换证完成：成功 1 个科目")
        task = EduTask.objects.get()
        self.assertContains(resp, "批量换证任务")

        # 对外单条接口行为不变：仍按身份证重出 PDF 并返回地址
        self.client.logout()
        payload = self.client.get(
            "/api/v1/association/gen_single_certificate", {"id_no": ID_MALE_1980}
        ).json()
        self.assertEqual(payload["code"], 200, payload)
        self.assertIn(f"/enroll/cert-pdf/{ID_MALE_1980}/", payload["data"])

        # 机构账号看不到继续教育台账
        self.client.force_login(self.org_user)
        for name in ("edu-batches", "edu-task"):
            args = [task.id] if name == "edu-task" else []
            self.assertEqual(
                self.client.get(reverse(f"enrollment:{name}", args=args)).status_code, 403, name
            )


class YidaDumpParsingTests(SimpleTestCase):
    """第二步迁入的字段解析：宜搭选项/日期/类别写法都要按口径归一。"""

    def test_text_handles_option_objects_and_lists(self):
        from apps.enrollment.management.commands.import_yida_subjects import _text

        self.assertEqual(_text({"text": "A类"}), "A类")
        self.assertEqual(_text([{"text": "杭州"}, {"text": "宁波"}]), "杭州、宁波")
        self.assertEqual(_text(None), "")
        self.assertEqual(_text(" 钢结构 "), "钢结构")

    def test_category_normalises_a_class_and_b_class(self):
        from apps.enrollment.management.commands.import_yida_subjects import _category

        self.assertEqual(_category("A"), "A")
        self.assertEqual(_category("A类"), "A")
        self.assertEqual(_category("b类"), "B")
        self.assertEqual(_category(""), "")

    def test_date_parses_yida_strings_and_millis(self):
        from apps.enrollment.management.commands.import_yida_subjects import _date

        self.assertEqual(str(_date("2023-02-13")), "2023-02-13")
        self.assertIsNone(_date(""))


class EduSubjectGranularityTests(TestCase):
    """M9 返工：继续教育候选与换证改成**科目粒度**（宜搭 D943「证书编号」口径）。"""

    @classmethod
    def setUpTestData(cls):
        cls.assoc = User.objects.create_user("assoc-m9", password="pw-assoc", is_staff=True)
        cls.province = User.objects.create_user("prov-m9", password="pw-prov", is_staff=True)
        cls.province.groups.add(Group.objects.get_or_create(name="省协会")[0])

    def setUp(self):
        self.client.force_login(self.assoc)
        self.media = tempfile.mkdtemp()
        self.media_override = override_settings(
            MEDIA_ROOT=self.media,
            CERT_PDF_STORAGE="local",
            CERT_PDF_CONVERTER="apps.enrollment.cert_pdf.placeholder_convert",
        )
        self.media_override.enable()

    def tearDown(self):
        self.media_override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _person(self, sfzhm=ID_MALE_1980, xm="王一", prev_cert_no="浙质检099301", dwm="科目粒度检测有限公司"):
        cert = Certificate.objects.create(
            sfzhm=sfzhm, xm=xm, hgz_no=prev_cert_no, dwm=dwm, source=Certificate.SOURCE_LEGACY
        )
        return cert

    def _legacy(self, cert, legacy_major, kmm, *, prev_cert_no=None, deprecated=False):
        return CertificateSubject.objects.create(
            certificate=cert,
            km_code="",
            kmm=kmm,
            legacy_major=legacy_major,
            prev_cert_no=prev_cert_no or cert.hgz_no,
            category="",
            kind=CertificateSubject.KIND_PREV,
            deprecated=deprecated,
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )

    def _current(self, cert, kmm, category="A"):
        return CertificateSubject.objects.create(
            certificate=cert,
            km_code="",
            kmm=kmm,
            category=category,
            kind=CertificateSubject.KIND_CERT,
            state=CertificateSubject.STATE_ISSUED,
            issued_at=timezone.now(),
        )

    def _batch(self, major="主体结构工程现场检测"):
        batch = services.create_edu_batch(actor=self.assoc, title="2026 换证批", yyyy="2026", major=major)
        return services.set_edu_batch_state(batch, EduBatch.STATE_ENROLLING, actor=self.assoc)

    def _photo(self, sfzhm=ID_MALE_1980, xm="王一"):
        PxbmPhoto.objects.create(
            id=new_id(), xm=xm, sfzhm=sfzhm, photo=PNG_1PX, zt=PxbmPhoto.ZT_PASSED, addt=timezone.now()
        )

    def _finish(self, batch, subject, target=None, result=EduEnrollment.RESULT_DONE, credit="24"):
        services.enroll_edu(batch, [(subject.id, target or "")], actor=self.assoc)
        enrollment = (
            EduEnrollment.objects.get(batch=batch, subject=subject, target_major=target)
            if target
            else EduEnrollment.objects.get(batch=batch, subject=subject)
        )
        services.record_edu_result(
            enrollment, actor=self.assoc, result=result, credit=credit, trained_at="2026-11-01"
        )
        return enrollment

    def _candidate_ids(self, batch, keyword=""):
        return [row["subject"].id for row in services.edu_candidates(batch, keyword)]

    def _candidate_targets(self, batch, keyword=""):
        return [(row["subject"].id, row["target"]) for row in services.edu_candidates(batch, keyword)]

    def _mapped_subjects(self, name):
        return legacy_major.normalize_major(name)

    # -- 重点 1：已有新证、仍有未转换目标的人必须还在名单 -------------------
    def test_person_with_new_cert_and_pending_subject_stays_candidate(self):
        cert = self._person()
        self._current(cert, "钢结构")  # 已经有新证科目
        converted = self._legacy(cert, "室内环境质量检测", "主体结构及装饰装修（室内环境）")
        # 这条老科目的目标专业已经换出了当代科目（来源指回老行）
        current = self._current(cert, "主体结构及装饰装修（室内环境）")
        current.source_subject = converted
        current.converted_at = timezone.now()
        current.save(update_fields=["source_subject", "converted_at"])
        pending = self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")

        batch = self._batch()
        self.assertEqual(self._candidate_ids(batch), [pending.id])

        # 已有新证不影响：这个人还在名单里，可以继续报未转换的科目
        services.enroll_edu(batch, [pending.id], actor=self.assoc)
        self.assertTrue(EduEnrollment.objects.filter(batch=batch, subject=pending).exists())
        self.assertFalse(EduEnrollment.objects.filter(batch=batch, subject=converted).exists())

    # -- 重点 2：部分科目换证后，其余科目仍在名单 ---------------------------
    def test_partial_conversion_keeps_remaining_subjects(self):
        cert = self._person()
        first = self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")
        second = self._legacy(cert, "钢结构工程检测", "钢结构", prev_cert_no=cert.hgz_no)
        self._photo()

        batch = self._batch()
        self._finish(batch, first, result=EduEnrollment.RESULT_DONE)
        self._finish(batch, second, result=EduEnrollment.RESULT_UNDONE)

        task = services.run_edu_renewal(batch, actor=self.assoc)
        self.assertEqual(task.total, 1)  # 只转「完成」的科目
        self.assertEqual(task.success, 1)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.converted_at)
        self.assertIsNone(second.converted_at)  # 未完成科目留在培训证侧
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 1)

        # 其余科目在下一批（或补报轮）仍在名单里
        batch2 = self._batch()
        self.assertEqual(self._candidate_ids(batch2), [second.id])
        self._finish(batch2, second)
        services.run_edu_renewal(batch2, actor=self.assoc)
        second.refresh_from_db()
        self.assertIsNotNone(second.converted_at)
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 2)
        # 当代科目两行都在，旧行只做历史留档
        current = set(cert.subjects.filter(prev_cert_no="").values_list("kmm", flat=True))
        self.assertEqual(current, {"建筑材料及构配件", "钢结构"})
        self.assertEqual(cert.subjects.filter(prev_cert_no="").count(), 2)

    # -- 重点 3：整证换证被禁止 --------------------------------------------
    def test_whole_certificate_renewal_is_rejected(self):
        cert = self._person()
        pending = self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")
        self._current(cert, "钢结构")

        with self.assertRaises(ValidationError) as ctx:
            services.renew_by_education(cert.sfzhm, actor=self.assoc, edu_major="见证取样检测（房建）")
        self.assertIn("禁止整证换证", "；".join(ctx.exception.messages))

        # 单证入口的提示同样走页面
        resp = self.client.post(
            reverse("enrollment:cert-renew"), {"id_no": cert.sfzhm}, follow=True
        )
        self.assertContains(resp, "禁止整证换证")

        # 科目级换证也不接受「当代科目」（必须带上一版培训证编号）
        batch = self._batch()
        current = self._current(cert, "建筑节能")
        result = services.enroll_edu(batch, [current.id], actor=self.assoc)
        self.assertEqual(result["created"], [])
        self.assertEqual(result["skipped"], 1)
        enrollment = EduEnrollment.objects.create(
            batch=batch,
            certificate=cert,
            subject=current,
            target_major="钢结构",
            sfzhm=cert.sfzhm,
            xm=cert.xm,
        )
        with self.assertRaises(ValidationError) as ctx:
            services.convert_edu_subject(enrollment, actor=self.assoc)
        self.assertIn("禁止整证换证", "；".join(ctx.exception.messages))

        pending.refresh_from_db()
        self.assertIsNone(pending.converted_at)
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 0)

    # -- 换证不复活已撤证科目 / A-B 两行不猜 --------------------------------
    def test_conversion_does_not_revive_revoked_subject(self):
        cert = self._person()
        legacy = self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")
        revoked = self._current(cert, "建筑材料及构配件", "A")
        revoked.state = CertificateSubject.STATE_REVOKED
        revoked.save(update_fields=["state"])
        self._photo()

        batch = self._batch()
        self._finish(batch, legacy)
        task = services.run_edu_renewal(batch, actor=self.assoc)

        self.assertEqual(task.failed, 1)
        item = task.items.get()
        self.assertIn("已撤证", item.error)
        revoked.refresh_from_db()
        self.assertEqual(revoked.state, CertificateSubject.STATE_REVOKED)
        self.assertFalse(cert.subjects.filter(prev_cert_no="").exclude(pk=revoked.pk).exists())

    def test_conversion_refuses_ambiguous_ab_rows(self):
        cert = self._person()
        self._current(cert, "建筑材料及构配件", "A")
        self._current(cert, "建筑材料及构配件", "B")

        with self.assertRaises(ValidationError) as ctx:
            services._current_subject(cert, "建筑材料及构配件", now=timezone.now())
        self.assertIn("判不出", "；".join(ctx.exception.messages))

        # 撤掉 B 类后唯一「已发证且未撤证」的 A 类行承接换证
        CertificateSubject.objects.filter(certificate=cert, category="B").update(
            state=CertificateSubject.STATE_REVOKED
        )
        row, created = services._current_subject(cert, "建筑材料及构配件", now=timezone.now())
        self.assertFalse(created)
        self.assertEqual(row.category, "A")

    # -- 映射：一对多自选 / 已取消 / 写法归并 -------------------------------
    def test_multi_or_targets_are_self_selected(self):
        self.assertEqual(
            self._mapped_subjects("见证取样检测（通用）"),
            ["建筑材料及构配件", "道路工程", "市政工程材料"],
        )
        # 早期换证遗留写法多一个「检测」：按后缀容错比对，不新建重复行
        self.assertEqual(self._mapped_subjects("建筑材料及构配件检测"), [])
        self.assertTrue(legacy_major.same_major("建筑材料及构配件检测", "建筑材料及构配件"))
        self.assertEqual(self._mapped_subjects("钢结构工程检测"), ["钢结构"])
        self.assertEqual(self._mapped_subjects("建筑智能化系统工程质量检测"), [])  # 已取消
        self.assertTrue(legacy_major.is_deprecated("建筑智能化系统工程质量检测"))

        cert = self._person()
        subject = self._legacy(cert, "见证取样检测（通用）", "建筑材料及构配件")
        self._photo()
        batch = self._batch()

        # 一对多：候选按「培训证科目 × 合格证科目」逐项列出，不自作主张展开
        self.assertEqual(
            self._candidate_targets(batch),
            [
                (subject.id, "建筑材料及构配件"),
                (subject.id, "道路工程"),
                (subject.id, "市政工程材料"),
            ],
        )

        # 只报 1 个目标也能提交，换证只生成这一个
        self._finish(batch, subject, target="市政工程材料")
        services.run_edu_renewal(batch, actor=self.assoc)
        self.assertEqual(
            list(cert.subjects.filter(prev_cert_no="").values_list("kmm", flat=True)),
            ["市政工程材料"],
        )
        # 没报的两个目标还在候选里（已报 / 已换的自动消失）
        self.assertEqual(
            self._candidate_targets(batch),
            [(subject.id, "建筑材料及构配件"), (subject.id, "道路工程")],
        )
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 1)

    def test_enroll_three_targets_and_convert_only_completed(self):
        cert = self._person()
        subject = self._legacy(cert, "见证取样检测（通用）", "建筑材料及构配件")
        self._photo()
        batch = self._batch()
        targets = ["建筑材料及构配件", "市政工程材料", "道路工程"]
        result = services.enroll_edu(
            batch, [(subject.id, target) for target in targets], actor=self.assoc
        )
        self.assertEqual(len(result["created"]), 3)

        # 只完成两个 → 只换两个，第三个目标不换
        for target in targets:
            enrollment = EduEnrollment.objects.get(batch=batch, subject=subject, target_major=target)
            services.record_edu_result(
                enrollment,
                actor=self.assoc,
                result=EduEnrollment.RESULT_DONE if target != "道路工程" else EduEnrollment.RESULT_UNDONE,
                credit="24",
                trained_at="2026-11-02",
            )
        task = services.run_edu_renewal(batch, actor=self.assoc)
        self.assertEqual((task.total, task.success), (2, 2))
        self.assertEqual(
            set(cert.subjects.filter(prev_cert_no="").values_list("kmm", flat=True)),
            {"建筑材料及构配件", "市政工程材料"},
        )
        subject.refresh_from_db()
        self.assertIsNotNone(subject.converted_at)
        # 没完成的目标没有被换掉，补训后还能再换
        batch2 = self._batch()
        self.assertEqual(self._candidate_targets(batch2), [(subject.id, "道路工程")])
        self._finish(batch2, subject, target="道路工程")
        services.run_edu_renewal(batch2, actor=self.assoc)
        self.assertEqual(
            set(cert.subjects.filter(prev_cert_no="").values_list("kmm", flat=True)),
            {"建筑材料及构配件", "市政工程材料", "道路工程"},
        )
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 2)

    # -- 来源链路：老证编号 → 老科目；合格证编号 → 当代科目；批次 → 换了哪些 --
    def test_source_chain_queries(self):
        cert = self._person(prev_cert_no="浙质检099401")
        subject = self._legacy(cert, "见证取样检测（通用）", "建筑材料及构配件")
        self._photo()
        batch = self._batch()
        self._finish(batch, subject, target="市政工程材料")
        services.run_edu_renewal(batch, actor=self.assoc)

        # 1) 按上一版培训证编号查老科目
        self.assertEqual([row.id for row in services.legacy_subjects("浙质检099401")], [subject.id])
        # 2) 按合格证编号查当代科目
        current = list(services.current_subjects(cert.hgz_no))
        self.assertEqual([row.kmm for row in current], ["市政工程材料"])
        # 3) 按批次查这批换了哪些
        converted = list(services.batch_converted_subjects(batch))
        self.assertEqual([row.kmm for row in converted], ["市政工程材料"])
        # 4) 从哪条老科目换来的：新行指回老行与批次，老行留转换标记
        self.assertEqual(current[0].source_subject_id, subject.id)
        self.assertEqual(current[0].converted_batch_id, batch.id)
        chain = services.conversion_chain(subject)
        self.assertEqual([row.id for row in chain["derived"]], [current[0].id])
        self.assertEqual(chain["converted"], {"市政工程材料"})
        self.assertEqual(chain["targets"], ["建筑材料及构配件", "道路工程", "市政工程材料"])
        subject.refresh_from_db()
        self.assertIsNotNone(subject.converted_at)
        self.assertEqual(subject.converted_batch_id, batch.id)
        # 老行本身不被改写
        self.assertEqual((subject.legacy_major, subject.kmm, subject.prev_cert_no),
                         ("见证取样检测（通用）", "建筑材料及构配件", "浙质检099401"))

    def test_pdf_only_renders_current_subjects(self):
        cert = self._person()
        self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")
        current = self._current(cert, "钢结构")
        self.assertEqual([row.id for row in cert_pdf.active_subjects(cert)], [current.id])
        items = cert_pdf.build_certificate_items(cert_pdf.active_subjects(cert))
        self.assertEqual(items, ["钢结构A"])

    # -- 上一版培训证科目迁入 ----------------------------------------------
    def test_import_prev_subjects_is_idempotent_and_skips_deprecated(self):
        persons = [
            {
                "sfzhm": ID_MALE_1980,
                "xm": "王一",
                "prev_cert_no": "浙质检077001",
                "dwm": "迁入检测有限公司",
                "issue_date": "2021-06-01",
                "subjects": "见证取样检测（通用）、建筑智能化系统工程质量检测",
            },
            {"sfzhm": "", "xm": "坏数据", "prev_cert_no": "浙质检077002", "subjects": "钢结构工程检测"},
        ]
        first = services.import_prev_subjects(persons, actor=self.assoc)
        self.assertEqual(first["people"], 1)
        # 05 已取消也落一行并打标记：通用 1 行 + 智能化 1 行
        self.assertEqual(first["created"], 2)
        self.assertEqual(first["deprecated"], 1)
        self.assertEqual(first["skipped"], 1)  # 缺身份证 1 条

        cert = Certificate.objects.get(sfzhm=ID_MALE_1980)
        self.assertEqual(cert.hgz_no, "浙质检077001")
        rows = cert.subjects.filter(prev_cert_no="浙质检077001")
        self.assertEqual(rows.count(), 2)
        self.assertTrue(all(row.kind == CertificateSubject.KIND_PREV for row in rows))
        self.assertTrue(all(row.category == "" for row in rows))  # 培训证科目没有 A/B 类
        self.assertEqual(
            set(rows.filter(deprecated=True).values_list("kmm", flat=True)),
            {"建筑智能化系统工程质量检测"},
        )

        again = services.import_prev_subjects(persons, actor=self.assoc)
        self.assertEqual(again["created"], 0)
        self.assertEqual(again["existing"], 2)

        # 已取消的科目不进候选名单；一对三的科目按合格证科目逐项列
        batch = self._batch()
        self.assertEqual(
            sorted(target for _, target in self._candidate_targets(batch)),
            ["市政工程材料", "建筑材料及构配件", "道路工程"],
        )

    def test_d943_converted_rows_are_skipped(self):
        """D943 识别口径：合格证编号 / 专业类别 / 证书编号 任一非空即为换证后行。"""
        self.assertFalse(
            services.is_d943_converted_row(
                {"xm": "王一", "sfzhm": ID_MALE_1980, "subjects": "钢结构工程检测",
                 "change_date": "2024-05-01", "hgz_no": "", "category": "", "cert_no": ""}
            )
        )
        self.assertTrue(services.is_d943_converted_row({"hgz_no": "浙质检000001"}))
        self.assertTrue(services.is_d943_converted_row({"category": "A"}))
        self.assertTrue(services.is_d943_converted_row({"cert_no": "浙质检000002"}))

        result = services.import_prev_subjects(
            [
                {"sfzhm": ID_MALE_1980, "xm": "王一", "prev_cert_no": "浙质检077003",
                 "subjects": "钢结构工程检测", "hgz_no": "浙质检000009"},
            ],
            actor=self.assoc,
        )
        self.assertEqual(result["people"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertFalse(Certificate.objects.filter(sfzhm=ID_MALE_1980).exists())

    def test_converted_rows_have_no_category_and_reuse_cert_rows(self):
        """换证出来的科目不分 A/B；同名新发证行已存在时复用，不建重复行。"""
        cert = self._person()
        subject = self._legacy(cert, "见证取样检测（房建）", "建筑材料及构配件")
        existing = self._current(cert, "建筑材料及构配件", category="A")
        self._photo()
        batch = self._batch()
        self._finish(batch, subject)
        services.run_edu_renewal(batch, actor=self.assoc)

        rows = cert.subjects.filter(kind=CertificateSubject.KIND_CERT).exclude(
            kind=CertificateSubject.KIND_PREV
        )
        self.assertEqual([row.id for row in rows], [existing.id])  # 复用，不新增
        self.assertEqual(existing.category, "A")  # 原有类别不被清空
        # 再举一个没有既有行的目标：换证行无类别
        cert2 = self._person(sfzhm=ID_FEMALE_1980, xm="李二", prev_cert_no="浙质检099402")
        subject2 = self._legacy(cert2, "钢结构工程检测", "钢结构")
        self._photo(sfzhm=ID_FEMALE_1980, xm="李二")
        batch2 = self._batch()
        self._finish(batch2, subject2)
        services.run_edu_renewal(batch2, actor=self.assoc)
        renew = cert2.subjects.get(kind=CertificateSubject.KIND_RENEW)
        self.assertEqual((renew.kmm, renew.category), ("钢结构", ""))
        self.assertFalse(renew.has_category)
        self.assertEqual(renew.display_name, "钢结构")
        # PDF 只放当代科目，换证行以「无类别」口径出现
        self.assertEqual(cert_pdf.build_certificate_items([renew]), ["钢结构"])


class SubjectMasterTests(TestCase):
    """科目主数据：合格证 10 科目顺序、培训证 10 老科目映射、05 已取消。"""

    def test_cert_subjects_are_business_order(self):
        names = list(Subject.cert_subjects().values_list("name", flat=True))
        self.assertEqual(
            names,
            [
                "建筑材料及构配件",
                "主体结构及装饰装修（主体结构）",
                "主体结构及装饰装修（室内环境）",
                "钢结构",
                "地基基础",
                "建筑节能",
                "建筑幕墙",
                "市政工程材料",
                "道路工程",
                "桥梁及地下工程",
            ],
        )

    def test_training_mapping_matches_legacy_major(self):
        for code, old, targets, kind in legacy_major.TRAINING_MAJORS:
            row = Subject.objects.get(generation=Subject.GEN_TRAINING, code=code)
            self.assertEqual(row.name, old)
            self.assertEqual(
                sorted(row.maps_to.values_list("name", flat=True)), sorted(targets)
            )
            self.assertEqual(legacy_major.normalize_major(old), targets)
            self.assertEqual(row.deprecated, kind == legacy_major.MATCH_DEPRECATED)

    def test_deprecated_subject_is_not_a_candidate(self):
        row = Subject.objects.get(name="建筑智能化系统工程质量检测")
        self.assertTrue(row.deprecated)
        self.assertEqual(row.maps_to.count(), 0)
        labels = dict(Subject.training_choices())
        self.assertEqual(labels["建筑智能化系统工程质量检测"], "建筑智能化系统工程质量检测（已取消）")


class SubjectFormTests(TestCase):
    def _payload(self, **kwargs):
        data = {
            "xm": "张三",
            "xb": "男",
            "sfzhm": ID_MALE_1980,
            "km_code": "01",
            "is_zs": "0",
        }
        data.update(kwargs)
        return data

    def test_unknown_subject_is_rejected(self):
        form = ApplicationForm(self._payload(km_code="99"))
        self.assertFalse(form.is_valid())
        self.assertIn("km_code", form.errors)

    def test_payload_uses_master_name(self):
        form = ApplicationForm(self._payload(km_code="05"))
        self.assertTrue(form.is_valid(), form.errors)
        payload = form.as_payload()
        self.assertEqual(payload["km_code"], "05")
        self.assertEqual(payload["kmm"], "地基基础")

    def test_historical_text_is_kept_as_option(self):
        form = ApplicationForm(current_code="", current_name="老口径材料检测")
        choices = dict(form.fields["km_code"].choices)
        self.assertEqual(choices[""], "老口径材料检测（历史科目）")


class UnitMasterTests(TestCase):
    """单位主数据：legacy_row(DW) 导入、同名同地区走别名、外键回填、机构账号绑定。"""

    @classmethod
    def setUpTestData(cls):
        LegacyRow.objects.create(
            source_table="DW",
            source_rowid="ROW1",
            row_hash="h1",
            payload={
                "ID": "DW-OLD",
                "NAME": "同名检测有限公司",
                "AREA_CODE": "01",
                "AREA_NAME": "杭州",
                "ADDT": "2011-01-01 00:00:00",
            },
        )
        LegacyRow.objects.create(
            source_table="DW",
            source_rowid="ROW2",
            row_hash="h2",
            payload={
                "ID": "DW-NEW",
                "NAME": "同名检测有限公司",
                "AREA_CODE": "01",
                "AREA_NAME": "杭州",
                "ADDT": "2016-10-11 10:27:21",
            },
        )
        LegacyRow.objects.create(
            source_table="DW",
            source_rowid="ROW3",
            row_hash="h3",
            payload={
                "ID": "DW-NB",
                "NAME": "宁波另一家检测有限公司",
                "AREA_CODE": "04",
                "AREA_NAME": "宁波",
                "ADDT": "2012-01-01 00:00:00",
            },
        )

    def test_import_is_idempotent_and_keeps_alias(self):
        call_command("import_legacy_units", "--skip-backfill", verbosity=0)
        self.assertEqual(Unit.objects.count(), 2)
        unit = Unit.objects.get(dwid="DW-OLD")
        self.assertEqual(unit.name, "同名检测有限公司")
        self.assertEqual(unit.area_name, "杭州")
        self.assertEqual(list(UnitAlias.objects.values_list("dwid", "unit__dwid")), [("DW-NEW", "DW-OLD")])

        call_command("import_legacy_units", "--skip-backfill", verbosity=0)
        self.assertEqual(Unit.objects.count(), 2)
        self.assertEqual(UnitAlias.objects.count(), 1)

    def test_backfill_links_accounts_registrations_and_certificates(self):
        unit = Unit.objects.create(dwid="DW-OLD", name="同名检测有限公司", area_code="01", area_name="杭州")
        UnitAlias.objects.create(dwid="DW-NEW", unit=unit)
        user = User.objects.create_user("org-unit", password="pw")
        UnitAccount.objects.create(
            user=user, dwid="DW-NEW", dwm="旧写法", area_code="01", area_name="杭州"
        )
        registration = PxbmRegistration.objects.create(
            id=new_id(), dwid="DW-NEW", dwm="旧写法", sfzhm=ID_MALE_1980
        )
        cert = Certificate.objects.create(
            sfzhm=ID_FEMALE_1980, xm="李二", hgz_no="浙质检099901", dwid="DW-OLD"
        )

        call_command("import_legacy_units", verbosity=0)

        account = UnitAccount.objects.get(user=user)
        self.assertEqual(account.unit_id, unit.id)
        self.assertEqual(account.dwm, "同名检测有限公司")
        registration.refresh_from_db()
        cert.refresh_from_db()
        self.assertEqual(registration.unit_id, unit.id)
        self.assertEqual(cert.unit_id, unit.id)

    def test_unit_account_save_syncs_snapshot(self):
        unit = Unit.objects.create(dwid="DW-SYNC", name="同步检测有限公司", area_code="04", area_name="宁波")
        user = User.objects.create_user("org-sync", password="pw")
        account = UnitAccount.objects.create(user=user, unit=unit, dwid="x", dwm="y")
        self.assertEqual((account.dwid, account.dwm), ("DW-SYNC", "同步检测有限公司"))
        self.assertEqual((account.area_code, account.area_name), ("04", "宁波"))


class DwSubmitImportTests(TestCase):
    """单位注册/完善申请：legacy_row(DW_SUBMIT2) → dw_submit2，1:1 保留老状态。"""

    @classmethod
    def setUpTestData(cls):
        cls.org_user = User.objects.create_user("old-org", password="pw")
        cls.dw_user = User.objects.create_user("dw-org", password="pw")
        UnitAccount.objects.create(user=cls.dw_user, dwid="DW-A", dwm="老单位A")
        LegacyRow.objects.create(
            source_table="DW_SUBMIT2",
            source_rowid="R1",
            row_hash="h1",
            payload={
                "ID": "SUB-BY-ACCOUNT",
                "TY": "1",
                "ZT": "2",
                "NAME": "老单位A",
                "DWID": "DW-A",
                "AREA_CODE": "01",
                "AREA_NAME": "杭州",
                "PXZH": "old-org",
                "PXMM": "pw123",
                "ADDT": "2018-01-29 22:29:56",
                "SH_T": "2018-02-01 09:00:00",
                "YJ": "资料不全",
                "IS_AUTO_SH": "0",
            },
        )
        LegacyRow.objects.create(
            source_table="DW_SUBMIT2",
            source_rowid="R2",
            row_hash="h2",
            payload={
                "ID": "SUB-BY-DWID",
                "TY": "3",
                "ZT": "1",
                "NAME": "老单位A",
                "DWID": "DW-A",
                "ADDT": "2019-05-06 10:00:00",
            },
        )
        LegacyRow.objects.create(
            source_table="DW_SUBMIT2",
            source_rowid="R3",
            row_hash="h3",
            payload={
                "ID": "SUB-NO-ACCOUNT",
                "TY": "0",
                "ZT": "0",
                "NAME": "新单位B",
                "DWID": "DW-ZZZ",
                "AREA_CODE": "04",
                "AREA_NAME": "宁波",
            },
        )

    def test_import_keeps_state_and_backfills_applicant(self):
        call_command("import_dw_submits", verbosity=0)

        self.assertEqual(DwSubmit2.objects.count(), 3)
        first = DwSubmit2.objects.get(pk="SUB-BY-ACCOUNT")
        self.assertEqual((first.ty, first.zt, first.yj), ("1", "2", "资料不全"))
        self.assertEqual(first.applicant_id, self.org_user.id)
        self.assertEqual(timezone.localtime(first.sh_t).strftime("%Y-%m-%d %H:%M"), "2018-02-01 09:00")

        # 没填账号时按单位 ID 找机构账号
        self.assertEqual(DwSubmit2.objects.get(pk="SUB-BY-DWID").applicant_id, self.dw_user.id)
        # 账号与单位都对不上：留空，不丢行
        unmatched = DwSubmit2.objects.get(pk="SUB-NO-ACCOUNT")
        self.assertIsNone(unmatched.applicant_id)
        self.assertEqual(unmatched.zt, "0")

    def test_import_is_idempotent_and_dry_run_writes_nothing(self):
        out = StringIO()
        call_command("import_dw_submits", "--dry-run", stdout=out, verbosity=0)
        self.assertEqual(DwSubmit2.objects.count(), 0)
        self.assertIn("新建 3", out.getvalue())

        call_command("import_dw_submits", verbosity=0)
        call_command("import_dw_submits", verbosity=0)
        self.assertEqual(DwSubmit2.objects.count(), 3)

    def test_refuses_production_database(self):
        from .management.commands._legacy_import import ensure_rehearsal_db

        with mock.patch.dict(connection.settings_dict, {"NAME": "sxh_pxbm"}):
            with self.assertRaises(CommandError):
                ensure_rehearsal_db()
        with mock.patch.dict(connection.settings_dict, {"NAME": "sxh_pxbm_rehearsal"}):
            self.assertEqual(ensure_rehearsal_db(), "sxh_pxbm_rehearsal")

    def test_refresh_applicant_when_account_appears(self):
        """账号后来建起来：重跑只补 applicant_id，不动审批状态。"""
        DwSubmit2.objects.create(id="SUB-BY-ACCOUNT", ty="1", zt="2", name="老单位A", pxzh="old-org")
        user = User.objects.get(username="old-org")
        out = StringIO()
        call_command("import_dw_submits", stdout=out, verbosity=0)

        sub = DwSubmit2.objects.get(pk="SUB-BY-ACCOUNT")
        self.assertEqual(sub.applicant_id, user.id)
        self.assertEqual(sub.zt, "2")
        self.assertEqual(DwSubmit2.objects.count(), 3)
        self.assertIn("重标账号 1", out.getvalue())


class ManEditSqImportTests(TestCase):
    """人员修改删除申请：MAN_EDIT_SQ + MAN_EDIT_SQ_FIELDS，对不上人员也保留。"""

    @classmethod
    def setUpTestData(cls):
        PxbmRegistration.objects.create(id=new_id(), xm="张三", sfzhm=ID_MALE_1980)
        LegacyRow.objects.create(
            source_table="MAN_EDIT_SQ",
            source_rowid="R1",
            row_hash="h1",
            payload={
                "ID": "SQ-MATCHED",
                "TY": "edit",
                "ZT": "1",
                "DWM": "老单位A",
                "DWID": "DW-A",
                "SQR": "郑海青",
                "LXDH": "15900000000",
                "U_ID": "U-1",
                "XM": "张三",
                "SFZHM": ID_MALE_1980,
                "YY": "职称填错了",
                "ADDT": "2020-08-27 10:50:46",
                "SH_T": "2020-08-28 09:00:00",
                "EDITED": "1",
            },
        )
        LegacyRow.objects.create(
            source_table="MAN_EDIT_SQ",
            source_rowid="R2",
            row_hash="h2",
            payload={
                "ID": "SQ-UNMATCHED",
                "TY": "del",
                "ZT": "2",
                "DWM": "老单位A",
                "DWID": "DW-A",
                "XM": "李四",
                "SFZHM": ID_FEMALE_1980,
                "YY": "已离职",
                "ADDT": "2020-09-01 10:00:00",
                "YY2": "不批准",
            },
        )
        LegacyRow.objects.create(
            source_table="MAN_EDIT_SQ_FIELDS",
            source_rowid="F1",
            row_hash="f1",
            payload={
                "ID": "FIELD-1",
                "FID": "SQ-MATCHED",
                "XH": 1,
                "FIELD_NAME": "zc",
                "FIELD_HZ": "职称",
                "FIELD_TYPE": "c",
                "IS_DROP_LIST": "1",
                "OLD_VALUE": "助理工程师",
                "NEW_VALUE": "工程师",
                "OLD_BLOB": {"mime": "text/plain", "size": 3, "__blob__": "s1"},
                "IS_HAVE_VALUE_OB": "1",
                "IS_HAVE_VALUE_NB": "1",
                "IS_OK": "1",
            },
        )
        # 父申请不在源表里：孤儿字段不落库
        LegacyRow.objects.create(
            source_table="MAN_EDIT_SQ_FIELDS",
            source_rowid="F2",
            row_hash="f2",
            payload={"ID": "FIELD-ORPHAN", "FID": "SQ-MISSING", "XH": 1, "FIELD_NAME": "xm"},
        )
        LegacyBlob.objects.create(
            source_table="MAN_EDIT_SQ_FIELDS",
            source_rowid="F1",
            column_name="OLD_BLOB",
            byte_size=3,
            sha256="s1",
            storage=LegacyBlob.STORAGE_DB,
            data=b"old",
        )

    def test_import_marks_match_and_keeps_unmatched_rows(self):
        out = StringIO()
        call_command("import_man_edit_sq", stdout=out, verbosity=0)

        self.assertEqual(ManEditSq.objects.count(), 2)
        matched = ManEditSq.objects.get(pk="SQ-MATCHED")
        self.assertEqual(matched.target_matched, "1")
        self.assertEqual((matched.ty, matched.zt, matched.edited), ("edit", "1", "1"))
        unmatched = ManEditSq.objects.get(pk="SQ-UNMATCHED")
        self.assertEqual(unmatched.target_matched, "0")
        self.assertEqual(unmatched.target_note, "pxbm 无此人")
        self.assertEqual(unmatched.zt, "2")
        self.assertIn("对不上（pxbm 无此人） 1", out.getvalue())

        field = ManEditSqField.objects.get(pk="FIELD-1")
        self.assertEqual((field.field_hz, field.old_value, field.new_value), ("职称", "助理工程师", "工程师"))
        self.assertEqual(bytes(field.old_blob), b"old")
        self.assertFalse(ManEditSqField.objects.filter(pk="FIELD-ORPHAN").exists())

    def test_import_is_idempotent(self):
        call_command("import_man_edit_sq", verbosity=0)
        call_command("import_man_edit_sq", verbosity=0)
        self.assertEqual(ManEditSq.objects.count(), 2)
        self.assertEqual(ManEditSqField.objects.count(), 1)

    def test_remark_after_pxbm_backfill(self):
        """pxbm 后来补了人：重跑只刷新匹配标注，不动已审批状态。"""
        call_command("import_man_edit_sq", verbosity=0)
        self.assertEqual(ManEditSq.objects.get(pk="SQ-UNMATCHED").target_matched, "0")

        PxbmRegistration.objects.create(id=new_id(), xm="李四", sfzhm=ID_FEMALE_1980)
        before = ManEditSq.objects.get(pk="SQ-UNMATCHED").sh_t
        out = StringIO()
        call_command("import_man_edit_sq", stdout=out, verbosity=0)

        marked = ManEditSq.objects.get(pk="SQ-UNMATCHED")
        self.assertEqual(marked.target_matched, "1")
        self.assertEqual(marked.target_note, "")
        self.assertEqual((marked.zt, marked.sh_t), ("2", before))
        self.assertIn("重标匹配 1", out.getvalue())


class PxbmPhotoImportTests(TestCase):
    """报名照片：内容外置，只把文件键与 MIME 写进 pxbm_photo。"""

    def setUp(self):
        self.blob_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.blob_dir, True)
        key = "33/photo1.jpg"
        target = Path(self.blob_dir) / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8jpeg-bytes")
        LegacyRow.objects.create(
            source_table="PXBM_PHOTO",
            source_rowid="R1",
            row_hash="h1",
            payload={
                "ID": "PHOTO-1",
                "XM": "张三",
                "SFZHM": ID_MALE_1980,
                "TY": "pxbm",
                "ZT": "1",
                "DWID": "DW-A",
                "DWM": "老单位A",
                "AREA_CODE": "01",
                "AREA_NAME": "杭州",
                "ADDT": "2020-03-23 10:31:10",
                "PHOTO": {"mime": "image/jpeg", "size": 14, "__blob__": "s1"},
            },
        )
        LegacyBlob.objects.create(
            source_table="PXBM_PHOTO",
            source_rowid="R1",
            column_name="PHOTO",
            byte_size=14,
            sha256="s1",
            mime="image/jpeg",
            storage=LegacyBlob.STORAGE_FS,
            object_key=key,
        )
        # 文件已不在盘上的行：元数据照落，计入「文件缺失」
        LegacyRow.objects.create(
            source_table="PXBM_PHOTO",
            source_rowid="R2",
            row_hash="h2",
            payload={
                "ID": "PHOTO-MISSING",
                "XM": "李四",
                "ZT": "0",
                "DWID": "DW-B",
                "DWM": "老单位B",
                "AREA_NAME": "宁波",
                "PHOTO": {"mime": "image/jpeg"},
            },
        )
        LegacyBlob.objects.create(
            source_table="PXBM_PHOTO",
            source_rowid="R2",
            column_name="PHOTO",
            byte_size=10,
            sha256="s2",
            mime="image/jpeg",
            storage=LegacyBlob.STORAGE_FS,
            object_key="33/gone.jpg",
        )
        # 同一单位第二人、没有照片：抽样时该单位张数更多
        LegacyRow.objects.create(
            source_table="PXBM_PHOTO",
            source_rowid="R3",
            row_hash="h3",
            payload={
                "ID": "PHOTO-3",
                "XM": "王五",
                "ZT": "0",
                "DWID": "DW-A",
                "DWM": "老单位A",
                "AREA_NAME": "杭州",
            },
        )

    def test_import_writes_photo_key_without_blob(self):
        with override_settings(LEGACY_BLOB_DIR=self.blob_dir):
            out = StringIO()
            call_command("import_pxbm_photos", stdout=out, verbosity=0)

            photo = PxbmPhoto.objects.get(pk="PHOTO-1")
            self.assertEqual(photo.photo_key, "33/photo1.jpg")
            self.assertEqual(photo.photo_mime, "image/jpeg")
            self.assertFalse(photo.photo)
            found = unit_apply.photo_bytes(photo)
            self.assertEqual(found[0][:2], b"\xff\xd8")
            self.assertEqual(found[1], "image/jpeg")

            missing = PxbmPhoto.objects.get(pk="PHOTO-MISSING")
            self.assertEqual(missing.photo_key, "")
            self.assertIn("文件缺失 1", out.getvalue())

    def test_import_skips_existing_and_dry_run_writes_nothing(self):
        with override_settings(LEGACY_BLOB_DIR=self.blob_dir):
            call_command("import_pxbm_photos", "--dry-run", verbosity=0)
            self.assertEqual(PxbmPhoto.objects.count(), 0)

            call_command("import_pxbm_photos", verbosity=0)
            call_command("import_pxbm_photos", verbosity=0)
            self.assertEqual(PxbmPhoto.objects.count(), 3)

            # 行在但没照片内容：只补文件键，不覆盖审核状态
            PxbmPhoto.objects.filter(pk="PHOTO-1").update(photo_key="", zt=PxbmPhoto.ZT_REJECTED)
            call_command("import_pxbm_photos", verbosity=0)
            photo = PxbmPhoto.objects.get(pk="PHOTO-1")
            self.assertEqual(photo.photo_key, "33/photo1.jpg")
            self.assertEqual(photo.zt, PxbmPhoto.ZT_REJECTED)

    def test_unit_filter_and_sample_units(self):
        with override_settings(LEGACY_BLOB_DIR=self.blob_dir):
            call_command("import_pxbm_photos", "--unit", "老单位A", verbosity=0)
            self.assertEqual(
                set(PxbmPhoto.objects.values_list("id", flat=True)), {"PHOTO-1", "PHOTO-3"}
            )

            PxbmPhoto.objects.all().delete()
            out = StringIO()
            call_command("import_pxbm_photos", "--sample-units", "1", stdout=out, verbosity=0)
            # 老单位A 2 张、老单位B 1 张：抽样优先人多的单位
            self.assertEqual(
                set(PxbmPhoto.objects.values_list("id", flat=True)), {"PHOTO-1", "PHOTO-3"}
            )
            self.assertIn("抽样 1 家单位", out.getvalue())



class PxbmImportTests(TestCase):
    """培训报名：PXBM_YYYY + PXBM → pxbm_yyyy / pxbm，1:1 照抄、幂等、异常只计数。"""

    @classmethod
    def setUpTestData(cls):
        cls.existing = PxbmRegistration.objects.create(id="PXBM-EXIST", xm="库里已有", dwid="DW-A")
        LegacyRow.objects.create(
            source_table="PXBM_YYYY",
            source_rowid="B1",
            row_hash="b1",
            payload={
                "ID": "BATCH-1",
                "YYYY": "2020",
                "DJC": "01",
                "T1": "2020-03-01 00:00:00",
                "T2": "2020-04-01 00:00:00",
                "BZ": "全省",
                "ADDT": "2020-02-20 09:00:00",
                "ALLOW_PR": "0",
                "MOVE_N": "0",
            },
        )
        LegacyRow.objects.create(
            source_table="PXBM",
            source_rowid="R1",
            row_hash="h1",
            payload={
                "ID": "PXBM-1",
                "YYYY": "2020",
                "DJC": "01",
                "XM": "张三",
                "XB": "男",
                "SFZHM": ID_MALE_1980,
                "ZT": "2",
                "FS": "95.5",
                "FS2": "88",
                "KM_CODE": "02",
                "KMM": "见证取样检测（通用）",
                "DWID": "DW-A",
                "DWM": "老单位A",
                "ADDT": "2020-03-16 14:09:49",
                "IS_FP": "0",
            },
        )
        LegacyRow.objects.create(
            source_table="PXBM",
            source_rowid="R2",
            row_hash="h2",
            payload={"ID": "PXBM-2", "YYYY": "2020", "DJC": "01", "XM": "李四", "SFZHM": "123"},
        )
        LegacyRow.objects.create(
            source_table="PXBM",
            source_rowid="R3",
            row_hash="h3",
            payload={"ID": "PXBM-EXIST", "YYYY": "2020", "DJC": "01", "XM": "库里已有"},
        )

    def test_import_keeps_old_values_and_counts_anomalies(self):
        out = StringIO()
        call_command("import_pxbm", stdout=out, verbosity=0)

        self.assertTrue(PxbmBatch.objects.filter(pk="BATCH-1", yyyy="2020", djc="01").exists())
        self.assertEqual(PxbmRegistration.objects.count(), 3)
        row = PxbmRegistration.objects.get(pk="PXBM-1")
        self.assertEqual((row.xm, row.zt, str(row.fs)), ("张三", "2", "95.50"))
        self.assertEqual(
            timezone.localtime(row.addt).strftime("%Y-%m-%d %H:%M"), "2020-03-16 14:09"
        )
        self.assertEqual(row.del_flag, "0")

        self.assertEqual(PxbmRegistration.objects.get(pk="PXBM-2").sfzhm, "123")
        text = out.getvalue()
        self.assertIn("跳过（已存在） 1", text)
        self.assertIn("身份证不合法 1", text)

    def test_import_is_idempotent_and_dry_run_writes_nothing(self):
        call_command("import_pxbm", "--dry-run", verbosity=0)
        self.assertEqual(PxbmRegistration.objects.count(), 1)
        self.assertEqual(PxbmBatch.objects.count(), 0)

        call_command("import_pxbm", verbosity=0)
        call_command("import_pxbm", verbosity=0)
        self.assertEqual(PxbmRegistration.objects.count(), 3)
        self.assertEqual(PxbmBatch.objects.count(), 1)

    def test_limit_only_takes_first_rows(self):
        call_command("import_pxbm", "--limit", "1", verbosity=0)
        self.assertEqual(PxbmRegistration.objects.count(), 2)


class ManImportTests(TestCase):
    """人员库：MAN → man，一人多条原样保留、异常只计数、幂等。"""

    @classmethod
    def setUpTestData(cls):
        for rowid, old_id, sfzhm, xm in (
            ("R1", "MAN-1", ID_MALE_1980, "王利民"),
            ("R2", "MAN-2", ID_MALE_1980, "王利民"),
            ("R3", "MAN-3", "abc", "错证号"),
        ):
            LegacyRow.objects.create(
                source_table="MAN",
                source_rowid=rowid,
                row_hash=rowid,
                payload={
                    "ID": old_id,
                    "XM": xm,
                    "SFZHM": sfzhm,
                    "DWID": "DW-A",
                    "CSRQ": "1970-06-27 00:00:00",
                    "SGZ_BH": "002890",
                    "SGZ_N": 1,
                    "IS_HAVE_PXZ": "0",
                    "ADDT": "2016-10-11 10:27:21",
                    "XH": 2791,
                },
            )

    def test_import_keeps_duplicate_person_rows(self):
        out = StringIO()
        call_command("import_man", stdout=out, verbosity=0)

        self.assertEqual(Man.objects.count(), 3)
        self.assertEqual(Man.objects.filter(sfzhm=ID_MALE_1980).count(), 2)
        row = Man.objects.get(pk="MAN-1")
        self.assertEqual((row.xm, row.sgz_bh, row.xh), ("王利民", "002890", 2791))
        self.assertEqual(timezone.localtime(row.csrq).strftime("%Y-%m-%d"), "1970-06-27")
        self.assertIn("身份证不合法 1", out.getvalue())

    def test_import_is_idempotent(self):
        call_command("import_man", "--dry-run", verbosity=0)
        self.assertEqual(Man.objects.count(), 0)

        call_command("import_man", verbosity=0)
        call_command("import_man", verbosity=0)
        self.assertEqual(Man.objects.count(), 3)


class CityIsolationTests(TestCase):
    """地市协会：按绑定地区只读本市报名/证书/班级，跨地区 404，未绑定地区 403。"""

    @classmethod
    def setUpTestData(cls):
        cls.batch = PxbmBatch.objects.create(id="batch-city", yyyy="2026", djc="01")
        cls.hz = Unit.objects.create(dwid="dw-hz", name="杭州检测有限公司", area_code="01", area_name="杭州")
        cls.nb = Unit.objects.create(dwid="dw-nb", name="宁波检测有限公司", area_code="04", area_name="宁波")
        cls.org_hz = User.objects.create_user("org-hz", password="pw")
        UnitAccount.objects.create(user=cls.org_hz, unit=cls.hz)
        cls.org_nb = User.objects.create_user("org-nb", password="pw")
        UnitAccount.objects.create(user=cls.org_nb, unit=cls.nb)

        city_group, _ = Group.objects.get_or_create(name="地市协会")
        cls.city = User.objects.create_user("city-hz", password="pw")
        cls.city.groups.add(city_group)
        CityAccount.objects.create(user=cls.city, area_code="01", area_name="杭州")
        cls.city_nb = User.objects.create_user("city-nb", password="pw")
        cls.city_nb.groups.add(city_group)
        CityAccount.objects.create(user=cls.city_nb, area_code="04", area_name="宁波")
        cls.city_unbound = User.objects.create_user("city-none", password="pw")
        cls.city_unbound.groups.add(city_group)
        cls.province = User.objects.create_user("prov-city", password="pw", is_staff=True)

        cls.hz_app = cls._apply(cls.org_hz, "杭州张三", ID_MALE_1980, "01")
        cls.nb_app = cls._apply(cls.org_nb, "宁波李四", ID_FEMALE_1980, "02")

    @classmethod
    def _apply(cls, org, name, sfzhm, km_code):
        return services.create_application(
            actor=org,
            batch=cls.batch,
            data={
                "xm": name,
                "xb": "女" if sfzhm == ID_FEMALE_1980 else "男",
                "sfzhm": sfzhm,
                "km_code": km_code,
                "kmm": Subject.name_of(km_code) or "历史科目",
                "is_zs": "0",
                "bz": "",
            },
        )

    def test_review_list_is_scoped_by_area(self):
        self.client.force_login(self.city)
        resp = self.client.get(reverse("enrollment:review-list"), {"state": "all"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "杭州张三")
        self.assertNotContains(resp, "宁波李四")

    def test_scope_follows_practice_area_for_branch(self):
        """主体在杭州、从业在宁波（分公司）：人归宁波地市看，杭州看不到。"""
        PxbmRegistration.objects.filter(pk=self.hz_app.pxbm_id).update(
            practice_unit_name="杭州检测有限公司宁波分公司",
            practice_area_code="04",
            practice_area_name="宁波",
        )
        self.client.force_login(self.city_nb)
        resp = self.client.get(reverse("enrollment:review-list"), {"state": "all"})
        self.assertContains(resp, "杭州张三")
        self.assertEqual(
            self.client.get(reverse("enrollment:review-detail", args=[self.hz_app.id])).status_code,
            200,
        )
        # 主体地区是杭州，但按从业地区应该看不到
        self.client.force_login(self.city)
        resp = self.client.get(reverse("enrollment:review-list"), {"state": "all"})
        self.assertNotContains(resp, "杭州张三")
        self.assertEqual(
            self.client.get(reverse("enrollment:review-detail", args=[self.hz_app.id])).status_code,
            404,
        )

    def test_cross_area_detail_is_404(self):
        self.client.force_login(self.city)
        self.assertEqual(
            self.client.get(reverse("enrollment:review-detail", args=[self.hz_app.id])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:review-detail", args=[self.nb_app.id])).status_code,
            404,
        )

    def test_city_is_read_only(self):
        self.client.force_login(self.city)
        resp = self.client.post(
            reverse("enrollment:review-decide", args=[self.hz_app.id]), {"decision": "approve"}
        )
        self.assertEqual(resp.status_code, 403)
        self.hz_app.refresh_from_db()
        self.assertEqual(self.hz_app.state, Application.STATE_DRAFT)

    def test_city_without_area_is_rejected_with_prompt(self):
        self.client.force_login(self.city_unbound)
        resp = self.client.get(reverse("enrollment:review-list"))
        self.assertEqual(resp.status_code, 403)
        self.assertContains(resp, "还没有绑定地区", status_code=403)

    def test_pages_outside_city_menu_are_denied(self):
        self.client.force_login(self.city)
        for name in ("publicity-list", "promise-review-list", "edu-batches", "op-recalls"):
            self.assertEqual(
                self.client.get(reverse(f"enrollment:{name}")).status_code, 403, name
            )

    def test_certificate_scope_by_area(self):
        Certificate.objects.create(
            sfzhm=ID_MALE_1980, xm="杭州持证人", hgz_no="浙质检088001", area_code="01"
        )
        Certificate.objects.create(
            sfzhm=ID_FEMALE_1980, xm="宁波持证人", hgz_no="浙质检088002", area_code="04"
        )
        self.client.force_login(self.city)
        resp = self.client.get(reverse("enrollment:cert-list"))
        self.assertContains(resp, "杭州持证人")
        self.assertNotContains(resp, "宁波持证人")
        self.assertEqual(
            self.client.get(reverse("enrollment:cert-detail", args=["浙质检088001"])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:cert-detail", args=["浙质检088002"])).status_code,
            404,
        )

    def test_certificate_scope_uses_practice_area(self):
        """证书主体在杭州、从业在宁波：地市按从业地区看，杭州看不到。"""
        Certificate.objects.create(
            sfzhm=ID_MALE_1980,
            xm="分公司持证人",
            hgz_no="浙质检088003",
            area_code="01",
            area_name="杭州",
            practice_area_code="04",
            practice_area_name="宁波",
        )
        self.client.force_login(self.city_nb)
        self.assertContains(
            self.client.get(reverse("enrollment:cert-list")), "分公司持证人"
        )
        self.client.force_login(self.city)
        self.assertNotContains(
            self.client.get(reverse("enrollment:cert-list")), "分公司持证人"
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:cert-detail", args=["浙质检088003"])).status_code,
            404,
        )

    def test_class_and_exam_scope_by_local_members(self):
        Application.objects.filter(pk=self.hz_app.pk).update(state=Application.STATE_APPROVED)
        Application.objects.filter(pk=self.nb_app.pk).update(state=Application.STATE_APPROVED)
        self.hz_app.refresh_from_db()
        self.nb_app.refresh_from_db()
        class_hz = services.create_class(
            actor=self.province, batch=self.batch, km_code="01", kmm="建筑材料及构配件"
        )
        class_nb = services.create_class(
            actor=self.province, batch=self.batch, km_code="02", kmm="主体结构及装饰装修（主体结构）"
        )
        services.assign_to_class(self.hz_app, class_obj=class_hz, actor=self.province)
        services.assign_to_class(self.nb_app, class_obj=class_nb, actor=self.province)
        plan_hz = services.create_exam_plan(
            actor=self.province, class_obj=class_hz, t1=None, t2=None, ksdd="杭州考场"
        )
        plan_nb = services.create_exam_plan(
            actor=self.province, class_obj=class_nb, t1=None, t2=None, ksdd="宁波考场"
        )

        self.client.force_login(self.city)
        resp = self.client.get(reverse("enrollment:class-list"))
        self.assertContains(resp, class_hz.name)
        self.assertNotContains(resp, class_nb.name)

        resp = self.client.get(reverse("enrollment:class-detail", args=[class_hz.id]))
        self.assertContains(resp, "杭州张三")
        self.assertNotContains(resp, "宁波李四")
        self.assertEqual(
            self.client.get(reverse("enrollment:class-detail", args=[class_nb.id])).status_code,
            404,
        )

        resp = self.client.get(reverse("enrollment:exam-list"))
        # 考试列表按老 JSP（ksbmDjcGl）不显示考场地点，用班级科目名判断收敛
        self.assertContains(resp, class_hz.kmm)
        self.assertNotContains(resp, class_nb.kmm)
        self.assertEqual(
            self.client.get(reverse("enrollment:exam-detail", args=[plan_hz.id])).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("enrollment:exam-detail", args=[plan_nb.id])).status_code, 404
        )

    def test_province_still_sees_everything(self):
        self.client.force_login(self.province)
        resp = self.client.get(reverse("enrollment:review-list"), {"state": "all"})
        self.assertContains(resp, "杭州张三")
        self.assertContains(resp, "宁波李四")


class PromiseSubjectFormTests(TestCase):
    """实操承诺科目改走培训证科目主数据下拉：选项、已取消拒绝、名称取自主数据。"""

    def test_options_come_from_training_subjects(self):
        choices = dict(PromiseForm().fields["km_code"].choices)
        self.assertEqual(len(choices), 10)
        self.assertEqual(choices["01"], "见证取样检测（房建）")
        self.assertEqual(choices["05"], "建筑智能化系统工程质量检测（已取消）")
        self.assertEqual(choices["10"], "市政桥梁检测")

    def test_deprecated_subject_is_rejected(self):
        form = PromiseForm({"km_code": "05", "category": "A", "note": ""})
        self.assertFalse(form.is_valid())
        self.assertIn("新标准已取消", "；".join(form.errors["km_code"]))

    def test_unknown_subject_is_rejected(self):
        form = PromiseForm({"km_code": "99", "category": "A"})
        self.assertFalse(form.is_valid())
        self.assertIn("km_code", form.errors)

    def test_payload_uses_master_name(self):
        form = PromiseForm({"km_code": "07", "category": "AB", "note": "  "})
        self.assertTrue(form.is_valid(), form.errors)
        payload = form.as_payload()
        self.assertEqual(payload["km_code"], "07")
        self.assertEqual(payload["kmm"], "钢结构工程检测")
        self.assertEqual(payload["note"], "")


class CertificateStateMachineTests(TestCase):
    """证书生命周期状态机：五处动作一条路径 + 非法转移 / 并发抢证 / 重复调用幂等。"""

    @classmethod
    def setUpTestData(cls):
        cls.assoc = User.objects.create_user("assoc-sm", password="pw-assoc", is_staff=True)
        cls.province = User.objects.create_user("prov-sm", password="pw-prov", is_staff=True)

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.override = override_settings(
            MEDIA_ROOT=self.media,
            CERT_PDF_STORAGE="local",
            CERT_PDF_CONVERTER="apps.enrollment.cert_pdf.placeholder_convert",
            CERT_HGZ_INITIAL=2000,
            CERT_HGZ_WIDTH=6,
        )
        self.override.enable()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _cert(self, *, sfzhm=ID_MALE_1980, hgz_no="浙质检002001"):
        return Certificate.objects.create(
            sfzhm=sfzhm, xm="状态机张三", hgz_no=hgz_no, area_code="01", area_name="杭州"
        )

    def _subject(self, cert, *, km_code="01", kmm="建筑材料及构配件", category="A", state=""):
        return CertificateSubject.objects.create(
            certificate=cert,
            km_code=km_code,
            kmm=kmm,
            category=category,
            state=state or CertificateSubject.STATE_PRE_ISSUED,
        )

    # -- 1. 非法转移一律报错 ------------------------------------------------
    def test_illegal_transitions_raise(self):
        cert = self._cert()
        revoked = self._subject(cert, state=CertificateSubject.STATE_REVOKED)
        for action in (
            services.CERT_ACTION_ISSUE,
            services.CERT_ACTION_RENEW,
            services.CERT_ACTION_REVOKE,
        ):
            with self.assertRaises(ValidationError) as ctx:
                services.transition_certificate_subject(revoked, action)
            self.assertIn("不能执行", "；".join(ctx.exception.messages))
        with self.assertRaises(ValidationError):
            services.transition_certificate_subject(revoked, "not-an-action")
        revoked.refresh_from_db()
        self.assertEqual(revoked.state, CertificateSubject.STATE_REVOKED)

        # 已发证不能重复发证
        issued = self._subject(cert, km_code="02", state=CertificateSubject.STATE_ISSUED)
        with self.assertRaises(ValidationError):
            services.transition_certificate_subject(issued, services.CERT_ACTION_ISSUE)
        issued.refresh_from_db()
        self.assertEqual(issued.state, CertificateSubject.STATE_ISSUED)

        # 入口动作同样拒绝：没有待发证的科目就不发证
        with self.assertRaises(ValidationError) as ctx:
            services.issue_certificates(actor=self.assoc, certificate=cert)
        self.assertIn("没有待发证的科目", "；".join(ctx.exception.messages))

    # -- 2. 并发抢同一张证：行锁重读，旧快照不能覆盖 -------------------------
    def test_stale_snapshot_cannot_double_issue(self):
        cert = self._cert()
        subject = self._subject(cert)
        stale = CertificateSubject.objects.get(pk=subject.pk)  # 另一个调用方手里的旧快照

        services.transition_certificate_subject(subject, services.CERT_ACTION_ISSUE)

        # 后到的调用按主键加锁重读，看到已发证直接拒绝，而不是用旧状态再发一次
        with self.assertRaises(ValidationError) as ctx:
            services.transition_certificate_subject(stale, services.CERT_ACTION_ISSUE)
        self.assertIn("不能执行", "；".join(ctx.exception.messages))
        stale.refresh_from_db()
        self.assertEqual(stale.state, CertificateSubject.STATE_ISSUED)
        self.assertEqual(cert.subjects.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(action=AuditLog.ACTION_CERT_ISSUE).count(), 0
        )

    # -- 3. 重复调用幂等 ---------------------------------------------------
    def test_repeat_calls_are_idempotent(self):
        payload = dict(
            sfzhm=ID_MALE_1980,
            xm="状态机张三",
            km_code="01",
            kmm="建筑材料及构配件",
            category="A",
        )
        first = services._pre_issue_one(actor=self.assoc, **payload)
        second = services._pre_issue_one(actor=self.assoc, **payload)
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(Certificate.objects.count(), 1)
        self.assertEqual(CertificateSubject.objects.count(), 1)
        self.assertEqual(
            CertificateSubject.objects.get().state, CertificateSubject.STATE_PRE_ISSUED
        )

        cert = Certificate.objects.get()
        self.assertEqual(
            services.issue_certificates(actor=self.assoc, certificate=cert), 1
        )
        with self.assertRaises(ValidationError):
            services.issue_certificates(actor=self.assoc, certificate=cert)

        # 换证：同日同专业重复提交不叠加次数与变更记录
        services.renew_by_education(
            cert.sfzhm, actor=self.assoc, edu_major="见证取样检测（房建）"
        )
        services.renew_by_education(
            cert.sfzhm, actor=self.assoc, edu_major="见证取样检测（房建）"
        )
        cert.refresh_from_db()
        self.assertEqual(cert.renew_count, 1)
        self.assertEqual(
            cert.changes.filter(change_type=CertificateChange.TYPE_EDUCATION).count(), 1
        )

        # 撤证：重复撤同一类别没有可撤科目，不重复写变更记录
        services.revoke_subjects(cert, categories=["A"], actor=self.province)
        with self.assertRaises(ValidationError):
            services.revoke_subjects(cert, categories=["A"], actor=self.province)
        cert.refresh_from_db()
        self.assertEqual(cert.state, Certificate.STATE_REVOKED)
        self.assertEqual(
            cert.changes.filter(change_type=CertificateChange.TYPE_RECALL).count(), 1
        )

    # -- 4. 按身份证重出证也走同一条状态机 ----------------------------------
    def test_regenerate_issues_pending_through_machine(self):
        cert = self._cert(sfzhm=ID_FEMALE_1980)
        self._subject(cert)
        PxbmPhoto.objects.create(
            id=new_id(),
            xm="状态机张三",
            sfzhm=ID_FEMALE_1980,
            photo=PNG_1PX,
            zt=PxbmPhoto.ZT_PASSED,
            addt=timezone.now(),
        )

        result = services.gen_single_certificate(ID_FEMALE_1980, actor=self.assoc)
        self.assertEqual(result["issued"], 1)
        self.assertEqual(
            CertificateSubject.objects.get().state, CertificateSubject.STATE_ISSUED
        )

        again = services.gen_single_certificate(ID_FEMALE_1980, actor=self.assoc)
        self.assertEqual(again["issued"], 0)
        self.assertIn("/enroll/cert-pdf/", again["data"])


class BackfillCertificateAreaTests(TestCase):
    """两套机构维度回填：从业按人员表最新单位，主体按自身单位归位，幂等。"""

    @classmethod
    def setUpTestData(cls):
        cls.hz = Unit.objects.create(
            dwid="DW-BF-HZ", name="杭州回填检测有限公司", area_code="01", area_name="杭州"
        )
        cls.no_area = Unit.objects.create(
            dwid="DW-BF-NONE", name="无地区单位", area_code="", area_name=""
        )
        cls.nb = Unit.objects.create(
            dwid="DW-BF-NB", name="宁波回填检测有限公司", area_code="04", area_name="宁波"
        )
        cls.sx = Unit.objects.create(
            dwid="DW-BF-SX", name="绍兴回填检测有限公司", area_code="05", area_name="绍兴"
        )
        UnitAlias.objects.create(unit=cls.nb, dwid="DW-BF-OLD")

        def man(rowid, sfzhm, dwid, addt, **extra):
            payload = {"SFZHM": sfzhm, "DWID": dwid, "ADDT": addt}
            payload.update(extra)
            LegacyRow.objects.create(
                source_table="MAN", source_rowid=rowid, row_hash=f"h-{rowid}", payload=payload
            )

        # 同一人两条历史：旧单位在绍兴、新单位在宁波 → 从业必须按 ADDT 取最新（宁波）
        man("M1", "330101198001010022", "DW-BF-SX", "2016-10-11 10:27:21")
        man("M2", "330101198001010022", "DW-BF-NB", "2022-11-25 09:52:57")
        # 人员表里的单位没有地区码
        man("M3", "330101198001010033", "DW-BF-NONE", "2020-01-01 00:00:00")
        # 标了删除的较新行不参与，取剩下的绍兴
        man("M4", "330101198001010077", "DW-BF-NB", "2023-01-01 00:00:00", IS_MAY_DEL="1")
        man("M5", "330101198001010077", "DW-BF-SX", "2016-10-11 10:27:21")

    def _cert(self, sfzhm, hgz_no, **kwargs):
        return Certificate.objects.create(sfzhm=sfzhm, xm="回填", hgz_no=hgz_no, **kwargs)

    def _certs(self):
        """六条样本：跨地区、删除行、主体待归位、单位无地区、全空、本来一致。"""
        return {
            "moved": self._cert(
                "330101198001010022",
                "浙质检091001",
                dwid="DW-BF-SX",
                dwm="绍兴回填检测有限公司",
                area_code="05",
                area_name="绍兴",
            ),
            "deleted_row": self._cert(
                "330101198001010077", "浙质检091002", area_code="13", area_name="其它"
            ),
            "kept": self._cert(
                "330101198001010055",
                "浙质检091003",
                dwid="DW-BF-HZ",
                dwm="杭州回填检测有限公司",
                area_code="02",
                area_name="湖州",
            ),
            "no_area": self._cert(
                "330101198001010033", "浙质检091004", area_code="06", area_name="台州"
            ),
            "blank": self._cert("330101198001010044", "浙质检091005"),
            "already": self._cert(
                "330101198001010011", "浙质检091006", area_code="01", area_name="杭州"
            ),
        }

    def test_backfill_two_institution_dimensions(self):
        certs = self._certs()

        out = StringIO()
        call_command("backfill_certificate_area", stdout=out)
        text = out.getvalue()
        # 从业里能由人员表确定的 2 条首次填充；主体纠正 1 条、补齐 1 条
        self.assertIn("证书 6 条：从业机构地区改写 0 条、首次填充 2 条", text)
        self.assertIn("能由人员表确定从业机构 2 条", text)
        self.assertIn("主体机构地区纠正 1 条、补齐 1 条", text)
        self.assertIn("两套地区不一致 2 条", text)
        self.assertIn("无法确定从业机构 4 条（其中用主体值兜底 4 条）", text)

        # 跨地区：主体是绍兴，从业按最新单位改成宁波
        moved = certs["moved"]
        moved.refresh_from_db()
        self.assertEqual((moved.area_code, moved.area_name), ("05", "绍兴"))
        self.assertEqual(
            (moved.practice_area_code, moved.practice_area_name), ("04", "宁波")
        )
        self.assertEqual(moved.practice_unit_name, "宁波回填检测有限公司")

        # 删除行不参与：从业取剩下有效的绍兴
        deleted_row = certs["deleted_row"]
        deleted_row.refresh_from_db()
        self.assertEqual((deleted_row.practice_area_code, deleted_row.practice_area_name), ("05", "绍兴"))

        # 主体按证书自身单位归位（湖州 → 杭州）；从业不确定时用主体兜底
        kept = certs["kept"]
        kept.refresh_from_db()
        self.assertEqual((kept.area_code, kept.area_name), ("01", "杭州"))
        self.assertEqual((kept.practice_area_code, kept.practice_area_name), ("01", "杭州"))

        # 单位没有地区码 → 无法确定，主体原值不动
        no_area = certs["no_area"]
        no_area.refresh_from_db()
        self.assertEqual((no_area.area_code, no_area.area_name), ("06", "台州"))
        self.assertEqual((no_area.practice_area_code, no_area.practice_area_name), ("06", "台州"))

        # 两套全空 → 13 其它
        blank = certs["blank"]
        blank.refresh_from_db()
        self.assertEqual((blank.area_code, blank.area_name), ("13", "其它"))
        self.assertEqual((blank.practice_area_code, blank.practice_area_name), ("13", "其它"))

        # 幂等：重跑不再改写
        out = StringIO()
        call_command("backfill_certificate_area", stdout=out)
        again = out.getvalue()
        self.assertIn("从业机构地区改写 0 条、首次填充 0 条", again)
        self.assertIn("主体机构地区纠正 0 条、补齐 0 条", again)
        self.assertEqual(Certificate.objects.filter(practice_area_code="04").count(), 1)

    def test_registrations_get_practice_area(self):
        pxbm = PxbmRegistration.objects.create(
            sfzhm="330101198001010022",
            xm="回填报名",
            dwid="DW-BF-HZ",
            dwm="杭州回填检测有限公司",
            area_code="01",
            area_name="杭州",
        )
        out = StringIO()
        call_command("backfill_certificate_area", stdout=out)
        pxbm.refresh_from_db()
        self.assertEqual((pxbm.area_code, pxbm.area_name), ("01", "杭州"))
        self.assertEqual(
            (pxbm.practice_area_code, pxbm.practice_area_name), ("04", "宁波")
        )
        self.assertIn("报名人员 1 条", out.getvalue())

    def test_dry_run_does_not_write(self):
        cert = self._cert(
            "330101198001010022", "浙质检091007", area_code="02", area_name="湖州"
        )
        out = StringIO()
        call_command("backfill_certificate_area", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn("--dry-run", text)
        self.assertIn("首次填充 1 条", text)
        self.assertIn("（预演，未落库）", text)
        cert.refresh_from_db()
        self.assertEqual((cert.area_code, cert.area_name), ("02", "湖州"))
        self.assertEqual(cert.practice_area_code, "")


class ImportYidaPracticeUnitsTests(TestCase):
    """宜搭 8D65 从业机构字段导入：写法归一、覆盖反推值、空值保留反推、幂等。"""

    @classmethod
    def setUpTestData(cls):
        Unit.objects.create(dwid="DW-YD-HZ", name="杭州从业检测有限公司", area_code="01", area_name="杭州")
        Unit.objects.create(dwid="DW-YD-NB", name="宁波从业检测有限公司", area_code="04", area_name="宁波")
        Unit.objects.create(dwid="DW-YD-TZ", name="台州从业检测有限公司", area_code="06", area_name="台州")

    def _cert(self, sfzhm, hgz_no, **kwargs):
        return Certificate.objects.create(
            sfzhm=sfzhm, xm="宜搭从业", hgz_no=hgz_no,
            practice_unit_name="老人员表反推单位", **kwargs
        )

    def _dump(self, rows):
        root = Path(tempfile.mkdtemp())
        shard = root / "01_杭州"
        shard.mkdir(parents=True)
        (shard / "00001.json").write_text(
            json.dumps({"page": 1, "total": len(rows), "rows": rows}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.addCleanup(shutil.rmtree, root, True)
        return root

    @staticmethod
    def _row(sfzhm, unit, area, issued="2024-05-06"):
        return {
            "textField_logkj5y4": sfzhm,
            "multiSelectField_logkj5y1": [unit] if unit else [],
            "textareaField_m03ajeu9": "",
            "textField_lsafpv4k": area,
            "dateField_lolgjaqo": issued,
        }

    def test_import_normalizes_and_overwrites(self):
        moved = self._cert("330101198001010022", "浙质检092001", area_code="06", area_name="台州",
                           practice_area_code="04", practice_area_name="宁波")
        placeholder = self._cert("330101198001010033", "浙质检092002", area_code="01", area_name="杭州",
                                 practice_area_code="04", practice_area_name="宁波")
        unknown = self._cert("330101198001010044", "浙质检092003", area_code="06", area_name="台州",
                             practice_area_code="04", practice_area_name="宁波")
        manual = self._cert("330101198001010055", "浙质检092004", area_code="01", area_name="杭州",
                            practice_area_code="04", practice_area_name="宁波")
        with_suffix = self._cert("330101198001010066", "浙质检092005",
                                 practice_area_code="04", practice_area_name="宁波")
        with_code = self._cert("330101198001010077", "浙质检092006",
                               practice_area_code="04", practice_area_name="宁波")
        # 同一人两行：旧行宁波 2019、新行杭州 2024 → 取新行
        dump = self._dump(
            [
                self._row("330101198001010022", "杭州宜搭乘检测有限公司", "杭州"),
                self._row("330101198001010033", "宁波宜搭乘检测有限公司", "--"),
                self._row("330101198001010044", "省外某检测有限公司", "省外"),
                self._row("330101198001010066", "杭州宜搭乘检测有限公司", "杭州市"),
                self._row("330101198001010077", "杭州宜搭乘检测有限公司", "01 杭州"),
                self._row("330101198001010088", "宁波宜搭乘检测有限公司", "宁波", "2019-01-01"),
                self._row("330101198001010088", "杭州宜搭乘检测有限公司", "杭州", "2024-01-01"),
            ]
        )
        newest = self._cert("330101198001010088", "浙质检092007",
                           practice_area_code="04", practice_area_name="宁波")

        out = StringIO()
        call_command("import_yida_practice_units", "--dump", str(dump), stdout=out)
        text = out.getvalue()
        self.assertIn("按身份证去重 6 人", text)
        self.assertIn("宜搭覆盖 6 张，改写 6 张", text)
        self.assertIn("仍靠 MAN 反推 1 张", text)
        self.assertIn("无法归一的地区原值 '省外'：1 张", text)

        moved.refresh_from_db()
        self.assertEqual((moved.practice_area_code, moved.practice_area_name), ("01", "杭州"))
        self.assertEqual(moved.practice_unit_name, "杭州宜搭乘检测有限公司")

        # 宜搭地区为空（--）：保留 MAN 反推值
        placeholder.refresh_from_db()
        self.assertEqual((placeholder.practice_area_code, placeholder.practice_area_name), ("04", "宁波"))

        # 认不出的写法归 13 其它
        unknown.refresh_from_db()
        self.assertEqual((unknown.practice_area_code, unknown.practice_area_name), ("13", "其它"))

        # 8D65 无此人：原样保留
        manual.refresh_from_db()
        self.assertEqual((manual.practice_area_code, manual.practice_area_name), ("04", "宁波"))

        # 写法差异都归一到地区码口径
        for cert in (with_suffix, with_code, newest):
            cert.refresh_from_db()
        self.assertEqual((with_suffix.practice_area_code, with_suffix.practice_area_name), ("01", "杭州"))
        self.assertEqual((with_code.practice_area_code, with_code.practice_area_name), ("01", "杭州"))
        self.assertEqual((newest.practice_area_code, newest.practice_area_name), ("01", "杭州"))

        # 幂等：重跑改写 0 张
        out = StringIO()
        call_command("import_yida_practice_units", "--dump", str(dump), stdout=out)
        self.assertIn("改写 0 张", out.getvalue())

    def test_textarea_fallback_and_dry_run(self):
        cert = self._cert("330101198001010099", "浙质检092008",
                          practice_area_code="04", practice_area_name="宁波")
        row = self._row("330101198001010099", "", "杭州")
        row["textareaField_m03ajeu9"] = "备用填写的从业机构"
        dump = self._dump([row])
        out = StringIO()
        call_command("import_yida_practice_units", "--dump", str(dump), "--dry-run", stdout=out)
        self.assertIn("--dry-run", out.getvalue())
        self.assertIn("改写 1 张", out.getvalue())
        cert.refresh_from_db()
        self.assertEqual(cert.practice_area_code, "04")
        call_command("import_yida_practice_units", "--dump", str(dump), stdout=StringIO())
        cert.refresh_from_db()
        self.assertEqual(cert.practice_unit_name, "备用填写的从业机构")
        self.assertEqual((cert.practice_area_code, cert.practice_area_name), ("01", "杭州"))


class ScreensTests(TestCase):
    """按老系统截图复刻的栏目：省协会 200，其他角色 403，未实现动作落到说明页。"""

    KEYS = [
        "xhsh_config",
        "xhsh_newDwSh",
        "xhsh_oldDwSh",
        "xhsh_dwFull",
        "xhsh_photoSh",
        "xhsh_uEditDelSq",
        "xhdwu_dwGl",
        "xhdwu_manGl",
        "xhdwu_memberDwGl",
        "xhdwu_del4ClassMan",
        "xhch_changeGl",
        "xhch_dyPxzForChange",
        "xhch_exportChangeMx",
        "xhch_noPxzUFlow",
        "xhpx_createPxYear",
        "xhpx_pxbmData",
        "xhpx_pxbmExport",
        "xhpxin_inputPxResult",
        "xhpx_exportPxXm",
        "xhpx_dispPxWts",
    ]

    @classmethod
    def setUpTestData(cls):
        cls.province = User.objects.create_user("screen-prov", password="pw", is_staff=True)
        unit = Unit.objects.create(dwid="dw-screen", name="截图检测有限公司", area_code="01", area_name="杭州")
        cls.unit_user = User.objects.create_user("screen-unit", password="pw")
        UnitAccount.objects.create(user=cls.unit_user, unit=unit)
        city_group, _ = Group.objects.get_or_create(name="地市协会")
        cls.city = User.objects.create_user("screen-city", password="pw")
        cls.city.groups.add(city_group)
        CityAccount.objects.create(user=cls.city, area_code="01", area_name="杭州")

    def test_province_can_open_every_screen(self):
        self.client.force_login(self.province)
        for key in self.KEYS:
            resp = self.client.get(reverse("enrollment:screen", args=[key]))
            self.assertEqual(resp.status_code, 200, key)

    def test_list_screen_keeps_old_headers_and_pager(self):
        self.client.force_login(self.province)
        resp = self.client.get(reverse("enrollment:screen", args=["xhsh_newDwSh"]))
        for head in ("地区", "单位", "营业执照(图片)", "注册时间", "审核时间", "审批意见", "审批"):
            self.assertContains(resp, head)
        self.assertContains(resp, "记录数：")
        self.assertContains(resp, "末页 &gt;&gt;")

    def test_other_roles_are_denied(self):
        for user in (self.city, self.unit_user):
            self.client.force_login(user)
            resp = self.client.get(reverse("enrollment:screen", args=["xhsh_newDwSh"]))
            self.assertEqual(resp.status_code, 403, user.username)

    def test_unimplemented_action_says_backend_missing(self):
        self.client.force_login(self.province)
        resp = self.client.get(
            reverse("enrollment:screen-action", args=["xhsh_newDwSh", "new-dw-info"])
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "后端未实现")

    def test_menu_points_to_screen_page(self):
        self.client.force_login(self.province)
        resp = self.client.get(reverse("enrollment:review-list"))
        for path in (
            "/enroll/screens/xhsh_config/",
            "/enroll/screens/xhdwu_dwGl/",
            "/enroll/screens/xhch_changeGl/",
            "/enroll/screens/xhpx_createPxYear/",
        ):
            self.assertContains(resp, path)


class RootEntryTests(TestCase):
    """根路径入口：未登录跳登录页，登录后按角色分流，不再摔 404/403。"""

    @classmethod
    def setUpTestData(cls):
        unit = Unit.objects.create(dwid="dw-home", name="首页检测有限公司", area_code="01", area_name="杭州")
        cls.unit_user = User.objects.create_user("home-unit", password="pw")
        UnitAccount.objects.create(user=cls.unit_user, unit=unit)

        city_group, _ = Group.objects.get_or_create(name="地市协会")
        cls.city = User.objects.create_user("home-city", password="pw")
        cls.city.groups.add(city_group)
        CityAccount.objects.create(user=cls.city, area_code="01", area_name="杭州")

        cls.province = User.objects.create_user("home-prov", password="pw", is_staff=True)

    def test_anonymous_root_goes_to_login(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/accounts/login/")

    def test_root_redirects_by_role(self):
        for user, target in (
            (self.unit_user, "/enroll/"),
            (self.city, "/enroll/review/"),
            (self.province, "/enroll/review/"),
        ):
            self.client.force_login(user)
            resp = self.client.get("/")
            self.assertEqual(resp.status_code, 302, user.username)
            self.assertEqual(resp["Location"], target, user.username)
            # 落点本身要能打开，不能再 403
            self.assertEqual(self.client.get(target).status_code, 200, user.username)

    def test_login_success_goes_through_root(self):
        """登录成功后先回 /，再由根入口按角色送到各自首页（地市不再落 403）。"""
        resp = self.client.post("/accounts/login/", {"username": "home-city", "password": "pw"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/")
        self.assertEqual(self.client.get("/").status_code, 302)


class RegistrationReviewTests(TestCase):
    """注册审核六栏：提交→待审→通过/退回→再提交、配置开关、照片写库、修改申请落库、审计。

    老表口径：`dw_submit2`（新/老注册、完善）、`man_edit_sq`（人员修改删除）、
    `pxbm_photo.zt`（照片）、`config_paras`（三个审核开关）。
    """

    @classmethod
    def setUpTestData(cls):
        cls.province = User.objects.create_user("reg-prov", password="pw", is_staff=True)
        cls.unit = Unit.objects.create(
            dwid="dw-reg", name="注册检测有限公司", area_code="01", area_name="杭州"
        )
        cls.unit_user = User.objects.create_user("reg-unit", password="pw")
        UnitAccount.objects.create(user=cls.unit_user, unit=cls.unit)
        # 没有绑定单位的账号：走「单位注册」
        cls.applicant = User.objects.create_user("reg-new", password="pw")
        # 另一家单位，用来验越权
        cls.other_unit = Unit.objects.create(
            dwid="dw-reg2", name="别人检测有限公司", area_code="01", area_name="杭州"
        )
        cls.other_pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            u_id="u-reg-other",
            dwid=cls.other_unit.dwid,
            dwm=cls.other_unit.name,
            xm="别人",
            sfzhm=ID_FEMALE_1980,
            addt=timezone.now(),
        )
        cls.pxbm = PxbmRegistration.objects.create(
            id=new_id(),
            u_id="u-reg-1",
            dwid=cls.unit.dwid,
            dwm=cls.unit.name,
            xm="张三",
            xb="男",
            sfzhm=ID_MALE_1980,
            xl="大专",
            area_code="01",
            area_name="杭州",
            kmm="混凝土",
            addt=timezone.now(),
        )
        cls.photo = PxbmPhoto.objects.create(
            id="photo-reg-1",
            xm="张三",
            sfzhm=ID_MALE_1980,
            dwid=cls.unit.dwid,
            dwm=cls.unit.name,
            photo=JPEG,
            zt=PxbmPhoto.ZT_PENDING,
            addt=timezone.now(),
        )
        cls.empty_photo = PxbmPhoto.objects.create(
            id="photo-reg-2", xm="没照片", zt=PxbmPhoto.ZT_PENDING, addt=timezone.now()
        )

    # --------------------------------------------------------------- 工具
    def _register_form(self, **overrides) -> dict:
        data = {
            "name": "新注册检测有限公司",
            "area_code": "01",
            "dwty": "jc",
            "tax_bh": "91330000TEST01",
            "address": "杭州市西湖区",
            "lxr": "李四",
            "tel": "0571-88880000",
            "tel_move": "13900000000",
            "email": "new@example.com",
            "pxzh": "neworg",
            "pxmm": "Pw123456",
        }
        data.update(overrides)
        return data

    def _submit_new(self, **overrides) -> DwSubmit2:
        self.client.force_login(self.applicant)
        resp = self.client.post(
            reverse("enrollment:unit-register", args=["0"]), self._register_form(**overrides)
        )
        self.assertEqual(resp.status_code, 302)
        return DwSubmit2.objects.filter(applicant=self.applicant).order_by("-addt").first()

    def _review_url(self, key: str, pk: str) -> str:
        return reverse("enrollment:unit-registration-review", args=[key, pk])

    # ------------------------------------------------- 提交 → 通过 → 建号
    def test_new_registration_submit_approve_creates_unit_and_account(self):
        sub = self._submit_new()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PENDING)
        self.assertEqual(sub.ty, DwSubmit2.TY_NEW)
        self.assertTrue(sub.ip)
        # 机构侧能看到自己的待审状态
        home = self.client.get(reverse("enrollment:unit-home"))
        self.assertContains(home, "未审批")
        # 省协会审批页能打开并看到提交内容
        self.client.force_login(self.province)
        page = self.client.get(self._review_url("xhsh_newDwSh", sub.id))
        self.assertContains(page, "新注册检测有限公司")
        self.assertContains(page, "91330000TEST01")
        resp = self.client.post(
            self._review_url("xhsh_newDwSh", sub.id),
            {"decision": "pass", "opinion": "材料齐全"},
        )
        self.assertEqual(resp.status_code, 302)

        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PASSED)
        self.assertIsNotNone(sub.sh_t)
        self.assertEqual(sub.yj, "材料齐全")

        unit = Unit.objects.get(name="新注册检测有限公司")
        self.assertEqual(unit.area_code, "01")
        self.assertEqual(sub.dwid, unit.dwid)
        account_user = User.objects.get(username="neworg")
        self.assertTrue(account_user.check_password("Pw123456"))
        account = UnitAccount.objects.get(user=account_user)
        self.assertEqual(account.unit_id, unit.id)

        # 新机构登录后看到自己的单位
        self.client.force_login(account_user)
        home = self.client.get(reverse("enrollment:unit-home"))
        self.assertContains(home, "新注册检测有限公司")
        self.assertEqual(home.status_code, 200)

        # 审计留痕：谁/何时/动作/from→to/IP
        logs = AuditLog.objects.filter(
            object_type=AuditLog.OBJECT_UNIT_REGISTER, object_id=sub.id
        )
        actions = set(logs.values_list("action", flat=True))
        self.assertIn(AuditLog.ACTION_SUBMIT, actions)
        self.assertIn(AuditLog.ACTION_APPROVE, actions)
        approve = logs.get(action=AuditLog.ACTION_APPROVE)
        self.assertEqual(approve.from_state, DwSubmit2.ZT_PENDING)
        self.assertEqual(approve.to_state, DwSubmit2.ZT_PASSED)
        self.assertEqual(approve.actor_name, "reg-prov")
        self.assertTrue(approve.ip)

    def test_approve_twice_is_rejected(self):
        sub = self._submit_new()
        self.client.force_login(self.province)
        url = self._review_url("xhsh_newDwSh", sub.id)
        self.client.post(url, {"decision": "pass"})
        sub.refresh_from_db()
        with self.assertRaises(ValidationError):
            unit_apply.approve_registration(sub, actor=self.province)

    # ------------------------------------------------ 退回必填理由 + 再提交
    def test_reject_needs_reason_then_resubmit_reuses_row(self):
        sub = self._submit_new()
        self.client.force_login(self.province)
        url = self._review_url("xhsh_newDwSh", sub.id)

        self.client.post(url, {"decision": "reject", "opinion": ""})
        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PENDING, "没填理由不能退回")
        self.assertFalse(
            AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_UNIT_REGISTER,
                object_id=sub.id,
                action=AuditLog.ACTION_RETURN,
            ).exists()
        )

        self.client.post(url, {"decision": "reject", "opinion": "营业执照看不清"})
        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_REJECTED)
        self.assertEqual(sub.yj, "营业执照看不清")

        # 机构看到退回理由，改完再提交：复用同一条记录，状态回 0
        self.client.force_login(self.applicant)
        home = self.client.get(reverse("enrollment:unit-home"))
        self.assertContains(home, "营业执照看不清")
        resp = self.client.post(
            reverse("enrollment:unit-register", args=["0"]),
            self._register_form(address="杭州市滨江区（已改）"),
        )
        self.assertEqual(resp.status_code, 302)
        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PENDING)
        self.assertEqual(sub.address, "杭州市滨江区（已改）")
        self.assertEqual(sub.yj, "")
        self.assertIsNone(sub.sh_t)
        self.assertEqual(
            DwSubmit2.objects.filter(applicant=self.applicant, ty=DwSubmit2.TY_NEW).count(), 1
        )
        again = (
            AuditLog.objects.filter(object_id=sub.id, action=AuditLog.ACTION_SUBMIT)
            .order_by("-created_at")
            .first()
        )
        self.assertEqual(again.from_state, DwSubmit2.ZT_REJECTED)

        self.client.force_login(self.province)
        self.client.post(url, {"decision": "pass", "opinion": "这次可以"})
        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PASSED)

    # ----------------------------------------------------- 配置开关真起作用
    def test_config_switch_makes_registration_skip_audit(self):
        self.client.force_login(self.province)
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhsh_config", "config-save"]),
            {"newDw": "0", "oldDw": "0", "resetPwd": "0"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(unit_apply.config_value(unit_apply.CONFIG_NEW_DW), "0")
        page = self.client.get(reverse("enrollment:screen", args=["xhsh_config"]))
        self.assertContains(page, 'value="0" selected')

        sub = self._submit_new(name="免审检测有限公司", pxzh="autoor")
        self.assertEqual(sub.zt, DwSubmit2.ZT_PASSED, "配置为不需要审核时应自动通过")
        self.assertEqual(sub.is_auto_sh, "1")
        unit = Unit.objects.get(name="免审检测有限公司")
        self.assertTrue(UnitAccount.objects.filter(user__username="autoor", unit=unit).exists())

        # 开关打回「需要审核」后，新提交又变待审
        self.client.force_login(self.province)
        self.client.post(
            reverse("enrollment:screen-action", args=["xhsh_config", "config-save"]),
            {"newDw": "1", "oldDw": "0", "resetPwd": "0"},
        )
        other = User.objects.create_user("reg-new2", password="pw")
        self.client.force_login(other)
        self.client.post(
            reverse("enrollment:unit-register", args=["0"]),
            self._register_form(name="再交检测有限公司", pxzh="neworg2"),
        )
        sub2 = DwSubmit2.objects.get(applicant=other)
        self.assertEqual(sub2.zt, DwSubmit2.ZT_PENDING)

    def test_config_page_only_for_province(self):
        self.client.force_login(self.unit_user)
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhsh_config", "config-save"]),
            {"newDw": "0", "oldDw": "0", "resetPwd": "0"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(unit_apply.config_value(unit_apply.CONFIG_NEW_DW), "1")

    # ------------------------------------------------------------- 越权
    def test_org_and_city_cannot_review(self):
        sub = self._submit_new()
        city_group, _ = Group.objects.get_or_create(name="地市协会")
        city = User.objects.create_user("reg-city", password="pw")
        city.groups.add(city_group)
        CityAccount.objects.create(user=city, area_code="01", area_name="杭州")
        photo_url = reverse("enrollment:photo-review-decide", args=["xhsh_photoSh", self.photo.id, "pass"])
        for user in (self.unit_user, city):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self._review_url("xhsh_newDwSh", sub.id)).status_code, 403)
            self.assertEqual(self.client.get(reverse("enrollment:zhmm-review", args=["xhsh_config"])).status_code, 403)
            self.assertEqual(self.client.post(photo_url).status_code, 403)
        # 地市/省协会也不该看到机构侧的「单位信息与申请」
        self.client.force_login(city)
        self.assertEqual(self.client.get(reverse("enrollment:unit-home")).status_code, 403)
        self.photo.refresh_from_db()
        self.assertEqual(self.photo.zt, PxbmPhoto.ZT_PENDING)
        sub.refresh_from_db()
        self.assertEqual(sub.zt, DwSubmit2.ZT_PENDING)

    def test_change_request_is_scoped_to_own_unit(self):
        self.client.force_login(self.unit_user)
        resp = self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {
                "u_id": self.other_pxbm.id,
                "ty": ManEditSq.TY_EDIT,
                "reason": "改名字",
                "xm": "别人二",
            },
        )
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(ManEditSq.objects.exists())

    # ------------------------------------------------------- 照片审核写库
    def test_photo_decide_writes_zt_and_audit(self):
        self.client.force_login(self.province)
        pass_url = reverse("enrollment:photo-review-decide", args=["xhsh_photoSh", self.photo.id, "pass"])
        reject_url = reverse(
            "enrollment:photo-review-decide", args=["xhsh_photoSh", self.empty_photo.id, "reject"]
        )
        # GET 不能改状态
        self.assertEqual(self.client.get(pass_url).status_code, 403)
        self.assertEqual(self.client.post(pass_url).status_code, 302)
        self.assertEqual(self.client.post(reject_url).status_code, 302)

        self.photo.refresh_from_db()
        self.empty_photo.refresh_from_db()
        self.assertEqual(self.photo.zt, PxbmPhoto.ZT_PASSED)
        self.assertIsNotNone(self.photo.edit_t)
        self.assertEqual(self.empty_photo.zt, PxbmPhoto.ZT_REJECTED)

        log = AuditLog.objects.get(
            object_type=AuditLog.OBJECT_PHOTO,
            object_id=self.photo.id,
            action=AuditLog.ACTION_PHOTO_PASS,
        )
        self.assertEqual(log.to_state, PxbmPhoto.ZT_PASSED)
        self.assertEqual(log.actor_name, "reg-prov")

        image = self.client.get(
            reverse("enrollment:photo-review-image", args=["xhsh_photoSh", self.photo.id])
        )
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/jpeg")
        self.assertEqual(b"".join(image.streaming_content) if image.streaming else image.content, JPEG)
        missing = self.client.get(
            reverse("enrollment:photo-review-image", args=["xhsh_photoSh", self.empty_photo.id])
        )
        self.assertEqual(missing.status_code, 404)

    def test_photo_screen_shows_real_state_and_buttons(self):
        self.client.force_login(self.province)
        page = self.client.get(reverse("enrollment:screen", args=["xhsh_photoSh"]))
        self.assertContains(page, "张三")
        self.assertContains(page, "设为通过")
        self.assertContains(page, "设为不通过")
        self.assertContains(page, "/photo/photo-reg-1/image/")
        self.assertNotContains(page, "后端未实现")

    # --------------------------------------------- 人员修改申请审批后真落库
    def test_person_change_edit_applies_to_pxbm(self):
        self.client.force_login(self.unit_user)
        resp = self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {
                "u_id": self.pxbm.id,
                "ty": ManEditSq.TY_EDIT,
                "reason": "学历填错了",
                "contact": "13800000000",
                "xm": "张三丰",
                "xl": "本科",
            },
        )
        self.assertEqual(resp.status_code, 302)
        sq = ManEditSq.objects.get()
        self.assertEqual(sq.zt, ManEditSq.ZT_PENDING)
        self.assertEqual(sq.u_id, self.pxbm.u_id)
        self.assertEqual(ManEditSqField.objects.filter(fid=sq.id).count(), 2)

        self.client.force_login(self.province)
        url = reverse("enrollment:person-change-review", args=["xhsh_uEditDelSq", sq.id])
        page = self.client.get(url)
        self.assertContains(page, "张三丰")
        self.client.post(url, {"decision": "pass", "opinion": "核对无误"})

        self.pxbm.refresh_from_db()
        sq.refresh_from_db()
        self.assertEqual(self.pxbm.xm, "张三丰")
        self.assertEqual(self.pxbm.xl, "本科")
        self.assertEqual(sq.zt, ManEditSq.ZT_PASSED)
        self.assertEqual(sq.edited, "1")
        self.assertIsNotNone(sq.edit_t)
        self.assertEqual(ManEditSqField.objects.filter(fid=sq.id, is_ok="1").count(), 2)

        types = set(
            AuditLog.objects.filter(
                object_type=AuditLog.OBJECT_PERSON_CHANGE, object_id=sq.id
            ).values_list("action", flat=True)
        )
        self.assertIn(AuditLog.ACTION_SUBMIT, types)
        self.assertIn(AuditLog.ACTION_APPROVE, types)
        # 修改历史表能查到前后值
        history = unit_apply.change_history(self.pxbm)
        self.assertEqual(len(history), 1)
        old_values = {f.field_name: f.old_value for f in history[0]["fields"]}
        self.assertEqual(old_values["xm"], "张三")

    def test_person_change_delete_marks_only(self):
        self.client.force_login(self.unit_user)
        self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {"u_id": self.pxbm.id, "ty": ManEditSq.TY_DEL, "reason": "人员已离职"},
        )
        sq = ManEditSq.objects.get()
        self.assertEqual(ManEditSqField.objects.filter(fid=sq.id).count(), 0)
        self.client.force_login(self.province)
        self.client.post(
            reverse("enrollment:person-change-review", args=["xhsh_uEditDelSq", sq.id]),
            {"decision": "pass"},
        )
        self.pxbm.refresh_from_db()
        self.assertEqual(self.pxbm.del_flag, "1")
        self.assertIsNotNone(self.pxbm.del_at)
        self.assertTrue(PxbmRegistration.objects.filter(pk=self.pxbm.pk).exists(), "不物理删")
        self.assertNotIn(
            self.pxbm.pk, [p.pk for p in unit_apply.unit_people(UnitAccount.objects.get(user=self.unit_user))]
        )

    def test_person_change_reject_needs_reason_and_keeps_data(self):
        self.client.force_login(self.unit_user)
        self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {"u_id": self.pxbm.id, "ty": ManEditSq.TY_EDIT, "reason": "改姓名", "xm": "张三改"},
        )
        sq = ManEditSq.objects.get()
        self.client.force_login(self.province)
        url = reverse("enrollment:person-change-review", args=["xhsh_uEditDelSq", sq.id])
        self.client.post(url, {"decision": "reject", "opinion": ""})
        sq.refresh_from_db()
        self.assertEqual(sq.zt, ManEditSq.ZT_PENDING, "不批准必须填理由")
        self.client.post(url, {"decision": "reject", "opinion": "与身份证不符"})
        sq.refresh_from_db()
        self.pxbm.refresh_from_db()
        self.assertEqual(sq.zt, ManEditSq.ZT_REJECTED)
        self.assertEqual(sq.yy2, "与身份证不符")
        self.assertEqual(self.pxbm.xm, "张三")

    def test_empty_change_request_is_rejected(self):
        self.client.force_login(self.unit_user)
        resp = self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {"u_id": self.pxbm.id, "ty": ManEditSq.TY_EDIT, "reason": "改学历", "xl": "大专"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ManEditSq.objects.exists())

    # ---------------------------------------------------- 改密申请按配置走
    def test_password_reset_follows_config(self):
        self.client.force_login(self.unit_user)
        self.client.post(reverse("enrollment:unit-password"), {"mm": "NewPass123"})
        sq = DwZhmmSq2.objects.get()
        # 默认 zhmm_reset_sh=0：提交即生效
        self.assertEqual(sq.zt, DwZhmmSq2.ZT_PASSED)
        self.unit_user.refresh_from_db()
        self.assertTrue(self.unit_user.check_password("NewPass123"))

        ConfigPara.objects.update_or_create(
            code=unit_apply.CONFIG_RESET_PWD, defaults={"v": "1"}
        )
        self.client.force_login(self.unit_user)
        self.client.post(reverse("enrollment:unit-password"), {"mm": "Another123"})
        pending = DwZhmmSq2.objects.filter(zt=DwZhmmSq2.ZT_PENDING).get()
        self.unit_user.refresh_from_db()
        self.assertTrue(self.unit_user.check_password("NewPass123"), "待审时不能先改密码")

        self.client.force_login(self.province)
        page = self.client.get(reverse("enrollment:zhmm-review", args=["xhsh_config"]))
        self.assertContains(page, "reg-unit")
        self.client.post(
            reverse("enrollment:zhmm-review", args=["xhsh_config"]),
            {"pk": pending.pk, "decision": "pass", "opinion": "同意"},
        )
        pending.refresh_from_db()
        self.assertEqual(pending.zt, DwZhmmSq2.ZT_PASSED)
        self.unit_user.refresh_from_db()
        self.assertTrue(self.unit_user.check_password("Another123"))

    # ------------------------------------------------- 六栏页面读的是真数据
    def test_six_screens_read_real_rows(self):
        sub = self._submit_new()
        self.client.force_login(self.unit_user)
        self.client.post(
            reverse("enrollment:unit-person-change-new"),
            {"u_id": self.pxbm.id, "ty": ManEditSq.TY_EDIT, "reason": "改学历", "xl": "本科"},
        )
        self.client.force_login(self.province)
        new_dw = self.client.get(reverse("enrollment:screen", args=["xhsh_newDwSh"]))
        self.assertContains(new_dw, "新注册检测有限公司")
        self.assertContains(new_dw, "未审批")
        self.assertNotContains(new_dw, "后端未实现")

        edit_del = self.client.get(reverse("enrollment:screen", args=["xhsh_uEditDelSq"]))
        self.assertContains(edit_del, "注册检测有限公司")
        self.assertContains(edit_del, "学历")
        self.assertContains(edit_del, "修改申请")

        # 状态筛选真的生效
        filtered = self.client.get(
            reverse("enrollment:screen", args=["xhsh_newDwSh"]), {"state": "1"}
        )
        self.assertNotContains(filtered, "新注册检测有限公司")
        self.assertEqual(sub.zt, DwSubmit2.ZT_PENDING)




class UnitLibraryTests(TestCase):
    """单位人员库：添加/修改单位、添加/修改人员、科目锁定/撤销、导出、审计、越权。"""

    @classmethod
    def setUpTestData(cls):
        cls.province = User.objects.create_user("ul-prov", password="pw", is_staff=True)
        cls.unit = Unit.objects.create(
            dwid="dw-ul-1",
            name="单位库测试检测有限公司",
            area_code="01",
            area_name="杭州",
            address="杭州市测试路1号",
            tax_no="91330100TEST00001",
            lxr="张三",
            tel="057188880001",
            tel_move="13800000001",
            email="test@example.com",
            post_code="310000",
            is_member="0",
        )
        cls.unit_user = User.objects.create_user("ul-unit", password="pw")
        UnitAccount.objects.create(user=cls.unit_user, unit=cls.unit)
        city_group, _ = Group.objects.get_or_create(name="地市协会")
        cls.city = User.objects.create_user("ul-city", password="pw")
        cls.city.groups.add(city_group)
        CityAccount.objects.create(user=cls.city, area_code="01", area_name="杭州")

    def setUp(self):
        self.client.force_login(self.province)

    # ---- 单位 ----
    def test_unit_add_writes_unit_and_audit(self):
        data = {
            "name": "新添加检测有限公司",
            "area_code": "01",
            "address": "杭州市新路2号",
            "lxr": "李四",
            "tel": "057188880002",
            "tel_move": "13800000002",
            "email": "new@example.com",
            "tax_bh": "91330100TEST00002",
            "post_code": "310001",
            "yyzz": SimpleUploadedFile("yyzz.jpg", b"\xff\xd8\xff\xe0" + b"0" * 20, content_type="image/jpeg"),
        }
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-add"]), data
        )
        self.assertEqual(resp.status_code, 302)
        unit = Unit.objects.get(name="新添加检测有限公司")
        self.assertEqual(unit.area_name, "杭州")
        self.assertEqual(unit.lxr, "李四")
        self.assertTrue(unit.yyzz)
        audit = AuditLog.objects.filter(
            action=AuditLog.ACTION_UNIT_CREATE, object_id=unit.dwid
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.ip, "127.0.0.1")
        # 营业执照能查看
        lic = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-license"]),
            {"id": unit.dwid},
        )
        self.assertEqual(lic.status_code, 200)
        self.assertEqual(lic["Content-Type"], "image/jpeg")

    def test_unit_add_invalid_params_readable_error(self):
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-add"]),
            {"name": "", "area_code": "", "tel": "abc"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "请输入单位名称")
        self.assertNotIn(b"Traceback", resp.content)
        self.assertEqual(Unit.objects.filter(name="").count(), 0)

    def test_unit_edit_keeps_license_and_syncs_snapshots(self):
        self.unit.yyzz = b"\xff\xd8\xff\xe0old"
        self.unit.save()
        PxbmRegistration.objects.create(
            u_id="u-sync",
            dwid=self.unit.dwid,
            dwm=self.unit.name,
            area_code="01",
            area_name="杭州",
            xm="同步人",
            sfzhm="330101198001010011",
        )
        Man.objects.create(
            dwid=self.unit.dwid,
            xm="同步人",
            sfzhm="330101198001010011",
            area_code="01",
            is_jc="1",
        )
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-edit"]),
            {
                "id": self.unit.dwid,
                "name": "改名不生效",
                "area_code": "02",
                "address": "宁波市新地址",
                "lxr": "王五",
                "tel": "057488880002",
                "tel_move": "13800000003",
                "email": "edit@example.com",
                "tax_bh": "91330100TEST00001",
                "post_code": "315000",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.name, "单位库测试检测有限公司")
        self.assertEqual(self.unit.area_code, "02")
        self.assertEqual(self.unit.address, "宁波市新地址")
        self.assertEqual(bytes(self.unit.yyzz), b"\xff\xd8\xff\xe0old")
        self.assertEqual(
            Man.objects.filter(dwid=self.unit.dwid).first().area_code, "02"
        )
        self.assertEqual(PxbmRegistration.objects.get(u_id="u-sync").area_code, "02")
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_UNIT_EDIT, object_id=self.unit.dwid
            ).exists()
        )

    # ---- 人员 ----
    def _add_person(self, sfzhm="330101198001010011", xm="新人员"):
        return self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-add-man"]),
            {
                "dwid": self.unit.dwid,
                "xm": xm,
                "xb": "男",
                "sfzhm": sfzhm,
                "xl_code": "03",
                "xl_get_year": "2000",
                "xl_zy": "土木工程",
                "zc_code": "02",
                "zc_get_year": "2010",
                "zc_zy": "结构",
            },
        )

    def test_person_add_and_edit_with_history_and_audit(self):
        resp = self._add_person()
        self.assertEqual(resp.status_code, 302)
        man = Man.objects.get(sfzhm="330101198001010011")
        self.assertEqual(man.xm, "新人员")
        self.assertEqual(man.xl, "大学本科")
        self.assertEqual(man.dwid, self.unit.dwid)
        self.assertEqual(man.is_jc, "1")
        self.assertTrue(PxbmPhoto.objects.filter(pk=man.id, zt=PxbmPhoto.ZT_PASSED).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_MAN_CREATE, object_id=man.id
            ).exists()
        )
        # 同时存在的报名记录要跟着改
        reg = PxbmRegistration.objects.create(
            id=new_id(), u_id=man.id, xm="新人员", xb="男", sfzhm=man.sfzhm
        )
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-edit"]),
            {
                "id": man.id,
                "dwid": self.unit.dwid,
                "xm": "改名人员",
                "xb": "男",
                "sfzhm": "330101198001010011",
                "tel_move": "13900000009",
                "xl_code": "02",
                "xl_get_year": "2005",
                "xl_zy": "工程管理",
                "zc_code": "01",
                "zc_get_year": "2015",
                "zc_zy": "工民建",
            },
        )
        self.assertEqual(resp.status_code, 302)
        man.refresh_from_db()
        self.assertEqual(man.xm, "改名人员")
        self.assertEqual(man.tel_move, "13900000009")
        reg.refresh_from_db()
        self.assertEqual(reg.xm, "改名人员")
        hist = ManBaseinfoEditHi.objects.get(u_id=man.id)
        self.assertIn("xm:新人员", hist.old_nr)
        audit = AuditLog.objects.filter(
            action=AuditLog.ACTION_MAN_EDIT, object_id=man.id
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.detail["改前"]["xm"], "新人员")
        self.assertEqual(audit.detail["改后"]["xm"], "改名人员")
        self.assertEqual(audit.ip, "127.0.0.1")
        page = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-history"])
        )
        self.assertContains(page, "改名人员")
        self.assertContains(page, "xm:新人员")

    def test_person_add_invalid_sfzhm_readable(self):
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-add"]),
            {
                "dwm": self.unit.name,
                "xm": "错号",
                "xb": "男",
                "sfzhm": "123",
                "xl_code": "03",
                "xl_get_year": "2000",
                "xl_zy": "土木",
                "zc_code": "02",
                "zc_get_year": "2010",
                "zc_zy": "结构",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "身份证号")
        self.assertFalse(Man.objects.filter(xm="错号").exists())

    def test_lock_unlock_and_del_km_with_history(self):
        man = Man.objects.create(
            dwid=self.unit.dwid,
            xm="持证人员",
            xb="男",
            sfzhm="330101198001010022",
            area_code="01",
            is_jc="1",
            is_have_pxz="1",
        )
        km1 = ManKm.objects.create(u_id=man.id, dwid=man.dwid, kmcode="01", is_lock="0")
        km2 = ManKm.objects.create(u_id=man.id, dwid=man.dwid, kmcode="02", is_lock="0")
        # 锁定
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-lock"]),
            {"uid": man.id, "opType": "bat_lock", "v": "1", "ids": [km1.id, km2.id], "yy": "核查中"},
        )
        self.assertEqual(
            resp.status_code, 302, f"{dict(resp.headers)} {resp.content!r}"
        )
        km1.refresh_from_db()
        self.assertEqual(km1.is_lock, "1")
        self.assertEqual(ManLockKmHi.objects.filter(u_id=man.id, ty="1").count(), 1)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_KM_LOCK, object_id=man.id
            ).exists()
        )
        # 解锁
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-lock"]),
            {"uid": man.id, "opType": "bat_lock", "v": "0", "ids": [km1.id], "yy": "核查通过"},
        )
        self.assertEqual(resp.status_code, 302)
        km1.refresh_from_db()
        self.assertEqual(km1.is_lock, "0")
        self.assertEqual(ManLockKmHi.objects.filter(u_id=man.id).count(), 2)
        # 撤销：只打标记不物理删
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-unlock"]),
            {"uid": man.id, "opType": "bat_del", "ids": [km2.id], "yy": "重复科目"},
        )
        self.assertEqual(resp.status_code, 302)
        km2.refresh_from_db()
        self.assertEqual(km2.del_flag, "1")
        self.assertTrue(ManKm.objects.filter(pk=km2.id).exists())
        self.assertEqual(ManDelKmHi.objects.filter(u_id=man.id).count(), 1)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.ACTION_KM_DEL, object_id=man.id
            ).exists()
        )
        # 非法参数给可读中文错误，不 500
        bad = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-lock"]),
            {"uid": man.id, "opType": "bat_lock", "v": "1"},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertContains(bad, "请选择要锁定的科目", status_code=400)
        bad2 = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-lock"]),
            {"uid": man.id, "opType": "bat_lock", "v": "1", "ids": [km1.id], "yy": ""},
        )
        self.assertEqual(bad2.status_code, 400)
        self.assertContains(bad2, "请输入锁定", status_code=400)
        # 历史页面能查到
        page = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "km-lock-history"])
        )
        self.assertContains(page, "持证人员")
        page2 = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "km-del-history"])
        )
        self.assertContains(page2, "重复科目")

    # ---- 会员单位 / 导出 ----
    def test_member_add_export_filter_sync_valid_delete(self):
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-add"]),
            {"name": "单位库测试检测有限公司", "post_code": "310000", "area_code": "01"},
        )
        self.assertEqual(resp.status_code, 302)
        m1 = DwMember.objects.get(name="单位库测试检测有限公司")
        DwMember.objects.create(
            name="另一家会员", post_code="315000", area_code="02", area_name="宁波"
        )
        # 导出跟随筛选：dw 过滤后表头 + 1 行
        from openpyxl import load_workbook
        from io import BytesIO

        resp = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-export"]),
            {"dw": "单位库测试"},
        )
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(BytesIO(resp.content))
        ws = wb.active
        self.assertEqual(
            [ws.cell(1, i).value for i in range(1, 5)],
            ["地区", "邮编", "会员单位", "添加时间"],
        )
        self.assertEqual(ws.max_row, 2)
        self.assertEqual(ws.cell(2, 3).value, "单位库测试检测有限公司")
        # 同步全部（POST）+ 生效全部（POST）
        self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-sync-all"])
        )
        m1.refresh_from_db()
        self.assertEqual((m1.n, m1.n2, m1.dwid), (1, 1, self.unit.dwid))
        self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-valid-all"])
        )
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.is_member, "1")
        # 删除会员：打标记不物理删，且清会员标记
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-delete-row"]),
            {"id": m1.id},
        )
        self.assertEqual(resp.status_code, 302)
        m1.refresh_from_db()
        self.assertEqual(m1.del_flag, "1")
        self.assertTrue(DwMember.objects.filter(pk=m1.id).exists())
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.is_member, "0")

    def test_del4_calc_and_mark_delete(self):
        man = Man.objects.create(
            dwid=self.unit.dwid,
            xm="可删人员",
            xb="女",
            sfzhm="330101198001010033",
            area_code="01",
            is_jc="1",
            is_have_pxz="0",
        )
        man2 = Man.objects.create(
            dwid=self.unit.dwid,
            xm="有证人员",
            xb="男",
            sfzhm="330101198001010044",
            area_code="01",
            is_jc="1",
            is_have_pxz="1",
            pxzxh=1,
        )
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_del4ClassMan", "del4-calc"])
        )
        self.assertEqual(resp.status_code, 302)
        man.refresh_from_db()
        man2.refresh_from_db()
        self.assertEqual(man.is_may_del, "1")
        self.assertEqual(man2.is_may_del, "0")
        resp = self.client.post(
            reverse("enrollment:screen-action", args=["xhdwu_del4ClassMan", "del4-del"]),
            {"uids": [man.id]},
        )
        self.assertEqual(resp.status_code, 302)
        man.refresh_from_db()
        self.assertEqual(man.del_flag, "1")
        self.assertTrue(Man.objects.filter(pk=man.id).exists())
        self.assertTrue(
            AuditLog.objects.filter(action=AuditLog.ACTION_DEL4_DEL, object_id=man.id).exists()
        )

    def test_pages_render_with_man_and_actions(self):
        man = Man.objects.create(
            dwid=self.unit.dwid,
            xm="页面人员",
            xb="女",
            sfzhm="330101198501010028",
            area_code="01",
            is_jc="1",
            is_have_pxz="1",
            pxzxh=12,
        )
        for key in ("xhdwu_dwGl", "xhdwu_manGl", "xhdwu_memberDwGl", "xhdwu_del4ClassMan"):
            resp = self.client.get(reverse("enrollment:screen", args=[key]))
            self.assertEqual(resp.status_code, 200, key)
            self.assertNotContains(resp, "后端未实现", msg_prefix=key)
        page = self.client.get(reverse("enrollment:screen", args=["xhdwu_manGl"]))
        self.assertContains(page, "页面人员")
        self.assertContains(page, f"?id={man.id}")
        for action in ("man-pxz", "man-hgz", "man-lock", "man-unlock"):
            resp = self.client.get(
                reverse("enrollment:screen-action", args=["xhdwu_manGl", action]),
                {"id": man.id, "uid": man.id},
            )
            self.assertEqual(resp.status_code, 200, action)

    # ---- 权限 / CSRF / 非法参数 ----
    def test_other_roles_403_on_write_actions(self):
        urls = [
            ("xhdwu_dwGl", "dw-add"),
            ("xhdwu_manGl", "man-add"),
            ("xhdwu_memberDwGl", "member-add"),
            ("xhdwu_del4ClassMan", "del4-calc"),
        ]
        for user in (self.unit_user, self.city):
            self.client.force_login(user)
            for key, action in urls:
                resp = self.client.post(
                    reverse("enrollment:screen-action", args=[key, action]), {}
                )
                self.assertEqual(resp.status_code, 403, (user.username, key, action))

    def test_csrf_required_and_get_write_rejected(self):
        from django.test import Client

        c = Client(enforce_csrf_checks=True)
        c.force_login(self.province)
        resp = c.post(
            reverse("enrollment:screen-action", args=["xhdwu_dwGl", "dw-add"]),
            {"name": "无令牌单位", "area_code": "01"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(Unit.objects.filter(name="无令牌单位").exists())
        # GET 直接打写动作（sync-all）不改变数据
        resp = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_memberDwGl", "member-valid-all"])
        )
        self.assertIn(resp.status_code, (403, 405))

    def test_invalid_ids_give_readable_errors_not_500(self):
        for key, action in [
            ("xhdwu_dwGl", "dw-edit"),
            ("xhdwu_dwGl", "dw-license"),
            ("xhdwu_manGl", "man-edit"),
            ("xhdwu_manGl", "man-lock"),
            ("xhdwu_memberDwGl", "member-edit"),
        ]:
            resp = self.client.get(
                reverse("enrollment:screen-action", args=[key, action])
            )
            self.assertIn(resp.status_code, (400, 404), (key, action))
            self.assertNotIn(b"Traceback", resp.content)
        resp = self.client.get(
            reverse("enrollment:screen-action", args=["xhdwu_manGl", "man-edit"]),
            {"id": "not-exist"},
        )
        self.assertEqual(resp.status_code, 404)
        self.assertContains(resp, "人员不存在", status_code=404)


class CaseSensitiveAccountTests(TestCase):
    """用户名区分大小写：与老库 Oracle 的二进制比较一致。

    `auth_user.username` 是 `utf8mb4_bin`（迁移 0023），所以 `ZSJC` 与 `zsjc` 是两个账号，
    各自能登、错大小写登不进；链路上不许加 `iexact` / `lower()` 之类的大小写兜底。
    """

    def setUp(self):
        self.upper = User.objects.create_user("ZSJC", password="pw-upper")
        self.lower = User.objects.create_user("zsjc", password="pw-lower")

    def test_case_variants_are_two_accounts(self):
        self.assertNotEqual(self.upper.pk, self.lower.pk)
        self.assertEqual(User.objects.filter(username="ZSJC").count(), 1)
        self.assertEqual(User.objects.filter(username="zsjc").count(), 1)

    def test_each_case_logs_in_with_own_password(self):
        self.assertEqual(authenticate(username="ZSJC", password="pw-upper").pk, self.upper.pk)
        self.assertEqual(authenticate(username="zsjc", password="pw-lower").pk, self.lower.pk)

    def test_wrong_case_cannot_log_in(self):
        self.assertIsNone(authenticate(username="ZsJc", password="pw-upper"))
        self.assertIsNone(authenticate(username="ZsJc", password="pw-lower"))
        # 换口令也不行：错大小写就是另一个账号
        self.assertIsNone(authenticate(username="ZSJC", password="pw-lower"))

    def test_login_view_rejects_wrong_case(self):
        resp = self.client.post(
            reverse("login"), {"username": "Zsjc", "password": "pw-upper"}
        )
        self.assertEqual(resp.status_code, 200)  # 留在登录页，未登录成功
        self.assertNotIn("_auth_user_id", self.client.session)
        resp = self.client.post(reverse("login"), {"username": "ZSJC", "password": "pw-upper"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.upper.pk)
