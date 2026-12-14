# XCagi CI SSOT

XCagi 的 CI 调度入口以本仓根级 `.github/workflows/` 为准。`xc/.github/workflows/` 中尚未清退的文件仅用于迁入契约核查，不是本仓调度或发布入口。已由根级安全日报接替的旧配置已物理删除；历史原件可从固定提交 `b65d8cb7cb37590a7e641ef9767d3e49e422ee41` 追溯。现行入口为 [XCagi engineering checks](../.github/workflows/engineering-checks.yml)，使用本仓版本、产品线、依赖与工作流校验，运行 SQLite 迁移与模型比对、员工打包和运行时契约测试。NeuroBus 使用独立 Redis 实例测试跨进程投递、重试及死信恢复。每次 PR、合入 main 或手动运行均生成含检出提交 SHA 的 JUnit 回执，选定场景必须全部执行并通过。[Changelog gate](../.github/workflows/fhd-changelog-gate.yml) 与本地 `push_preflight.py` 共用产品路径范围及校验实现。

[原仓 CI SSOT](https://github.com/xcagi/XCMAX/blob/395bb8e15e93639bf68a933c0b01d73273dd5294/docs/CI_SSOT.md#共享工程状态与-pr-生命周期) 仅供历史追溯，不作为 XCagi 现行施工、部署或共享台账依据；现行工程事实以本仓 main、根级工作流及本仓工单和 PR 回执为准。

根级 [Mod Auto Publish](../.github/workflows/fhd-mod-auto-publish.yml) 为官方公开模块/员工的唯一现行发布入口。main push 只依据前后 SHA 生成明确标识 `plan_only` 的候选回执，不读取发布凭据、不打包或上架；正式发布需要 main 上显式 `workflow_dispatch`、`publish_release=true`、固定源码 SHA 的必要检查、签名和 MODstore 独立审核。候选只从 `xc/mods/` 公开清单发现，禁止历史导出目录、内部编制、客户及未明确公开的包进入构建矩阵。现有 `build_mod.py`、`publish_modstore.py` 核验目录、市场及下载 SHA；不另建商店或交易系统。首次线上验收前须确认服务端 `MODSTORE_AUTO_PUBLISH_REPOSITORY=xcagi/XCagi` 与部署授权，仓库规则/签名/发布令牌仍独立核验。历史商品对账、版本化制品保全及 `packages.json` 兼容投影收敛由 #998 持续验收，候选计划不是生产发布。手动运行时 `publish_release=false` 且 `mod_id` 留空，会对固定 main SHA 的全部官方公开清单与当前两类公开商品目录进行只读核对（含历史未变更包），仅生成 `source-plan.json` 回执，不使用发布凭据、不构建矩阵、不上架；分页异常明确标未知并使作业失败，只有两类完整目录均成功才能标注商品未公开可见。回执用于 #998 现有发布链的逐项补发，不作为市场索引；真实发布仍按原授权、检查、签名和独立审核执行。

XCagi 从 `xc/config/release_train.json` 核验本仓发布列车。MODstore 部署镜像由部署方维护和核对。跨产品线证据生成需要官网工程。

员工编制从 `xc/config/duty_roster.json` 与员工清单生成桌面、移动及宿主目录投影。账号检查默认可对照宿主、商店和官网，在本仓通过 `--host-only` 核对宿主授权、注册跳转与价格契约。包含商店的联验需要其发布工件。

工程检查在锁定依赖环境执行 `python scripts/dev/ssot_cli.py gate --product`，逐一检查登记在本产品仓的已启用域，遇到漂移即失败。输出同时列出官网团队负责的跨仓域。原有 `gate` 和 `drift` 保留全部已启用域的联验语义。

三方账号契约检查从当前仓库读取宿主和官网组件。运行 `python scripts/dev/ssot_plugins/account_system.py check` 时，通过 `MODSTORE_DEPLOY_ROOT` 或 `XCAGI_MODSTORE_CONTRACT_ROOT` 指定包含商店服务、市场前端与 Java 镜像文件的完整商店契约目录。宿主独立验收使用 `--host-only`。

仪表盘 DOM 合约回归使用 `xc/scripts/ci/fetch_dashboard_contract.py` 从本仓 `xc/delivery/dashboard-contract/` 离线校验两份已公开原件的固定 SHA-256 后写入指定测试目录，不再实时下载公网文件或读取旧仓。设置 `XCAGI_DASHBOARD_ASSETS_ROOT` 指向该目录，运行 `xc/frontend/tests/xcmaxDashboardStatusEvidence.test.ts`。两份原件仅供原 DOM 回归，不是完整生产发布目录。网页宿主默认从 `/var/lib/xcagi-dashboard/current` 提供完整发布工件，可用同一环境变量指定其他发布目录。时间轨图同步须显式选择受信发布工作目录，禁止发现旧 checkout 或默认写入安装态。原件更新时须审阅文件版本、来源及授权并更新对应摘要。

Mod 宿主独立回归保留全部 12 个原测试选择器，并单独保存 `host-mod-ecosystem-junit`。商店固定合约由当前检出树 `成都修茈科技有限公司/MODstore_deploy/modstore_server`、`modman` 的原 Git 树摘要核验，保留原跨服务回归。不再由根工程检查或 pytest 实时检出旧仓。仅接受权属方批准且通过 P098/P099 审查的原件；不同的正式脱敏包须独立审阅来源、覆盖范围和固定摘要。原件缺失、摘要不符、工作树污染或测试未执行均明确失败，不能以宿主回归替代跨服务结果。保留本地 `XCAGI_WORKFLOW_EMPLOYEE_MODS_ROOT` 与 `XCAGI_MODSTORE_CONTRACT_ROOT` 显式入口。商店的授权原件与跨服务验收记录见 #338。

四个拆分工作流员工包经审查，从固定提交 `fe71b166845b80b6b13dd9f0fb9436925790167c` 迁入 `xc/mods/employees/`。原始 1.0.0 清单保存在 `xc/tests/fixtures/workflow_employee_manifests/`。当前包 1.0.1 仅更新包版本及宿主版本要求（`>=1.0.0.8`）。独立作业 `workflow-employee-contracts` 核对原清单与后端入口共八个 SHA-256，执行原业务断言、缺件及篡改负控，并从当前源码签名构建、实际安装、激活、核对回执及调用宿主 HTTP 路由。真实电话员工的状态路由只验证包与宿主交互；真机通话需要设备验收。

真实模型留出集由根工作流 `task-holdout-real-model.yml` 手动派发。工作流限定本仓受保护的 main 和首次运行，沿用所选模型验收环境、13 项任务、3 轮试验和 140 分钟上限。39 次任务全部通过才满足该套件的 1.0 工程门槛。部署方须在本仓配置原有的受审环境和授权模型配额，按对应 SHA、数据集与原始试验回执验收。

桌面八小时采样由根级 [Desktop native eight-hour soak](../.github/workflows/fhd-desktop-soak.yml) 在本仓 main 手动派发，输入发布目录已登记的产品版本和完整发布 SHA。Windows x64、macOS arm64 与 macOS x64 各使用一台已登记的物理验收机及对应的已安装应用。三台设备的原始测量由 [发布闭环工作流](../.github/workflows/fhd-closure-evidence-report.yml) 按原 run、attempt、设备身份和制品摘要独立核验。公开 Actions 的保留期受仓库上限约束，超期原件须由受控归档方提供。

## 仓库公开准入与脱敏

沿用原仓 Gitleaks、明文凭据检查、客户运行数据准入、已排除文件指纹和嵌套压缩包检查。根工作流 `.github/workflows/gitleaks.yml` 在 PR 和 main push 上检查新增凭据，并检查 Git 索引中的现有私有路径和文件；手动运行额外扫描当前工作树凭据。公开仓取消原私有仓对整类 Markdown、测试目录、工作流和环境变量样例的全局 Gitleaks 放行。输出不包含命中凭据值，公开 CI 不输出私有压缩包成员名单。旧客户原件不迁入，只保留文件级摘要拒绝规则。

本地安装：`pre-commit install`（仓库根目录）。独立复验：`python3 xc/scripts/ci/test_guard_customer_data.py`、`python3 xc/scripts/ci/test_private_data.py`；受控本地执行 `python3 xc/scripts/ci/guard_customer_data.py`、`python3 xc/scripts/ci/check_private_data.py` 以定位存量问题。扫描通过仅代表对应范围通过；不表示历史提交已脱敏。曾经公开的凭据须轮换或撤销，历史清理另按安全事件处置，不能依赖删除现有文件。

公开日报由根工作流 `.github/workflows/fhd-security-metrics-collect.yml` 每天 UTC 00:30 或手动触发。Gitleaks 扫描检出历史，Trivy 核查依赖与秘密。仅发布来源 SHA 与命中计数。扫描器出错或原件与退出状态不一致时作业失败，Trivy 存在中、高或严重项时先保存有效计数再失败。公开仓 Actions 制品最多保留 90 天。Gitleaks SARIF、Trivy 原始 JSON 与诊断日志只留在临时执行环境；受控 120 天原件归档由安全和基础设施负责人单独验收（#407）。

## Vue 长列表 Chromium 比较

[Frontend long-list Chromium comparison](../.github/workflows/frontend-long-list.yml) 在一次作业内依次检出基线与候选，运行各自原有的 Playwright 组件基准。涉及列表组件、夹具或相关构建配置的 PR 和 main 推送自动比较事件中的两个固定提交。手动运行时填写两侧完整的 40 位提交 SHA。基线须含 1,000 行和 10,000 行加载、清空以及连续 30 轮 10,000 行采样。候选还须提供每次全选的数据并满足挂载行数上限。

构件保存 14 天，包括每侧的原始 `memory-curve.json`、运行环境和日志，以及同标签对齐的 JSON、Markdown 和 SVG。旧基线缺少全选耗时采样时，对应变化率显示为 `n/a`。这项组件比较独立于桌面及移动设备的 8 小时和 72 小时耐久验收。

## 管理端自动更新接线

根 `publish-release.yml` 接收同仓 main 的成功 Build All Packages 完成事件，复用该次管理端原件及固定源码 SHA 生成现有 FHD 兼容包，使用原 `fhd-push-release.sh` 交给稳定通道更新器；不重建管理端、不公开服务器包、正式签名安装包按 P041 常设授权自动晋级，真机及业务验收后置，保留手动补偿入口。按产品所有者决定，管理端更新不再依赖已退役的旧仓安全扫描工作流，不迁回该流程；保留原成功构建身份、制品摘要、production 环境、原稳定通道冻结、完整性校验及回滚。不自动启动全量 CI，也不改变现行独立安全检查。官网 cron 安装默认保留 FHD 自动更新 cron。根发布入口自动调用原稳定更新器，仅已验证的正式 main tarball 通过 root 部署控制器、固定源码及归档摘要应用常设授权，记录独立审计，不生成虚假人工审批；其他自治操作保持原审批门禁；成功必须同时读回 exact SHA、归档摘要和管理端资产摘要及健康状态。实际验证失败或显式撤回不标记生产激活成功；无确切绑定的旧 cron 路径仍遵循其既有账本。版本/SHA 原包采用逐文件完整摘要核验及不覆盖的原子提交，同字节重试复用，异摘要保全原件并阻断；staging 与 stable 原包清单分别归档。旧候选若缺少该合同，不自动应用。


## 发布后自动回执对账

根级 [Release acceptance closeout](../.github/workflows/release-acceptance-closeout.yml) 每小时第 7、37 分钟自动读取真实公开版本指针及同版本/同 SHA 的管理员安装回执。沿用 `xc/scripts/dev/release_acceptance_closeout.py` 的独立业务验收、持久化与原工单关闭/重开机制；不以候选配置、单平台成功或 CI 结果替代客户验收。手动派发默认只读，缺 `MARKET_ADMIN_TOKEN` 明确失败，公开日志和工单不写入设备 ID、原始错误或客户数据。原 `xc/.github/workflows/release-acceptance-closeout.yml` 已迁入并退役。此对账不是发布前真机安装执行器，不自动生成验收或批准记录。

## MODstore 主线发布证据

在 main 手动运行 [发布 CI](../.github/workflows/fhd-ci-cd.yml)，固定调度当时的 SHA。工程检查、Agent 跨模块合约和商店 Python / Java 工作流均成功后，才生成本次 attempt 的业务回执。发布审批也要核验同 SHA 运行的原始制品。

[安全证据入口](../.github/workflows/fhd-security-full-scan.yml) 只接收安全负责人已有的全量签名报告，不执行扫描。受保护环境 security-evidence-main 通过变量 MODSTORE_EVIDENCE_PUBLIC_KEY 提供 PEM 公钥，通过机密 MODSTORE_SIGNED_RELEASE_REPORTS 提供 JSON。其 payload 是原始 UTF-8 文档的 Base64，signature 是对原始字节的 SHA-256 签名的 Base64。文档包含 repository 和按现行 REQUIRED_SCANNERS 索引的 reports，每份包含 release_sha、source_sha、available、scanned_at 和 findings。每个发现须明确给出 id、severity、status、secret 和 applicable。仅发布去标识化结果，保留全部发现的等级与状态。缺件、身份不符、过期或未通过原门禁会停止，不能用日报代替，重试需重新派发。两次调度须对应同一 main SHA。

生产调度继续使用审批文件、签名制品、不可变切换和独立读回。发布前在主机使用数据库容器的匹配客户端生成独立快照，验证目录和整份数据流。夜间备份、异地复制与恢复演练各自保留。工作流注册不代表已有通过回执。
