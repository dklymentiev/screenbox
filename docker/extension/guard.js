// Operator native-dialog guard (see background.js, NATIVE DIALOG GUARD). Runs in the page's
// MAIN world. Injected by file: on commit into managed tabs, and as a document_start content
// script for the URL an agent tab is being opened on, which runs before the page's own scripts
// (v3.3: this replaces the debugger-based preload).
(function fnDialogGuard() {
  if (window.__operatorGuard) return 'already';
  window.__operatorGuard = true;
  const log = (type, message, answer) => {
    try {
      (window.__operatorDialogs = window.__operatorDialogs || []).push({
        type, message: String(message == null ? '' : message).slice(0, 300), answer,
        url: location.href.slice(0, 300), at: Date.now(),
      });
    } catch (_) {}
  };
  window.alert = function (m) { log('alert', m, undefined); };
  window.confirm = function (m) { log('confirm', m, true); return true; };
  window.prompt = function (m, d) { const a = d == null ? '' : String(d); log('prompt', m, a); return a; };

  // beforeunload handlers still run, because pages save state in them. What they lose is the
  // power to raise the dialog: preventDefault and returnValue become no-ops on the event.
  const tame = (e) => {
    try { Object.defineProperty(e, 'returnValue', { configurable: true, get() { return ''; }, set() { log('beforeunload', 'returnValue set', 'leave'); } }); } catch (_) {}
    try { e.preventDefault = function () { log('beforeunload', 'preventDefault', 'leave'); }; } catch (_) {}
    return e;
  };
  const wrapped = new WeakMap();
  const add = EventTarget.prototype.addEventListener;
  const rem = EventTarget.prototype.removeEventListener;
  EventTarget.prototype.addEventListener = function (type, fn, opts) {
    if (type === 'beforeunload' && this === window && fn) {
      let w = wrapped.get(fn);
      if (!w) {
        w = function (e) { tame(e); return typeof fn === 'function' ? fn.call(this, e) : fn.handleEvent(e); };
        wrapped.set(fn, w);
      }
      return add.call(this, type, w, opts);
    }
    return add.call(this, type, fn, opts);
  };
  EventTarget.prototype.removeEventListener = function (type, fn, opts) {
    return rem.call(this, type, (type === 'beforeunload' && wrapped.get(fn)) || fn, opts);
  };
  let prop = null;
  try {
    Object.defineProperty(window, 'onbeforeunload', { configurable: true, get() { return prop; }, set(v) { prop = v; } });
  } catch (_) {}
  add.call(window, 'beforeunload', function (e) {
    if (typeof prop !== 'function') return;
    tame(e);
    const r = prop.call(window, e);
    if (r != null) log('beforeunload', 'handler returned text', 'leave');
  });
  return 'installed';
})();
