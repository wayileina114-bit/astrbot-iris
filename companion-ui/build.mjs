import { createRequire } from 'node:module';
import crypto from 'node:crypto';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import fs from 'node:fs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const coreRoot = path.resolve(__dirname, '..');
const dashboardModules = path.resolve(coreRoot, 'dashboard', 'node_modules');
const require = createRequire(import.meta.url);

// Reuse the host dashboard's installed Vite + Vue toolchain with zero duplicate installs.
const { build } = await import(
  'file://' + path.join(dashboardModules, 'vite', 'dist', 'node', 'index.js').replace(/\\/g, '/')
);
const vuePlugin = (
  await import(
    'file://' + path.join(dashboardModules, '@vitejs', 'plugin-vue', 'dist', 'index.mjs').replace(/\\/g, '/')
  )
).default;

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

const rawArgs = process.argv.slice(2).filter(Boolean);
const inspectFlag = rawArgs.includes('--inspect-build-id');
const requested = rawArgs.filter((arg) => !arg.startsWith('--'));
const selected = requested.length
  ? targets.filter((t) => requested.includes(t.name))
  : targets;

if (!selected.length) {
  console.error(`Unknown build target(s): ${requested.join(', ')}`);
  process.exit(1);
}

const sharedAlias = {
  '@shared': path.join(__dirname, 'src', 'shared'),
  vue: path.join(dashboardModules, 'vue', 'dist', 'vue.runtime.esm-bundler.js'),
  '@lucide/vue': path.join(dashboardModules, '@lucide', 'vue', 'dist', 'esm', 'lucide-vue.mjs'),
};

const SOURCE_EXTENSIONS = ['.ts', '.js', '.mjs', '.vue', '.css', '.json'];
const IMPORT_SPECIFIER_RE =
  /(?:from\s+|import\s*\(\s*|@import\s+)['"]([^'"]+)['"]/g;

function resolveLocalImport(fromFile, specifier) {
  let candidateBase = null;
  if (specifier.startsWith('@shared/')) {
    candidateBase = path.join(__dirname, 'src', 'shared', specifier.slice('@shared/'.length));
  } else if (specifier.startsWith('./') || specifier.startsWith('../')) {
    candidateBase = path.resolve(path.dirname(fromFile), specifier);
  } else {
    return null;
  }

  const candidates = [
    candidateBase,
    ...SOURCE_EXTENSIONS.map((ext) => candidateBase + ext),
    ...SOURCE_EXTENSIONS.map((ext) => path.join(candidateBase, 'index' + ext)),
  ];
  for (const candidate of candidates) {
    const resolved = path.resolve(candidate);
    if (
      resolved.startsWith(coreRoot) &&
      !resolved.includes(`${path.sep}node_modules${path.sep}`) &&
      fs.existsSync(resolved) &&
      fs.statSync(resolved).isFile()
    ) {
      return resolved;
    }
  }
  return null;
}

function collectTransitiveSourceFiles(seedDirs) {
  const discovered = new Set();
  const queue = [];

  const enqueueFile = (fullPath) => {
    const resolved = path.resolve(fullPath);
    if (discovered.has(resolved)) return;
    if (!fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) return;
    discovered.add(resolved);
    queue.push(resolved);
  };

  const walk = (dir) => {
    if (!fs.existsSync(dir)) return;
    const entries = fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile()) {
        enqueueFile(full);
      }
    }
  };

  for (const dir of seedDirs) walk(dir);

  while (queue.length > 0) {
    const current = queue.shift();
    const ext = path.extname(current).toLowerCase();
    if (!['.ts', '.js', '.mjs', '.vue', '.css', '.html'].includes(ext)) continue;
    const content = fs.readFileSync(current, 'utf8');
    IMPORT_SPECIFIER_RE.lastIndex = 0;
    let match;
    while ((match = IMPORT_SPECIFIER_RE.exec(content)) !== null) {
      const resolved = resolveLocalImport(current, match[1]);
      if (resolved) enqueueFile(resolved);
    }
  }

  return Array.from(discovered).sort((a, b) =>
    path.relative(coreRoot, a).replace(/\\/g, '/').localeCompare(path.relative(coreRoot, b).replace(/\\/g, '/')),
  );
}

function computeBuildMeta(targetName, seedDirs) {
  const files = collectTransitiveSourceFiles(seedDirs);
  const hash = crypto.createHash('sha256');
  hash.update(targetName);
  const relFiles = [];
  for (const full of files) {
    const rel = path.relative(coreRoot, full).replace(/\\/g, '/');
    relFiles.push(rel);
    hash.update('\0');
    hash.update(rel);
    hash.update('\0');
    hash.update(fs.readFileSync(full));
  }
  return {
    entry: targetName,
    buildId: `${targetName}-${hash.digest('hex').slice(0, 12)}`,
    files: relFiles,
  };
}

if (inspectFlag) {
  const report = selected.map((target) =>
    computeBuildMeta(target.name, [target.root, path.join(__dirname, 'src', 'shared')]),
  );
  console.log(JSON.stringify(report, null, 2));
  process.exit(0);
}

for (const target of selected) {
  console.log(`\n[companion-ui] Building "${target.name}" -> ${target.outDir}`);
  // Keep public scene assets clean without wiping unrelated legacy files until cutover.
  const outStage = path.join(__dirname, 'dist', target.name);
  fs.rmSync(outStage, { recursive: true, force: true });
  const { buildId } = computeBuildMeta(target.name, [target.root, path.join(__dirname, 'src', 'shared')]);

  await build({
    configFile: false,
    root: target.root,
    base: './',
    publicDir: target.publicDir,
    define: {
      __IRIS_BUILD_ID__: JSON.stringify(buildId),
    },
    plugins: [vuePlugin()],
    resolve: {
      alias: sharedAlias,
      dedupe: ['vue'],
    },
    build: {
      outDir: outStage,
      emptyOutDir: true,
      target: 'es2022',
      assetsInlineLimit: 4096,
      cssCodeSplit: true,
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

  // Write build metadata manifest inside staged assets/ for cross-bundle verification.
  const stagedAssetsDir = path.join(outStage, 'assets');
  fs.mkdirSync(stagedAssetsDir, { recursive: true });
  fs.writeFileSync(
    path.join(stagedAssetsDir, 'build-meta.json'),
    JSON.stringify({ entry: target.name, buildId, builtAt: new Date().toISOString() }, null, 2) + '\n',
    'utf8',
  );

  // Sync stage -> target plugin view directory (only if COMPANION_UI_DEPLOY=1)
  if (process.env.COMPANION_UI_DEPLOY === '1') {
    fs.mkdirSync(target.outDir, { recursive: true });

    // Phase 1: Copy all hashed assets & non-entry files FIRST while preserving existing hashed assets.
    for (const entry of fs.readdirSync(outStage, { withFileTypes: true })) {
      if (entry.name === 'index.html') continue;
      const srcPath = path.join(outStage, entry.name);
      const dstPath = path.join(target.outDir, entry.name);
      fs.cpSync(srcPath, dstPath, { recursive: true, force: true });
    }

    // Phase 2: Atomically replace index.html LAST (temp write + rename).
    const stagedHtmlPath = path.join(outStage, 'index.html');
    const targetHtmlPath = path.join(target.outDir, 'index.html');
    if (fs.existsSync(stagedHtmlPath)) {
      const tmpHtmlPath = path.join(target.outDir, `index.html.tmp.${process.pid}`);
      fs.writeFileSync(tmpHtmlPath, fs.readFileSync(stagedHtmlPath));
      fs.renameSync(tmpHtmlPath, targetHtmlPath);
    }

    // Phase 3: Only prune obsolete old hashed assets when COMPANION_UI_PRUNE_OLD=1 is explicitly set.
    if (process.env.COMPANION_UI_PRUNE_OLD === '1') {
      const stagedAssetsDir = path.join(outStage, 'assets');
      const targetAssetsDir = path.join(target.outDir, 'assets');
      if (fs.existsSync(stagedAssetsDir) && fs.existsSync(targetAssetsDir)) {
        const keep = new Set(fs.readdirSync(stagedAssetsDir));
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
    }
    console.log(`[companion-ui] Deployed "${target.name}" -> ${target.outDir}`);
  } else {
    console.log(`[companion-ui] Staged "${target.name}" at ${outStage}`);
  }
}

void require;
