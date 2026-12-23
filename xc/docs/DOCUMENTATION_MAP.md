# 文档地图

本页说明仓库内**主文档（单一入口）**与**历史 / 专题归档**的分工，避免在子目录根散落多份「修复说明」却找不到架构总览。

## Canonical（优先阅读）

| 文档 | 说明 |
|------|------|
| [START_HERE.md](START_HERE.md) | **日常入口**：18 份可执行文档 + 覆盖率 artifact 下载 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 系统架构与设计决策 |
| [FEATURE_MAP.md](FEATURE_MAP.md) | 功能边界与目录职责 |
| [QUICK_START.md](QUICK_START.md) | 快速启动 |
| [MIGRATION_REGISTRY.md](MIGRATION_REGISTRY.md) | 迁移与入口统一登记 |
| [TECH_STACK.md](TECH_STACK.md) | 技术栈摘要 |
| [SSOT_INDEX.md](SSOT_INDEX.md) | 发布与部署入口 |
| [reports/COVERAGE_RAMP.md](reports/COVERAGE_RAMP.md) | 覆盖率 `fail_under` 分阶段目标与补测清单 |
| [guides/RATE_LIMITING.md](guides/RATE_LIMITING.md) | 全站 / 路由级 / Redis 限流并存策略 |
| [guides/DEPENDENCY_LOCKS.md](guides/DEPENDENCY_LOCKS.md) | uv / Poetry 依赖锁定与 CI 安装说明 |
| [DELIVERABLE_PRODUCT.md](DELIVERABLE_PRODUCT.md) | **可交付产品**：交付物清单、验收 API、发版自检命令 |
| [security/LOCAL_DATA_POLICY.md](security/LOCAL_DATA_POLICY.md) | **客户交付**：版本与安装包对齐、升级/回滚、日志与诊断包、SLA 话术模板 |
| [XCAGI-客户使用说明书.md](XCAGI-客户使用说明书.md) | **客户上手**：桌面版安装、主界面、对话派活、数据对接与本机数据说明（面向老板/业务员） |

## 子项目入口

| 区域 | 说明 |
|------|------|
| [../XCAGI/README.md](../XCAGI/README.md) | 后端 XCAGI 子树说明（若独立检出） |
| [../frontend/README.md](../frontend/README.md) | Web 前端 SPA |

## Historical / 专题归档

| 位置 | 内容 |
|------|------|
| [reports/](reports/) | 阶段性报告与评估；完成态报告见 [reports/_completed/](reports/_completed/)，不覆盖现行规范。 |
| [证据归档指针](evidence/ARCHIVE_POINTER.md) | 历史原件、清单及独立核验限制；未验证原件不得从主干清退。 |
| 文档清退归档（2026-12-23） | 29 篇不可达/已废弃文档已移出工作区，原件与 SHA-256 清单见 `~/XCMAX-archives/docs-triage-20261223/`；需要时从 Git 历史或该归档取回。 |

## 工具与调试脚本说明

| 位置 | 内容 |
|------|------|
| [../tools/debug/README.md](../tools/debug/README.md) | 诊断脚本（如 `diagnose_pro_mode.py`、`diagnose_routes.py`） |
| [../scripts/README.md](../scripts/README.md) | 根级脚本约定与 launchers |

## Regression fixtures

- [ELT / MIMO intake samples](../testdata/elt-intake-samples/README.md) — synthetic xlsx/csv for drop-file → ingest → KB QA
