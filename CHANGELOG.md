# CHANGELOG — AstrBot-Iris

本文件记录 **AstrBot-Iris** 衍生发行版相对上游 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（基线 `v4.29.4` · AGPL-3.0）的定制演进日志。

上游 AstrBot 自身的版本变更历史保留在 [`changelogs/`](./changelogs/) 目录中，二者清晰区隔。

---

## [Iris 滚动发布演进（`main` → `release` / `latest`）]

### 2026-12-30 · 对话内存优化、表情包选图与模型决策修复

- 对话结束后，后台任务和回调会更早释放消息对象。历史消息的身份核验复用已有查询结果，保留原有的身份和访问权限检查。
- 调整表情包提示词，引导模型先按情绪或画面搜索，再发送指定候选。搜索不可用时仍可按分类随机选图。
- 修复 System One 选择和评分时因概率四舍五入而误判结果无效的问题。超出容差或格式错误的结果仍会被拒绝。
- 补齐来源媒体的 8 KiB 内联阈值，修复部分模块加载失败的问题。其他媒体的默认阈值保持不变。
- 补齐插件通过 `Context.llm_generate` 调用模型的用量统计，并修复静默跨日时未重置每日行动计数的问题。

### 2026-12-25 · 公开仓门面清理、隐私脱敏与 AGPL-3.0 合规闭环

- **文档与门面整理**
  - 移除根目录上游多语言冗余说明（`README_es.md`、`README_fr.md`、`README_ja.md`、`README_ru.md`、`README_zh.md`、`README_zh-TW.md`），统一以中英双语 [`README.md`](./README.md) 与 [`README.en.md`](./README.en.md) 作为主入口。
  - 移除内部阶段性设计草稿（`docs/design/iris-iv*.md`）。
  - 移除上游专用配置 `.github/auto_assign.yml` 与 `.github/FUNDING.yml`。
- **协作模板本地化**
  - 重写 `.github/ISSUE_TEMPLATE/`（中英 Bug 报告、功能建议与 `config.yml`）、`.github/PULL_REQUEST_TEMPLATE.md` 与 `.github/copilot-instructions.md`，对齐 AstrBot-Iris 仓库、构建命令与隐私脱敏要求。
  - 精简并本地化 [`CONTRIBUTING.md`](./CONTRIBUTING.md)，对齐 `dashboard`、`companion-ui/build.mjs`、`design/sync-tokens.mjs`、`ruff` 与隔离单测流程。
- **隐私脱敏与元数据修正**
  - `scripts/audit_db_maintenance.py` 默认数据库路径由本机盘符路径改为相对路径 `data/data_v4.db`。
  - `data/plugins/astrbot_plugin_angel_eye/tests/test_migrations.py` 中的具体群号、QQ 号、昵称、群名、消息 ID 与媒体 `fileid`/`rkey` 全面替换为合成占位符。
  - 修正 `astrbot_plugin_cat_companion` 与 `astrbot_plugin_qq_profile_fetcher` 的 `metadata.yaml`（`author` 与 `repo` 指向 AstrBot-Iris 正式仓库）。
- **AGPL-3.0 合规闭环**
  - 新增 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) 汇总上游 AstrBot、CodedThemes、KaTeX、`astrbot_plugin_angel_eye` 及核心依赖的开源许可与致谢。
  - 在 [`FIRST_NOTICE.md`](./FIRST_NOTICE.md) 与 [`FIRST_NOTICE.en-US.md`](./FIRST_NOTICE.en-US.md) 顶部加注 AstrBot-Iris 衍生发行版边界横幅（完整保留原 AGPL/反诈声明）。
  - 在 `dashboard/src/views/AboutPage.vue` 并列保留上游 AstrBot 入口与 **AstrBot-Iris 对应源码入口**（满足 AGPL-3.0 §13）。
  - 在 `data/plugins/astrbot_plugin_angel_eye/README.md` 补齐 AGPL-3.0 §5(a) 本地修改声明与日期，并将 `GPL-3.0` 笔误统一为 `AGPL-3.0`。
- **使用文档补全**
  - 在 `README.md` 与 `README.en.md` 中补齐个人数据白名单（含 `data/config/`、`data/plugin_data/`、`data/companion/`、`data/knowledge_base/`）、`CHANGELOG.md` 入口、可选 C/C++ 加速模块的纯 Python 自动降级说明，以及 Windows 更新启动与实例迁移指引。

### AstrBot-Iris 基线定制能力（基于 AstrBot `v4.29.4`）

- **Iris 记忆与伴侣内核（`astrbot/core/companion/`）**
  - 引入长期记忆、权威引用溯源（`memory_references.py`）、增量生活快照（`soul/living_snapshot.py`）、记忆回响与睡眠整理（`soul/memory_echoes.py`、`soul/sleep_memory.py`）。
  - 引入动态情绪（`affect.py`）与共享书桌谱系（`desk_lineage.py`）；在内置插件 `data/plugins/astrbot_plugin_cat_companion/` 中提供书桌胶囊（`desk_capsules.py`）与潜意识 MRI 接口（`desk_mri_api.py`）。
  - 提供可选 C/C++ 加速模块（`_vector_math.c`、`_iris_vector.cpp`、`_iris_recall.cpp`，通过 `scripts/build_companion_vector_math.py` 手动编译）；未编译或加载失败时自动降级为纯 Python 实现。
- **双前端与统一设计令牌**
  - 新增 `design/tokens.json` 与 `design/sync-tokens.mjs`，统一 Titanium & Obsidian 深/浅主题令牌。
  - 定制 `dashboard/` WebUI 主题。
  - 新增 `companion-ui/` 双视图源码（伴侣控制台与模型分工），复用 `dashboard/node_modules` 并部署至 `data/plugins/astrbot_plugin_cat_companion/views/`。
- **内置插件矩阵**
  - `astrbot_plugin_cat_companion`：Cat Companion Core 伴侣核心插件与静态视图。
  - `astrbot_plugin_qq_profile_fetcher`：QQ 资料与高清头像获取插件。
  - `astrbot_plugin_angel_eye`：基于上游 `kawayiYokami/astrbot_plugin_angel_eye` 内置的群聊历史查询插件（含本地维护与迁移单测脱敏）。
- **分发与展示**
  - 通过 `.github/workflows/release-dist.yml` 自动构建预编译前端并同步 `release` 分支与 GitHub Releases。
  - 通过 `.github/workflows/pages.yml` 部署 `site/` 在线交互展示官网。
  - 提供 `update.ps1` 与 `update.sh` 一键安全更新脚本。
