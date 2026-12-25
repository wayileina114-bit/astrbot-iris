<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./site/assets/hero-banner-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./site/assets/hero-banner-en-light.svg">
  <img alt="AstrBot-Iris — A deeply customized AstrBot distribution for personal companion experiences" src="./site/assets/hero-banner-en-dark.svg" width="100%">
</picture>

<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong> · <a href="./CHANGELOG.md">Changelog</a> · <a href="./THIRD_PARTY_NOTICES.md">Third-Party Notices</a> · <a href="https://wayileina114-bit.github.io/astrbot-iris/">Live Showcase</a> · <a href="https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest">GitHub Releases</a>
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
  A personal-oriented distribution deeply customized on top of <a href="https://github.com/AstrBotDevs/AstrBot">AstrBot</a> (<code>v4.29.4</code> · AGPL-3.0).<br>
  Bundles Iris source-bound long-term memory, affect &amp; proactive life engine, Shared Desk, Subconscious MRI, Model Routing, and a refreshed Iris theme.<br>
  GitHub Actions prebuilds the frontends and publishes directly to the <code>release</code> branch for effortless, zero-zip pulling and safe one-click updates.
</p>

</div>

---

## Key Highlights

- **Iris Memory & Authoritative Provenance** (`astrbot/core/companion/`): Combines long-term memory, source references (`memory_references.py`), incremental living snapshot compression (`soul/living_snapshot.py`), memory echoes & sleep consolidation (`soul/memory_echoes.py`, `soul/sleep_memory.py`), plus optional C/C++ vector/recall acceleration modules (`_vector_math.c`, `_iris_vector.cpp`, `_iris_recall.cpp`, built manually via [`scripts/build_companion_vector_math.py`](./scripts/build_companion_vector_math.py); automatically falls back to pure Python when not compiled).
- **Companion Console & Subconscious Inspection** (`companion-ui/src/console/`): Unified views covering Shared Desk (`SharedDeskView`), Subconscious MRI (`MriView`), Life Astrolabe & proactive living (`LifeAstrolabe` / `LifeView`), Diaries & Thoughts (`DiariesView` / `ThoughtsView`), Memory Maintenance & Codex (`MemoryMaintenancePanel` / `CodexView`).
- **Dedicated Model Routing View** (`companion-ui/src/routing/`): `RoutingApp.vue` provides task-level model assignment and routing inspection while reusing the host dashboard's Vite/Vue toolchain with zero duplicate installs.
- **Titanium & Obsidian Design System** (`design/tokens.json` + `dashboard/`): Cohesive dark & light visual tokens shared across the admin dashboard, companion console, and live showcase site.
- **Automated Prebuilt Distribution**: Every push to `main` triggers [release-dist.yml](./.github/workflows/release-dist.yml) to compile both Dashboard and Companion UI, syncing the ready-to-run bundle (`astrbot/dashboard/dist/`) to the `release` branch and [Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest).

---

## AstrBot-Iris vs. Upstream AstrBot

| Dimension | Upstream AstrBot | AstrBot-Iris Edition |
| :--- | :--- | :--- |
| **Positioning & Base Version** | General-purpose multi-platform LLM chatbot & dev framework | Personal companion distribution customized on AstrBot `v4.29.4` |
| **Memory & Persona** | Standard conversation context and general memory | Source-bound long-term memory, incremental snapshot compression, memory echoes & sleep consolidation (`astrbot/core/companion/`) |
| **Affect & Proactive Life** | No built-in unified companion state or subconscious UI | Unified companion state, dynamic affect (`astrbot/core/companion/affect.py`), Shared Desk lineage (`astrbot/core/companion/desk_lineage.py`), plus Shared Desk capsules (`desk_capsules.py`) and Subconscious MRI API (`desk_mri_api.py`) under `data/plugins/astrbot_plugin_cat_companion/` |
| **Dashboard Theme** | Default upstream WebUI appearance | Customized Iris `dashboard/` powered by Titanium & Obsidian tokens |
| **Companion Frontend** | Requires building separate panels | Built-in `companion-ui/` dual views: Companion Console (`views/companion`) & Model Routing (`views/模型分工`) |
| **Bundled Plugins** | Core framework only; plugins installed individually | Pre-bundles `astrbot_plugin_cat_companion`, `astrbot_plugin_qq_profile_fetcher`, and `astrbot_plugin_angel_eye` |
| **Distribution & Updates** | Manual sync or local frontend builds | Prebuilt `release` branch + atomic `update.ps1` / `update.sh` scripts preserving all personal data |

---

## System Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./site/assets/architecture-en-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./site/assets/architecture-en-light.svg">
    <img alt="AstrBot-Iris System Architecture Diagram" src="./site/assets/architecture-en-dark.svg" width="100%">
  </picture>
</p>

Key repository directories:

- `astrbot/core/companion/` — Memory, provenance references, affect, Shared Desk lineage, and `soul/` lifecycle modules
- `dashboard/` — Customized AstrBot WebUI (Vue 3.3 / Vite 6 / Vuetify 3.7)
- `companion-ui/` — Dual-view frontend reusing `dashboard/node_modules`, deployed to `data/plugins/astrbot_plugin_cat_companion/views/`
- `data/plugins/` — Bundled ready-to-use plugins
- `design/tokens.json` — Shared dark/light design tokens

---

## Quick Start & Safe One-Click Updates (No Node.js / pnpm Required)

On every push to `main`, GitHub Actions builds the frontends and pushes a **prebuilt bundle** (including `astrbot/dashboard/dist/`) to the **`release`** branch and updates the rolling [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest).

### 1. First-Time Setup (Clone the `release` Branch)

```bash
git clone -b release --single-branch https://github.com/wayileina114-bit/astrbot-iris.git astrbot-iris
cd astrbot-iris
```

- **AstrBot Launcher users (or migrating from upstream AstrBot)**:
  1. Stop the running instance completely and back up your `data/` directory;
  2. Replace the instance's `core` directory with the cloned `astrbot-iris` (**keep your existing `data/cmd_config.json`, `data/data_v4.db`, `data/config/`, `data/plugin_data/`, `data/companion/`, `data/companion_soul/`, and `data/knowledge_base/`**);
  3. Run the updater once before the first launch (on Windows, you can directly double-click `更新Iris.bat` in the repository root) so the prebuilt Iris frontend is synced into `data/dist/`;
  4. Start the instance and perform a hard refresh in your browser (`Ctrl + F5` / `Cmd + Shift + R`).
- The optional C/C++ vector and recall accelerators require no compilation and automatically fall back to pure Python when absent. To compile them manually in an x64 MSVC shell on Windows, see [`scripts/build_companion_vector_math.py`](./scripts/build_companion_vector_math.py).
- If you only need the standalone WebUI static bundle, download `astrbot-iris-webui-dist.zip` from [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest).

### 2. Daily One-Click Update (Preserves Config & Memory Databases)

**Stop AstrBot via Launcher first**, then run the script for your OS from the repository root:

**Windows (Double-click or PowerShell)**:

- Double-click `更新Iris.bat` in the repository root to invoke `update.ps1` safely;
- Or run the PowerShell script directly from the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File .\update.ps1
```

> Common options (untracked personal data always remains untouched):
> - `-Force`: discard local modifications in tracked files and reset to `origin/release`:
>   ```powershell
>   powershell -ExecutionPolicy Bypass -File .\update.ps1 -Force
>   ```
> - `-Rollback`: roll back to the commit recorded in `.iris-last-good-rev` and re-sync `data/dist/`:
>   ```powershell
>   powershell -ExecutionPolicy Bypass -File .\update.ps1 -Rollback
>   ```

**Linux / macOS (Bash)**:

```bash
bash ./update.sh
```

> Supported options and positional arguments: `./update.sh [OPTIONS] [REMOTE] [BRANCH]` (defaults to `origin release`):
> - `--force` / `-f`: discard local tracked modifications and reset to `REMOTE/BRANCH`;
> - `--rollback`: roll back to the commit recorded in `.iris-last-good-rev` and re-sync `data/dist/`;
> - `--help` / `-h`: show usage help.

### 3. What the Update Script Does & Untouched Data Whitelist

Running [update.ps1](./update.ps1) or [update.sh](./update.sh) automatically:

1. Verifies repository sentinels, checks for running AstrBot/Python processes referencing this directory (aborting safely if any are active), and refuses to run when tracked files have uncommitted edits;
2. Fast-forwards `release` with `--ff-only` to pull the latest backend code, bundled plugins, and prebuilt frontend (using `--depth=1` shallow fetch when switching branches or passing `-Force` / `--force`);
3. Atomically syncs `astrbot/dashboard/dist/` to `data/dist/` via `data/.dist-update-staging`, and records the previous `HEAD` in `.iris-last-good-rev` whenever the revision changes.

> **Personal Data Whitelist (Never Touched)**
> - `data/cmd_config.json` (instance configuration & keys)
> - `data/data_v4.db` (chat & memory databases)
> - `data/config/` (plugin & module configuration directory)
> - `data/plugin_data/` (plugin persistent storage directory)
> - `data/companion/` (companion runtime state & associated data)
> - `data/companion_soul/` (companion soul & living snapshot state)
> - `data/knowledge_base/` (local knowledge base directory)
> - Logs and any other custom plugins you installed

Restart AstrBot via AstrBot Launcher once the script completes!

<details>
<summary><strong>Troubleshooting & FAQ (Click to Expand)</strong></summary>

<br>

- **Q1: The updater stops with `Local tracked changes detected` / `Detected local tracked modifications`.**
  Some Git-tracked files were modified locally. Inspect `git status`, back up or run `git stash` first. If you are sure you want to discard tracked edits, run `powershell -ExecutionPolicy Bypass -File .\update.ps1 -Force` on Windows or `bash ./update.sh --force` (or `-f`) on Linux / macOS.

- **Q2: I still see the old upstream WebUI after updating.**
  Perform a hard refresh in your browser (`Ctrl + F5` / `Cmd + Shift + R`) and make sure you ran `update.ps1` or `update.sh` so `astrbot/dashboard/dist/` is synced into `data/dist/`.

- **Q3: Why is `astrbot/dashboard/dist/` missing when cloning `main`?**
  `main` contains source code only; prebuilt artifacts are published exclusively to the `release` branch and [GitHub Releases (`latest`)](https://github.com/wayileina114-bit/astrbot-iris/releases/tag/latest). Users should always clone `release`.

- **Q4: Do I need Node.js or `pnpm install`?**
  **No** — regular users never need Node.js or pnpm. Only developers modifying `dashboard/` or `companion-ui/` source code need Node.js 24+ and pnpm 10+.

- **Q5: What if I forget to stop AstrBot before updating? Are there caveats with `-Rollback` / `--rollback`?**
  Both `update.ps1` and `update.sh` automatically detect active AstrBot/Python processes referencing the repository directory and abort safely before touching files. Even so, you should stop the instance via AstrBot Launcher first so SQLite/runtime state flushes cleanly and in case process enumeration is restricted. Note also that `-Rollback` / `--rollback` relies on the commit recorded in `.iris-last-good-rev` still existing in the local Git object store: on `--depth=1` shallow clones (or after `--force` and Git GC pruning), older commits may no longer be present locally, in which case you must fetch deeper history before rolling back.

</details>

---

## Developer Source Build (`main` Branch)

To modify backend or frontend source code, clone `main` (requirements: Python `>=3.12`, Node.js `24+`, pnpm `10+`; CI uses Node.js `24.13.0` and pnpm `10.28.2`):

```bash
git clone https://github.com/wayileina114-bit/astrbot-iris.git
cd astrbot-iris/dashboard
pnpm install --frozen-lockfile
pnpm run build
cd ..
COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs
```

Notes:
- `companion-ui/build.mjs` reuses Vite and Vue directly from `dashboard/node_modules` with zero duplicate installs. Setting `COMPANION_UI_DEPLOY=1` deploys both built targets (`companion` and `模型分工`) into `data/plugins/astrbot_plugin_cat_companion/views/`.
- To build a single companion view target, pass `companion` or `routing`, e.g. `COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs companion`.
- See [.github/workflows/release-dist.yml](./.github/workflows/release-dist.yml) for the automated release pipeline and [.github/workflows/pages.yml](./.github/workflows/pages.yml) for GitHub Pages deployment.

---

## Bundled & Optional Plugins

| Plugin Directory / Name | Type | Version | Description | Author / Upstream | License |
| :--- | :--- | :--- | :--- | :--- | :--- |
| [`astrbot_plugin_cat_companion`](./data/plugins/astrbot_plugin_cat_companion) | Bundled (in-house) | `v0.1.0` | Cat Companion Core: unified companion state, source-bound memory, affect, diary, Shared Desk, MRI, and Model Routing views (includes prebuilt static assets; supports `aiocqhttp`, requires AstrBot `>=4.29.0`) | AstrBot-Iris | AGPL-3.0 |
| [`astrbot_plugin_qq_profile_fetcher`](./data/plugins/astrbot_plugin_qq_profile_fetcher) | Bundled (in-house) | `v1.0.0` | QQ profile & HD avatar fetcher providing `/查资料`, `/查头像` commands and LLM function tools | Gemini / AstrBot-Iris | AGPL-3.0 |
| [`astrbot_plugin_angel_eye`](./data/plugins/astrbot_plugin_angel_eye) | Bundled (upstream) | `1.1.0` | Angel Eye: QQ group chat history search tool allowing LLMs to query messages by keyword and time | [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) | AGPL-3.0 |
| `astrbot_plugin_listen_music` | **Optional** (not bundled) | — | Music playback plugin; not packaged in this repo — install on demand from AstrBot WebUI Plugin Market or GitHub | [57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music) | Per upstream repo |

> Other community plugins can be installed directly from the AstrBot WebUI Plugin Market.

---

## Changelog, License & Acknowledgments

- **Iris Customization Changelog**: See [`CHANGELOG.md`](./CHANGELOG.md) (upstream AstrBot changelogs remain in [`changelogs/`](./changelogs/)).
- **Third-Party Notices**: See [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md).
- **Contributing Guide**: See [`CONTRIBUTING.md`](./CONTRIBUTING.md).
- This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)**, matching upstream [AstrBot](https://github.com/AstrBotDevs/AstrBot). See [LICENSE](./LICENSE) for details. Bundled plugins and `dashboard/` retain their own `LICENSE` files and copyright notices.
- Thanks to the following upstream projects and contributors:
  - [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) — Core multi-platform chatbot and plugin framework
  - [CodedThemes](https://codedthemes.com/) — Base Vue admin template for `dashboard/` (MIT, see [`dashboard/LICENSE`](./dashboard/LICENSE))
  - [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) — Angel Eye group chat history query plugin
  - [57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music) — Recommended optional music plugin
