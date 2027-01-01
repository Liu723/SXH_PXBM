from django.urls import path

from . import unit_apply, views

app_name = "enrollment"

urlpatterns = [
    # 协会侧（先匹配字面量，别被 <pk> 吞掉）
    path("review/", views.review_list, name="review-list"),
    path("review/<str:pk>/", views.review_detail, name="review-detail"),
    path("review/<str:pk>/decide/", views.review_decide, name="review-decide"),
    path("review/<str:pk>/delete/", views.review_delete, name="review-delete"),
    path(
        "review/<str:pk>/materials/<str:mid>/decide/",
        views.review_material_decide,
        name="review-material-decide",
    ),
    path("review/<str:pk>/photo/decide/", views.review_photo_decide, name="review-photo-decide"),
    # 培训编班 / 考试计划 / 成绩（M4 第二段）
    path("classes/", views.class_list, name="class-list"),
    path("classes/<str:pk>/", views.class_detail, name="class-detail"),
    path("classes/<str:pk>/assign/", views.class_assign, name="class-assign"),
    path("classes/<str:pk>/trained/", views.class_mark_trained, name="class-trained"),
    path("classes/<str:pk>/delete/", views.class_delete, name="class-delete"),
    path("exams/", views.exam_list, name="exam-list"),
    path("exams/<str:pk>/", views.exam_detail, name="exam-detail"),
    path("exams/<str:pk>/score/", views.score_record, name="score-record"),
    path("exams/<str:pk>/delete/", views.exam_plan_delete, name="exam-plan-delete"),
    # 实操承诺申请（M4 第三段）
    path("promises/review/", views.promise_review_list, name="promise-review-list"),
    path("promises/review/<str:pk>/decide/", views.promise_decide, name="promise-decide"),
    path("promises/", views.promise_list, name="promise-list"),
    path("promises/new/", views.promise_create, name="promise-create"),
    path("promises/<str:pk>/", views.promise_detail, name="promise-detail"),
    path("promises/<str:pk>/submit/", views.promise_submit, name="promise-submit"),
    path("promises/<str:pk>/materials/", views.promise_material_upload, name="promise-material"),
    path(
        "promises/<str:pk>/materials/<str:mid>/file/",
        views.promise_material_file,
        name="promise-material-file",
    ),
    # 承诺人员公示
    path("publicity/", views.publicity_list, name="publicity-list"),
    path("publicity/generate/", views.publicity_generate, name="publicity-generate"),
    path("publicity/<str:pk>/", views.publicity_detail, name="publicity-detail"),
    path("publicity/<str:pk>/start/", views.publicity_start, name="publicity-start"),
    path("publicity/<str:pk>/confirm/", views.publicity_confirm, name="publicity-confirm"),
    path("publicity/<str:pk>/export/", views.publicity_export, name="publicity-export"),
    # 证书台账与发证（M5）：字面量路由必须在 <str:pk>/ 之前
    path("certs/", views.cert_list, name="cert-list"),
    path("certs/pre-issue/", views.cert_pre_issue, name="cert-pre-issue"),
    path("certs/issue/", views.cert_issue, name="cert-issue"),
    path("certs/renew/", views.cert_renew, name="cert-renew"),
    path("certs/regenerate/", views.cert_regenerate, name="cert-regenerate"),
    # 变更记录台账（M7）：同样必须在 <str:hgz_no>/ 之前
    path("certs/changes/", views.cert_changes, name="cert-changes"),
    path("certs/changes/new/", views.cert_change_create, name="cert-change-create"),
    path("certs/changes/import/", views.cert_change_import, name="cert-change-import"),
    path("certs/<str:hgz_no>/revoke/", views.cert_revoke, name="cert-revoke"),
    path("certs/<str:hgz_no>/", views.cert_detail, name="cert-detail"),
    # 本地演练后端的证书 PDF 直出（OSS 配置下由对象存储给预签名地址）
    path("cert-pdf/<str:sfzhm>/", views.cert_pdf_file, name="cert-pdf"),
    # 证书查验页（扫码页，公开）
    path("verify/<str:hgz_no>/", views.cert_verify, name="cert-verify"),
    # 实操考核与结果公示（M6）：字面量路由同样要在 <str:pk>/ 之前
    path("op-scores/", views.op_scores, name="op-scores"),
    path("op-retakes/", views.op_retakes, name="op-retakes"),
    path("op-review/", views.op_review, name="op-review"),
    path("op-publicity/", views.op_publicities, name="op-publicities"),
    path("op-publicity/<str:pk>/", views.op_publicity_detail, name="op-publicity-detail"),
    path("op-publicity/<str:pk>/start/", views.op_publicity_start, name="op-publicity-start"),
    path("op-publicity/<str:pk>/confirm/", views.op_publicity_confirm, name="op-publicity-confirm"),
    path("op-recalls/", views.op_recalls, name="op-recalls"),
    path("op-recalls/<str:pk>/revoke/", views.op_recall_execute, name="op-recall-execute"),
    # 继续教育批次与一键批量换证（M8）：字面量路由同样要在 <str:pk>/ 之前
    path("edu/", views.edu_batches, name="edu-batches"),
    path("edu/create/", views.edu_batch_create, name="edu-batch-create"),
    path("edu/tasks/<str:pk>/", views.edu_task, name="edu-task"),
    path("edu/tasks/<str:pk>/retry/", views.edu_task_retry, name="edu-task-retry"),
    path("edu/<str:pk>/", views.edu_batch_detail, name="edu-batch-detail"),
    path("edu/<str:pk>/state/", views.edu_batch_state, name="edu-batch-state"),
    path("edu/<str:pk>/enroll/", views.edu_enroll, name="edu-enroll"),
    path("edu/<str:pk>/result/", views.edu_result, name="edu-result"),
    path("edu/<str:pk>/run/", views.edu_run, name="edu-run"),
    # 报名数据导出（E1：预填 xlsx，省协会/地市/机构三端按角色收敛）
    path("exports/registration/", views.export_registration, name="export-registration"),
    # 机构侧
    path("", views.my_applications, name="my-list"),
    path("new/", views.application_create, name="create"),
    # 老系统有、本期未实现的栏目占位页（step 取自老 JSP）
    path("todo/<str:step>/", views.todo_page, name="todo"),
    # 注册审核六栏的后端（配置保存、审批、照片通道、人员修改申请）
    path(
        "screens/<str:key>/license/<str:pk>/",
        unit_apply.registration_license,
        name="registration-license",
    ),
    path(
        "screens/<str:key>/photo/<str:pk>/image/",
        unit_apply.photo_image,
        name="photo-review-image",
    ),
    path(
        "screens/<str:key>/photo/<str:pk>/<str:decision>/",
        unit_apply.photo_decide,
        name="photo-review-decide",
    ),
    path(
        "screens/<str:key>/unit-review/<str:pk>/",
        unit_apply.review_registration,
        name="unit-registration-review",
    ),
    path(
        "screens/<str:key>/person-review/<str:pk>/",
        unit_apply.review_person_change,
        name="person-change-review",
    ),
    path("screens/<str:key>/zhmm/", unit_apply.zhmm_review, name="zhmm-review"),
    # 机构侧：单位信息与各类申请（新系统补充的入口，菜单里标「新增」）
    path("unit/", unit_apply.unit_home, name="unit-home"),
    path("unit/register/<str:ty>/", unit_apply.unit_register, name="unit-register"),
    path("unit/password/", unit_apply.unit_password, name="unit-password"),
    path("unit/person-change/", unit_apply.unit_person_change, name="unit-person-change"),
    path("unit/person-change/new/", unit_apply.unit_person_change_new, name="unit-person-change-new"),
    # 按老系统截图复刻的栏目页（规格在 screens.py），动作未实现的落到说明页
    path("screens/<str:key>/", views.screen_page, name="screen"),
    path("screens/<str:key>/<str:action>/", views.screen_action, name="screen-action"),
    path("<str:pk>/", views.application_detail, name="detail"),
    path("<str:pk>/edit/", views.application_edit, name="edit"),
    path("<str:pk>/delete/", views.application_delete, name="delete"),
    path("<str:pk>/submit/", views.application_submit, name="submit"),
    path("<str:pk>/photo/", views.photo_upload, name="photo-upload"),
    path("<str:pk>/photo/file/", views.photo_file, name="photo-file"),
    path("<str:pk>/materials/", views.material_upload, name="material-upload"),
    path("<str:pk>/materials/<str:mid>/file/", views.material_file, name="material-file"),
]
