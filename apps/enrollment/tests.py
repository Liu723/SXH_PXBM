"""M4 第一段（报名 → 审核）与第二段（编班 → 考试计划 → 成绩）最小用例。

覆盖：完整闭环、审核前置校验、退回后改再提交、跨单位越权、机构越权进审核台、
编班科目/批次校验、培训登记、考试计划编号、成绩结论落库与不可重复合格。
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
    ExamPlan,
    KsglKscjPxz,
    KsglKscc,
    Material,
    PxbmBatch,
    PxbmClass,
    PxbmPhoto,
    PxbmRegistration,
    ReviewRecord,
    UnitAccount,
    new_id,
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
