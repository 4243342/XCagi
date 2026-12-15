# XCAGI 当前版本

> 本文件是版本**数字**的单一事实来源（SSOT）。已发布/候选/客户运行四层关系见 [`docs/architecture/PRODUCT_VERSION_SSOT.md`](docs/architecture/PRODUCT_VERSION_SSOT.md)。完整发布说明见 [`CHANGELOG.md`](CHANGELOG.md)。
> 若 README、发布工作流或下载清单与本文件不一致，必须先修正再发布。

---

## 📦 当前构建候选与工具链映射

| 口径 | 版本 | 用途 |
|------|------|------|
| **XCAGI 稳定产品版本** | `1.0.1.8` | 对外版本、发布目录、下载清单、Windows 文件/产品版本、Python/FastAPI、Android / HarmonyOS `versionName` |
| **工具链兼容版本** | `1.0.1` | npm/Electron、Dart/Flutter、iOS/macOS `MARKETING_VERSION` |

Windows 候选使用上表四段产品版本。每次构建以源码 SHA、安装包摘要和 Actions 回执识别。同版历史交付、真机验收与正式发布可在[产品版本与交付状态说明](docs/architecture/PRODUCT_VERSION_SSOT.md)中分别核对。npm、Electron、Dart pub 和 Apple 市场版本自动取产品版本前三段；表中工具链版本为生成投影。

## 🔗 必须同步的锚点

完整锚点以 [`verify_version_anchors.py`](scripts/dev/verify_version_anchors.py) 的 `ANCHORS` 为准，由 `version_sync.py --apply` 同步。产品线状态另执行 `python scripts/dev/product_lines_status.py generate` 同步。只编辑上表四段产品版本；工具链行、发布火车当前值、候选下载配置及桌面安装包名均为派生值。独立子工程保留自己的包版本。`build-info.json` 是构建身份回执，不随源码版本同步改写；必须由实际构建重新生成。已发布制品、Android 历史制品身份及历史验收记录保持原样。

## 🔒 稳定版规则（本文件即动态 SSOT）

上表「稳定产品版本 / 工具链兼容版本」是现行口径；规则与脚本必须**动态读取本文件**，不得在 `.cursor/rules` 或其他说明里写死某一代版本号。所有新制品、下载清单、发布目录和对外说明必须使用上表产品版本；工具链内部按上表三段映射。构建号、Git SHA、SHA-256 和签名状态用于区分同一稳定版本下的不同构建。

每版 Windows x64、Mac arm64/x64 必须冻结同一 main 完整源码 SHA、产品版本与发布组合；各平台二进制 SHA-256 独立记录。先保留私有候选，再用原包跑实机安装、升级、业务、数据保留及失败恢复；证据齐全并获发布授权后才晋级原字节，禁止验收后重打包。
Windows 使用 `release-desktop` 的 `windows_installer_only=true,candidate_only=true`；Mac 使用 `release-desktop-mac-ota` 的 `candidate_only=true` 分别原生构建两架构。不得用会部署生产的大编排代替候选构建。
Windows 五模式必须同候选全部通过；五模式是隔离安装链检查，不能替代现场 15 项原场景及客户实际旧包升级验收；未签名交付仍保持 stable OTA 关闭。历史制品、证据和发布记录不回写、不跨 SHA 继承；候选通过不等于客户验收或已发布。

任何版本变更都必须先修改本文件，再执行 `version_sync.py --apply` / `verify_version_anchors.py`，并同步 README、CHANGELOG、CI 发布约定、下载清单和 `README.md`；未完成同步前不得发布。

产品定义与领域术语由[仓库根目录的产品宪章](../README.md)维护。

## 📱 各端交付等级（对外口径 SSOT）

| 端 | 等级 | 说明 |
|----|------|------|
| **Windows 桌面** | 签约级 | 主交付面 |
| **macOS 桌面** | 签约级 | arm64 + x64 dmg |
| **Web / 后端** | 签约级 | FastAPI + Vue SPA |
| **Android** | **待发布验收** | Flutter 主线已具备登录、SSE 对话、4 Tab、审批和通知；真机二维码/深链、真实审批与签名发布证据未闭环 |
| **HarmonyOS** | **待发布验收** | Flutter ARM64 未签名构建；main 原包冻结、签名及真机安装和业务验收待完成 |

声称 vs 实测差距见 [`docs/CLAIMED_VS_ACTUAL.md`](docs/CLAIMED_VS_ACTUAL.md)。

相关说明：[README](README.md)、[CHANGELOG](CHANGELOG.md)、[架构](docs/ARCHITECTURE.md)、[能力边界](docs/FEATURE_MAP.md)、[迁移](docs/MIGRATION_REGISTRY.md)。

*2026-12-05 核对候选制品身份与产品宪章引用。*
