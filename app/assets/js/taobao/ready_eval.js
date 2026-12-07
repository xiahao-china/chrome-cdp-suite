() => ({
  hasMtop: Boolean(window.lib && window.lib.mtop && typeof window.lib.mtop.request === 'function'),
  hasToken: document.cookie.includes('_m_h5_tk='),
  hasBaxia: Boolean(window.__baxia__ || window.baxiaCommon || window.AWSC),
  loggedIn: document.cookie.includes('unb=') || document.cookie.includes('tracknick='),
  cookie: document.cookie,
  url: location.href,
  webdriver: navigator.webdriver
})
