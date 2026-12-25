# Third-Party Notices & Attributions

**AstrBot-Iris** is a derivative distribution built on top of **AstrBot** (`v4.29.4`) and licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** (see [`LICENSE`](./LICENSE)).

This document summarizes upstream projects, bundled plugins, template attributions, and notable open-source libraries used in this repository. All original license files and copyright notices are preserved verbatim.

---

## 1. Core Upstream & Bundled Plugins

| Component | Upstream / Author | License | License File / Notes |
| :--- | :--- | :--- | :--- |
| **AstrBot** (`v4.29.4`) | [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) | AGPL-3.0-or-later | [`LICENSE`](./LICENSE). AstrBot-Iris modifies the core, adds `astrbot/core/companion/`, customizes `dashboard/`, and adds `companion-ui/`. |
| **astrbot_plugin_angel_eye** (`1.1.0`) | [kawayiYokami/astrbot_plugin_angel_eye](https://github.com/kawayiYokami/astrbot_plugin_angel_eye) | AGPL-3.0 | [`data/plugins/astrbot_plugin_angel_eye/LICENSE`](./data/plugins/astrbot_plugin_angel_eye/LICENSE). Locally modified for AstrBot-Iris bundling (see modification notice in [`data/plugins/astrbot_plugin_angel_eye/README.md`](./data/plugins/astrbot_plugin_angel_eye/README.md) per AGPL-3.0 §5(a)). |
| **astrbot_plugin_cat_companion** (`v0.1.0`) | AstrBot-Iris | AGPL-3.0 | [`data/plugins/astrbot_plugin_cat_companion/LICENSE`](./data/plugins/astrbot_plugin_cat_companion/LICENSE). Bundled in-house plugin. |
| **astrbot_plugin_qq_profile_fetcher** (`v1.0.0`) | Gemini / AstrBot-Iris | AGPL-3.0 | [`data/plugins/astrbot_plugin_qq_profile_fetcher/LICENSE`](./data/plugins/astrbot_plugin_qq_profile_fetcher/LICENSE). Bundled in-house plugin. |

### Recommended Optional Plugin (Not Bundled)

- **astrbot_plugin_listen_music** — [57Darling02/astrbot_plugin_listen_music](https://github.com/57Darling02/astrbot_plugin_listen_music). Not included in this repository; users may install it separately per its upstream license.

---

## 2. Dashboard UI Template & Key Frontend Libraries

The `dashboard/` directory inherits its base Vue admin template from **CodedThemes**, and reuses open-source libraries declared in [`dashboard/package.json`](./dashboard/package.json).

| Project / Package | Author / Source | License | Notes |
| :--- | :--- | :--- | :--- |
| **CodedThemes Vue Admin Template** (`dashboard/`) | CodedThemes (Copyright (c) 2023 CodedThemes) | MIT | Full license text preserved in [`dashboard/LICENSE`](./dashboard/LICENSE). |
| **KaTeX** (`katex`) | Khan Academy / [KaTeX](https://github.com/KaTeX/KaTeX) | MIT | Math typesetting in Markdown rendering (`dashboard/package.json`). |
| **Vue / Vue Router / Pinia / vue-i18n** | Vue.js contributors | MIT | Frontend application framework, routing, state, and localization. |
| **Vuetify** (`vuetify`) | Vuetify LLC / contributors | MIT | Material UI component library for `dashboard/`. |
| **Vite** (`vite`) | Vite contributors | MIT | Frontend bundler shared by `dashboard/` and `companion-ui/`. |
| **Monaco Editor** (`monaco-editor`) | Microsoft | MIT | In-browser code/config editor. |
| **Mermaid** (`mermaid`) | Knut Sveidqvist / Mermaid contributors | MIT | Diagram rendering in Markdown views. |
| **highlight.js** / **Shiki** | highlight.js / Shiki contributors | BSD-3-Clause / MIT | Syntax highlighting. |
| **markdown-it** / **DOMPurify** | markdown-it / cure53 contributors | MIT / MPL-2.0 or Apache-2.0 | Markdown parsing and HTML sanitization. |
| **ApexCharts** / **vue3-apexcharts** | ApexCharts contributors | MIT | Charts and telemetry visuals. |
| **@mdi/font** / **@lucide/vue** | Pictogrammers / Lucide contributors | Apache-2.0 & MIT / ISC | UI icon sets. |
| **Tiptap** (`@tiptap/*`) | überdosis / Tiptap contributors | MIT | Rich text editing components. |
| **axios** / **lodash** / **date-fns** / **qrcode** | Respective open-source contributors | MIT | HTTP, utility, date, and QR rendering libraries. |

> Note: Exact installed dependency licenses are governed by each package's own `LICENSE` file in `node_modules/` and Python site-packages. For the complete list of direct dependencies, refer to [`dashboard/package.json`](./dashboard/package.json) and [`pyproject.toml`](./pyproject.toml).

---

## 3. AGPL-3.0 Compliance & Corresponding Source

In accordance with **AGPL-3.0 §5(a)** and **§13**:

- Modified files carry appropriate modification notices (see [`CHANGELOG.md`](./CHANGELOG.md) and [`data/plugins/astrbot_plugin_angel_eye/README.md`](./data/plugins/astrbot_plugin_angel_eye/README.md)).
- Users interacting with a networked instance of AstrBot-Iris may access the Corresponding Source at:
  **https://github.com/wayileina114-bit/astrbot-iris**
- The original upstream AstrBot source code is available at:
  **https://github.com/AstrBotDevs/AstrBot**

---

## 4. Acknowledgments

Thank you to the AstrBot maintainers and community, CodedThemes, KaTeX, kawayiYokami, 57Darling02, and every open-source contributor whose work makes AstrBot-Iris possible.
