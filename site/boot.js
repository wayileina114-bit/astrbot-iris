// Pre-paint theme & lang restore (CSP script-src 'self', zero inline scripts)
(() => {
  try {
    const d = document.documentElement;
    const p = new URLSearchParams(location.search);
    const ut = p.get('theme');
    const ul = p.get('lang');
    const ls = window.localStorage;
    const st = ls.getItem('astrbot_iris_theme');
    const sl = ls.getItem('astrbot_iris_lang');
    const th = ut === 'light' || ut === 'dark' ? ut
      : st === 'light' || st === 'dark' ? st
      : window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
    const lg = ul === 'en' || ul === 'zh' ? ul
      : sl === 'en' || sl === 'zh' ? sl
      : /^en\b/i.test(navigator.language || '') ? 'en' : 'zh';
    d.setAttribute('data-theme', th);
    d.setAttribute('lang', lg === 'en' ? 'en' : 'zh-CN');
    const m = document.querySelector('meta[name="theme-color"]');
    if (m) m.setAttribute('content', th === 'light' ? '#ECEAE6' : '#0D0F16');
  } catch { /* ignore storage/URL errors */ }
})();
