# AstrBot-Iris（定制版 AstrBot + 伴侣系统插件）

基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（AGPL-3.0）深度定制的个人向版本，内置 Iris 长期记忆与权威溯源、动态情绪与主动生活引擎、共享书桌、潜意识 MRI、模型分工面板与全新 Iris 主题前端，方便朋友直接从 GitHub 拉取与自动更新，无需手动传分享包。

## 内置内容

- **AstrBot Iris 定制核心**：`astrbot/`（含记忆溯源、增量快照压缩、模型分工与稳定性优化）
- **定制前端界面**：`dashboard/`（Iris 主题与交互优化）与 `companion-ui/`（伴侣控制台 / 模型分工）
- **内置插件**（位于 `data/plugins/`）：
  - `astrbot_plugin_cat_companion`（自研：伴侣控制台、共享书桌、MRI、模型分工视图，已含预编译静态资源）
  - `astrbot_plugin_qq_profile_fetcher`（自研：QQ 资料辅助获取）
  - `astrbot_plugin_angel_eye`（上游：[kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye)，保留原 AGPL-3.0 协议与版权声明）

> **可选第三方插件（未直接打包，需自行按需安装）**：
> - `astrbot_plugin_listen_music`：[57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music)（可在 AstrBot 插件市场/GitHub 地址直接安装）
> - 其他社区插件请直接在 AstrBot WebUI 插件市场安装。

---

## 推荐安装与一键更新（无需安装 Node.js / pnpm）

本仓库通过 GitHub Actions 在每次推送 `main` 时自动编译前端，并将**包含预编译前端产物**（`astrbot/dashboard/dist/`）的即用版本同步到 **`release`** 分支，同时发布到 [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest)。

### 1. 首次获取（克隆 `release` 分支）

```bash
git clone -b release --single-branch https://github.com/wayileina114-bit/astrbot-iris.git astrbot-iris
cd astrbot-iris
```

- 如果使用 **AstrBot Launcher**：将实例的 `core` 目录替换为克隆好的 `astrbot-iris`（**保留你原有的 `data/cmd_config.json`、`data/data_v4.db`、`data/companion_soul/` 等个人数据**），然后通过 Launcher 启动即可。
- 首次启动前建议运行一次更新脚本，会自动将预编译前端同步到 `data/dist/`。

### 2. 日常一键更新（保留你的配置和记忆数据库）

**先通过 Launcher 停止 AstrBot**，然后在项目根目录运行：

- **Windows（PowerShell）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\update.ps1
  ```
- **Linux / macOS**：
  ```bash
  bash ./update.sh
  ```

更新脚本会自动：
1. 从 `origin/release` 拉取最新后端代码、内置插件与预编译前端；
2. 将最新的 `astrbot/dashboard/dist/` 原子同步到 `data/dist/`（避免被旧版官方前端缓存遮蔽）；
3. **绝对不会触碰**你的 `data/cmd_config.json`、`data/data_v4.db`、`data/companion_soul/`、日志与其他自定义插件。

更新完成后重新通过 AstrBot Launcher 启动即可！

---

## 开发者从源码构建（`main` 分支）

如果你想基于源码自行修改前端，请克隆 `main` 分支（需 Node.js 24+ 与 pnpm 10+）：

```bash
git clone https://github.com/wayileina114-bit/astrbot-iris.git
cd astrbot-iris/dashboard
pnpm install --frozen-lockfile
pnpm run build
cd ..
COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs
```

---

## 开源协议与致谢

- 本项目遵循与上游 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 相同的 **GNU Affero General Public License v3.0 (AGPL-3.0)**，详见 [LICENSE](./LICENSE)。
- 感谢 [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) 与 [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) 及其社区贡献者。
