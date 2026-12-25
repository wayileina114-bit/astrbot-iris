<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/hero-banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./site/assets/hero-banner-light.svg">
  <img alt="AstrBot-Iris — 面向个人伴侣体验深度定制的 AstrBot 发行版" src="./site/assets/hero-banner-dark.svg" width="100%">
</picture>

<p align="center">
  <strong>简体中文</strong> · <a href="./README.en.md">English</a> · <a href="./CHANGELOG.md">更新日志</a> · <a href="./THIRD_PARTY_NOTICES.md">第三方声明</a> · <a href="https://wayileina114-bit.github.io/astrbot-iris/">在线展示官网</a> · <a href="https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest">GitHub Releases</a>
</p>

<p align="center">
  <a href="https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest"><img src="https://img.shields.io/github/v/release/wayileina114-bit/astrbot-iris?style=flat-square&label=Release&color=8B96FF" alt="Release Latest"></a>
  <a href="./.github/workflows/release-dist.yml"><img src="https://img.shields.io/github/actions/workflow/status/wayileina114-bit/astrbot-iris/release-dist.yml?branch=main&style=flat-square&label=CI%20Build&color=3DD68C" alt="CI Build Workflow"></a>
  <a href="./.github/workflows/pages.yml"><img src="https://img.shields.io/github/actions/workflow/status/wayileina114-bit/astrbot-iris/pages.yml?branch=main&style=flat-square&label=Pages%20Deploy&color=63E6F0" alt="Pages Deploy Workflow"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0-F0BD6E?style=flat-square" alt="AGPL-3.0 License"></a>
  <a href="./pyproject.toml"><img src="https://img.shields.io/badge/Python-%3E%3D3.12-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python >=3.12"></a>
  <a href="./dashboard/package.json"><img src="https://img.shields.io/badge/Vue-3.3%20%7C%20Vite%206-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white" alt="Vue 3.3 and Vite 6"></a>
</p>

<p align="center">
  基于 <a href="https://github.com/AstrBotDevs/AstrBot">AstrBot</a>（<code>v4.29.4</code> · AGPL-3.0）深度定制的个人向发行版。<br>
  内置 Iris 长期记忆与权威溯源、动态情绪与主动生活引擎、共享书桌、潜意识 MRI、模型分工面板与全新 Iris 主题前端。<br>
  通过 GitHub Actions 自动编译预制前端并同步 <code>release</code> 分支，朋友无需手动传包即可一键拉取与安全更新。
</p>

</div>

---

## 核心亮点

- **Iris 记忆与权威溯源引擎**（`astrbot/core/companion/`）：结合长期记忆、引用溯源（`memory_references.py`）、增量快照压缩（`soul/living_snapshot.py`）、记忆回响与睡眠整理（`soul/memory_echoes.py`、`soul/sleep_memory.py`），并提供可选的 C/C++ 向量与召回加速模块（`_vector_math.c`、`_iris_vector.cpp`、`_iris_recall.cpp`，需通过 [`scripts/build_companion_vector_math.py`](./scripts/build_companion_vector_math.py) 手动编译；未编译或加载失败时自动降级为纯 Python 实现）。
- **伴侣控制台与潜意识观测**（`companion-ui/src/console/`）：围绕共享书桌（`SharedDeskView`）、潜意识 MRI（`MriView`）、星盘与主动生活（`LifeAstrolabe` / `LifeView`）、日记与思绪（`DiariesView` / `ThoughtsView`）、记忆维护与图鉴（`MemoryMaintenancePanel` / `CodexView`）构建一体化视图。
- **独立模型分工与路由视图**（`companion-ui/src/routing/`）：通过 `RoutingApp.vue` 直观管理不同任务的模型分工与运行配置，与主机前端共享依赖、零重复安装。
- **Titanium & Obsidian 视觉体系**（`design/tokens.json` + `dashboard/`）：深邃星夜与温润日间双主题设计令牌，贯穿管理后台、伴侣控制台与在线展示官网。
- **开箱即用的预编译分发**：每次推送 `main` 时，[release-dist.yml](./.github/workflows/release-dist.yml) 自动构建 Dashboard 与 Companion UI，将含 `astrbot/dashboard/dist/` 的即用版发布到 `release` 分支及 [Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest)。

---

## 与原生上游 AstrBot 核心差异

| 维度 | 原生上游 AstrBot | AstrBot-Iris 定制版 |
| :--- | :--- | :--- |
| **定位与核心版本** | 通用多平台 LLM 聊天机器人与开发框架 | 基于 AstrBot `v4.29.4` 深度定制的个人向伴侣发行版 |
| **记忆与人格系统** | 标准对话上下文与通用记忆能力 | 内置长期记忆、权威引用溯源、增量快照压缩、记忆回响与睡眠整理（`astrbot/core/companion/`） |
| **情绪与主动生活** | 无内置统一伴侣状态与潜意识视图 | 统一伴侣状态、动态情绪（`astrbot/core/companion/affect.py`）、共享书桌谱系（`astrbot/core/companion/desk_lineage.py`），以及内置插件 `data/plugins/astrbot_plugin_cat_companion/` 下的书桌胶囊（`desk_capsules.py`）与潜意识 MRI 接口（`desk_mri_api.py`） |
| **管理端视觉与交互** | 上游默认 WebUI 风格 | 定制 Iris 主题 `dashboard/`（Titanium & Obsidian 设计令牌） |
| **伴侣专属前端** | 需自行开发独立面板 | 内置 `companion-ui/` 双视图：伴侣控制台（`views/companion`）与模型分工（`views/模型分工`） |
| **内置插件矩阵** | 仅含核心框架，插件需逐一安装 | 预置 `astrbot_plugin_cat_companion`、`astrbot_plugin_qq_profile_fetcher`、`astrbot_plugin_angel_eye` |
| **分发与朋友更新** | 需手动同步或自行编译前端 | `release` 分支自带预编译前端产物，`update.ps1` / `update.sh` 一键安全更新并保留个人数据 |

---

## 系统全景架构

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./site/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./site/assets/architecture-light.svg">
    <img alt="AstrBot-Iris 系统全景架构图" src="./site/assets/architecture-dark.svg" width="100%">
  </picture>
</p>

关键仓库目录说明：

- `astrbot/core/companion/` — 记忆、权威溯源、动态情绪、共享书桌谱系与 `soul/` 生命周期模块
- `dashboard/` — 定制版 AstrBot WebUI（Vue 3.3 / Vite 6 / Vuetify 3.7）
- `companion-ui/` — 复用宿主 `dashboard/node_modules` 的双视图前端源码，构建产物部署至 `data/plugins/astrbot_plugin_cat_companion/views/`
- `data/plugins/` — 内置即用插件目录
- `design/tokens.json` — 全局深/浅主题视觉令牌

---

## 朋友极速上手与安全一键更新（无需安装 Node.js / pnpm）

本仓库通过 GitHub Actions 在每次推送 `main` 时自动编译前端，并将**包含预编译前端产物**（`astrbot/dashboard/dist/`）的即用版本同步到 **`release`** 分支，同时发布到 [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest)。

### 1. 首次获取（克隆 `release` 分支）

```bash
git clone -b release --single-branch https://github.com/wayileina114-bit/astrbot-iris.git astrbot-iris
cd astrbot-iris
```

- 如果使用 **AstrBot Launcher**（或从原生 AstrBot 迁移）：
  1. 先完整停止当前实例，并备份个人数据目录 `data/`；
  2. 将实例的 `core` 目录替换为克隆好的 `astrbot-iris`（**完整保留原有的 `data/cmd_config.json`、`data/data_v4.db`、`data/config/`、`data/plugin_data/`、`data/companion/`、`data/companion_soul/`、`data/knowledge_base/` 等个人数据**）；
  3. 首次启动前运行一次下方对应的更新脚本（Windows 可直接双击根目录的 `更新Iris.bat`），它会自动将预编译前端同步到 `data/dist/`；
  4. 启动实例后在浏览器按 `Ctrl + F5`（macOS 为 `Cmd + Shift + R`）强制刷新，即可看到 Iris 主题与伴侣入口。
- 可选 C/C++ 向量与召回加速模块默认无需编译，未编译时会自动使用纯 Python 降级路径；如需在 Windows x64 MSVC 环境下手动构建，可参考 [`scripts/build_companion_vector_math.py`](./scripts/build_companion_vector_math.py)。
- 如只需单独覆盖 WebUI 静态包，也可前往 [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest) 下载 `astrbot-iris-webui-dist.zip`。

### 2. 日常一键更新（保留你的配置和记忆数据库）

**先通过 Launcher 停止 AstrBot**，然后在项目根目录运行对应脚本：

**Windows（双击或 PowerShell）**：

- 直接双击仓库根目录的 `更新Iris.bat` 即可调用 `update.ps1` 完成安全更新；
- 也可在根目录手动执行 PowerShell 脚本：

```powershell
powershell -ExecutionPolicy Bypass -File .\update.ps1
```

> 常用可选参数（均不会触碰未跟踪的个人数据文件）：
> - `-Force`：丢弃本地已跟踪文件改动并强制重置到远端 `origin/release`：
>   ```powershell
>   powershell -ExecutionPolicy Bypass -File .\update.ps1 -Force
>   ```
> - `-Rollback`：按上次更新记录的 `.iris-last-good-rev` 回滚代码并重新同步 `data/dist/`：
>   ```powershell
>   powershell -ExecutionPolicy Bypass -File .\update.ps1 -Rollback
>   ```

**Linux / macOS（Bash）**：

```bash
bash ./update.sh
```

> 支持的选项与位置参数：`./update.sh [OPTIONS] [REMOTE] [BRANCH]`（默认 `origin release`）：
> - `--force` / `-f`：丢弃本地已跟踪文件改动并强制重置到远端分支；
> - `--rollback`：按 `.iris-last-good-rev` 回滚到上次更新前的提交并重新同步 `data/dist/`；
> - `--help` / `-h`：查看完整帮助说明。

### 3. 更新脚本做了什么 & 个人数据白名单

运行 [update.ps1](./update.ps1) 或 [update.sh](./update.sh) 时，会自动完成：

1. 校验仓库哨兵、检测当前目录是否存在仍在运行的 AstrBot/Python 进程（若仍在运行会自动安全中止），并检查是否存在未提交的已跟踪改动（保护你的本地修改）；
2. 在 `release` 分支上默认以 `--ff-only` 快进拉取最新后端代码、内置插件与预编译前端（切换分支或使用 `-Force` / `--force` 时执行 `--depth=1` 浅拉取并重置）；
3. 通过暂存目录 `data/.dist-update-staging` 将最新的 `astrbot/dashboard/dist/` 原子同步到 `data/dist/`，并在提交发生变化时将旧提交写入 `.iris-last-good-rev` 作为回滚锚点。

> **绝不覆盖的个人数据白名单**
> - `data/cmd_config.json`（实例配置与密钥）
> - `data/data_v4.db`（会话与记忆数据库）
> - `data/config/`（插件与模块配置目录）
> - `data/plugin_data/`（插件持久化数据目录）
> - `data/companion/`（伴侣运行状态与关联数据目录）
> - `data/companion_soul/`（伴侣灵魂与长期快照状态）
> - `data/knowledge_base/`（本地知识库目录）
> - 运行日志与其他自行安装的自定义插件

更新完成后重新通过 AstrBot Launcher 启动即可！

<details>
<summary><strong>常见问题与避坑 FAQ（点击展开）</strong></summary>

<br>

- **Q1：运行更新脚本后提示 `Local tracked changes detected` / `Detected local tracked modifications` 怎么办？**
  这说明仓库中有已被 Git 跟踪的文件被手动改过。请先检查 `git status` 并自行备份或 `git stash`；如果确认丢弃这些代码改动，Windows 可运行 `powershell -ExecutionPolicy Bypass -File .\update.ps1 -Force`，Linux / macOS 可运行 `bash ./update.sh --force`（或 `-f`）。

- **Q2：启动后看到的还是旧版官方 WebUI，没有 Iris 主题？**
  浏览器强刷缓存（`Ctrl + F5` / `Cmd + Shift + R`），并确认已运行过 `update.ps1` 或 `update.sh`（该脚本会把 `astrbot/dashboard/dist/` 同步至 `data/dist/`，防止旧缓存遮蔽）。

- **Q3：为什么克隆 `main` 分支后找不到 `astrbot/dashboard/dist/`？**
  `main` 分支保存前端源码，预编译产物只在 `release` 分支与 [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest) 中提供。普通用户请务必克隆 `release` 分支。

- **Q4：需要运行 `pnpm install` 或安装 Node.js 吗？**
  普通用户和朋友**完全不需要**。只有想自己修改 `dashboard/` 或 `companion-ui/` 源码的开发者才需要 Node.js 24+ 与 pnpm 10+。

- **Q5：更新时忘记先停止 AstrBot 怎么办？使用 `-Rollback` / `--rollback` 有什么前提？**
  `update.ps1` 与 `update.sh` 均已内置活跃进程检测：若发现本目录仍有运行中的 AstrBot/Python 进程，会自动安全中止而不会半途改写文件。不过仍建议先在 AstrBot Launcher 中手动停止实例（以确保数据库与状态优雅落盘，且避免受限环境下无法枚举进程）。另外，`-Rollback` / `--rollback` 依赖 `.iris-last-good-rev` 中记录的旧提交仍保留在本地 Git 对象库中——若仓库以 `--depth=1` 浅克隆或经 `--force` / Git GC 清理导致旧提交不在本地，回滚将无法直接恢复，此时请先抓取历史或重新克隆对应提交。

</details>

---

## 开发者从源码构建（`main` 分支）

如果你想基于源码自行修改后端或前端，请克隆 `main` 分支（环境要求：Python `>=3.12`、Node.js `24+`、pnpm `10+`；CI 使用 Node.js `24.13.0` 与 pnpm `10.28.2`）：

```bash
git clone https://github.com/wayileina114-bit/astrbot-iris.git
cd astrbot-iris/dashboard
pnpm install --frozen-lockfile
pnpm run build
cd ..
COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs
```

说明：
- `companion-ui/build.mjs` 直接复用 `dashboard/node_modules` 中的 Vite 与 Vue 工具链，无需在 `companion-ui/` 重复安装依赖；设置 `COMPANION_UI_DEPLOY=1` 时会将构建结果同步至 `data/plugins/astrbot_plugin_cat_companion/views/`（含 `companion` 与 `模型分工` 两个目标）。
- 仅构建单个伴侣前端目标时，可追加参数 `companion` 或 `routing`，例如：`COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs companion`。
- 自动化发布流程见 [.github/workflows/release-dist.yml](./.github/workflows/release-dist.yml)，GitHub Pages 部署流程见 [.github/workflows/pages.yml](./.github/workflows/pages.yml)。

---

## 内置与可选插件

| 插件目录 / 名称 | 类型 | 版本 | 说明 | 作者 / 上游来源 | 协议 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| [`astrbot_plugin_cat_companion`](./data/plugins/astrbot_plugin_cat_companion) | 内置（自研） | `v0.1.0` | Cat Companion Core：统一伴侣状态、溯源记忆、情绪、日记、共享书桌、MRI 与模型分工视图（含预编译静态资源；支持 `aiocqhttp`，要求 AstrBot `>=4.29.0`） | AstrBot-Iris | AGPL-3.0 |
| [`astrbot_plugin_qq_profile_fetcher`](./data/plugins/astrbot_plugin_qq_profile_fetcher) | 内置（自研） | `v1.0.0` | QQ 资料与高清头像获取插件，提供 `/查资料`、`/查头像` 指令及 LLM 函数工具 | Gemini / AstrBot-Iris | AGPL-3.0 |
| [`astrbot_plugin_angel_eye`](./data/plugins/astrbot_plugin_angel_eye) | 内置（上游） | `1.1.0` | 天使之眼：群聊聊天记录查询工具，支持按关键词和时间回看 QQ 群聊记录 | [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) | AGPL-3.0 |
| `astrbot_plugin_listen_music` | **可选**（未内置） | — | 听歌插件；未直接打包进仓库，可在 AstrBot WebUI 插件市场或上游 GitHub 按需安装 | [57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music) | 以上游仓库为准 |

> 其他社区插件请直接在 AstrBot WebUI 插件市场按需安装。

---

## 更新日志、开源协议与致谢

- **Iris 定制演进日志**：见 [`CHANGELOG.md`](./CHANGELOG.md)（上游 AstrBot 自身变更日志保留在 [`changelogs/`](./changelogs/)）。
- **第三方许可与致谢汇总**：见 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)。
- **贡献指南**：见 [`CONTRIBUTING.md`](./CONTRIBUTING.md)。
- 本项目遵循与上游 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 相同的 **GNU Affero General Public License v3.0 (AGPL-3.0)**，详见 [LICENSE](./LICENSE)。各内置插件及 `dashboard/` 均保留其独立的 `LICENSE` 与原版权声明。
- 衷心感谢以下上游项目与社区贡献者：
  - [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) — 核心多平台机器人与插件框架
  - [CodedThemes](https://codedthemes.com/) — `dashboard/` 基础模板（MIT，详见 [`dashboard/LICENSE`](./dashboard/LICENSE)）
  - [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) — 天使之眼群聊记录检索插件
  - [57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music) — 推荐可选听歌插件
