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
    const navLang = String(raw).toLowerCase();
    return navLang.startsWith('zh') ? 'zh' : navLang ? 'en' : 'zh';
  };

  const params = safeGet(() => new URLSearchParams(location.search));
  const ut = params ? params.get('theme') : null;
  const ul = params ? params.get('lang') : null;

  const st = safeGet(() => window.localStorage.getItem('astrbot_iris_theme'));
  const sl = safeGet(() => window.localStorage.getItem('astrbot_iris_lang'));

  const prefersLight = Boolean(safeGet(() => window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches));

  const th = ut === 'light' || ut === 'dark' ? ut
    : st === 'light' || st === 'dark' ? st
    : prefersLight ? 'light' : 'dark';

  const lg = ul === 'en' || ul === 'zh' ? ul
    : sl === 'en' || sl === 'zh' ? sl
    : resolveLocale();

  const d = document.documentElement;
  d.setAttribute('data-theme', th);
  d.setAttribute('lang', lg === 'en' ? 'en' : 'zh-CN');

  const m = document.querySelector('meta[name="theme-color"]');
  if (m) m.setAttribute('content', th === 'light' ? '#ECEAE6' : '#0D0F16');
})();
