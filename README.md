# SXH_PXBM 培训报名系统

浙江省工程建设质量管理协会培训报名系统的重构工程。当前为 **M1-3 工程骨架**：可启动、可连库、可冒烟，业务模块按方案 §2.1 逐个追加。

- 方案依据：《培训报名系统重构方案-V1.1》§3（RDS 接入）、§8（代码托管与工程流程）
- 技术栈：**Django 5.2 LTS** + **MySQL 8.0（阿里云 RDS `rm-bp1493yge6578brt0`）**，驱动走 **PyMySQL + cryptography**
- 运行时：Python 3.12（Django 5.2 支持 3.10–3.13，本地统一 3.12），无前端构建链，静态文件原生

## 目录结构

```
SXH_PXBM/
├── manage.py                  # 入口，默认 config.settings.dev
├── config/
│   ├── __init__.py            # 注册 PyMySQL 为 MySQLdb
│   ├── settings/
│   │   ├── base.py            # 公共配置；数据库全部读环境变量
│   │   ├── dev.py             # 本地开发（DEBUG=True）
│   │   └── prod.py            # 生产（缺 SECRET_KEY/DB_PASSWORD 直接启动失败）
│   ├── urls.py                # 根路由：admin + platform
│   ├── wsgi.py / asgi.py
├── apps/
│   ├── platform/              # 平台基础：健康检查（后续 region/账号/审计落这里）
│   │   ├── views.py           # /healthz、/healthz/live
│   │   └── urls.py
│   ├── legacy/                # 老库镜像 ETL：legacy_row / legacy_blob / legacy_etl_state
│   └── archive/               # 老证书只读查询：legacy_certificate 读模型 + 查询页 + 导出
├── deploy/
│   └── gunicorn.conf.py       # 3 worker，绑 127.0.0.1:8081
├── requirements.txt           # 依赖锁版本
├── requirements-etl.txt       # ETL 额外依赖（oracledb，仅本机跑 ETL 时装）
├── .env.example               # 环境变量模板（复制成 .env，.env 不入 Git）
└── .gitignore
```

后续按方案追加 `catalog / enrollment / theory / zkz / promise / assess / certificate / archive / compat / bridge / ops`，均放在 `apps/` 下。

## 环境变量

| 变量 | 说明 | 本地默认 |
|---|---|---|
| `DJANGO_SETTINGS_MODULE` | 配置模块 | `config.settings.dev` |
| `DJANGO_SECRET_KEY` | SECRET_KEY（生产必填） | 开发占位值 |
| `DJANGO_ALLOWED_HOSTS` | 逗号分隔（生产必填） | `127.0.0.1,localhost` |
| `DB_HOST` | 数据库地址 | `127.0.0.1` |
| `DB_PORT` | 数据库端口 | `13306`（SSH 隧道） |
| `DB_NAME` | 库名 | `.env.example` 里填演练库 `sxh_pxbm_rehearsal` |
| `DB_USER` | 账号 | `pxbm_app` |
| `DB_PASSWORD` | 口令（**绝不入库**） | 空 |
| `DB_CONN_MAX_AGE` | 连接复用秒数 | `60` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | 生产 CSRF 白名单，逗号分隔 | 空 |

连接参数已在 `base.py` 固定：`charset=utf8mb4`、`isolation_level=read committed`、`USE_TZ=True`（库内存 UTC，展示 `Asia/Shanghai`）。**`sql_mode` 与排序规则均跟随 RDS 实例默认，连接侧不再下发 `init_command`**——实例已含 `STRICT_TRANS_TABLES` / `ONLY_FULL_GROUP_BY` 等 6 项，应用覆盖反而会丢掉保护（M1 实测）。代码里不写 `COLLATE`。

## 本地启动（Windows / macOS / Linux 通用）

### 1. 起 SSH 隧道

RDS 未开外网地址，本地必须经省协会跳板转发：

```bash
ssh -N -L 13306:rm-bp1493yge6578brt0.mysql.rds.aliyuncs.com:3306 root@121.43.210.193
```

保持该终端常开；验证（只读，不写任何数据）：

```bash
mysql -h 127.0.0.1 -P 13306 -u pxbm_app -p -e "SELECT 1;"
```

> 端口被占用时改隧道本地端口，并同步改 `.env` 里的 `DB_PORT`。隧道只做本机端口转发，**不改 RDS 白名单、不开公网**。

### 2. 装依赖

```powershell
cd E:\AI\SXH_PXBM
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Linux / macOS 用 `source .venv/bin/activate` 后 `pip install -r requirements.txt`。

跑老库镜像 ETL（`manage.py legacy_etl`）需额外安装 `requirements-etl.txt`：`pip install -r requirements-etl.txt`。该文件只有 `oracledb`，刻意不并入 `requirements.txt`，生产不装。

### 3. 配环境

```powershell
Copy-Item .env.example .env
# 打开 .env，填 DB_PASSWORD；DB_NAME 本地保持演练库，不要填生产库 sxh_pxbm
```

### 4. 启动

```powershell
.\.venv\Scripts\python.exe manage.py check --database default
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

浏览器访问 `http://127.0.0.1:8000/healthz`：

- 200 且 `{"status":"ok","checks":{"db":"ok"}}`：Django 与 RDS 链路都通
- 503 且 `checks.db` 有错误类型：Django 正常、数据库不可用（多为隧道没起或口令错）

## 老证书查询（M2）

入口 `/archive/legacy-certs/`，**仅后台管理员**（`is_staff`，未登录跳 admin 登录），不对外。

数据链路：`legacy_row` + `legacy_blob`（照片外置文件）→ 读模型 `legacy_certificate`。页面请求只查读模型（约 7.9 万行 + 索引），不在请求里扫 staging 的 JSON。

读模型覆盖**老库三代**（宜搭 2024 后新合格证不接）：

| 代际 | `cert_generation` | 数据来源 | 证号 | 条数 | 发证/换证 | 专业类别 | 变更/补办 | 照片 |
|---|---|---|---|---|---|---|---|---|
| 旧合格证 2007–2017 | `hgz_legacy` | `HGZ_INFO` | `HGZ_BH`（9 位，无培训证号） | 36,619 | `FZRQ` / 无换证日期 | `KMM` | 源表无变更结构 → 无变更 | 无 |
| 上岗证（2019 前） | `sgz` | `SGZ_DY_HI` + `SGZ_DY_PAGE1~4` | `MAN.SGZ_BH`（回退 `PAGE1.ZH`） | 19,275 | `PAGE1.FZRQ` / `PAGE1.HZRQ` | `PAGE2.FD1` | `PAGE3` 四组变更 + `PAGE4` 事项（按人归并） | 无 |
| 培训证 2019–2024 | `pxz` | `PXZ_INFO` | `PXZZH` | 23,375 | `FZRQ` / `HZRQ` | `KMM1` | `CHANGE1..6` + 变更台账 | 有（23,309） |
| 宜搭新合格证 2024 后 | —（不接） | 宜搭 | — | — | — | — | — | — |

- **唯一约束为 `(cert_generation, cert_no, id_card)`**：三代号段互不相通、不能跨代唯一；老库存在「不同人共用同一证号」，故只在**同代+同证号+同身份证**时才去重（保留发证日期最新、同日取源 ROWID 较大者），不同人的重号全部保留，并在页面与导出中标注「该证号在源库存在多人共用」
- 证号为空的行用 `HGZ_INFO#<ROWID>` 兜底入模（当前 1 条：`HGZ_INFO#AAAli4AAFAAA1/fAAD`，郑志钢）
- **默认视图 = 上岗证 + 培训证**（沿用老系统人员库习惯）；旧合格证需在「证书版本」勾选或选「全部」；结果按代分组，**同一人最新一代加粗**
- 上岗证的 `PAGE1` 与 `PAGE3/PAGE4` 的 `ID` 分属不同打印批次（两者与 `HI.ID` 的交集几乎不相交），故证面按 `ID` 取、变更/科目按人（`PAGE*.ID -> HI.U_ID -> MAN.ID`）归并

构建读模型（**只在演练库/本地库执行**，命令会拒绝在 `sxh_pxbm` 上跑）：

```powershell
.\.venv\Scripts\python.exe manage.py legacy_cert_build              # 全量重建（先清空读模型）
.\.venv\Scripts\python.exe manage.py legacy_cert_build --dry-run    # 只看来源行数
.\.venv\Scripts\python.exe manage.py legacy_cert_build --limit 200  # 小样本试跑
```

能力与口径：

- 筛选：证书版本（多选：旧合格证 / 上岗证 / 培训证 / 全部）、地区、年度次、单位（模糊）、姓名（模糊）、身份证（模糊）、流水号区间、变更类型、打印状态
- 结果：照片缩略、证书版本、证书编号、姓名/性别、身份证、单位、地区、上岗证号、流水号、年度次、发证/换证日期、专业类别、变更、打印
- 导出：`导出 Excel` / `按地区分表导出`（xlsx，单次上限 5 万行，含「证书版本」「证号共用」列）
- 流水号 = `PXZ_INFO.XH`（仅培训证有）；年度次 = `YYYY_DJC`；发证/换证日期统一解析中文日期（`HZRQ` 的字面量 `null` 已归一为空）
- 变更类型**沿用老系统口径**（`ks2/WEB-INF/jsp/xhchange/changeSq.jsp`、`changeGl.jsp`、`dyPxzForChange.jsp`），对照关系见下表
- 打印状态：培训证取 `SGZ_DY_HI.IS_DY`（按人归并）、上岗证取自身 `IS_DY`、旧合格证无打印台账 → 无记录——**整体口径待业务确认**
- **只查信息，不生成、不下载 PDF**；照片通过 `/archive/legacy-certs/<id>/photo/` 从 `LEGACY_BLOB_DIR` 读取（默认仓库下 `_legacy_blobs/`，可用环境变量覆盖）

**变更类型对照（老系统 `xhchange` 枚举 → 本页展示）**

| 老系统枚举码 | 老系统页面标签 | 本页展示 | 本页数据来源 |
|---|---|---|---|
| `man` | 人员流动 | 人员流动 | 培训证：`CHANGE_EXPORT_SGZ.CTY`（台账缺失时按文本推定）；上岗证：`PAGE3` 含「工作单位变更」/`PAGE4` 事项 |
| `man2` | 人员流动（换证） | 人员流动（换证） | Oracle 存量数据无此取值，当前 0 条 |
| `dw` | 单位整体变更 | 单位整体变更 | 培训证同上；上岗证：`PAGE3/PAGE4` 含「整体更名/单位整体变更」 |
| `dw2` | 单位整体变更（换证） | 单位整体变更（换证） | Oracle 存量数据无此取值，当前 0 条 |
| `bb` | 遗失补办 | 遗失补办 | 培训证取台账；上岗证：`PAGE3/PAGE4` 文本含「补办」 |
| `ps` | 破损换新 | 破损换新 | Oracle 存量数据无此取值，当前 0 条 |
| —（无变更记录） | 老系统无此分类 | 无变更 | 台账/变更页均无记录的证书 |

> 说明：老系统把「换证」作为 `man/dw` 的变体（打印页 `ty=man2/dw2`），`ps` 破损换新仅见于申请页选项；
> 这三类在 Oracle 存量数据里均无对应记录，故筛选项只列出库中实际存在的取值，一旦 ETL 抽到相应数据会自动出现。
> `CHANGE_SQ.CHANGE_TY` 实测分布：`man` 11,812 / `dw` 1,972 / `bb` 20。旧合格证 `HGZ_INFO` 无 `CTY` 列，统一记「无变更」。

**口径核对：原始行 vs 入模行（2026-12-28）**

| 代际 | 原始行 | 入模（现行） | 跳过（现行） | 说明 |
|---|---|---|---|---|
| 旧合格证 `hgz_legacy` | 36,622（`HGZ_INFO`） | **36,619** | **3** | 仅同一人同证号的重复行被去重；1 条空证号已用 `HGZ_INFO#<ROWID>` 兜底入模；113 条不同人重号全部保留 |
| 上岗证 `sgz` | 33,151（`SGZ_DY_HI` 打印任务行） | **19,275** | **13,876** | 缺 `PAGE1` 证面页 13,691；同一人多条打印任务 185；不同人共用证号 3 已保留（如 `019246` 李志祯/刘蓉） |
| 培训证 `pxz` | 23,375（`PXZ_INFO`） | 23,375 | 0 | — |
| **合计** | — | **79,269** | — | 旧合格证 36,619 + 上岗证 19,275 + 培训证 23,375 |

> 早期按 `(cert_generation, cert_no)` 唯一时旧合格证只有 36,505 条，差额 117 = 113 条不同人重号（被静默压掉）+ 3 条同一人重复 + 1 条空证号。
> 现已改为 `(cert_generation, cert_no, id_card)` 唯一 + 空证号兜底，**113 条不同人的证已全部回到读模型**，只丢同一人的 3 条重复行。
> 上岗证同样有 3 个证号是不同人共用（`019246` 李志祯/刘蓉、`019234` 胡浙安/雷江林、`012556` 两个不同身份证的郑媛媛），一并保留，因此总数是 79,269（比先按「只影响旧合格证」估的 79,266 多 3 条）。

旧合格证重号样例（114 个 `HGZ_BH` 重号、230 行，其中 224 行是「双方身份证都非空且不同」；现两条都保留，页面标注「多人共用」）：

| `HGZ_BH` | 人员 A | 人员 B |
|---|---|---|
| `02010021` | 裘雷 3302\*\*\*\*0013 建筑工程材料见证取样检测（宁波工程学院建工试验室） | 胡国锋 3301\*\*\*\*0017 建筑工程室内空气质量检测（慈溪市建设工程质量检测中心） |
| `01010001` | 郭朝福 3308\*\*\*\*0891 建筑工程材料见证取样检测（富阳市求实市政工程质量检测室） | 朱建军 3301\*\*\*\*0058 建筑工程室内空气质量检测（杭州市建筑工程质量检测中心） |
| `06010007` | 郭印 1490\*\*\*\*0917 建设工程地基基础检测（浙江应用地质研究所） | 柳惠斌 3305\*\*\*\*4756 建筑工程材料见证取样检测（湖州市质监站检测中心） |
| `06010043` | 徐建华 3305\*\*\*\*6939 建筑工程材料见证取样检测（湖州金钉子商品混凝土有限公司） | 谷盈葛 3303\*\*\*\*1214 建设工程地基基础检测（浙江公路机械技工学校） |
| `04010018` | 李苗英 3306\*\*\*\*0021 建筑工程材料见证取样检测（上虞市方兴建设工程检测有限公司） | 钱雯雯 3306\*\*\*\*0021 建筑工程室内空气质量检测（上虞市建筑工程质量检测中心） |

去重规则：同代+同证号+同身份证时保留发证日期更新的一条（同日取源 ROWID 较大者）；这 114 组里只有 3 组发证日期齐全，其余发证日期为空。

其他需知情的口径：上岗证有 127 行因人员库 `MAN` 无该人（`MAN.ID` 未命中）改用 `PAGE1.ZH` 兜底证号与地区，未丢弃；培训证 64 行源数据姓名为空仍入模（列表显示空姓名）；源库姓名中带全角/半角填充空格（如「裘  雷」），按姓名模糊查询时需按原样输入或改用身份证。

## 老系统 SOAP 兼容层（M3，进行中）

单位端老客户端仍调用 `SgzData`，M3 用 spyne 复刻契约，端点：`POST /api/v1/association/soap`（无尾斜杠，`?wsdl` 可看契约）。

| 方法 | 状态 | 数据源 |
|---|---|---|
| `getMansByDwmWithXml` | 已接 | 老库 `DW.NAME` → `MAN`（人员）+ `PXZ_INFO.KMM1`（科目） |
| `getMansPage` | 已接 | 同上，按 `MAN.ID` 固定 200 人/页 |
| `getMansByPageIndex` | 已接 | 同上，带 `fzdw` 与 `dw/fz` |
| `manPxzAndKmsInfo` | 已接 | 宜搭只读接口（合格证 `FORM-8D65…` + 报名信息 `FORM-DEB4…`），科目判定见 `apps/compat/kms.py` |

报文本体：外层 escape（不用 CDATA），内层 `encoding="GBK"`；人员类根元素 `<response>`（`retCode`/`rec`），人员证类根元素 `<xml>`（`code=ok|err`）。

- 老客户端口令固定 `userid` + 32 位 md5，新系统只从环境变量读（`COMPAT_SOAP_USER` / `COMPAT_SOAP_PASSWORD_HASH`），未配置一律按「用户名或密码错误」拒绝
- 宜搭凭据（`COMPAT_YIDA_APP_KEY/SECRET/SYSTEM_TOKEN/APP_TYPE`）缺任意一项时该接口返回 200 + `服务暂不可用`，其余三个方法不受影响
- golden 语料 `apps/compat/tests/golden/g01..g10`：G01/G02/G04/G05/G06/G07/G09 为 2026-12-29 线上实采真实回包，**含真实姓名/身份证/手机号，未入库**（`.git/info/exclude` 屏蔽）
- 逐字比对 10/10 全开（manPxz 用 golden 里的真实宜搭子表行回放数据源，不联网）；G04 是「三科目 A/B 全部已撤证 → `kms` 整段不输出且仍 `code=ok`」
- 撤证口径：落在 8D65 科目子表 `tableField_lolhb68u` 的 A 类 `selectField_lzqrty1n` / B 类 `selectField_lzqrty1o`，主表状态字段没有「已撤证」；老服务 `views.py` 只读 8D65（L71/L213/L263/L292）与报名信息表单，不读 D943 科目表
- 性能：`legacy_row.payload` 无索引，首次装载 `MAN` 6.4 万行约 11–14 秒，之后走进程内 TTL 缓存（`COMPAT_CACHE_TTL`，默认 300 秒），实测二次调用 0.02 秒；宜搭查询同样按身份证做 300 秒缓存

## 培训报名：机构填报 → 协会办理审核（M4 第一段）

入口 `/enroll/`，登录入口 `/accounts/login/`（机构与协会共用；登出 `/accounts/logout/`）。

**表结构（兼容优先：核心域老表 1:1 + 外围新表）**

| 表 | 性质 | 说明 |
|---|---|---|
| `pxbm` | 老表 1:1 | 53 列，列名/宽度/枚举照抄 Oracle `SGZ2.PXBM`（2026-12-29 只读导出数据字典），新系统只写报名核心列 |
| `pxbm_photo` | 老表 1:1 | 12 列，主键即人员 `u_id`，一人一张照片；`zt` 0=未审核 / 1=通过 / 2=不通过 |
| `pxbm_yyyy` | 老表 1:1 | 11 列，培训报名年（批次）；机构填报时选批次，`mid` 回填到 `pxbm` |
| `enroll_application` | 新表 | 与 `pxbm` 一行 1:1：状态机、退回次数、公示状态、`cert_state`/`cert_no`（M5 发证动作位，本段恒为未发证/空号） |
| `enroll_material` | 新表 | 照片以外的证明材料（学历/职称/工作/其他），逐件审核 |
| `enroll_review` | 新表 | 审核记录：对象（报名单/材料/照片）、结论、理由、依据、审核人、时间 |
| `enroll_audit` | 新表 | 操作审计：谁、何时、动作、对象、`from_state → to_state`、依据（材料清单 / 公示批次）、IP |
| `enroll_unit_account` | 新表 | 登录账号 → 单位绑定（`unit` 指向单位主数据；可见性隔离靠它，机构只能看本单位 `pxbm.dwid`） |
| `enroll_unit` / `enroll_unit_alias` | 新表 | 单位主数据（`dwid` 唯一、单位名 + 地区码唯一）与老库重复行别名；报名/证书用 `unit` 外键引用 |
| `enroll_subject` | 新表 | 科目主数据：现行合格证 10 科目 + 培训证 10 个老科目及映射（05 建筑智能化已取消，不进候选） |
| `enroll_city_account` | 新表 | 地市协会账号 → 地区绑定（未绑定地区拒绝进入业务页） |

**角色三档（2026-12-30 收敛）**

| 角色 | 判定 | 数据范围 | 写动作 |
|---|---|---|---|
| 省协会 | `is_staff` / `is_superuser` 后台管理账号 | 全省 | 全部业务 |
| 地市协会 | 「地市协会」组 + `enroll_city_account.area_code` | 本市**从业机构地区**的报名 / 证书 / 有本地学员的班级与考试计划 | 只读 |
| 机构 | 其余登录账号 | 本单位（`UnitAccount.dwid`） | 本单位报名、材料、实操成绩 |

- 单位两套口径（2026-12-30 业务定稿）：老系统人员与单位单一绑定，宜搭拆成四个字段——
  **主体机构**名称/地区（8D65 `textField_logkj5xz` / `textField_logkj5y0`，落
  `enroll_certificate.dwid/dwm/area_code/area_name` 与 `pxbm.dwid/dwm/area_code/area_name`）与
  **从业机构**名称/地区（8D65 `multiSelectField_logkj5y1`（备用 `textareaField_m03ajeu9`）/
  `textField_lsafpv4k`，落 `practice_unit_name/practice_area_code/practice_area_name`）。
  **从业机构地区才是人真实工作地区**，地市协会按它看人；两套字段各自独立，不相互覆盖；
- 地市协会跨地区访问一律 404 / 空集；未绑定地区的账号直接 403 并提示联系省协会绑定；
- 科目与单位不再手填：报名/编班按 `enroll_subject` 下拉，换证继续教育专业按培训证科目下拉；历史自由文本作为「历史科目」选项保留可查；
- 单位主数据从演练库 `legacy_row(DW)` 导入（不连 Oracle）：`python manage.py import_legacy_units`（幂等，可回填报名/证书/账号的单位外键）；
- 两套机构维度回填：`python manage.py backfill_certificate_area`（幂等，支持 `--dry-run`）。
  从业机构走「老人员表 `legacy_row(MAN)` 按身份证取**最新有效**单位的 `DWID` → `DW` 单位名与地区码」，
  一个人多条历史记录按 `ADDT` 倒序、跳过 `IS_MAY_DEL`/`IS_LOCK`；主体机构按证书/报名自身单位归位，
  解析不到时只在为空时兜底。报告分四组数：从业地区改写/首次填充、主体地区纠正/补齐、
  两套地区不一致（主体≠从业，分公司跨地区场景）、无法确定（并用主体值兜底），另附两套地区分布。
- 从业机构权威来源：`python manage.py import_yida_practice_units`（幂等，支持 `--dry-run`）。
  读本地 8D65 分片（`_legacy_tmp/yida/pages/8D65_UNIT/shards`，按从业机构地区 11 个取值 + `--` 占位分片拉取，
  合计 31,424 / 31,424 无缺口），按身份证取最新发证日期一行的
  `multiSelectField_logkj5y1`（空则 `textareaField_m03ajeu9`）与 `textField_lsafpv4k`，
  覆盖 MAN 反推的从业值；宜搭两个字段为空才保留反推值，都为空用主体兜底。
  地区写法统一折算成现有地区码（`杭州`/`杭州市`/`01 杭州` → `01 杭州`，认不出归 `13 其它`）。

**状态机与老 `zt` 映射**（实现在 `apps/enrollment/services.py`，写动作全部在事务里并留审计）

| 新状态 | 含义 | 老表 `pxbm.zt` |
|---|---|---|
| `draft` | 草稿 | `0` 已报名 |
| `submitted` | 已提交待审核 | `1` 单位已回复（新系统语义：机构已提交） |
| `returned` | 已退回（可改再提交） | `0` 已报名 |
| `approved` | 审核通过 | `2` 协会已核定通过 |

- 提交前置：必须有照片且照片未判不通过；审核通过前置：照片已通过 + 无待审材料（顺序：先审照片与材料，再给报名单结论）
- 退回必须写理由；退回后机构可改可补材料再提交，`return_count` 累加
- 公示只是一个状态字段（`publicity_state`），系统不做 7 天定时/到期校验；一键发证、一键撤证属 M5，`cert_state`/`cert_no` 只留位不生成号
- 年龄口径按老系统实测：男 ≥65、女 ≥60 不能报名（身份证与所选性别必须一致，年龄由身份证推算）

**测试与自验**

```powershell
# 单测走本地 SQLite 内存库：RDS 的 pxbm_app 无建库权限，建 test_ 库会被 1044 拒绝
$env:DJANGO_SETTINGS_MODULE='config.settings.test'; .\.venv\Scripts\python.exe manage.py test

# 真实链路自验（只写演练库）：填报→传照片→传材料→提交→照片通过→材料通过→核定通过
.\.venv\Scripts\python.exe _legacy_tmp\e2e_enrollment.py   # 该脚本不入库
```

**已知缺口（须业务/方案确认）**

- 方案 §4.10「兼容优先」原文不在 `docs/`，本次老表口径以 Oracle 数据字典（`all_tab_columns` + `all_col_comments`）与实测枚举分布为准
- 老列 `NUMBER` 无精度，`fs`/`fs2` 落 `DECIMAL(8,2)`；`NUMBER` 型 `age2`/`down_n` 落 `INTEGER`——与 Oracle 原始精度不完全等价
- `PXBM.JG` 实测存在注释里没有的取值 `4`（89 行），来源待业务确认；本科段不写 `jg`
- 科目改为科目主数据下拉（现行合格证 10 科目），不再手填；历史报名的自由文本以「历史科目」保留；未接 `CONFIG_PXBM_ALLOW_KM` / `CONFIG_PXBM_KM_CODE_BJ`
- 账号体系为「账号→单位主数据绑定 / 地市协会→地区绑定 / 省协会=后台账号」三档，未接统一认证；材料存本地 `MEDIA_ROOT`，未接 OSS

## 培训计划、考试计划与成绩（M4 第二段）

主链在「报名审核」之后继续：核定通过 → 编班 → 登记培训 → 排考试计划 → 录成绩，**全部是协会人工动作**，不做时间卡点。

**新增表（老表 1:1 兼容 + 一张外围扩展）**

| 表 | 性质 | 说明 |
|---|---|---|
| `pxbm_class` | 老表 1:1 | 16 列，培训班级＝培训计划（科目、期次 `djq`、人数 `u_n`、培训时间 `t1/t2`、地点 `pxdd`） |
| `ksgl_kscc` | 老表 1:1 | 19 列，考试场次＝考试计划（考场编号 `cc_bh` 每科目 001 起、时间、地点、科目、`px_class_id` 挂班级、`un` 场次人数） |
| `ksgl_kscj_pxz` | 老表 1:1 | 32 列，培训考试成绩（`result` 只有合格/不合格，`cj` 分数，`nan` 缺考等非数字，`ty` 归类） |
| `enroll_exam_plan` | 新表 | 与 `ksgl_kscc` 一行 1:1：老表放不下的计划人数、计划状态、备注、发布信息 |

`enroll_application` 增 `stage`（培训阶段）：`未编班 → assigned 已编班 → trained 已培训 → examined 已考试`；成绩合格与否看 `pxbm.jg`（1 合格 / 2 不合格 / 3 缺考）。

**写库口径**

- 编班：回填 `pxbm.class_id`，并重算新旧两个班级的 `u_n`（科目、批次必须一致；已培训/已考试不允许再调班）
- 培训登记：`pxbm.is_real_px`（1 真培 / 2 未培）+ `pxbm.kq`（1 全勤 / 2 缺勤）
- 考试计划：`ksgl_kscc` 生成考场编号、挂 `px_class_id`/`px_class_name`、`px_un` 取班级人数；计划人数写在 `enroll_exam_plan.plan_size`
- 成绩：新增 `ksgl_kscj_pxz` 行，同时回填 `pxbm.fs`、`pxbm.jg`、`pxbm.kscj_id`；缺考记 `cj=0 / nan=缺考 / ty=缺考 / is_input=0 / result=不合格`
- `PXBM.JG=4`（存量 89 行）含义未明，**系统不写入该取值**；同一人同科目已有合格成绩时拒绝再录

**测试与自验（在 M4 第一段基础上追加）**

```powershell
$env:DJANGO_SETTINGS_MODULE='config.settings.test'; .\.venv\Scripts\python.exe manage.py test apps.enrollment
.\.venv\Scripts\python.exe _legacy_tmp\e2e_enrollment.py   # 一条链跑到「成绩合格」，脚本不入库
```

**本节缺口**

- 存量 `pxbm_class` 只有 1 行、`pxbm.class_id` 全为空——老系统这环几乎未启用，班级/编班的业务细则（分班规则、班级容量上限）需业务确认
- 副表 `ksgl_kssj_ap`（按科目考试时间）、`ksgl_ksdd`（mid 级地点）暂未建，考试时间/地点目前落在 `ksgl_kscc` 的 `t1/t2/ksdd`
- 准考证号 `zkz_bh`（4 位年 + 2 位科目 + 4 位流水）与准考证生成属 M5，成绩行该列暂空
- 成绩导入（Excel/临时表 `KSGL_KSCJ_INPUT_LOG`）未做，本期只做单人逐条录入

## 实操承诺申请与承诺人员公示（M4 第三段）

2024 新流程的前半段：机构按科目提交**实操承诺申请**（A/B 承诺类别 + 多名承诺人员 + 承诺材料）→ 协会**审批通过 / 退回** → 协会**生成公示名单**并导出 Excel → 工作人员人工**开始公示 / 公示确认**。预发证、实操考核、撤证留到 M5。

**老库探针结论（Oracle `SGZ2` 只读，2026-12-29）**

`all_tables` + `all_tab_comments` 全量扫描「承诺 / 实操 / 公示」：**老库没有实操承诺、承诺计划、承诺人员信息、公示名单这四类表**。唯一近似的是 `R_TR`「地区协会培训承诺和抽验结果-接口表」（13 列、0 行、`OP`/`OP_CH` 记抽验结果），语义是地区协会抽验结果对外接口，不是 2024 承诺流程，**未套用**，按新域建表。

**新增表（全部新表，无老表兼容）**

| 表 | 说明 |
|---|---|
| `enroll_promise` | 承诺申请主表：批次 + 科目 + 承诺类别（A / B / AB）、单位快照、`state`（draft/submitted/returned/approved）、退回次数 |
| `enroll_promise_person` | 承诺人员：一个人可同时进 A、B 两类；冗余姓名/身份证/单位/科目快照；`publicity_state` 三态（未公示 / 公示期 / 已公示）；`(promise, sfzhm, category)` 唯一 |
| `enroll_promise_material` | 承诺材料附件（文件落 `MEDIA_ROOT/promise_materials/<sha前两位>/<sha>`） |
| `enroll_promise_publicity` | 公示名单：一批 = 批次 × 科目 × 承诺类别，`batch_no` 形如 `GS202609-01A-01`；`state` 三态；公示确认人/时间、导出次数 |

**状态推进与留痕**

- 承诺申请：`draft →（提交）submitted →（通过）approved`，`submitted →（退回，必填理由）returned →（再提交）submitted`；提交前置「至少 1 名承诺人员 + 1 份承诺材料」
- 公示：生成时为「未公示」→ 人工点「开始公示」变「公示期」→ 人工点「公示确认」变「已公示」。**系统不存公示起止日期、不做 7 天时间卡点**，与宜搭现状一致（线下约定）
- 公示确认时同步写回报名链：匹配到的 `enroll_application.publicity_state = published`、`publicity_batch = 公示批次号`，机构侧报名详情可直接看到
- 全部动作写 `enroll_audit`（新增动作：`promise_create/submit/approve/return/material`、`publicity_generate/start/confirm/export`；对象类型 `promise`、`publicity`），公示确认还会为每条报名单各留一条审计（`from_state` 为原公示状态）
- 承诺类别支持「自动选择」：新建页默认带出本单位上一次承诺申请的类别（`enroll_promise` 空库时按 A 类）

**测试与自验**

```powershell
$env:DJANGO_SETTINGS_MODULE='config.settings.test'; .\.venv\Scripts\python.exe manage.py test
$env:DJANGO_SETTINGS_MODULE='config.settings.dev'; .\.venv\Scripts\python.exe manage.py migrate enrollment
.\.venv\Scripts\python.exe _legacy_tmp\e2e_enrollment.py   # 一条链跑到「公示确认」，脚本不入库
```

**本节缺口**

- 公示名单导出用 `openpyxl` 现场生成（表头：序号/姓名/身份证号/单位名称/科目/承诺类别/公示状态），未做名单模板盖章版
- 承诺材料只做上传与下载，没有逐件审核状态（审批结论在申请级别）
- 宜搭侧字段（`checkboxField_ly6kq0sq` 科目类别、`selectField_lol5numx` 公示状态等）只作口径参考，**不写宜搭**
- 预发证（一键发证）与按类别撤证属 M5；实操考核与考核结果公示属 M6，`application.cert_state` / `cert_no` 由 M5 写入

## 证书、编号与换证（M5）

公示确认之后：**预发证**（按人建证书、科目行置「待发证」）→ **一键发证**（科目行置「已发证」）。
继续教育换证与增科都不重新取号，变更记录用于证书扫码页展示。

### 两个编号的分工（不要再混用）

| 编号 | 存放位置 | 用途 | 新系统是否取号 |
|---|---|---|---|
| **合格证编号** `hgz_no`，形如 `浙质检031424` | `enroll_certificate.hgz_no`（唯一） | 二维码 `get_certificate_info?certificate_id=`、SOAP `pxzbh`、换证都认它 | **是**，首次发证按台账「当前最大 +1」 |
| **证书编号** `cert_no`，形如 `浙质检017945` | `enroll_certificate.cert_no` | 印在纸质证书上，承接老 `PXZ_INFO.PXZZH` 流水 | **否**，仅老证迁移回填，换证/增科原样沿用 |

取号算法照抄老 Django `utils.get_larger_code`：正则取编号里**第一段连续数字** → +1 → 按原宽度补零 → 替换回原串（前缀天然保留，代码里没有「浙质检」常量）。

### 三种编号场景

1. **首次发证**：本人无证书 → 台账取号（`CERT_HGZ_INITIAL` 默认 31423，即 2026-12-29 实测老系统最大 `浙质检031423`），建证书 + 科目行（`source=first`），不写变更记录；
2. **增科**：本人已有证书，新版本证书完成培训考试后再发新科目 → **沿用原编号**，只加科目行（`source=add`）并写一条「增加专业类别」变更记录；
3. **继续教育换证**：**沿用原证书版本（`version`）与编号**，不取号，只累计 `renew_count` 并写一条「继续教育换证」变更记录。

取号并发安全：`next_hgz_no()` 在数据库事务内对 `enroll_cert_number_ledger` 的序列行 `select_for_update` 后 +1，**不依赖 Redis 锁**；台账行缺失时按库内已有最大编号 + 配置基线初始化，`hgz_no` 另有唯一索引兜底。换证与增科完全不走取号路径。

### 证书生命周期状态机（2026-12-30 收敛）

预发证、发证、继续教育换证、按身份证重出证、撤证五个动作只走一个入口
`services.transition_certificate_subject()`：事务内按主键 `select_for_update` **重读**科目行 →
按 `SUBJECT_STATE_MACHINE` 判定 → 非法转移一律 `ValidationError` → 再由
`_settle_certificate_state()` 把证书主表收敛成「有效 / 已撤证」。

| 动作 | 允许的状态转移 |
|---|---|
| 预发证 | 已存在的行原样保留（待发证/已发证/已撤证自转，幂等；新行按「待发证」建） |
| 发证 | 待发证 → 已发证 |
| 换证 / 按身份证重出证 | 待发证 → 已发证；已发证 → 已发证（沿用编号） |
| 撤证 | 待发证 → 已撤证；已发证 → 已撤证 |

证书主表口径：还有未撤科目 → `valid`，全部撤完 → `revoked`。已撤证是终态，换证/预发证都不会复活已撤科目。

### 老表对照与「不做 1:1 兼容层」的理由

| 老表（Oracle `SGZ2`，只读探针 `_legacy_tmp/probe_cert_ddl.py`） | 结构 | 新域表 |
|---|---|---|
| `PXZ_INFO`（78 列，培训证） | 按人一证，`PXZZH`=`浙质检`+6 位流水，`KMM1..KMM11` 十一个科目位宽表 | `enroll_certificate` + `enroll_certificate_subject`（按行存，科目数不再受 11 个限制） |
| `HGZ_INFO`（27 列，合格证） | **按科目**存，`HGZ_BH` 是 9 位老编号（地区码+年度+科目码+4 位流水），`ZT` 0 未申领 / 1 已申领 | 同上（合格证编号改按人唯一，`pre_issued/issued` 两态表达申领进度） |
| `HGZ_HI`（22 列，合格证变化） / `MAN_KM`（15 列，人员科目） | 变更流水 / 人员-科目关系 | `enroll_certificate_change` / `enroll_certificate_subject` |

三张老表**互相冲突**（按人 vs 按科目、6 位 vs 9 位编号、科目位宽 vs 行），不可能 1:1 映射，故新域重建；1:1 兼容层留到「数据迁移」段，届时按人聚合 `PXZ_INFO` 的 11 个科目位灌入，并把 `HGZ_INFO.HGZ_BH` 作为历史字段保留。

### 新增表

| 表 | 说明 |
|---|---|
| `enroll_cert_number_ledger` | 编号台账：`series`（目前只有 `hgz_no`）+ 前缀 + 流水位数 + `current`，取号唯一入口 |
| `enroll_certificate` | 证书主表：按身份证唯一，`hgz_no` 唯一、`cert_no` 历史号、`version`、`state`（valid/revoked）、`first_issued_at`、`renew_count` |
| `enroll_certificate_subject` | 科目行：科目 × 承诺类别（A/B），`state`（pre_issued/issued/revoked）、`source`（first/add/renew/legacy），`(certificate, km_code, category)` 唯一 |
| `enroll_certificate_change` | 变更记录：照宜搭 `FORM-73E91A6EB357447E88501189E6CB0732Q9VA` 语义（变更日期/类型/原新单位/原新场所/变更科目/继续教育专业），`content` 存扫码页直接展示的一行摘要 |

### 页面与接口

| 入口 | 说明 |
|---|---|
| `GET /enroll/certs/` | 协会端证书台账：搜索、按已公示名单预发证、一键发证、按身份证换证 |
| `GET /enroll/certs/<hgz_no>/` | 证书详情：基本信息、专业类别记录、变更记录、操作审计、按人发放、按类别撤证 |
| `GET /enroll/verify/<hgz_no>/` | **公开**的证书查验页（扫码页同款：证书编号、专业类别记录、变更记录汇总） |
| `GET /enroll/cert-pdf/<身份证>/` | 仅本地演练后端：证书 PDF 直出（OSS 配置下改由对象存储给预签名地址） |
| `GET /api/v1/association/gen_single_certificate?id_no=<身份证号>` | **老路径原样保留**：`csrf_exempt` + 仅 GET，HTTP 状态恒 200 |

### 证书 PDF（对外契约复刻）

现网链路：**docx 模板渲染（docxtpl）→ soffice 转 PDF → 上传 OSS 固定路径 → 600 秒预签名 URL**，本段按同一口径实现（[cert_pdf.py](apps/enrollment/cert_pdf.py)、[cert_storage.py](apps/enrollment/cert_storage.py)）：

- 模板 `apps/enrollment/resources/certificate_model.docx` 从 121.43 生产目录 `association_service/resource/` **只读复制**（sha256 `0ba602bf…e799406`），变量 `certificate_code / company / name / sex / id_no / photo / qrcode / issuance_date / certificate_items(_t/_l/_r)` 与现网一致，**样式未改**；
- 专业类别文本与排布复刻老 `Utils.process_certificate_array`：≤5 条走顶部一行，>5 条分左右两列，「主体结构及装饰装修」两段固定置顶；
- 照片取本系统 `pxbm_photo`、编号取 `enroll_certificate.hgz_no`、二维码文本沿用 `https://qr.zjgcjs.org.cn/...get_certificate_info?certificate_id=<合格证编号>`；
- 对象键固定 `zjgcjs_org/practitioner/<身份证>/certificate.pdf`，预签名有效期 `CERT_PDF_URL_EXPIRES=600`；
- OSS 凭据只从环境变量 `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET` 读取（oss2 官方 `EnvironmentVariableCredentialsProvider`），**不进仓库、不打印、不写日志**；未配置凭据时自动降级到 `LocalCertificateStorage`（落 `MEDIA_ROOT/cert_pdfs`，URL 走站内只读下载口，无签名、不过期）；
- 转换器可替换：`CERT_PDF_CONVERTER` 默认 `cert_pdf.soffice_convert`；本机没有 LibreOffice 时指向 `cert_pdf.placeholder_convert`，只产出明确标注的占位 PDF。

`gen_single_certificate` 返回口径（`code` 200/400，HTTP 恒 200，`message` 成功时为 `null`）：

| 场景 | data | message |
|---|---|---|
| 正常出证 | 600 秒预签名 PDF 地址 | `null` |
| 该人已无任何有效科目 | `撤证成功`（并删除对象存储上的 PDF） | `null` |
| 查无此人（合格证信息表为空） | `null`（现网 `success(None)`） | `null` |
| 五句失败文案 | `null` | 未找到人员信息 / 查询出错 / 未找到人员照片 / 未找到合格证编号 / 渲染合格证数据时出错 |

### 撤证（按专业类别）

- 只撤**勾选的类别**（A / B 各自独立），另一类别不受影响；全部类别撤完时证书主表置「已撤证」；
- 同步删除该人对象存储上的证书 PDF（一人一份，路径按身份证）；下次调用对外接口时按剩余科目重新生成；
- 变更记录类型沿用宜搭「证书变更记录」既有选项 **`收回`**（不从 18 种之外新增自定义值），内容形如「收回证书：材料检测A（实操抽查不合格）」；
- 权限：**仅省协会（后台管理账号）**，地市协会与机构返回 403；
- 留审计：动作 `cert_revoke`，记录撤证前状态、科目、类别与原因；出证动作记 `cert_pdf`。

### 演练实测（2026-12-29，演练库 `sxh_pxbm_rehearsal`）

```text
[协会] 预发证 200 合格证编号=浙质检031429 科目=建筑工程材料见证取样检测A 状态=pre_issued
[协会] 一键发证 200 科目状态=issued 报名单 cert_state=issued cert_no=浙质检031429
[协会] 增科预发证 200 证书数=1 编号=浙质检031429（沿用） 科目数=2
[协会] 继续教育换证 200 编号=浙质检031429（沿用） 版本=1 换证次数=1
[接口] 生成证书 PDF code=200 data=http://127.0.0.1/enroll/cert-pdf/330101198203151234/ 文件=有 大小=672
[省协会] 撤 A 类 200 科目状态=revoked 证书=revoked PDF=无
[接口] 撤 A 后重出 PDF code=200 data=撤证成功 文件=无
```

**本地没做实的两段（明确标注）**：

1. **LibreOffice 转换**——本机未安装 soffice，演练走 `placeholder_convert` 产出的占位 PDF（672 字节），docx 渲染本身是真的；生产必须用 `soffice_convert`；
2. **OSS 上传与预签名**——本机没有 OSS 凭据，演练走 `LocalCertificateStorage`，返回站内相对地址（补成绝对地址），**没有真正调用 OSS `put_object` / `sign_url`**；配好 `OSS_ACCESS_KEY_ID/SECRET` 后自动切到 `OssCertificateStorage`，代码路径与老系统一致。

### 本节缺口

- 证书科目行的 `practical_result` 由 M6「实操考核结果公示」写入（见下一节）
- 宜搭「证书变更记录」表单只做字段对照，**不写宜搭**，人工编辑导入
- 老证迁移（`PXZ_INFO` → `enroll_certificate`）属数据迁移段，本段未灌数据
- 本地演练不覆盖 LibreOffice 转换与 OSS 上传/预签名两段（见上），生产部署需装 soffice 并配 OSS 环境变量
- 撤证只做「按类别收回 + 删 PDF」，未做「撤销依据材料上传」与批量撤证

## 实操考核与考核结果公示（M6）

机构录入实操考核结果（六值 + 首考/补考）→ **协会确认成绩** → 生成结果公示 → 开始公示 → 公示确认
（写证书科目实操结论 + 生成**待撤证清单** + 未通过科目进「实操待补考」）→ **省协会按清单撤证**。
公示仍是状态位（`none → period → published`），**不做 7 天时间卡点**，「开始公示」「公示确认」都由工作人员人工点。

### 老表结论：没有独立实操表

只读探针（`_legacy_tmp/probe_op_tables.py`、`probe_op_values.py`）扫了 `SGZ2` 全部 221 张表的表名、表注释与列注释：

| 老位置 | 结构 | 实测 | 结论 |
|---|---|---|---|
| `PXBM.OP_ZT` | 1 列，`0` 未设置 / `1` 通过 / `2` 未通过 | 91045 / 36469 / 51 | 实操结果的**唯一存量落点**，只有三值 |
| `PXBM.FS2` | 实操分数 | 127565 行**全空** | 老系统从未录过实操分数 |
| `R_TR`（13 列，`OP` / `OP_CH`） | 0/1/2 三值，**0 行** | 空表 | 地区协会**抽验结果接口表**，不是考核录入 |
| `KSGL_KSCJ_PXZ` | 理论成绩（合格/不合格） | 0 行 | 理论考试用，与实操无关 |

结论：**没有可 1:1 兼容的实操表**，按新域建 `enroll_op_*` 三张表；六值结果按下表回写老列，老系统读到的口径不变：

| 六值结果 | 回写 `pxbm.op_zt` |
|---|---|
| 通过 | `1` |
| 未通过 | `2` |
| 缺考 / 违纪 / 弃考 / 参考 | `0`（老表放不下，保留「未设置」，**不会被误判为通过**） |

### 新增表

| 表 | 说明 |
|---|---|
| `enroll_op_score` | 实操成绩：一人 × 科目 × 类别 × 首考/补考一条，`result` 六值、`state`（recorded/confirmed）、`score` 可空、`exam_date`/`exam_place`、录入人/确认人；`(batch, sfzhm, km_code, category, attempt)` 唯一 |
| `enroll_op_publicity` | 结果公示：`batch_no` 形如 `SJ202609-01A-01`（`SJ`+年月+次+`-`科目类别`-`序号），三态 + `score_count/pass_count/fail_count` |
| `enroll_op_recall` | 待撤证清单：公示确认时按 科目 × 类别 生成，`state`（pending/revoked/skipped）+ 关联 `certificate` / `subject`，`(publicity, score)` 唯一 |

同时给 `enroll_application.stage` 增加 **`practical`（实操已考核）**：协会确认实操成绩时推进，与理论成绩的 `examined` 衔接。

### 服务与页面

| 服务（[services.py](apps/enrollment/services.py)） | 说明 |
|---|---|
| `record_op_score()` | 机构录入（限本单位、报名须审核通过）；未确认前同一轮次可改（upsert），**已确认直接拒绝**；同步回写 `pxbm.op_zt` |
| `confirm_op_scores()` | 协会确认：`recorded → confirmed`，报名单阶段推到 `practical`，逐条留审计 |
| `generate_op_publicity()` | 已确认且未公示的成绩按 科目 × 类别 分组生成公示名单，统计通过/未通过 |
| `start_op_publicity()` / `confirm_op_publicity()` | 三态推进；确认时写 `CertificateSubject.practical_result`、生成待撤证清单、未通过科目进待补考 |
| `op_retake_rows()` | 待补考口径：已确认、非通过，且同科目同类别还没有通过记录（补考通过后自动消失） |
| `execute_op_recall()` | 复用 `revoke_subjects()`（按类别撤 + 删 PDF + 「收回」变更记录），同证书同类别其余清单项一起落定 |

| 入口 | 说明 |
|---|---|
| `GET/POST /enroll/op-scores/` | 机构侧录入台：按批次筛已审核通过人员，六值 + 首考/补考 + 日期 + 分数 + 备注 |
| `GET /enroll/op-retakes/` | 待补考清单（机构只看本单位，协会看全部） |
| `GET/POST /enroll/op-review/` | 协会确认台：按批次（可再按科目/类别）批量确认 |
| `GET/POST /enroll/op-publicity/` | 结果公示台账：按批次生成名单 |
| `GET /enroll/op-publicity/<id>/` | 公示详情：开始公示 / 公示确认 / 成绩表 / 待撤证清单 / 审计 |
| `GET /enroll/op-recalls/` | 待撤证清单；`POST /enroll/op-recalls/<id>/revoke/` 执行撤证（**仅省协会**，普通协会账号 403） |

审计动作：`op_score_record` / `op_score_confirm` / `op_publicity_generate` / `op_publicity_start` / `op_publicity_confirm` / `op_recall`，对象类型 `op_score` / `op_publicity` / `op_recall`。

### 演练实测（2026-12-29，演练库 `sxh_pxbm_rehearsal`）

```text
[机构] 录实操成绩 200 结果=未通过 状态=recorded 科目=建筑工程材料见证取样检测A pxbm.op_zt=2
[机构] 待补考页 200（协会确认前不入清单）含本人：否
[协会] 确认实操成绩 200 成绩状态=confirmed 报名单阶段=practical
[协会] 生成实操公示 200 SJ202609-01A-01 state=none 人数=1 通过=0 未通过=1
[协会] 实操开始公示 200 state=period
[协会] 实操公示确认 200 state=published 清单状态=pending 科目实操结论=未通过
[协会] 待撤证清单 200 待撤证=1 页面含本人：是
[协会] 待补考清单 200 条数=1
[省协会] 按清单撤证 200 清单=revoked 科目=[(材料检测,A,revoked),(主体结构,A,revoked)] 证书=revoked PDF=无
[接口] 清单撤证后重出 PDF code=200 data=撤证成功 文件=无
[省协会] 手工撤 B 类（无科目）200 提示=是
```

### 本节缺口

- 六值里的「参考」按**未通过**口径处理（进待补考、不撤证只有在已发证时才生成撤证项），老表无对应值，口径如需区分要业务再确认
- 待补考清单只做查询，没有「补考批次/补考计划」实体；补考仍走同一录入台（轮次选「补考」）
- 未做表格导入（机构逐个录入）；实际考核多为 Excel 批量，后续可加导入通道
- 撤证执行按**类别**粒度（复用 M5 服务），清单项只做「哪条触发的」追溯；同类别多科目会一起收回

## 证书变更记录与扫码页四分区（M7）

变更记录是证书扫码页的数据源。宜搭「证书变更记录」表单
`FORM-73E91A6EB357447E88501189E6CB0732Q9VA`（实测 `totalCount = 163,890`）只读探查后，
在本库 `enroll_certificate_change` 重构；**只落本库，不回写宜搭**（宜搭侧仍由人工编辑后导入）。

### 变更类型枚举：18 种（2026-12-30 补齐第 18 种）

交接文档写「18 种」，但表单 `selectField_loli9d0f` 的 `dataSource` 只列出 17 个；第 18 种
**`单位整体变更`** 由业务 2026-12-30 确认存在（表单数据里 9 个实例写全称、1 个写简写「单位整体」，
导入时归入同一 code `unit_overall`，**不另造第 19 种**）：

`增加专业类别` / `隐证` / `待核查` / `收回` / `单位注销` / `单位合并` / `单位分立` / `继续教育` /
`人员流动` / `机构名称变更` / `从业场所变更` / `实操抽查考核结果` / `证书管理内容变更` / `从业授权项目` /
`离职` / `变更记录隐藏` / `营业场所变更` / `单位整体变更`

内部 code 与中文一一对应（`CertificateChange.TYPE_CHOICES`，顺序即表单配置顺序）；`0008` 迁移把 M5 的旧值
`renew → education`、`unit → institution_name`、`other → cert_content` 就地改掉，不丢历史记录。

### 字段与预览口径

| 本库字段 | 宜搭 fieldId | 说明 |
|---|---|---|
| `sfzhm` | `selectField_lu0t3ilr` | **主查询键**（按身份证查，不是按合格证编号） |
| `change_type` | `selectField_loli9d0f` | 18 种枚举 |
| `change_date` | `dateField_loli9d0i` | 扫码页按此**升序** |
| `cert_no` | `textField_lolgjaqs` | 证书编号 |
| `subjects` | `multiSelectField_loli9d0h` | 改变更科目用 |
| `edu_major` / `credit` | `selectField_ltnumuyo` / `textField_mir5dj99` | 继续教育专业 / 学分 |
| `old_place` / `new_place` | `textField_ltnumuy8` / `textField_ltnumuyd` | 场所变更 |
| `old_unit` / `new_unit` | `textField_ltnumuyj` / `textField_ltnumuyl` | 机构变更 / 人员流动 |
| `content` | `textareaField_ltnqcekx` | 人类可读摘要（`由 X 变更为 Y` 口径） |
| `preview`（属性） | 同上 | 输出 `{"date":…,"type":…,"content":…}` JSON，日期 `%Y年%m月%d日` |

### 扫码页四分区（现状即契约）

`GET /enroll/verify/<合格证编号>/`（公开）只把 **5 种**类型拆成 3 个结构化区块，其余 13 种只进「预览」全量列表：

| 变更类型 | 目标列表 | 页面 `type` | 取值 |
|---|---|---|---|
| `机构名称变更` | `institution_records` | **整体变更** | `old_unit` / `new_unit` |
| `单位整体变更` | `institution_records` | **整体变更**（与机构名称变更同块同文案） | 同上 |
| `人员流动` | `institution_records` | 人员流动 | 同上 |
| `从业场所变更` | `place_records` | 从业场所变更 | `old_place` / `new_place` |
| `继续教育` | `next_education_records` | 继续教育 | `edu_major` + `credit` |
| 其余 13 种 | 不进任何列表 | — | 只出现在 `modify_records`（全量预览） |

> 归块依据：老系统把 `dw`（单位整体变更）与「整体更名」一起归为机构级变更
> （`apps/archive/services.py`），现网 4 分区里机构块的文案固定是「整体变更」，
> 故新类型不新增区块、沿用同一文案；数据实测见本节「演练实测」。

三处刻意保留的「缺陷即契约」：

1. `type_records` 在视图里定义后**从未赋值，恒为空数组**（现网 `views.py:1038` 同款），模板不消费它。
2. `modify_records` 是**全量**变更记录预览（18 种全包含），日期格式 `%Y年%m月%d日`。
3. 查不到合格证编号**不是 404**，而是渲染「**继续教育未完成，合格证已被冻结**」（`cert_frozen.html`，HTTP 200）。

身份证按 `前 6 位 + ******** + 后 4 位` 脱敏（复用 `cert_pdf.mask_id_no`）；无单位的人员显示「待入职」。

### 服务与页面

| 服务（[services.py](apps/enrollment/services.py)） | 说明 |
|---|---|
| `record_cert_change()` | 省协会手工新增：校验 18 位身份证 / 类型 / 按类型的必填字段组合（机构变更要「变更机构」、场所变更要「变更场所」、继续教育要专业、增科要科目），留审计 |
| `cert_change_rows()` | 按身份证取记录，`change_date` **升序**；未填身份证看最近 200 条 |
| `import_cert_changes()` | Excel 逐行导入：表头即契约（13 列，必需「身份证号」「变更类型」），**中文类型标签自动映射内部 code**，失败行带行号回显，整体留一条审计 |

| 入口 | 说明 |
|---|---|
| `GET /enroll/certs/changes/` | 变更记录台账：按身份证查询 + 升序明细 |
| `POST /enroll/certs/changes/new/` | 手工新增（**仅省协会**，普通协会账号 403） |
| `POST /enroll/certs/changes/import/` | Excel 导入（**仅省协会**） |
| `GET /enroll/verify/<hgz_no>/` | 扫码页四分区 + 预览 JSON |

### 演练实测（2026-12-29，演练库 `sxh_pxbm_rehearsal`）

```text
[省协会] 手工新增 institution_name   200 成功=是
[省协会] 手工新增 transfer           200 成功=是
[省协会] 手工新增 place              200 成功=是
[省协会] 手工新增 education          200 成功=是
[省协会] 手工新增 resign             200 成功=是
[省协会] Excel 导入 200 成功行=是 失败行=是（第 4 行身份证不合法）
[省协会] 台账按身份证查询 200 条数含「共 10 条」：是
[公开] 扫码页 200 分区命中={'整体变更': True, '人员流动': True, '从业场所变更': True,
        '继续教育记录': True, '变更记录预览': True, '身份证脱敏': True, '明文身份证': False}
[公开] 冻结编号扫码页 200 文案=是
```

### 本节缺口

- ~~文档「18 种」与表单 17 个不一致~~ → 2026-12-30 业务确认第 18 种为「单位整体变更」，已补进枚举与机构分区
- 「离职 → 待入职」按**无单位即待入职**近似（老 `PXBM` 没有在职状态列，`cert_pdf` 同口径）
- Excel 导入只收 `.xlsx`（单工作表、首行表头），不提供模板下载
- 变更记录隐藏（`变更记录隐藏`）目前只是枚举值，没有「对扫码页隐藏某条」的过滤逻辑

## 继续教育批次与一键批量换证（M8）

现网继续教育换证是**三段人工链路**：整理 Excel 名单 → 脚本 `update_by_seachdata` 改状态 →
`load_to_queue` 推 redis 队列出 PDF。新系统收敛成一个**批次任务**：

建批次（未开放 → 报名中 → 已截止）→ 从「当前证书持有人」里报名（可重复报名、重新培训，
2024 年没做完的人可补报）→ 逐人登记培训结果（五值）→ **一键批量换证**（沿用原编号与原版本、
换证次数 +1、自动写一条「继续教育」变更记录含专业与学分、重出 PDF），明细逐人落库、失败可重试。

对外 `GET /api/v1/association/gen_single_certificate?id_no=` **行为不变**（仍按身份证单条重出 PDF）。

### 培训结果枚举（与宜搭一致）

`未培训` / `完成` / `未完成` / `缺堂` / `违纪`（宜搭 `selectField_lol5numl`）。
只读探查发现该 fieldId 在表单里被多个组件复用（另有 `弃培` / `未考试` / `合格` / `不合格` / `缺考`
一组，属于考试结果组件），本系统只按「继续教育培训结果」这 5 个值落库。

### 新增表

| 表 | 说明 |
|---|---|
| `enroll_edu_batch` | 继续教育批次：`batch_no` 形如 `JXJY2026-01`、年度、默认专业、三态（draft/enrolling/closed）、开放/截止时间 |
| `enroll_edu_enrollment` | 报名：`(batch, certificate)` 唯一（**M9 起改为 `(batch, subject)` 科目粒度**，见下节）、`result` 五值、`credit`、`trained_at`、`state`（enrolled/trained）、`renewed_at` / `renewed_task` 防重复换证 |
| `enroll_edu_task` | 批量换证任务：`state`（running/success/partial/failed）、`total/success/failed`、起止时间 |
| `enroll_edu_task_item` | 任务明细：一人一行，`state`（pending/success/failed）、`attempts`、`error`、`renewed_at`；`(task, enrollment)` 唯一 |

### 服务与页面

| 服务（[services.py](apps/enrollment/services.py)） | 说明 |
|---|---|
| `create_edu_batch()` / `set_edu_batch_state()` | 批次号按年度自增；状态只能 未开放 → 报名中 → 已截止，已截止可重新开放补报 |
| `edu_candidates()` | 报名对象 = 当前证书持有人（证书有效且有未撤销科目），排除本批次已报名（**M9 起改为上一版培训证科目行**） |
| `enroll_edu()` | 批量报名；同批次重复勾选按跳过；换批次可重新报名（**M9 起按科目报名**） |
| `record_edu_result()` | 五值结果 + 学分 + 培训日期；改回「未培训」会清掉培训日期 |
| `run_edu_renewal()` | 只对「结果=完成且尚未换证」的人建任务；**逐人换证 + 重出 PDF 在同一事务**，失败整条回滚，不会出现「次数 +1 但没 PDF」 |
| `retry_edu_task()` | 只重跑失败明细；已成功的不会重复换证（报名行 `renewed_at` 拦重跑） |

| 入口 | 说明 |
|---|---|
| `GET /enroll/edu/` | 继续教育批次台账 + 新建批次 |
| `GET /enroll/edu/<id>/` | 批次详情：开放/截止报名、候选勾选报名、逐人登记结果、一键批量换证、任务历史 |
| `GET /enroll/edu/tasks/<id>/` | 任务明细（尝试次数、失败原因、换证时间）+ 失败重试 |

审计动作：`edu_batch_create` / `edu_batch_state` / `edu_enroll` / `edu_result` / `edu_task_run` / `edu_task_retry`，
对象类型 `edu_batch` / `edu_task`。

### 演练实测（2026-12-29，演练库 `sxh_pxbm_rehearsal`）

```text
[协会] 继续教育台账 200 含「继续教育批次」：是
[协会] 新建继续教育批次 200 JXJY2026-01 state=draft 名称=2026 继续教育补报轮
[协会] 开放报名 200 state=enrolling
[协会] 批量报名 200 报名数=2 提示=是
[协会] 登记培训结果 继续教育乙 200 结果=完成 学分=24 state=trained
[协会] 登记培训结果 继续教育甲 200 结果=完成 学分=24 state=trained
[协会] 一键批量换证 200 任务=dc498035 state=partial 目标=2 成功=1 失败=1
  明细 继续教育乙 换证失败 尝试=1 原因=未找到人员照片
  明细 继续教育甲 换证成功 尝试=1 原因=-
[协会] 甲换证 renew_count=1 编号=浙质检900001（沿用） PDF=有
       变更记录=继续教育：主体结构工程现场检测（24 学分）；沿用编号 浙质检900001
[协会] 失败重试 200 state=success 成功=2 失败=0 乙 renew_count=1 PDF=有
[协会] 二次一键换证（应无可换证）200 提示=是
[接口] 单条换证接口保持不变 code=200 data=http://127.0.0.1/enroll/cert-pdf/330101199505051234/
```

### 本节缺口

- 结果登记是**逐人表单**，没做 Excel 批量导入（本批人数通常几十人，导入可后续加）
- 任务在请求内同步执行（逐人渲染 PDF），没有后台队列；人数上千时需要换任务队列
- 「未完成 / 缺堂 / 违纪」只记录不过滤：这些人不能换证，但系统不自动发起补培
- 学分只存文本，不校验数值范围（现网也是文本）

## 继续教育：候选与换证改为科目粒度（M9 返工）

M8 的报名粒度是「一人一证」，会把整证一起换掉。按业务复述（2026-12-29）返工为**科目粒度**，
口径直接对齐宜搭 D943「培训合格证科目」表单：

- D943「证书编号」字段（`textField_lolgjaqs`）存的是**上一版培训证编号**；
  该字段非空 = 这个人在上一版培训证上有这些**人员科目**；
- 候选 = 该字段非空**且尚未转换**的**科目行**：同一人只要还有未转换科目就必须在名单里，
  **不会因为已经有新证而被剔除**；
- 一对三的培训证科目**不在换证时批量展开**：报名时在可选合格证科目里自选（报 1 个或 3 个都行），
  换证只按实际完成的目标科目生成，没报名 / 没完成的留在培训证侧，**禁止整证换证**；
- 来源链路可查：培训证科目行原样保留，新科目行 `source_subject` 指回老行、`converted_batch` 指回批次，
  老行只补 `converted_at` / `converted_batch` 两个转换标记；
- 本人后来新考科目发新证时沿用原证书编号，新证只显示新考 / 新转换的科目；
- **换证出来的科目不分 A/B 类**，只有新培训发证的科目才有专业类别（`kind` + `category` 两个口径分开存）；
- 只有**培训证这一代**参与继续教育换证；更早的合格证（2007–2017）和上岗证不进候选；
- 早期换证遗留写法多一个「检测」后缀（如 `建筑材料及构配件检测`），比对按后缀容错，视为同一科目。

### 权威映射（2026-12-29 业务方给定，之前按宜搭 `subject_alias` 推断的 20 条作废）

| 代码 | 培训证科目 | 合格证科目 |
|---|---|---|
| 01 | 见证取样检测（房建） | 建筑材料及构配件 |
| 02 | 见证取样检测（通用） | 建筑材料及构配件 / 道路工程 / 市政工程材料（一对三，报名时自选） |
| 03 | 地基基础工程检测 | 地基基础 |
| 04 | 室内环境质量检测 | 主体结构及装饰装修（室内环境） |
| 05 | 建筑智能化系统工程质量检测 | **已取消**：换证跳过，行上打 `deprecated` 标记，不进候选 |
| 06 | 建筑节能检测 | 建筑节能 |
| 07 | 钢结构工程检测 | 钢结构 |
| 08 | 主体结构工程现场检测 | 主体结构及装饰装修（主体结构） |
| 09 | 建筑幕墙工程检测 | 建筑幕墙 |
| 10 | 市政桥梁检测 | 桥梁及地下工程 |

### 模型与迁移（`0010` + `0011` + `0012`）

| 表 | 变更 |
|---|---|
| `enroll_certificate_subject` | 新增 `prev_cert_no`（上一版培训证编号）、`legacy_major`（映射前的培训证科目名）、`converted_at` / `converted_batch`、`source_subject`（来源老行）、**`kind`（cert 新培训发证 / renew 继续教育换证 / prev 培训证科目）**、**`deprecated`（新标准已取消）**；`category` 改为可空且只有 `kind=cert` 才有值；唯一约束 `(certificate, kind, prev_cert_no, km_code, kmm, category)`；索引 `(prev_cert_no, converted_at)`、`(kind, deprecated)` |
| `enroll_edu_enrollment` | 新增 `subject` 外键（报名粒度=培训证科目行）与 `target_major`（报名时自选的目标科目）；唯一约束由 `(batch, certificate)` → `(batch, subject)` → **`(batch, subject, target_major)`** |
| `enroll_audit_log` | 新增动作 `legacy_import`（上一版培训证科目迁入） |

映射表落在 [legacy_major.py](apps/enrollment/legacy_major.py)：`TRAINING_MAJORS` 10 行（代码 → 培训证科目 → 合格证科目），
`normalize_major()` 做映射、`strip_suffix()/same_major()` 做「检测」后缀容错、`is_deprecated()` 识别 05。
`0012` 的数据迁移按「`prev_cert_no` 非空 → prev；来源=换证 → renew 并清空类别；其余 → cert」回填。

### 服务与页面

| 服务（[services.py](apps/enrollment/services.py)） | 说明 |
|---|---|
| `edu_candidates()` | 候选 = `kind=prev` + `prev_cert_no` 非空 + 未取消 + 证书有效，按「培训证科目 × 还可选合格证科目」逐项返回（已换出 / 本批已报的自动消失），同一人只要还有可选项就还在名单里 |
| `enroll_edu()` | 按「培训证科目 + 目标科目」报名；一对一可只给科目 ID，一对三必须选目标；同一人同批可以多条 |
| `convert_edu_subject()` | 科目级换证：**只生成报名选定的那个目标科目**，新行 `kind=renew`、`category=""`；`source_subject` 指回老行、`converted_batch` 指回批次；老行只补转换标记；同一人同批 `renew_count` 只 +1；编号与版本不动 |
| `_current_subject()` | 同名科目已有新发证行（A/B）时**复用那一行并保留类别**，不建重复行；「检测」后缀按容错比对 |
| `run_edu_renewal()` | 只对「结果=完成 + 目标科目还没换过」的报名行建任务，逐条换证 + 重出 PDF 同一事务 |
| `renew_by_education()` | 证书上还有未转换培训证科目时**直接拒绝**（提示「禁止整证换证」）；无旧科目的证书行为不变（M5 契约） |
| `import_prev_subjects()` / `manage.py import_prev_subjects` | 把培训证科目灌成 `kind=prev` 行：**一条培训证科目一行**，05 也落库并打 `deprecated`；读 `archive.legacy_certificate`（`cert_generation='pxz'`）；幂等；禁止对生产库执行 |
| `is_d943_converted_row()` | D943 行识别：姓名/身份证/专业/换证日期有值，且**合格证编号、专业类别、证书编号三项为空**才算待换证；任一项非空即换证后行，迁入时跳过 |
| `legacy_subjects()` / `current_subjects()` / `batch_converted_subjects()` / `conversion_chain()` | 来源链路四条查询：按培训证编号查老科目、按合格证编号查当代科目、按批次查换了哪些、从哪条老科目换来的（含可选目标 / 已换目标 / 转换时间与批次） |

PDF：`cert_pdf.active_subjects()` 只取 `kind ∈ {cert, renew}` 的当代科目，培训证科目不上证；
换证行没有 A/B，按「无类别」口径上书（`build_certificate_items` 老逻辑）。

页面：批次详情是「培训证科目 × 合格证科目」候选表（勾一项=报一个目标，可勾 1 个或 3 个），
报名名单按目标科目成行；证书详情拆成「当代科目（代际 / 类别 / 来源老科目）」与
「上一版培训证科目（可选目标 / 已换出目标 / 转换批次 / 已取消标记）」两块。

### 测试（101 项全绿）

- 已有新证、仍有未转换目标的人**仍在候选名单**；
- 部分目标换证后**其余目标仍在名单**（没完成的不被换掉，下一批还能报）；
- **整证换证被拒**：单证入口 `renew_by_education()` 与科目级入口都拒绝；
- 一对三按目标自选：只报 1 个就只生成 1 行；报 3 个但只完成 2 个就只换 2 个；
- 来源链路四条查询：培训证编号 → 老科目、合格证编号 → 当代科目、批次 → 换了哪些、新行 → 来源老行；
- **换证行无 A/B 类**：`kind=renew` + `category=""`；同名新发证行已存在时复用并保留原类别；
- **D943 识别口径**：合格证编号 / 专业类别 / 证书编号任一非空即换证后行，迁入时跳过；
- 05 已取消：落库打 `deprecated` 标记、不进候选；
- PDF 只渲染当代科目；「检测」后缀写法按容错比对。

### SOAP 兼容层复核结论（以实采回包为证据，2026-12-29）

复核对象 `apps/compat/kms.py` 的科目名处理，**结论按 golden 原始回包定，不按推断**：

| 问题 | 证据 | 结论 |
|---|---|---|
| manPxz 回包是否过滤「主体结构及装饰装修（室内环境）」 | 原始回包 `_legacy_tmp/m3_capture/g02.response.xml`（内层 1261 字节）、`g07.response.xml`（内层 804 字节）里**都有**该科目（G02 `km_status=未考核`，G07 `非承诺制` `-`） | **不过滤**，原样输出；`kms.py` 不再删这一行 |
| `（主体结构）` 是否改名 | golden 的宜搭原始行是 `主体结构及装饰装修（主体结构）`，实采回包是 `主体结构及装饰装修` | **改名成立**，且在这个接口内完成 |
| 改名是不是字符串截断 | 现有语料里只有完整名；实现改为**完整科目名比对**，`…（主体结构）改造` 之类前缀相同的名字原样输出 | 不是截断 |
| 空 `mtel` 输出什么 | 实采 G11（杨晓楚）回包是 `<mtel></mtel>`（宜搭报名信息里手机号为空串） | 输出**空元素**；只有连报名信息都查不到才退回半角减号 `-`（G01 口径）。`service.py` 已按此修正 |

另外确认「过滤」并不发生在别处：`apps/enrollment/cert_pdf.py` 只有 `SPECIAL_A/SPECIAL_B`
把「室内环境 / 主体结构」两类单独排到证书最上面（`process_certificate_array`），是排版顺序，**不删科目**；
全仓没有第二处按科目名丢弃的逻辑。

golden 修正说明：上一轮为迁就代码改动删过 G02/G07 的室内环境行，已**按原始回包恢复**——
用 `_legacy_tmp/m3_build_golden.py` 的同一取数口径（`<manPxzAndKmsInfoResult>` 原文，GBK 可还原）
从 `m3_capture/g02.response.xml` / `g07.response.xml` 重新写回，`notes` 里的临时说明也已清掉。

新增 **G11**（2026-12-29 线上实采，杨晓楚 330411199109085852）：非承诺制 5 个科目（含「主体结构及装饰装修（室内环境）」）、
承诺制 2 个科目已考核（地基基础 / 钢结构）、`（主体结构）` 已输出大类名、`<mtel></mtel>` 空元素，
逐字比对已跑通；语料同样只落 `_legacy_tmp/m3_capture` 与本地 golden（不入库）。

`test_kms_keeps_indoor_env_and_renames_parent_structure` 守住三条：室内环境原样输出、
`（主体结构）` 改名、仅前缀相同的名字不截断；`test_pxz_builder_rules` 补了空 `mtel` 必须是空元素的断言。

### 演练实测（第三轮返工后，演练库 `sxh_pxbm_rehearsal`）

迁移 `0010` / `0011` / `0012` 已在演练库应用；`import_prev_subjects` 从 `legacy_certificate`
（pxz）迁入 20 条培训证（一条培训证科目一行，`--dry-run` 可先核对映射与可选科目）。

```text
[协会] 候选（培训证科目 × 合格证科目） 200 条数=25 甲可选=['建筑材料及构配件', '道路工程', '市政工程材料', '钢结构']
[协会] 批量报名（自选目标科目） 200 报名数=3 提示=是
[协会] 登记培训结果 继续教育乙 室内环境质量检测→主体结构及装饰装修（室内环境） 结果=完成 state=trained
[协会] 登记培训结果 继续教育甲 见证取样检测（通用）→建筑材料及构配件 结果=完成 state=trained
[协会] 登记培训结果 继续教育甲 见证取样检测（通用）→道路工程 结果=未完成 state=trained
[协会] 一键批量换证 200 任务=a4165abb state=partial 目标=2 成功=1 失败=1
  明细 继续教育乙 室内环境质量检测 换证失败 尝试=1 原因=未找到人员照片
  明细 继续教育甲 见证取样检测（通用） 换证成功 尝试=1 原因=-
[链路] 按培训证号 浙质检900001 查老科目 2 条：['见证取样检测（通用）', '钢结构工程检测']
[链路] 按合格证号查当代科目 → 来源老科目 {'建筑材料及构配件': '见证取样检测（通用）'}
[链路] 按批次 JXJY2026-01 查换出的科目 [('继续教育甲', '建筑材料及构配件')]
[链路] 老科目「见证取样检测（通用）」可选目标=['建筑材料及构配件','道路工程','市政工程材料']
       已换出=['建筑材料及构配件'] 转换批次=JXJY2026-01
[协会] 第二批候选 200 本人可选=[('继续教育乙','主体结构及装饰装修（室内环境）'),
       ('继续教育甲','道路工程'), ('继续教育甲','市政工程材料'), ('继续教育甲','钢结构')]
       含未完成目标=是 含未换科目=是 含已换目标=否
[协会] 整证换证入口（应被拒）提示=是
[协会] 失败重试 200 state=success 成功=2 失败=0 乙 renew_count=1 PDF=有
[协会] 二次一键换证（应无可换证）200 提示=是
[接口] 单条换证接口保持不变 code=200 data=http://127.0.0.1/enroll/cert-pdf/330101199505051234/
```

注意：甲报了 3 个目标里的 2 个（其中「道路工程」未完成），换证只生成「建筑材料及构配件」；
「道路工程」「市政工程材料」下一批仍可选，未完成的目标不会被换掉；换证行 `kind=renew`、`category=""`。

演练用 `CERT_PDF_CONVERTER=apps.enrollment.cert_pdf.placeholder_convert`（本机无 LibreOffice），
生产仍走 `soffice_convert`。

### 口径核对结论（只读探查，2026-12-29）

- D943 总数 `totalCount=169,621`；
- **「证书编号非空」拿不到精确计数**：`is_not` 空返回 0、空值 `eq` 被忽略返回全量；
  抽样 10 页 × 100 = 1000 行里 23 行非空（≈2.3%，按此粗估约 3.9k，**仅估计**）；
- 非空行特征：`发证类型(迁移)` = pxz/mid、发证日期 2019–2024、证书编号 = 该人 8D65 的「证书编号」；
  换证日期与证书状态为空；
- 换证后 D943 字段**保留不清空**：已换新证的 4 人仍有旧行；换证动作生成的是**新行**
  （带换证日期、专业为规范化新名），旧行不动；
- 因此单独看该字段**不能**判断是否已转换，必须逐科目比对映射后的科目是否已有新证科目 / 已转换行；
  现按业务方给的 D943 特征识别待换证行：姓名、身份证、专业名称、换证日期有值，
  **合格证编号 / 专业类别 / 证书编号三项为空**（`is_d943_converted_row()` 取反）。
- 65,414 / 50,188 / 54,019 这类数字只是某个时点的快照，核对一次对上号即可；
  **不写进代码、不做固定断言**（总行数会变），测试只验口径与链路，不验总数。
- SOAP 回包不做「室内环境过滤」：实采 G02/G07 里该科目都在，属于客户端自己处理的范围；
  `…（主体结构）检测` 的改名容错没有 golden 证据，是按早期遗留写法加的兼容。

## 注册审核六栏（M10）

省协会「注册审核」六栏（截图 1—6）上轮只有页面，本轮把后端接通。老库**都有表**，
所以全部按 1:1 兼容建，没有另造新域表：

| 老表（`SGZ2`） | 新表（同名） | 用在哪一栏 | 关键枚举 |
|---|---|---|---|
| `CONFIG_PARAS` | `config_paras` | 单位注册信息审核配置 | `new_dw_register_sh` / `old_dw_register_sh` / `zhmm_reset_sh`，1=要审核，0=不审核 |
| `DW_SUBMIT2` | `dw_submit2` | 新单位注册审核 / 老单位注册账号 / 单位完善 | `ty` 0=新注册、1=老注册、2=完善、3=老注册及完善；`zt` 0=未审批、1=通过、2=未通过 |
| `DW_ZHMM_SQ2` | `dw_zhmm_sq2` | 配置页下方的改密待审 | `zt` 0/1/2 |
| `MAN_EDIT_SQ` + `MAN_EDIT_SQ_FIELDS` | `man_edit_sq` / `man_edit_sq_fields` | 人员修改删除申请审核 | `ty` edit/del；`zt` 0=未批、1=批准、2=不批准、3=批准但限制字段 |

两处**新系统补列**（老表没有，模型里已注明）：`dw_submit2.applicant_id`（提交账号，
老表按「未登录也能填」设计，新系统要求先有账号）、`pxbm.del_flag` / `pxbm.del_at`
（人员删除只打标记，不物理删）。

### 状态机与审批

- 统一为 提交（`zt=0`）→ 通过（`1`）/ 退回（`2`）→ **可再提交**：再提交复用同一条记录
  （内容覆盖、`zt` 回 0、清掉 `sh_t`/`yj`），历史本身留在审计表里；
- 退回**必填理由**（老库 `yj` 宽 100，完整理由进 `AuditLog.detail`），机构在「单位信息」里能看到；
- 配置开关为「不需要审核」时提交即通过（`is_auto_sh=1`），但审批流水照写，不假装没发生；
- 通过后：新注册写 `enroll_unit` 并按提交的账号密码建号/绑定（`UnitAccount`）；
  老注册绑定既有单位；完善更新单位主数据；账号已绑别的单位直接拒绝，不踩别人的绑定；
- 每次动作写 `enroll_audit`（谁/何时/动作/from→to/意见/IP），对象类型新增
  `unit_register` / `unit_account` / `person_change`。

### 照片审核与人员修改删除

- 照片：`pxbm_photo.zt` 真写（1 通过 / 2 不通过），写 `edit_t` + 审计；预览依次读
  `pxbm_photo.photo` 的 BLOB、`photo_key` 指向的外置文件（`LEGACY_BLOB_DIR` 下，
  防目录穿越）、`LEGACY_BLOB_DIR/pxbm_photo/<id>.jpg|png`，都没有就明写「没有照片」，
  不再摆占位框；
- 人员修改删除：机构只能对**本单位**人员提交（越权 404），可改字段限定为
  姓名/性别/身份证/学历/职称/专业六项；批准即代执行（`edited=1`、写 `edit_t`），
  删除只打 `del_flag`；`man_edit_sq_fields` 逐字段留 `old_value`/`new_value`，可当修改历史查。

### 机构侧入口（新增组）

老机构框架没有注册入口（老系统注册在登录页），新系统补一组菜单「单位信息（新增）」：
`/enroll/unit/`（单位信息与申请状态）、`/enroll/unit/register/<ty>/`（注册/完善）、
`/enroll/unit/password/`（改密）、`/enroll/unit/person-change/`（人员修改删除申请）。

### 测试与实测

`RegistrationReviewTests`（15 项）覆盖：提交→通过（建号+绑定+审计）、退回必填理由→再提交复用、
配置开关自动通过、机构/地市越权 403、照片审核写库与预览通道、修改申请批准后 `pxbm` 真变、
删除只打标记、改密按配置走、六栏读真数据与状态筛选。

### 老数据迁入（只写演练库）

五个命令都从演练库 staging 表读（`legacy_row` / `legacy_blob`，不连 Oracle），
主键沿用老 ID 做幂等，支持 `--dry-run` / `--limit`，检测到生产库（库名含 `sxh_pxbm`
且不含 `rehearsal`）直接拒绝执行：

| 命令 | 源 → 目标 | 迁移与补列口径 |
|---|---|---|
| `import_dw_submits` | `DW_SUBMIT2` → `dw_submit2` | `ty/zt/sh_t/yj` 原样照搬；`applicant_id` 按 `PXZH` 匹配账号、否则按 `DWID` 匹配机构账号，都匹配不到留空并计数，账号后来建起来时重跑只补这一列；`YYZZ` 营业执照（1202 条 / 约 938 MB）不迁 |
| `import_man_edit_sq` | `MAN_EDIT_SQ` + `_FIELDS` → 同名表 | 申请与字段前后值照搬；`target_matched`/`target_note` 标出身份证能否对上 `pxbm`，对不上也落库；重跑只刷新该标注；字段的 `OLD_BLOB`/`NEW_BLOB` 按 ROWID 读回 |
| `import_pxbm_photos` | `PXBM_PHOTO` → `pxbm_photo` | 照片**外置不入库**：只写 `photo_key`/`photo_mime`（4.5 万张约 486 MB，塞 `longblob` 只会让演练库膨胀）；`--sample-units N` 按地区轮流挑 N 家人员最多的单位，`--unit 关键字` 手工指定，不带参数即全量 |
| `import_pxbm` | `PXBM_YYYY` + `PXBM` → `pxbm_yyyy` / `pxbm` | 53 列照抄（模型本就按数据字典建），批次先落，培训管理各栏才有年度可选；没有 BLOB 列；身份证不合法只计数不丢行；文本超列宽截断并打印列名 |
| `import_man` | `MAN` → `man` | 57 列 1:1 同名表，**一人多条原样保留不去重**（业务侧按身份证取最新有效一条）；没有 BLOB 列；宽度见 `models.Man` 说明（共用列沿用 `pxbm` 字典宽度，独有列按 6.4 万行实测最大值取档） |

实测（演练库）：`dw_submit2` 2739 条、`man_edit_sq` 4503 条 + 字段明细 23323 条、
`pxbm` 127567 条 + 批次 92 条、`man` 64309 条、
`pxbm_photo` 抽样 15 家单位（覆盖 12 个地市）3987 张，照片完整率 100%。

迁完 `pxbm` 后重跑两个补标命令：`man_edit_sq` 对上 `pxbm` 从 0 条变 **3333 条**
（另 1155 条 pxbm 无此人、15 条身份证不合法）；`dw_submit2` 仍 0 条对上账号——
它对的是**登录账号**（`PXZH`/`DWID`→机构账号），本次迁的报名与人员库不产生账号。

老表逻辑关联核对（不建物理外键）：

| 关系 | 连接字段 | 父表 | 基数 | 子表行数 | 空值 | 连不上父表的孤儿 |
|---|---|---|---|---|---|---|
| MAN → DW | `MAN.DWID` | `DW`（`enroll_unit` + 别名 3924 个 dwid） | 多:1 | 64309 | 16 | 2 |
| PXBM → DW | `PXBM.DWID` | `DW` | 多:1 | 127567 | 0 | 0 |
| PXBM_PHOTO → PXBM | `PXBM_PHOTO.ID` = `PXBM.U_ID` | `PXBM` | 1:多（一人多次报名） | 3991（抽样） | 0 | 421 |
| DW_SUBMIT2 → DW | `DW_SUBMIT2.DWID` | `DW` | 多:1 | 2741 | 89 | 137 |
| MAN_EDIT_SQ → PXBM | `MAN_EDIT_SQ.SFZHM`（空则 `U_ID`） | `PXBM` | 多:1 | 4505 | 0 | 1170 |

全量 185 项全绿。

## 迁移红线（重要）

- **禁止**对生产库 `sxh_pxbm` 执行 `migrate`。生产迁移只在发布流程中执行（方案 §3.7 M1-4）。
- 本地/演练统一用 `sxh_pxbm_rehearsal` 或本地 Docker MySQL 8；每次演练必须能从零重建。
- 首次需要建表时：`python manage.py migrate` 前先 `python manage.py migrate --plan` 确认目标库；`showmigrations` 核对。
- 冒烟探针（方案 M1-7）只在演练库建/删临时表，结束即删。

## 健康检查

| 端点 | 用途 | 依赖 |
|---|---|---|
| `GET /healthz/live` | 存活探针 | 无 |
| `GET /healthz` | 就绪探针 | MySQL（后续扩展 Redis / OSS） |

## 生产部署要点

```bash
export DJANGO_SETTINGS_MODULE=config.settings.prod
export DJANGO_SECRET_KEY=...   DJANGO_ALLOWED_HOSTS=...
export DB_HOST=rm-bp1493yge6578brt0.mysql.rds.aliyuncs.com DB_PORT=3306
export DB_NAME=sxh_pxbm DB_USER=pxbm_app DB_PASSWORD=...
python manage.py collectstatic --noinput
gunicorn -c deploy/gunicorn.conf.py config.wsgi:application   # 127.0.0.1:8081
```

- nginx `:8080` 反代到 `127.0.0.1:8081`；旧系统保留 `8082` 供回滚。
- 连接数预算：`3 worker × 2 线程 = 6` + 异步池 2 + 运维 2 = **10 条，硬上限 20**（RDS 为共享实例）；改 `workers/threads` 后 `manage.py check` 会用 `platform.E001` 校验是否超限。
- 服务器只拉 tag，不拉分支；`git describe --tags` 记入发布日志。

## 迁移演练（只写演练库 `sxh_pxbm_rehearsal`）

三步走，跑通一步再进下一步；命令幂等，`--dry-run` 只统计不落库，对生产库 `sxh_pxbm` 直接拒绝执行。

### 第一步：老库三代老证 → 新证书模型（已完成）

`manage.py import_legacy_certificates`（口径：旧合格证 → `kind=hgz_old`、上岗证 → `kind=sgz`、
培训证 → `kind=prev` 且带 `prev_cert_no` 进继续教育候选；一人一证，`hgz_no` 取该人最新一代证号；
科目按 `、，;` 拆分，`source=legacy`、`category=''`）

| 项 | 数值 |
|---|---|
| 老库基线 `legacy_certificate` | **79,269**（旧合格证 36,619 / 上岗证 19,275 / 培训证 23,375）✓ 与给的口径一致 |
| 去重人员 / 可落证 | 34,120 / 34,118 |
| 落地证书 | 34,098 新增（库内 34,121，含此前演练的 23 张） |
| 落地科目 | 76,987 新增：旧合格证 34,773 / 上岗证 18,904 / 培训证 23,310（库内培训证 23,333 = 本次 + 之前演练 23） |
| 待落 vs 实落 | 77,115 → 76,987，差 128 条是「同人同代多张证 + 科目重名」被唯一约束合并（旧合格证 127 / 上岗证 1） |
| 照片 | 培训证 23,308 行有照片引用，`LEGACY_BLOB_DIR` 对应文件 23,308 全部存在；23,375 行里 66 行无照片、1 行身份证为 15 位 |

跳过 2,146 行（打印样本已带姓名/证号）：

| 原因 | 行数 | 分布 |
|---|---|---|
| 15 位老身份证（不满足 18 位） | 2,080 | 旧合格证 1,711 / 上岗证 368 / 培训证 1 |
| 身份证为空 | 64 | 培训证 64 |
| 老库不同人共用同一证号 | 2 | 上岗证 019234 / 019246（各两人共用） |

二次执行新增 0，幂等确认。第二步（宜搭 D943 / 8D65 只读迁入）与第三步（变更记录约 163,890 条）
按「跑通一步再进下一步」分步执行，结果见下两节。

### 第二步：宜搭 D943 / 8D65 只读迁入（已完成，待确认第三步）

取数限制：宜搭 `data query` **单次查询最多返回前 30,000 条**（第 301 页报
「仅支持查看搜索结果返回的前30000条数据」），日期区间与 `like` 过滤均不可用。
因此改为**按字段值分片**（值是模糊匹配，分片会重叠，按业务键去重）：D943 按「专业名称」26 个取值、
8D65 按「从业机构地区」40 个取值。命令 `manage.py import_yida_subjects`。

| 项 | 8D65（合格证主表） | D943（科目） |
|---|---|---|
| 接口 totalCount | 31,424 | 169,621 |
| 拉取行数（含分片重叠）/ 去重 | 42,687 / **26,982** | 244,881 / **169,345** |
| 覆盖缺口 | 4,442 | 276 |

D943 去重后的三类特征与业务快照对号（快照只作核对，未写进代码或测试）：

| 类别 | 本次迁入核对值 | 业务快照 | 差 |
|---|---|---|---|
| 培训证来源老科目（`证书编号` 非空） | 53,746 | 54,019 | −273 |
| 换证科目（三项编号/类别为空、专业名称有值） | 65,414 | 65,414 | 0 |
| 24 年后新规则发证（`合格证编号` + `专业类别` 非空） | 50,185 | 50,188 | −3 |

差值合计 276，与 D943 取数缺口完全吻合 → 分类口径无差，缺的是没取到的行。

落地（演练库）：证书 **42,131**（较第一步 +8,010）；科目 `cert` 77,222 / `renew` 65,416 /
`prev` 53,804 / `hgz_old` 34,773 / `sgz` 18,904。去重口径：`cert` 待落 97,998 → 新增 77,220
（20,778 与 8D65 子表重复）；`prev` 待落 53,742 → 新增 30,471（23,271 与第一步老库培训证科目重复，
说明老库 `PXZZH` 与宜搭「证书编号」同号）。

跳过 91,327 行：D943 分片重叠 75,534、8D65 分片重叠 12,444、8D65 缺合格证编号 3,260、
8D65 子表无专业名称 82、身份证不是 18 位 7（如 15 位 `330824830921511`）。

第三步（变更记录约 163,890 条）见下节。

### 第三步：宜搭证书变更记录只读迁入（已完成）

表单 `FORM-73E91A6EB357447E88501189E6CB0732Q9VA`，接口 `totalCount=163,892`。
命令 `manage.py import_cert_changes_yida`（只读宜搭、只写演练库、按业务键幂等）。

**取数口径（踩过的两个坑）**

1. 变更类型枚举实测 **18 种 + 1 个简写**（模型原先是 17 种，缺的「单位整体变更」9 个实例、
   简写「单位整体」1 个实例已由业务确认补进第 18 种，导入时归入同一 code）；
2. 日期字段 `dateField_loli9d0i` 的区间过滤是**左开右闭**（`> 起 00:00 且 <= 止 00:00`），
   按「类型 × 日期区间」二分拉取会在每段起点那天漏行（实测继续教育漏 4,988 行）；
   改用**不按类型、只按日期窗口重叠覆盖**（窗口 30 天、步长 29 天）后补齐，
   脚本 `_legacy_tmp/yida/pull_windowed.py`，合并去重 `merge_changes.py`。

| 项 | 数值 |
|---|---|
| 宜搭 totalCount | **163,892** |
| 变更类型分布 | 继续教育 91,319 / 增加专业类别 31,818 / 人员流动 17,030 / 从业场所变更 16,222 / 机构名称变更 7,070 / 离职 421 / 单位合并 1 / 营业场所变更 1 / 单位整体变更 9 + 简写 1 |
| 窗口拉取落盘（含重叠） | 161,840 |
| 内容去重后唯一行 | **157,491**（差 6,401 见缺口清单 G6） |
| 落地变更记录 | **156,312** 条（库内 156,324，含此前演练的 12 条） |
| 重跑 | 新增 **0**、全部命中「库内已有同键记录」→ 幂等确认 |

落地分布：继续教育 86,316 / 增加专业类别 31,817 / 人员流动 15,986 / 从业场所变更 15,295 /
机构名称变更 6,850 / 离职 42 / 单位整体变更 4 / 单位合并 1 / 营业场所变更 1。跳过 1,179 行：

| 原因 | 行数 | 说明 |
|---|---|---|
| 该身份证无证书 | 790 | 只有历史变更、没有 8D65/D943 现行证书（或证书落在 8D65 缺口里） |
| 重复键（分片重叠） | 201 | 同人 + 同类型 + 同日期 + 同单位/场所/科目/学分（含「单位整体变更」同日重复 6 个实例） |
| 身份证非 18 位 | 188 | 15 位老身份证（如 `330824830921511`） |

「单位整体变更」的 10 个宜搭实例 → 4 条唯一变更（3 条全称 + 1 条简写，其余 6 条是同一天同一变更的重复实例），
已全部落库并在扫码页机构分区显示为「整体变更」。

**扫码页四分区验收**（演练库真实数据，`GET /enroll/verify/<合格证编号>/`）：

| 合格证编号 | 机构名称变更/人员流动 | 从业场所变更 | 继续教育 | 预览全量 | `type_records` | 身份证脱敏 | 单位 |
|---|---|---|---|---|---|---|---|
| 浙质检011130 | 3 | 2 | 4 | 11 | `[]` | 是 | 浙江邦尼建筑检测有限公司 |
| 浙质检017885 | 1 | 1 | 5 | 11 | `[]` | 是 | 嘉善县科正建设工程检测有限公司 |
| 浙质检019144 | 3 | 3 | 1 | 8 | `[]` | 是 | **待入职**（无单位） |
| 浙质检000000 | 13（其中「整体变更」5 = 单位整体变更 4 + 机构名称变更 1） | 3 | 0 | 19 | `[]` | 是 | — |

查不到的编号仍渲染「继续教育未完成，合格证已被冻结」且 HTTP 200（现网契约不变）。
三条既有契约（`type_records` 恒空、身份证前 6 + 8 星 + 后 4 脱敏、无单位显示「待入职」）
没有被新数据打破。

数据缺口（D943 少 276、8D65 少 4,442、变更记录实例差 6,401、无证书 790、身份证非 18 位……）
逐项写在 `docs/migration_gaps.md`，**该文件在 `.gitignore` 的 `docs/` 规则下，不进版本库**，
每项都带「数量 / 判定条件 / 补数方式」，供后续从宜搭后台导全量时销项。

## 分支与提交

- 分支：`main`（只接受 PR）/ `develop`（集成）/ `feat|fix/<模块>-<简述>` / `hotfix/<简述>`
- 提交信息：`<type>: <模块>-<一句话说明>`，`type ∈ feat|fix|refactor|test|docs|chore|perf`
- 迁移文件与对应功能同一提交；单次提交 ≤800 行（ETL 除外）
