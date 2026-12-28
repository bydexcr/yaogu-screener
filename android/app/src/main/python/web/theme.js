/* 主题切换（浅色 / 深色）：入口在设置面板里（桌面端顶栏齿轮按钮；手机端走原生设置页） */
(function () {
  'use strict';
  var KEY = 'yaogu.theme';
  var SOUND_KEY = 'yaogu.sound';
  var SOUND_MODE_KEY = 'yaogu.soundMode';
  var DARK = 'dark';
  var LIGHT = 'light';
  var soundMode = 'standard';
  var soundEnabled = true;


  function links() {
    return Array.prototype.slice.call(document.querySelectorAll('link[data-theme-dark]'));
  }

  function apply(theme) {
    var dark = theme === DARK;
    if (document.body) document.body.classList.toggle('dark', dark);
    document.documentElement.setAttribute('data-theme', dark ? DARK : LIGHT);
    // 移动端浏览器的地址栏 / 原生控件跟着主题走：默认主题是浅色，
    // 别再让浅色用户顶着一条深色地址栏（App 内 WebView 没有地址栏，这里是浏览器场景）
    var cs = document.getElementById('metaColorScheme');
    if (cs) cs.setAttribute('content', dark ? DARK : LIGHT);
    var tc = document.getElementById('metaThemeColor');
    if (tc) tc.setAttribute('content', dark ? '#080b0f' : '#eef1ef');
    try { document.documentElement.style.colorScheme = dark ? DARK : LIGHT; } catch (e) { /* 老 WebView */ }
    links().forEach(function (l) {
      // 用 media 开关：带 `media="not all"` 的样式表会被预加载但不生效，切换瞬间生效
      l.disabled = false;
      l.media = dark ? 'all' : 'not all';
    });
    // 设置面板里的分段按钮同步高亮
    var seg = document.getElementById('themeSeg');
    if (seg) {
      Array.prototype.forEach.call(seg.querySelectorAll('button[data-theme]'), function (b) {
        b.classList.toggle('on', b.getAttribute('data-theme') === (dark ? DARK : LIGHT));
      });
    }
  }

  function stored() {
    try { return localStorage.getItem(KEY) || LIGHT; } catch (e) { return LIGHT; }
  }

  function set(theme) {
    if (theme !== DARK && theme !== LIGHT) return;
    try { localStorage.setItem(KEY, theme); } catch (e) { /* 隐私模式忽略 */ }
    apply(theme);
    try {
      if (window.__rerenderCharts) window.__rerenderCharts();
    } catch (e) { /* 忽略 */ }
  }

  // 支持 ?theme=dark / ?theme=light 直接指定（便于分享链接与排查）
  function fromQuery() {
    try {
      var v = new URLSearchParams(location.search).get('theme');
      if (v === DARK || v === LIGHT) {
        try { localStorage.setItem(KEY, v); } catch (e) { /* 忽略 */ }
        return v;
      }
    } catch (e) { /* 忽略 */ }
    return null;
  }

  window.__theme = { set: set, get: stored, isDark: function () { return stored() === DARK; } };
  window.__openSheet = function (open) { openSheet(open); };   // 供侧栏「设置」调用

  // ---------------- 声音提醒 ----------------
  // 浏览器本地偏好 + PC 引擎 runtime/config 双通道；关闭后网页 beep 与服务端 winsound 都不响。
  function normalizeSoundMode(mode) {
    return (mode === 'off' || mode === 'soft' || mode === 'standard' || mode === 'alert')
      ? mode : 'standard';
  }

  function soundStoredMode() {
    try {
      var m = localStorage.getItem(SOUND_MODE_KEY);
      if (m) return normalizeSoundMode(m);
      return localStorage.getItem(SOUND_KEY) === '0' ? 'off' : 'standard';
    } catch (e) { return 'standard'; }
  }

  function soundUi(mode) {
    var seg = document.getElementById('soundSeg');
    if (!seg) return;
    Array.prototype.forEach.call(seg.querySelectorAll('button[data-sound-mode]'), function (b) {
      b.classList.toggle('on', b.getAttribute('data-sound-mode') === mode);
    });
  }

  function soundApply(mode, save) {
    soundMode = normalizeSoundMode(mode);
    soundEnabled = soundMode !== 'off';
    if (save) {
      try {
        localStorage.setItem(SOUND_MODE_KEY, soundMode);
        localStorage.setItem(SOUND_KEY, soundEnabled ? '1' : '0');
      } catch (e) { /* 忽略 */ }
    }
    soundUi(soundMode);
  }

  function soundSyncMode(mode) {
    soundApply(mode, true);
    var url = '/api/sound?mode=' + encodeURIComponent(soundMode);
    fetch(url, { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok) {
          var m = d.sound_mode || (d.sound === false ? 'off' : soundMode);
          if (normalizeSoundMode(m) !== soundMode) soundApply(m, true);  // 如 --no-sound 以服务端为准
        }
      })
      .catch(function () { /* 联调模式或离线时保留浏览器偏好 */ });
  }

  window.__sound = {
    get: function () { return soundEnabled; },
    getMode: function () { return soundMode; },
    set: function (on) { soundSyncMode(on ? 'standard' : 'off'); },
    setMode: soundSyncMode
  };

  // ---------------- 设置面板 ----------------
  // 焦点陷阱：设置面板与雷达页的候选详情弹窗共用（Tab 在弹窗内循环，不跑到背后的页面）
  window.__dlgTrap = function (e, box) {
    if (!box || e.key !== 'Tab') return;
    var list = Array.prototype.filter.call(
      box.querySelectorAll('a[href],button:not([disabled]),input:not([disabled]),select,textarea,[tabindex]:not([tabindex="-1"])'),
      function (n) { return n.offsetParent !== null || n === document.activeElement; });
    if (!list.length) return;
    var first = list[0], last = list[list.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };

  var sheetFocusBack = null;

  function openSheet(open) {
    var mask = document.getElementById('settingsMask');
    if (!mask) return;
    if (open === !mask.hidden) return;              // 状态没变就别反复折腾焦点
    var btn = document.getElementById('settingsBtn');
    if (open) {
      sheetFocusBack = document.activeElement;
      mask.hidden = false;
      if (btn) btn.setAttribute('aria-expanded', 'true');
      // 焦点进面板即可，别聚焦某个按钮：按钮一拿到焦点，浏览器会画一圈默认黑描边，
      // 和整套配色完全不符（用户反馈的"关闭按钮底框不一致"就是这个）。
      // 聚焦容器同样能把 Tab 圈在面板里。
      try {
        mask.tabIndex = -1;
        mask.focus({ preventScroll: true });
      } catch (e) { /* 老 WebView 不支持 focus(options) */ mask.focus(); }
    } else {
      mask.hidden = true;
      if (btn) btn.setAttribute('aria-expanded', 'false');
      if (sheetFocusBack && sheetFocusBack.focus) sheetFocusBack.focus();
      sheetFocusBack = null;
    }
  }

  // 手机同步地址：电脑端监听局域网时会生成令牌，这里把一整行可直接粘贴的 URL 显示出来
  function initSyncInfo() {
    var hint = document.getElementById('syncHint');
    var btn = document.getElementById('syncCopy');
    if (!hint || !btn) return;
    var url = '';
    fetch('/api/sync-info', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || d.ok === false) throw new Error((d && d.error) || '接口异常');
        url = (d.urls || [])[0] || '';
        if (!url) { hint.textContent = '没取到局域网地址（电脑可能只监听本机）'; return; }
        hint.textContent = url + (d.token ? '（含访问令牌）' : '');
      })
      .catch(function (e) { hint.textContent = '读取失败：' + (e.message || '未知'); });
    btn.addEventListener('click', function () {
      if (!url) return;
      var done = function () { btn.textContent = '已复制'; setTimeout(function () { btn.textContent = '复制'; }, 1600); };
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(url).then(done, done);
        } else {
          var ta = document.createElement('textarea');
          ta.value = url; document.body.appendChild(ta); ta.select();
          try { document.execCommand('copy'); } catch (ignore) {}
          document.body.removeChild(ta); done();
        }
      } catch (ignore) { done(); }
    });
  }

  function initSheet() {
    var btn = document.getElementById('settingsBtn');
    var mask = document.getElementById('settingsMask');
    var close = document.getElementById('settingsClose');
    var seg = document.getElementById('themeSeg');

    if (btn) btn.addEventListener('click', function () { openSheet(true); });
    if (close) close.addEventListener('click', function () { openSheet(false); });
    if (mask) {
      mask.addEventListener('click', function (e) {
        if (e.target === mask) openSheet(false);
      });
    }
    if (seg) {
      Array.prototype.forEach.call(seg.querySelectorAll('button[data-theme]'), function (b) {
        b.addEventListener('click', function () { set(b.getAttribute('data-theme')); });
      });
    }
    document.addEventListener('keydown', function (e) {
      var m = document.getElementById('settingsMask');
      var isOpen = !!(m && !m.hidden);
      if (e.key === 'Escape') { openSheet(false); return; }
      if (isOpen) window.__dlgTrap(e, m);
    });
  }

  function initSound() {
    soundApply(soundStoredMode(), false);
    var seg = document.getElementById('soundSeg');
    if (seg) {
      Array.prototype.forEach.call(seg.querySelectorAll('button[data-sound-mode]'), function (b) {
        b.addEventListener('click', function () {
          soundSyncMode(b.getAttribute('data-sound-mode'));
        });
      });
    }
    // 页面刷新后优先采用引擎当前状态（配置文件中的 sound / --no-sound）
    fetch('/api/sound', { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (d && d.ok) {
          soundApply(d.sound_mode || (d.sound === false ? 'off' : soundStoredMode()), true);
        }
      })
      .catch(function () { /* 联调服务无引擎时继续用本地偏好 */ });
  }

  // ?sheet=1（截图/排障用）必须在脚本求值时就记下来：
  // 个股分析页的 showMarket() 会 history.replaceState 清掉 query，
  // 等到 DOMContentLoaded 再读 location.search 就已经是空的了。
  var wantSheet = (function () {
    try { return new URLSearchParams(location.search).get('sheet') === '1'; } catch (e) { return false; }
  })();

  // 安卓端有 JS 桥（MainActivity 注入的 YaoguApp）时，才显示「数据接口与阈值」这一行；
  // 浏览器里没有桥，这一行保持隐藏。
  function initNativeBridge() {
    var row = document.getElementById('apiRow');
    var btn = document.getElementById('apiOpen');
    if (!row || !btn) return;
    var bridge = window.YaoguApp;
    if (!bridge || typeof bridge.openSettings !== 'function') return;
    row.hidden = false;
    btn.addEventListener('click', function () {
      try { bridge.openSettings(); } catch (e) { /* 忽略 */ }
    });
  }

  function init() {
    apply(fromQuery() || stored());
    initSheet();
    initSound();
    initSyncInfo();
    initNativeBridge();
    if (wantSheet) openSheet(true);
  }

  // 尽早切一次，避免深色用户看到浅色闪屏
  apply(fromQuery() || stored());
  soundApply(soundStoredMode(), false);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
