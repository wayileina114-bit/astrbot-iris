// Pre-paint theme & lang restore (CSP script-src 'self', zero inline scripts)
(() => {
  const safeGet = (fn) => {
    try {
      return fn();
    } catch {
      return null;
    }
  };

  const resolveLocale = () => {
    const raw = safeGet(() => navigator.language || (navigator.languages && navigator.languages[0]) || '') || '';
    const navLang = String(raw).trim().toLowerCase();
    return navLang.startsWith('zh') ? 'zh' : navLang ? 'en' : 'zh';
  };

  const normalizeTheme = (raw) => {
    if (typeof raw !== 'string') return null;
    const val = raw.trim().toLowerCase();
    return val === 'light' || val === 'dark' ? val : null;
  };

  const normalizeLang = (raw) => {
    if (typeof raw !== 'string') return null;
    const val = raw.trim().toLowerCase();
    if (/^zh(?:[-_][a-z0-9]+)*$/.test(val)) return 'zh';
    if (/^en(?:[-_][a-z0-9]+)*$/.test(val)) return 'en';
    return null;
  };

  const params = safeGet(() => new URLSearchParams(location.search));
  const ut = normalizeTheme(params ? params.get('theme') : null);
  const ul = normalizeLang(params ? params.get('lang') : null);
  const isEnPath = Boolean(safeGet(() => /(?:^|\/)en(?:\/(?:index\.html)?)?$/i.test(location.pathname)));

  const st = normalizeTheme(safeGet(() => window.localStorage.getItem('astrbot_iris_theme')));
  const sl = normalizeLang(safeGet(() => window.localStorage.getItem('astrbot_iris_lang')));

  const prefersLight = Boolean(safeGet(() => window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches));

  const th = ut || st || (prefersLight ? 'light' : 'dark');
  const lg = ul || (isEnPath ? 'en' : null) || sl || resolveLocale();

  const d = document.documentElement;
  d.setAttribute('data-theme', th);
  d.setAttribute('lang', lg === 'en' ? 'en' : 'zh-CN');

  const m = document.querySelector('meta[name="theme-color"]');
  if (m) m.setAttribute('content', th === 'light' ? '#ECEAE6' : '#0D0F16');
})();
