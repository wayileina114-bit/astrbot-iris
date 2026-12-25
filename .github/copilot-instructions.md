# AstrBot-Iris Development Instructions

**AstrBot-Iris** is a personal-oriented distribution deeply customized on top of upstream [AstrBot](https://github.com/AstrBotDevs/AstrBot) (`v4.29.4`, AGPL-3.0). It bundles source-bound companion memory and affect engines (`astrbot/core/companion/`), a themed Vue 3 dashboard (`dashboard/`), a dual-view companion frontend (`companion-ui/`), unified design tokens (`design/tokens.json`), and three bundled plugins (`astrbot_plugin_cat_companion`, `astrbot_plugin_qq_profile_fetcher`, `astrbot_plugin_angel_eye`).

## Branch & Distribution Model

- **`main`**: Source code branch. Automated builds run via `.github/workflows/release-dist.yml` (prebuilt bundle to `release` branch & GitHub Releases) and `.github/workflows/pages.yml` (`site/` GitHub Pages showcase).
- **`release`**: Ready-to-run branch containing prebuilt `astrbot/dashboard/dist/`. End users clone `release` and update via `update.ps1` / `update.sh` (without needing Node.js or pnpm).

## Local Development & Verification Commands

### Python Backend
- **Python 3.12+ required** (see `.python-version` and `pyproject.toml`).
- Check code style and formatting:
  - `ruff check .` (or scoped to modified files)
  - `ruff format --check .`
- Run focused regression tests isolated from live `data/` (never read/write a user's live `data/cmd_config.json` or `data/data_v4.db`):
  - `python -m pytest <path-to-test-file>`
- Optional C/C++ acceleration modules (`astrbot/core/companion/_vector_math.c`, `_iris_vector.cpp`, `_iris_recall.cpp`) are compiled manually via `scripts/build_companion_vector_math.py`. Runtime automatically falls back to pure Python when extensions are absent.

### Design Tokens
- Whenever `design/tokens.json` or generated theme outputs change, run:
  - `node design/sync-tokens.mjs --check`

### Dashboard (`dashboard/`)
- Use Node.js 24+ and pnpm 10+ (CI uses Node.js `24.13.0` and pnpm `10.28.2`).
- Build command:
  ```bash
  cd dashboard
  pnpm install --frozen-lockfile
  pnpm run build
  ```

### Companion UI (`companion-ui/`)
- Reuses `dashboard/node_modules` (do **not** install duplicate packages inside `companion-ui/`).
- Build and deploy both targets (`companion` and `模型分工`):
  ```bash
  COMPANION_UI_DEPLOY=1 node companion-ui/build.mjs
  ```

## Documentation & Compliance Rules

- Primary docs are bilingual: `README.md` (Simplified Chinese) and `README.en.md` (English).
- Iris customization history goes in root `CHANGELOG.md`; upstream history remains in `changelogs/`.
- Keep `THIRD_PARTY_NOTICES.md` accurate and never delete or alter root `LICENSE`, `dashboard/LICENSE`, or plugin `LICENSE` files.
- Comply with **AGPL-3.0 §5(a)** (document modifications and dates on modified upstream files) and **§13** (keep corresponding source link `https://github.com/wayileina114-bit/astrbot-iris` accessible in `dashboard/src/views/AboutPage.vue`).
- **Privacy**: Never commit real QQ/group IDs, API keys, tokens, private chat logs, or local absolute drive paths (use synthetic placeholders in tests and relative paths such as `data/data_v4.db` in scripts).
