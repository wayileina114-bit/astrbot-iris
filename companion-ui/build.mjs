import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import fs from 'node:fs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const coreRoot = path.resolve(__dirname, '..');
const dashboardModules = path.resolve(coreRoot, 'dashboard', 'node_modules');
const requireFromDashboard = createRequire(path.join(coreRoot, 'dashboard', 'package.json'));

function resolvePackageEntry(specifier, fallbackRelativePath) {
  try {
    return requireFromDashboard.resolve(specifier);
  } catch {
    return path.join(dashboardModules, fallbackRelativePath);
  }
}

// Reuse the host dashboard's installed Vite + Vue toolchain with zero duplicate installs.
const viteEntry = resolvePackageEntry('vite', path.join('vite', 'dist', 'node', 'index.js'));
const vuePluginEntry = resolvePackageEntry(
  '@vitejs/plugin-vue',
  path.join('@vitejs', 'plugin-vue', 'dist', 'index.mjs'),
);

const { build } = await import(pathToFileURL(viteEntry).href);
const vuePlugin = (await import(pathToFileURL(vuePluginEntry).href)).default;

const pluginRoot = path.join(coreRoot, 'data', 'plugins', 'astrbot_plugin_cat_companion');
const targets = [
  {
    name: 'companion',
    root: path.join(__dirname, 'src', 'console'),
    outDir: path.join(pluginRoot, 'views', 'companion'),
    publicDir: path.join(__dirname, 'public'),
  },
  {
    name: 'routing',
    root: path.join(__dirname, 'src', 'routing'),
    outDir: path.join(pluginRoot, 'views', '模型分工'),
    publicDir: false,
  },
];

const requested = process.argv.slice(2).filter(Boolean);
const selected = requested.length
  ? targets.filter((t) => requested.includes(t.name))
  : targets;

if (!selected.length) {
  console.error(`Unknown build target(s): ${requested.join(', ')}`);
  process.exit(1);
}

const sharedAlias = {
  '@shared': path.join(__dirname, 'src', 'shared'),
  vue: resolvePackageEntry(
    'vue/dist/vue.runtime.esm-bundler.js',
    path.join('vue', 'dist', 'vue.runtime.esm-bundler.js'),
  ),
  '@lucide/vue': resolvePackageEntry(
    '@lucide/vue',
    path.join('@lucide', 'vue', 'dist', 'esm', 'lucide-vue.mjs'),
  ),
};

for (const target of selected) {
  console.log(`\n[companion-ui] Building "${target.name}" -> ${target.outDir}`);
  // Keep public scene assets clean without wiping unrelated legacy files until cutover.
  const outStage = path.join(__dirname, 'dist', target.name);
  fs.rmSync(outStage, { recursive: true, force: true });

  await build({
    configFile: false,
    root: target.root,
    base: './',
    publicDir: target.publicDir,
    plugins: [vuePlugin()],
    resolve: {
      alias: sharedAlias,
      dedupe: ['vue'],
    },
    build: {
      outDir: outStage,
      emptyOutDir: true,
      target: 'es2020',
      assetsInlineLimit: 4096,
      cssCodeSplit: false,
      rollupOptions: {
        output: {
          entryFileNames: 'assets/[name]-[hash].js',
          chunkFileNames: 'assets/[name]-[hash].js',
          assetFileNames: 'assets/[name]-[hash][extname]',
        },
      },
    },
    logLevel: 'info',
  });

  // Sync stage -> target plugin view directory (only if COMPANION_UI_DEPLOY=1)
  if (process.env.COMPANION_UI_DEPLOY === '1') {
    fs.mkdirSync(target.outDir, { recursive: true });
    fs.cpSync(outStage, target.outDir, { recursive: true, force: true });

    // Prune stale hashed files in assets/ while strictly preserving scenes/ and any non-asset files.
    const stagedAssetsDir = path.join(outStage, 'assets');
    const targetAssetsDir = path.join(target.outDir, 'assets');
    if (fs.existsSync(stagedAssetsDir) && fs.existsSync(targetAssetsDir)) {
      const keep = new Set(fs.readdirSync(stagedAssetsDir));
      const stagedHtmlPath = path.join(outStage, 'index.html');
      if (fs.existsSync(stagedHtmlPath)) {
        const html = fs.readFileSync(stagedHtmlPath, 'utf8');
        for (const m of html.matchAll(/assets\/([A-Za-z0-9._-]+)/g)) keep.add(m[1]);
      }
      let pruned = 0;
      for (const name of fs.readdirSync(targetAssetsDir)) {
        if (!keep.has(name)) {
          fs.rmSync(path.join(targetAssetsDir, name), { force: true });
          pruned += 1;
        }
      }
      if (pruned > 0) console.log(`[companion-ui] Pruned ${pruned} stale asset(s) from ${targetAssetsDir}`);
    }
    fs.rmSync(outStage, { recursive: true, force: true });
    console.log(`[companion-ui] Deployed "${target.name}" -> ${target.outDir} (cleaned staging)`);
  } else {
    console.log(`[companion-ui] Staged "${target.name}" at ${outStage}`);
  }
}
