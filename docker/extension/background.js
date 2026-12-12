// Operator Chrome Extension -- Background Service Worker
//
// Architecture:
//   bridge (Node.js, ws://<host>:<port>) <-> background.js <-> chrome.scripting.executeScript -> page
//
// Key properties:
//   - Tab-pinned: the agent acts only on tabs in `managedTabs`, never on whatever has focus
//     and never on a tab it was not given, even when handed that tab's id.
//   - On-demand injection: no persistent content scripts. Each command runs via
//     chrome.scripting.executeScript on the target tab. The one standing injection is the
//     dialog guard, and only on managed tabs.
//   - Knows no site. Site-specific reading lives in the bridge's adapters as recipes, which
//     the generic primitives below evaluate. Nothing here is named after a site.
//   - Reads only (v3.3). No CDP, no debugger permission, no synthetic clicks or keys. Acting is real
//     input from outside the browser (an OS-level input tool, or xdotool on a screenbox desktop), aimed
//     at the rects this extension reports.

// ===== CONFIG =====

let WS_SCHEME = 'ws';
let WS_HOST = '127.0.0.1';
let WS_PORT = 3101;
let WS_TOKEN = '';
let WS_PATH = '';   // e.g. '/extension' for screenbox's ws-bridge
// v3.3 P1. 'owner': only tabs handed over (the person's own Chrome). 'desktop': every tab is the
// agent's (a screenbox desktop, where nobody marks tabs). Only config.json differs between them.
let MODE = 'owner';

// Scheme, host, port and token all come from config.json so the same build can talk to a
// bridge on this machine or one on a server (wss) without a code change.
async function loadConfig() {
  try {
    const resp = await fetch(chrome.runtime.getURL('config.json'));
    if (!resp.ok) return;
    const cfg = await resp.json();
    if (cfg.wsScheme === 'ws' || cfg.wsScheme === 'wss') WS_SCHEME = cfg.wsScheme;
    if (cfg.wsHost) WS_HOST = cfg.wsHost;
    if (cfg.wsPort) WS_PORT = cfg.wsPort;
    if (cfg.wsToken) WS_TOKEN = cfg.wsToken;
    if (typeof cfg.wsPath === 'string' && /^\/[\w\-\/]*$/.test(cfg.wsPath)) WS_PATH = cfg.wsPath;
    if (cfg.mode === 'desktop') MODE = 'desktop';
  } catch (e) { /* defaults */ }
}

// Page-read shaping (v3.3): trimSemantics / narrowSemantics live in narrow.js so every
// reader of this extension gets the same small answer.
importScripts('narrow.js');

const VERSION = chrome.runtime.getManifest().version;

// ===== STATE =====

let ws = null;
let reconnectTimer = null;
let keepAliveTimer = null;
const managedTabs = new Set();           // Tabs under agent control. [A] prefix in title.
const agentOpenedTabs = new Set();       // Of those, the ones the agent opened itself. Several at once, each one closed by the agent or by the person.
let lastTarget = null;                   // The tab the current command resolved to, for the dialog drain.

// ===== NAMED EXTRACTORS (CSP-safe) =====
// Pre-defined functions invoked by name. chrome.scripting.executeScript({func, args})
// serializes the function via Function.prototype.toString — does NOT use eval, so it
// bypasses page CSP (Google Ads, Cloudflare, Stripe, etc. that block 'unsafe-eval').
//
// Adding a new extractor:
//   1. Add a key+function to EXTRACTORS below.
//   2. Call from the adapter via browser.extractData('name', argsObj).
//   3. Function receives args as its first parameter (omit if no args).
//
// Avoid: closures over background.js state; arbitrary string eval; any page-side eval.
const EXTRACTORS = {
  // Page size in a few milliseconds: counts only, nothing is read or changed. Real-input tools use it to
  // decide whether reading the full structure (getSemantics) is worth its time on this page.
  pageSize: () => ({
    elements: document.getElementsByTagName('*').length,
    links: document.links.length,
    height: document.documentElement.scrollHeight,
    viewport: window.innerHeight,
    text: (document.body && document.body.textContent || '').length,
    // share of the viewport the largest visible iframe covers (0..1): a page whose content lives
    // in a frame, which the structure reader cannot see into
    frame: Math.round(100 * Math.max(0, ...[...document.querySelectorAll('iframe')].map((f) => {
      const r = f.getBoundingClientRect();
      const w = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0));
      const h = Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));
      return (w * h) / Math.max(1, innerWidth * innerHeight);
    }))) / 100,
    // visible text editors (contenteditable areas, textareas): their text is not in the structure,
    // so a page with one is read with the accessibility view, which shows what they hold
    editors: [...document.querySelectorAll('[contenteditable=""], [contenteditable="true"], textarea')]
      .filter((el) => { const r = el.getBoundingClientRect(); return r.width > 40 && r.height > 15 && r.bottom > 0 && r.top < innerHeight; })
      .length,
    // a visible captcha: a frame whose title or address says captcha or challenge (that is how the
    // common ones are built); its title, or null. Only the user may solve it.
    // Also inside open shadow roots (some widgets live there), and by the words a check shows on
    // screen: a site's own "spam check" has no frame (anon.community, 2026-10-27).
    captcha: (() => {
      const frames = [];
      const walk = (root, depth) => {
        root.querySelectorAll('iframe').forEach((f) => frames.push(f));
        if (depth < 4) root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot, depth + 1); });
      };
      walk(document, 0);
      const f = frames.find((fr) => {
        if (!/captcha|challenge/i.test((fr.title || '') + ' ' + (fr.src || ''))) return false;
        const r = fr.getBoundingClientRect();
        return r.width > 30 && r.height > 30 && r.bottom > 0 && r.top < innerHeight
          && getComputedStyle(fr).visibility !== 'hidden';
      });
      if (f) return (f.title || 'captcha').slice(0, 80);
      // an error that says "try again" is not a captcha: the agent retries ("The spam check took
      // too long. Please try again.", anon.community, 2026-10-27)
      const words = /captcha|verify (that )?you are (a )?human|not a robot|security check/i;
      const shown = [...document.querySelectorAll('[role="dialog"], [role="alert"], [aria-live], dialog[open], form')]
        .find((el) => {
          const r = el.getBoundingClientRect();
          const t = el.innerText || '';
          return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight && words.test(t) && !/try again/i.test(t);
        });
      if (!shown) return null;
      const line = (shown.innerText || '').split('\n').find((t) => words.test(t)) || 'check';
      return line.trim().slice(0, 80);
    })(),
    // a message the site shows about the last action (role alert / status, aria-live): errors such
    // as "Please try again" that the structure did not carry to the model
    message: (() => {
      const el = [...document.querySelectorAll('[role="alert"], [role="status"], [aria-live="assertive"], [aria-live="polite"]')]
        .find((e) => {
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight && (e.innerText || '').trim();
        });
      return el ? el.innerText.replace(/\s+/g, ' ').trim().slice(0, 160) : null;
    })(),
    // an open dialog of the page (role dialog / alertdialog, aria-modal, <dialog open>): its text,
    // buttons and rect in viewport CSS pixels, or null. The topmost visible one counts.
    modal: (() => {
      const shown = (el) => {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 20 && r.height > 20 && s.visibility !== 'hidden' && s.display !== 'none'
          && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
      };
      const list = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"], dialog[open]')]
        .filter(shown);
      // only a dialog that holds the centre of the screen blocks the page: Blogger's side menu is
      // role="dialog" too, and taking it for a modal hid the whole settings page (2026-10-27)
      const centre = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
      const top = list.reverse().find((el) => centre && el.contains(centre));
      if (!top) return null;
      const r = top.getBoundingClientRect();
      const buttons = [...top.querySelectorAll('button, [role="button"], a[href], input[type="submit"], input[type="button"]')]
        .filter(shown).map((b) => (b.innerText || b.value || b.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean).slice(0, 10);
      return { text: (top.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 400), buttons,
        rect: [r.left, r.top, r.width, r.height] };
    })(),
  }),
  // Cookie consent "accept" button of the main frame, for real-input tools (they click with the real mouse).
  // Reads only: returns the button's label and its rect in viewport CSS pixels, or null.
  // One general rule, no site or vendor lists: an Accept / Agree / Allow all / OK button inside a
  // box that talks about cookies or consent.
  cookieButton: () => {
    const words = /^(accept all( cookies)?|accept( cookies| and close| & close)?|allow all( cookies)?|allow cookies|i agree|agree( and (close|continue))?|got it|ok(ay)?|i understand|tout accepter|accepter( et fermer)?|j'accepte|alle akzeptieren|akzeptieren|aceptar( todo| todas)?|accetta( tutto)?|accepteren|zaakceptuj( wszystko)?)$/i;
    const about = /cookie|consent|gdpr|privacy|tracking|cookies|témoins|datenschutz/i;
    const shown = (el) => {
      const r = el.getBoundingClientRect();
      const s = getComputedStyle(el);
      return r.width > 4 && r.height > 4 && s.visibility !== 'hidden' && s.display !== 'none'
        && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
    };
    const pack = (el) => {
      const r = el.getBoundingClientRect();
      return { label: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 60),
        rect: [r.left, r.top, r.width, r.height], viewport: [innerWidth, innerHeight] };
    };
    for (const el of document.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]')) {
      const label = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
      if (!label || label.length > 40 || !words.test(label) || !shown(el)) continue;
      let box = el.parentElement;
      for (let i = 0; box && i < 6; i++, box = box.parentElement) {
        if (about.test((box.id || '') + ' ' + (box.className || '') + ' ' + (box.innerText || '').slice(0, 2000))) {
          return pack(el);
        }
      }
    }
    return null;
  },
  // Put a real DOM selection over an element's text, so the editor's own format toolbar
  // appears and can then be clicked.
  //
  // Why this exists: bold, italic, headings inside a body and a link on a word all live in
  // a floating toolbar that only shows on a selection, and nothing in the bridge can make
  // one. There is no drag and no triple click, press carries no modifiers so Ctrl+B and the
  // markdown shortcuts are out, and execute is refused outright by the CSP on the editors
  // that have one. An extractor is injected by the extension rather than
  // evaluated from a string, which is exactly what a page CSP does not block.
  //
  // args: { selector, index?, start?, end? }
  //   selector  what to select inside. index picks among matches, default the last one,
  //             because a walk usually wants the paragraph it has just written.
  //   start,end optional character offsets into the element's text. Omit both to take the
  //             whole thing. Offsets walk the text nodes in order, so they survive an
  //             element that is split into several spans.
  //
  // Returns what was actually selected, never what was asked for. A caller that trusts the
  // request instead of the readback is the same mistake as trusting an uploadFile flag.
  selectText: (args) => {
    const a = args || {};
    if (!a.selector) return { ok: false, why: 'no selector' };
    const all = Array.from(document.querySelectorAll(a.selector));
    if (!all.length) return { ok: false, why: 'nothing matched', selector: a.selector };
    const idx = typeof a.index === 'number' ? a.index : all.length - 1;
    const el = all[idx];
    if (!el) return { ok: false, why: 'index out of range', matches: all.length };

    el.scrollIntoView({ block: 'center' });
    const range = document.createRange();

    if (typeof a.start === 'number' || typeof a.end === 'number') {
      // Offsets are counted across the element's text nodes, not per node, so a word that
      // sits in its own span is still addressable by where it reads on the page.
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      const from = typeof a.start === 'number' ? a.start : 0;
      const to = typeof a.end === 'number' ? a.end : Number.MAX_SAFE_INTEGER;
      let seen = 0, startSet = false, node;
      while ((node = walker.nextNode())) {
        const len = node.nodeValue.length;
        if (!startSet && seen + len >= from) {
          range.setStart(node, from - seen);
          startSet = true;
        }
        if (startSet && seen + len >= to) {
          range.setEnd(node, Math.min(len, to - seen));
          break;
        }
        seen += len;
        if (startSet) range.setEnd(node, len);
      }
      if (!startSet) return { ok: false, why: 'start offset past the end of the text' };
    } else {
      range.selectNodeContents(el);
    }

    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);

    // Setting a Range is not enough on its own. A format toolbar is raised on the events a
    // mouse produces at the end of a drag, not on the selection changing, so Medium showed
    // nothing until these were sent. They are dispatched at the centre of the selection so
    // that a handler reading clientX/clientY to place the toolbar has somewhere to put it.
    const r0 = range.getBoundingClientRect();
    const cx = Math.round(r0.x + r0.width / 2);
    const cy = Math.round(r0.y + r0.height / 2);
    const opts = { bubbles: true, cancelable: true, composed: true, view: window,
                   clientX: cx, clientY: cy, button: 0, buttons: 0 };
    document.dispatchEvent(new Event('selectionchange', { bubbles: true }));
    for (const type of ['mousedown', 'mouseup', 'click']) {
      try { el.dispatchEvent(new MouseEvent(type, opts)); } catch (e) { /* older engines */ }
    }
    try { el.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true })); } catch (e) {}

    // A mousedown can collapse what was just selected. Put it back rather than reporting a
    // selection that no longer exists.
    if (sel.isCollapsed) {
      sel.removeAllRanges();
      sel.addRange(range);
    }

    // Optionally apply a style to what was just selected, without the toolbar.
    // The toolbar is raised on a TRUSTED mouseup and a dispatched one is not trusted, so on
    // Medium it never appears no matter what is sent. execCommand goes straight at the
    // document instead: the browser performs the edit itself and the editor sees the same
    // input events it would see from a person pressing Ctrl+B.
    // command: bold | italic | underline | createLink | formatBlock | removeFormat ...
    // value: the argument such a command needs, a url for createLink, a tag for formatBlock.
    let applied = null;
    if (a.command) {
      const before = el.innerHTML;
      let ran = false;
      try { ran = document.execCommand(a.command, false, a.value); } catch (e) { ran = false; }
      // execCommand's own return value lies: it says true for commands that changed
      // nothing. The honest signal is whether the markup moved.
      applied = { command: a.command, returned: ran, changed: el.innerHTML !== before };
    }

    // A selection an editor never noticed is worthless, and a collapsed one is no
    // selection at all. Say so rather than reporting success.
    const got = sel.toString();
    const rect = range.getBoundingClientRect();
    return {
      ok: got.length > 0,
      selected: got,
      length: got.length,
      collapsed: sel.isCollapsed,
      matches: all.length,
      index: idx,
      applied,
      html: a.command ? el.innerHTML.slice(0, 400) : undefined,
      rect: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)],
    };
  },

  // Take the frame that is playing, out of the video element itself.
  //
  // WHY this was added, 2026-09-02: an agent on the node was asked what was in a video on
  // a social site. Every screenshot came back with a black rectangle where the video was, and it
  // read that as "the video did not load" and gave up, saying no tool could reach it. Both
  // halves of that were wrong and cost an afternoon of the wrong conclusion. The video was
  // playing perfectly on the owner's screen. screenshot goes through CDP, and CDP composites
  // the page WITHOUT the hardware-accelerated video layer, so a playing video is captured as
  // black. No amount of retrying, waiting or clicking play changes that, because nothing on
  // the page is broken.
  //
  // The frame is reachable, just not through the screenshot path: drawImage on a video
  // element copies whatever is on it at that instant. execute cannot do it because that site's
  // CSP refuses page-side evaluation, which is exactly the case an extractor exists for.
  //
  // The two real walls are named rather than returned as a black picture, because a caller
  // that is told "tainted canvas" stops, and one that is handed a black JPEG tries again:
  //   - tainted canvas: the video came cross-origin without CORS. On sites that stream through
  //     MSE it does not, the media is fetched by script into a MediaSource and played from a same-origin blob:,
  //     so the canvas stays clean.
  //   - DRM: a Widevine stream is decoded outside the page and draws as black here too.
  //     Nothing in the browser can get that frame, and that is the point of DRM.
  //
  // Reading only. Seeking is deliberately not done here so that a read cannot move the
  // playhead under the person watching; pass through the video's own controls for that.
  //
  // args: { selector?, index?, quality? }
  //   selector  defaults to every <video>. index picks among them; without it the largest
  //             is taken, because a feed page carries autoplaying previews around the one
  //             the caller means.
  //   quality   JPEG quality, default 0.8. JPEG and not PNG: these go back through the
  //             bridge as a data url and a full-frame PNG is several megabytes of it.
  videoFrame: (args) => {
    const a = args || {};
    const vids = Array.from(document.querySelectorAll(a.selector || 'video'));
    if (!vids.length) return { ok: false, why: 'no video element' };

    const v = a.index != null
      ? vids[a.index]
      : vids.slice().sort((x, y) =>
          (y.videoWidth * y.videoHeight) - (x.videoWidth * x.videoHeight))[0];
    if (!v) return { ok: false, why: 'index out of range', videos: vids.length };

    // readyState below HAVE_CURRENT_DATA means there is genuinely no frame yet, which is a
    // different answer from a frame that cannot be copied, and the caller should wait.
    if (!v.videoWidth || v.readyState < 2) {
      return { ok: false, why: 'no frame yet', readyState: v.readyState,
               networkState: v.networkState, videos: vids.length };
    }

    const c = document.createElement('canvas');
    c.width = v.videoWidth;
    c.height = v.videoHeight;
    c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);

    let jpeg;
    try {
      jpeg = c.toDataURL('image/jpeg', a.quality || 0.8);
    } catch (e) {
      return { ok: false, why: 'tainted canvas', error: String(e),
               hint: 'the media is cross-origin without CORS; the frame is not readable' };
    }

    return {
      ok: true,
      at: v.currentTime,
      duration: v.duration,
      paused: v.paused,
      w: c.width,
      h: c.height,
      videos: vids.length,
      jpeg,
    };
  },

  // Primary text path — returns visible text of the page (or a CSS-selected element).
  // The text path for adapters that parse a page as text.
  bodyInnerText: (sel) => {
    const el = sel ? document.querySelector(sel) : document.body;
    return el ? el.innerText : null;
  },

  // Bring a point into view and report where it ended up. Clicks are dispatched at
  // viewport coordinates, but the rects come from the whole page: a field below the fold
  // was clicked at coordinates that pointed at something else entirely, or at nothing, and
  // the fill silently did nothing with no error to show for it. Scrolling first and using
  // the fresh rect is the difference between filling a form and appearing to.
  // Bring an element into view inside whatever actually scrolls around it, which is often a
  // dialog rather than the window. Three times in one session a required control sat below
  // the fold of a modal - TikTok's Post button, YouTube's advanced settings, YouTube's
  // audience question - and scrolling the window moved nothing, so the click reported a wall
  // when the truth was that the target was simply not on screen.
  scrollElementIntoView: (args) => {
    const a = args || {};
    if (!a.selector) return { error: 'scrollElementIntoView needs a selector' };
    let el = null;
    const roots = [document];
    while (roots.length && !el) {
      const root = roots.shift();
      try { el = root.querySelector(a.selector); } catch (_) { return { error: 'bad selector' }; }
      if (el) break;
      let all;
      try { all = root.querySelectorAll('*'); } catch (_) { continue; }
      for (const node of all) if (node.shadowRoot) roots.push(node.shadowRoot);
    }
    if (!el) return { found: false };
    try { el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' }); } catch (_) {
      try { el.scrollIntoView(); } catch (_) {}
    }
    const r = el.getBoundingClientRect();
    return {
      found: true,
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      inView: r.height > 0 && r.bottom > 0 && r.top < (window.innerHeight || 0),
    };
  },

  scrollPointIntoView: (args) => {
    const a = args || {};
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const y = Number(a.y) || 0;
    const margin = 120;
    if (y < margin || y > vh - margin) {
      window.scrollBy({ top: y - Math.round(vh / 2), behavior: "instant" });
    }
    return { scrolled: true, viewportHeight: vh, scrollY: window.scrollY };
  },

  // A cheap "did anything happen" stamp. A click that lands but changes nothing
  // is the most common failure on custom widgets, and it used to be indistinguishable
  // from a click that worked: the caller got "clicked" either way and only found out
  // three steps later. Counting a few kinds of element is enough to tell an opened menu,
  // a new modal or a navigation from a click that fell on the floor — and it costs a
  // fraction of a full semantics read, which matters when it runs after every click.
  pageFingerprint: () => {
    const visible = (el) => el.offsetWidth > 0 || el.offsetHeight > 0;

    // One walk that goes into shadow roots, because querySelectorAll does not.
    //
    // This is what made the whole `changed` mechanism blind on a Polymer app. On YouTube
    // Studio, opening the full-screen upload dialog moved the old counters by nothing at
    // all - buttons 11 to 11, links 32 to 32, dialogs 0 to 0 - and moved the text length by
    // fourteen characters, under the 40-character threshold. So a click that opened a modal
    // reported `changed: false`, the caller was told to treat a working action as a wall,
    // and every such click first paid for a pointless escalation to the debugger. The
    // semantics parser has always walked shadow roots; the fingerprint judging its actions
    // did not, and the two disagreed about whether the page had moved. Google Ads is the
    // same technology, and this is a large part of why it needs a hand-written adapter.
    const M = {
      inputs: 'input, textarea, select',
      buttons: 'button, a[role=button], [type=submit]',
      links: 'a[href]',
      dialogs: 'dialog[open], [role=dialog], [aria-modal=true], .modal, .Modal',
      options: '[role=option], [role=listbox] li, [role=menuitem]',
    };
    const n = { inputs: 0, buttons: 0, links: 0, dialogs: 0, options: 0, checked: 0, expanded: 0, shadows: 0, visible: 0 };
    // A budget, because this runs on every poll of waitForStable. Deep enough for the apps
    // that need it, bounded so a pathological page cannot stall the wait.
    let seen = 0;
    const BUDGET = 20000;
    const walk = (root) => {
      let els;
      try { els = root.querySelectorAll('*'); } catch (e) { return; }
      for (const el of els) {
        if (++seen > BUDGET) return;
        if (el.matches('input:checked')) n.checked++;
        if (el.matches('[aria-expanded="true"]')) n.expanded++;
        if (visible(el)) {
          n.visible++;
          for (const k in M) if (el.matches(M[k])) n[k]++;
        }
        if (el.shadowRoot) { n.shadows++; walk(el.shadowRoot); }
      }
    };
    walk(document);

    return {
      url: location.href,
      title: document.title,
      // Which document this is, and whether it has finished arriving. Without these,
      // waitForStable could certify the page you are about to leave: Chrome keeps the old
      // document on screen until the new one commits, so during a hard reload the old,
      // complete page sits perfectly still and passes the quiet test, and the read that
      // follows lands on the half-built replacement. timeOrigin is a new number for every
      // document, so a commit registers as movement; readyState keeps a page that is still
      // parsing from counting as settled.
      doc: Math.round(performance.timeOrigin),
      ready: document.readyState,
      inputs: n.inputs,
      buttons: n.buttons,
      // Plain links are counted, because nothing else counted them at all and whole pages
      // consist of nothing else. A maker profile finished loading its Links block a full
      // second after waitForStable had declared the page settled: one <a> appeared, which
      // is not a button, and it carried thirteen characters of text, under the 40-character
      // threshold. The read that followed reported the maker as having no profile link.
      links: n.links,
      dialogs: n.dialogs,
      options: n.options,
      textLength: (document.body?.innerText || "").length,
      // Three reactions the original counters missed entirely (RFC-002): a checkbox or
      // radio flipping, a menu or accordion opening, and the page scrolling to something.
      // Each is a common outcome of a click that changes no element counts and moves the
      // text length by less than the 40-character threshold, so each used to read as
      // "the page ignored me" and cost a pointless escalation.
      //
      // Deliberately NOT tracked here: document.activeElement. A synthetic dispatchEvent
      // does not move focus - only a real browser click does - so focus would register a
      // change for trusted clicks and never for the synthetic attempt being judged, which
      // is precisely backwards.
      checked: n.checked,
      scrollY: Math.round(window.scrollY),
      expanded: n.expanded,
      // How many elements are on screen. The counters above ask "is this a button, a link,
      // a dialog", and a component framework can answer no to all three while plainly
      // changing the page. YouTube Studio pre-renders its upload dialog and merely reveals
      // it: three nodes are added, its controls are <ytcp-button> rather than <button> and
      // carry no role, and the text grows by fourteen characters, under the 40-character
      // threshold. Every specific counter reported no movement for a full-screen modal.
      // What did move is how much of the page is visible, and that needs no knowledge of
      // the framework in use.
      visible: n.visible,
      // Diagnostics for when a page still reports no movement: how many shadow roots the
      // walk entered and how many elements it saw before the budget ran out.
      shadows: n.shadows,
      nodes: seen,
    };
  },


  // The readable text of a page, budgeted. getSemantics reports interactive
  // elements only, so prices, plan terms and FAQ answers — the very things that decide
  // whether a listing costs money — are invisible to an agent working from it. On
  // one pricing page that blindness produced a confident "there is no free option" while the
  // page said $4.9 and the FAQ spelled out the free route. bodyInnerText exists but
  // returns the whole document including nav and footer, which is why it was kept away
  // from the agent: one call could dump 50K of chrome. This trims the furniture, caps
  // the length, and says when it truncated, so reading a page costs a known amount.
  pageText: (args) => {
    const a = args || {};
    const max = Math.min(Math.max(a.max || 4000, 200), 20000);
    let root = a.selector ? document.querySelector(a.selector) : null;
    if (!root && !a.selector) root = document.querySelector('main') || document.querySelector('article');
    if (!root) root = document.body;
    if (!root) return { error: 'No such element: ' + (a.selector || 'body') };

    // innerText of the LIVE element: only a rendered node keeps the layout breaks, so table cells
    // stay apart (a detached copy ran them together: "SO-5006Acme CorpPaid$322.78").
    // Page furniture (nav, header, footer) repeats on every page and answers nothing: its text is
    // taken out of the result, without touching the page.
    let raw = root.innerText || root.textContent || '';
    root.querySelectorAll('nav, header, footer').forEach((n) => {
      const t = (n.innerText || '').trim();
      if (t.length > 20) raw = raw.replace(t, '');
    });
    const lines = [];
    for (const line of raw.split('\n')) {
      const t = line.trim();
      if (t && t !== lines[lines.length - 1]) lines.push(t);
    }
    const text = lines.join('\n');
    return {
      selector: a.selector || (root.tagName || '').toLowerCase(),
      chars: text.length,
      truncated: text.length > max,
      text: text.slice(0, max),
    };
  },

  // Ctrl+F for an agent. Answers "is this text on the page, and what is it part of".
  //
  // It exists because of a duplicate post: a publish had worked, the profile was then read
  // to check, the feed served a cached page with an older post on top, that was read as
  // failure and the button was pressed again. Asking "what is at the top" is not the same
  // question as "is this already here", and only the second one is safe to act on.
  //
  // The tightest containers win. A React feed splits a sentence across a dozen nested
  // elements, so matching any element whose textContent contains the needle would report
  // <body> first; an element is a match only when no child of it also matches.
  findText: (args) => {
    const a = args || {};
    const needle = String(a.text || '').trim().toLowerCase();
    if (!needle) return { error: 'find needs text' };
    const limit = Math.min(Math.max(a.limit || 5, 1), 20);

    const matches = [];
    const roots = [document];

    // A feed item's permalink is a sibling of the text, not an ancestor of it, so climbing
    // for an <a> finds nothing. Climb until an ancestor contains links, then hand back the
    // first few and let the caller pick: on a profile that ancestor is the post, and its
    // links are the author and the permalink.
    const linksNear = (el) => {
      const out = [];
      const add = (href) => { if (href && out.indexOf(href) === -1 && out.length < 5) out.push(href); };
      let cur = el;
      let levelsAfterFirstHit = 0;
      for (let i = 0; i < 12 && cur; i++) {
        if (cur.tagName === 'A' && cur.getAttribute('href')) { add(cur.href); return out; }
        const found = cur.querySelectorAll ? cur.querySelectorAll('a[href]') : [];
        for (const a of found) add(a.href);
        // The first ancestor holding a link is usually the paragraph, whose only link is the
        // one written in the text. The permalink lives a level or two higher, on the post
        // itself, so keep climbing a little past the first hit rather than stopping at it.
        if (out.length) {
          levelsAfterFirstHit++;
          if (levelsAfterFirstHit > 5 || out.length >= 4) return out;
        }
        cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
      }
      return out;
    };

    // Text inside a script tag is not on the page. Threads ships every post's words in an
    // inline JSON payload, so without this the first hit for any post is that payload, which
    // is both noise and a false positive for "is it rendered".
    const SKIP = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, TITLE: 1, HEAD: 1 };

    while (roots.length) {
      const root = roots.shift();
      let all;
      try { all = root.querySelectorAll('*'); } catch (_) { continue; }
      for (const el of all) {
        if (el.shadowRoot) roots.push(el.shadowRoot);
        if (SKIP[el.tagName]) continue;
        const text = (el.textContent || '');
        if (!text || text.toLowerCase().indexOf(needle) === -1) continue;
        // Not the tightest container if a child also holds the whole needle.
        let childHasIt = false;
        for (const child of el.children) {
          if ((child.textContent || '').toLowerCase().indexOf(needle) !== -1) { childHasIt = true; break; }
        }
        if (childHasIt) continue;
        let rect;
        try { rect = el.getBoundingClientRect(); } catch (_) { continue; }
        // No area means nothing is drawn there, so it is not on the page in any sense the
        // caller cares about.
        if (rect.width < 1 || rect.height < 1) continue;
        matches.push({
          text: text.trim().slice(0, 120),
          tag: (el.tagName || '').toLowerCase(),
          rect: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)],
          inView: rect.bottom > 0 && rect.top < (window.innerHeight || 0),
          links: linksNear(el),
        });
        if (matches.length >= limit) break;
      }
      if (matches.length >= limit) break;
    }

    return {
      found: matches.length > 0,
      count: matches.length,
      matches,
      scrollY: Math.round(window.scrollY || 0),
      scrollHeight: Math.round(Math.max(document.body ? document.body.scrollHeight : 0,
                                        document.documentElement ? document.documentElement.scrollHeight : 0)),
      viewportHeight: Math.round(window.innerHeight || 0),
    };
  },

  // Locates a form field by its visible label, clears and focuses it, and hands back
  // the click point. fillInput used to do this with an inline `execute`, which
  // dies with an unsafe-eval CSP error on exactly the hardened sign-up forms it exists
  // for — httpbin, Stripe, Cloudflare and friends. As a named extractor it runs as a
  // real function, so CSP is irrelevant.
  // Read back what a form actually contains. Semantics reports labels, never
  // values, so "did the fill stick" was unanswerable — and `execute` cannot answer it
  // either on any site with a strict CSP, which is most sign-up forms. Filling blind and
  // hoping is how a run reports success on an empty form.
  formValues: () => {
    const out = [];
    document.querySelectorAll('input, textarea, select').forEach((el) => {
      if (el.offsetHeight === 0) return;
      const type = (el.type || el.tagName).toLowerCase();
      if (['submit', 'button', 'image', 'reset', 'hidden'].indexOf(type) >= 0) return;
      const label = el.getAttribute('aria-label') || el.placeholder || el.name || '';
      const value = type === 'checkbox' || type === 'radio' ? String(el.checked) : String(el.value || '');
      // A password never leaves the page: only whether it is filled and how long it is.
      if (type === 'password') {
        out.push({ label: label.slice(0, 40), type, value: '', filled: value.length > 0, length: value.length });
        return;
      }
      out.push({ label: label.slice(0, 40), type, value: value.slice(0, 80), filled: value.length > 0 });
    });
    return out;
  },

  findInputByLabel: (args) => {
    const wanted = (args && args.label) || '';
    const placeholder = (args && args.placeholder) || '';
    const idx = args && args.index != null ? args.index : -1;
    const norm = (s) => (s || '').replace(/\s+/g, ' ').replace(/[:*]\s*$/, '').trim().toLowerCase();
    const target = norm(wanted);

    // Score every visible field and take the best, instead of the first that matches.
    // The original "walk up 5 ancestors and test textContent" reached a wrapper holding
    // EVERY label on the form, so the first field answered to any query and all values
    // landed in one box.
    const fields = document.querySelectorAll('input, textarea');
    let best = null, bestIdx = -1, bestScore = 0;
    for (let i = 0; i < fields.length; i++) {
      const inp = fields[i];
      if (inp.offsetHeight === 0) continue;
      if (['hidden', 'submit', 'button', 'image', 'reset'].indexOf((inp.type || '').toLowerCase()) >= 0) continue;
      if (idx >= 0 && i !== idx) continue;
      if (placeholder && !(inp.placeholder || '').includes(placeholder)) continue;
      if (!target) { best = inp; bestIdx = i; bestScore = 1; break; }

      // Read the field's OWN label the way a person does, nearest association first.
      const own = [];
      if (inp.getAttribute('aria-label')) own.push(inp.getAttribute('aria-label'));
      if (inp.id) {
        const forEl = document.querySelector('label[for="' + CSS.escape(inp.id) + '"]');
        if (forEl) own.push(forEl.textContent);
      }
      const wrap = inp.closest('label');
      if (wrap) own.push(wrap.textContent);
      if (inp.placeholder) own.push(inp.placeholder);
      if (inp.name) own.push(inp.name);

      let score = 0;
      for (let k = 0; k < own.length; k++) {
        const c = norm(own[k]);
        if (!c) continue;
        if (c === target) score = Math.max(score, 3);
        else if (c.indexOf(target) === 0 || target.indexOf(c) === 0) score = Math.max(score, 2);
        else if (c.indexOf(target) >= 0) score = Math.max(score, 1);
      }

      // Weakest fallback: plenty of forms label a field with a plain <div> that is neither
      // a <label>, nor aria-labelled, nor tied by `for`. Strict association alone misses
      // those entirely — a textarea labelled by a sibling div reported "Input not found"
      // however the label was phrased, and the agent ground through a dozen calls on it.
      // Only look at SMALL ancestors: the original code walked five levels and reached a
      // wrapper holding every label on the form, which made the first field answer to
      // everything.
      if (score === 0) {
        let p = inp;
        for (let j = 0; j < 3 && p; j++) {
          p = p.parentElement;
          if (!p) break;
          const t = norm(p.textContent);
          if (!t || t.length > 120) continue;
          if (t.indexOf(target) >= 0) { score = 1; break; }
        }
      }

      if (score > bestScore) { best = inp; bestIdx = i; bestScore = score; }
    }
    if (!best) return { found: false };

    const proto = best.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement : window.HTMLInputElement;
    const nativeSet = Object.getOwnPropertyDescriptor(proto.prototype, 'value').set;
    nativeSet.call(best, '');
    best.dispatchEvent(new Event('input', { bubbles: true }));
    best.dispatchEvent(new Event('change', { bubbles: true }));
    best.scrollIntoView({ block: 'center' });
    best.focus();
    const rect = best.getBoundingClientRect();
    return {
      found: true,
      idx: bestIdx,
      score: bestScore,
      name: best.name || null,
      x: Math.round(rect.x + rect.width / 2),
      y: Math.round(rect.y + rect.height / 2)
    };
  },

  // Write a value into a field the way the page's own framework expects.
  // Typed keystrokes reach some forms and not others: React and friends keep the value in
  // their own state, and a value set past them is wiped on the next render or ignored on
  // submit. Four sites in one night reported "typed" fields that stayed empty. Using the
  // element's native setter and then dispatching the events the framework listens for puts
  // the value where the page will actually read it. Verified by reading the field back.
  setFieldValue: (args) => {
    const wanted = args && args.value != null ? String(args.value) : '';
    const idx = args && args.index != null ? args.index : -1;
    const name = (args && args.name) || '';
    const fields = document.querySelectorAll('input, textarea');
    let el = null;
    if (idx >= 0 && fields[idx]) el = fields[idx];
    if (!el && name) {
      for (let i = 0; i < fields.length; i++) {
        if (fields[i].name === name) { el = fields[i]; break; }
      }
    }
    if (!el) el = document.activeElement && /^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)
      ? document.activeElement : null;
    if (!el) return { ok: false, reason: 'no field to write to' };

    const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement : window.HTMLInputElement;
    const nativeSet = Object.getOwnPropertyDescriptor(proto.prototype, 'value').set;
    el.focus();
    nativeSet.call(el, wanted);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
    return { ok: el.value === wanted, value: el.value, name: el.name || null, idx: idx };
  },

  // Fetch a same-origin URL with credentials and return it base64-encoded.
  fetchAsBase64: async (args) => {
    try {
      const r = await fetch(args.url, { credentials: 'include', headers: (args && args.headers) || {} });
      const ct = r.headers.get('content-type');
      const buf = await r.arrayBuffer();
      let bin = '';
      const bytes = new Uint8Array(buf);
      const chunk = 0x8000;
      for (let i = 0; i < bytes.length; i += chunk) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
      }
      return { ok: r.ok, status: r.status, contentType: ct, bytes: bytes.length, b64: btoa(bin) };
    } catch (e) {
      return { ok: false, error: String(e && e.message || e) };
    }
  },
  // Inspect network resources + likely PDF/document sources on the page.
  findPdfResources: () => {
    const res = (performance.getEntriesByType('resource') || [])
      .map(r => ({ name: r.name, type: r.initiatorType, size: r.transferSize }))
      .filter(r => /pdf|document|\.json|blob:|attachment|download|render/i.test(r.name));
    const embeds = [...document.querySelectorAll('embed,object,iframe')]
      .map(e => ({ tag: e.tagName, src: e.src || e.data || null, type: e.type || null }));
    const links = [...document.querySelectorAll('a[href]')]
      .map(a => ({ text: (a.textContent||'').trim().slice(0,40), href: a.href }))
      .filter(a => /pdf|download|document/i.test(a.href + ' ' + a.text));
    return { resources: res.slice(0, 60), embeds, links: links.slice(0, 40) };
  },
  // Scroll a range of page-canvases into view, wait for PDF.js to render each,
  // and capture them as PNG data URLs. args: { start, end, settleMs, timeoutMs }.
  captureRange: async (args) => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
    const settle = (args && args.settleMs) || 350;
    const timeout = (args && args.timeoutMs) || 4000;
    const canvases = [...document.querySelectorAll('canvas')];
    const start = (args && args.start) || 0;
    const end = Math.min((args && args.end) || canvases.length, canvases.length);
    const isBlank = (c) => {
      try {
        const w = c.width, h = c.height;
        const ctx = c.getContext('2d');
        const sx = Math.max(1, Math.floor(w/30)), sy = Math.max(1, Math.floor(h/30));
        const d = ctx.getImageData(0,0,w,h).data;
        for (let y=0; y<h; y+=sy) for (let x=0; x<w; x+=sx) {
          const p=(y*w+x)*4;
          if (d[p]<245||d[p+1]<245||d[p+2]<245) return false;
        }
        return true;
      } catch(e){ return null; }
    };
    const out = [];
    for (let i=start; i<end; i++) {
      const c = canvases[i];
      if (!c) continue;
      c.scrollIntoView({ block: 'center' });
      const t0 = Date.now();
      let blank = isBlank(c);
      while (blank === true && (Date.now()-t0) < timeout) {
        await sleep(150);
        blank = isBlank(c);
      }
      await sleep(settle); // let progressive render finish
      let dataUrl=null, err=null;
      try { dataUrl = c.toDataURL('image/png'); } catch(e){ err=String(e.message||e); }
      out.push({ index: i, w: c.width, h: c.height, blank: isBlank(c), dataUrl, err });
    }
    return out;
  },
  // Find the PDF scroll container and set its scrollTop. args: { top } number or 'bottom'.
  pdfScroll: (args) => {
    // pick the element with the largest scrollHeight that actually scrolls
    let best = null, bestH = 0;
    document.querySelectorAll('*').forEach(el => {
      const sh = el.scrollHeight, ch = el.clientHeight;
      if (sh > ch + 50 && ch > 200 && sh > bestH) { best = el; bestH = sh; }
    });
    if (!best) best = document.scrollingElement || document.documentElement;
    if (args && args.top !== undefined) {
      best.scrollTop = (args.top === 'bottom') ? best.scrollHeight : args.top;
    }
    return { scrollTop: best.scrollTop, scrollHeight: best.scrollHeight, clientHeight: best.clientHeight };
  },
  // Map which canvases are currently rendered (non-blank) by sampling pixels.
  canvasRenderMap: () => {
    const out = [];
    document.querySelectorAll('canvas').forEach((c, i) => {
      const w = c.width, h = c.height;
      let blank = true;
      try {
        const ctx = c.getContext('2d');
        const sx = Math.max(1, Math.floor(w/40)), sy = Math.max(1, Math.floor(h/40));
        const d = ctx.getImageData(0,0,w,h).data;
        for (let y=0; y<h && blank; y+=sy) {
          for (let x=0; x<w; x+=sx) {
            const p = (y*w + x)*4;
            if (d[p] < 245 || d[p+1] < 245 || d[p+2] < 245) { blank = false; break; }
          }
        }
      } catch(e) { blank = null; }
      out.push({ index: i, w, h, blank });
    });
    return out;
  },
  // Dump only the canvases whose index is in args.indices (PNG data URLs).
  dumpCanvasesByIndex: (args) => {
    const want = new Set(args.indices || []);
    const out = [];
    document.querySelectorAll('canvas').forEach((c, i) => {
      if (!want.has(i)) return;
      let dataUrl = null, err = null;
      try { dataUrl = c.toDataURL('image/png'); } catch(e){ err = String(e.message||e); }
      out.push({ index: i, w: c.width, h: c.height, dataUrl, err });
    });
    return out;
  },
  // Dump all <canvas> elements as PNG data URLs at their full internal resolution.
  // Used to rescue documents rendered to canvas (PDF.js viewers, e-sign forms).
  // args: { minW, minH } optional thresholds to skip tiny canvases.
  dumpCanvases: (args) => {
    const minW = (args && args.minW) || 50;
    const minH = (args && args.minH) || 50;
    const out = [];
    document.querySelectorAll('canvas').forEach((c, i) => {
      const w = c.width, h = c.height;
      if (w < minW || h < minH) return;
      let dataUrl = null, err = null;
      try { dataUrl = c.toDataURL('image/png'); }
      catch (e) { err = String(e && e.message || e); }
      out.push({ index: i, w, h, dataUrl, err });
    });
    return out;
  },
  // Wait-for-table check -- returns true if a data row is rendered.
  // Covers plain tables and the Material data table.
  hasDataTable: () => !!document.querySelector(
    'table tbody tr, material-data-table .ess-row, .ess-cell, [role="row"]'
  ),
  // Find any element with text containing the given pattern AND a nearby close icon.
  // Searches the full DOM, chips and non-chip filter UIs alike.
  findElementWithCloseByText: (textContains) => {
    const needle = (textContains || '').toLowerCase();
    const results = [];
    // Walk all elements, find ones whose own text (not children's) contains the needle.
    const all = document.body.querySelectorAll('*');
    for (const el of all) {
      const ownText = Array.from(el.childNodes)
        .filter(n => n.nodeType === 3)
        .map(n => n.textContent.trim())
        .join(' ');
      const fullText = el.textContent.trim();
      if (!fullText.toLowerCase().includes(needle)) continue;
      // Constraint: element itself should be reasonably sized chip/badge
      const r = el.getBoundingClientRect();
      if (r.width < 50 || r.width > 800) continue;
      if (r.height < 16 || r.height > 80) continue;
      if (r.y < 0 || r.y > window.innerHeight + 200) continue;
      // Look for close icon nearby (inside this element OR its parent)
      const closeEl = el.querySelector('[aria-label*="Close" i], [aria-label*="Remove" i], [aria-label*="Clear" i], material-icon[icon="close"]')
        || (() => {
          const icons = el.querySelectorAll('material-icon, i.material-icon, svg');
          for (const i of icons) {
            const t = (i.textContent || '').trim().toLowerCase();
            if (t === 'close' || t === 'cancel' || t === 'clear') return i;
          }
          return null;
        })();
      let closeAt = null;
      if (closeEl) {
        const cr = closeEl.getBoundingClientRect();
        closeAt = { x: Math.round(cr.x + cr.width / 2), y: Math.round(cr.y + cr.height / 2) };
      }
      results.push({
        text: fullText.substring(0, 120),
        ownText: ownText.substring(0, 80),
        tag: el.tagName.toLowerCase(),
        cls: (el.className || '').toString().substring(0, 100),
        rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        center: { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) },
        closeAt,
        closeTag: closeEl?.tagName.toLowerCase() || null,
      });
    }
    // Dedupe by rect
    const seen = new Set();
    return results.filter(r => {
      const k = r.rect.x + ',' + r.rect.y + ',' + r.rect.w;
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
  },
  // List all visible material-popup / overlay elements on the page (regardless of parent).
  // Diagnostic — Material popups often render at body level, not as children of trigger.
  findVisiblePopups: () => {
    const out = [];
    document.querySelectorAll('material-popup, .menu-overlay, [role="menu"], [role="listbox"], .popup, [class*="popup"]').forEach(el => {
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) return;
      out.push({
        tag: el.tagName.toLowerCase(),
        cls: (el.className || '').toString().substring(0, 100),
        role: el.getAttribute('role'),
        rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        text: el.textContent.trim().substring(0, 200),
      });
    });
    return out;
  },



















};

// ===== NATIVE DIALOG GUARD =====
//
// alert, confirm, prompt and the "Leave this page?" of beforeunload are drawn by the browser,
// not the page, and they stop the page dead until a human answers. A command that runs in the
// page while one is up never returns. On 2026-10-13 an agent on X sat behind a "Leave this
// page?" for 21 sessions, reading every hang as a missing element and retrying.
//
// The debugger cannot rescue such a page after the fact. Measured on Chrome 155: a CDP
// session attached once the dialog is up is never told about it,
// Page.enable hangs, and Page.handleJavaScriptDialog answers "No dialog is showing". Only a
// session that was attached BEFORE the dialog sees it, and keeping the debugger on every
// managed tab means a permanent yellow bar. So the dialog is prevented instead: this guard is
// put into the page before the page's own scripts and answers the dialog itself.
//
// Policy: full autonomy. confirm is answered OK, prompt with its default text,
// beforeunload is not allowed to hold the tab, even if that loses a draft. Nothing is answered
// silently: every answer is recorded and handed to the agent with its next reply.
//
// Runs in the MAIN world because that is where the page calls window.alert. Only ever put
// into tabs the agent was given: a person's own tabs keep the browser's dialogs.
// The guard itself lives in guard.js, so it can be injected by file both ways below.

// Put the guard into a managed tab: every frame now, or one frame as it commits. Failures are
// expected (a frame gone mid-navigation, a page no extension may touch) and are not errors.
function injectGuard(tabId, frameId) {
  const target = frameId == null ? { tabId, allFrames: true } : { tabId, frameIds: [frameId] };
  return chrome.scripting.executeScript({
    target, world: 'MAIN', injectImmediately: true, files: ['guard.js'],
  }).catch(() => null);
}

// A page that raises a dialog from its first inline script beats the commit-time injection.
// For the URL an agent tab is being opened on, the guard is registered as a document_start
// content script, which Chrome runs before any page script. It is removed once the tab has
// settled, so tabs the person opens on the same address keep their own dialogs.
async function guardUrlWhileOpening(url) {
  let pattern;
  try {
    const u = new URL(url);
    if (!/^https?:$/.test(u.protocol)) return null;
    pattern = `${u.protocol}//${u.hostname}${u.pathname}*`;
  } catch (_) { return null; }
  const id = 'opguard-' + Date.now() + '-' + Math.floor(Math.random() * 1e6);
  try {
    await chrome.scripting.registerContentScripts([{
      id, matches: [pattern], js: ['guard.js'], runAt: 'document_start', world: 'MAIN',
      allFrames: true, persistAcrossSessions: false,
    }]);
    return id;
  } catch (_) { return null; }
}

function unguardUrl(id) {
  if (id) chrome.scripting.unregisterContentScripts({ ids: [id] }).catch(() => {});
}

// Take what the guard answered since the last look. Short budget and never fatal: a drain is
// bookkeeping, and a page that will not answer it is caught by the command's own watchdog.
// W3 (v3.3): is a page modal up? Runs in the same page call as the dialog drain, top frame
// only, so telling the agent costs no extra round trip. A modal is an open <dialog>, an
// aria-modal dialog, or a fixed layer over the viewport centre that holds a control.
// Runs in the page (MAIN world, every frame): hand over the dialogs the guard answered and,
// in the top frame, whether a page modal is up. Self-contained on purpose: no eval, so it
// also works on pages whose CSP forbids it.
function fnDrainAndProbe() {
  const d = window.__operatorDialogs || []; window.__operatorDialogs = [];
  let modal;
  if (window === window.top) { try { modal = probeModal(); } catch (_) { modal = undefined; } }
  return { d, modal };

  function probeModal() {
    const shown = (el) => {
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      return r.width > 20 && r.height > 20 && cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) > 0;
    };
    const CONTROL = 'button,a[href],input:not([type=hidden]),select,textarea,[role=button],[role=link],[role=checkbox],[role=radio],[role=combobox],[role=menuitem],[role=option],[role=tab]';
    let m = [...document.querySelectorAll('dialog[open],[role=dialog][aria-modal=true],[role=alertdialog]')].filter(shown).pop();
    if (!m) {
      let e = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
      while (e && e !== document.body && e !== document.documentElement) {
        if (getComputedStyle(e).position === 'fixed' && shown(e) && e.querySelector(CONTROL)) { m = e; break; }
        e = e.parentElement;
      }
    }
    if (!m) return null;
    const txt = (el) => (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder || '').replace(/\s+/g, ' ').trim();
    const head = m.querySelector('h1,h2,h3,h4,[role=heading]');
    const label = (m.getAttribute('aria-label') || (head && txt(head)) || txt(m)).slice(0, 80);
    const controls = [...m.querySelectorAll(CONTROL)].filter(shown).map((c) => txt(c).slice(0, 40)).filter(Boolean).slice(0, 8);
    return { label, controls };
  }
}

const lastModal = new Map();     // tabId -> { label, controls } while a page modal is up

async function drainDialogs(tabId) {
  if (tabId == null || !managedTabs.has(tabId)) return [];
  let timer;
  try {
    const results = await Promise.race([
      chrome.scripting.executeScript({
        target: { tabId, allFrames: true }, world: 'MAIN',
        func: fnDrainAndProbe,
      }),
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('drain timed out')), 2000); }),
    ]);
    const top = results.find((r) => r && r.frameId === 0);
    if (top && top.result && top.result.modal !== undefined) {
      if (top.result.modal) lastModal.set(tabId, top.result.modal); else lastModal.delete(tabId);
    }
    return results.flatMap((r) => Array.isArray(r && r.result && r.result.d) ? r.result.d.map((d) => ({ ...d, tabId })) : []);
  } catch (_) {
    return [];
  } finally {
    clearTimeout(timer);
  }
}

// ===== FROZEN TAB WATCHDOG =====
//
// The guard cannot reach everything. A fresh about:blank iframe carries the browser's own
// alert, and a page script can simply never yield. Either way chrome.scripting.executeScript
// never comes back, and before this the agent waited out the bridge's 30 s timeout, got
// "Command timeout" and tried again, forever.
//
// Without the debugger there is no telling a dialog from a busy loop, and it does not matter:
// both leave a tab that will not answer. Under the owner's full-autonomy policy the tab is
// closed and its address reopened, and the reply says so plainly. chrome.tabs.remove works on
// a tab held by a native dialog; the baseline run on 2026-10-16 closed every one it left.
const PAGE_BUDGET_MS = 8000;

function frozenError(tabId) {
  const e = new Error(`Tab ${tabId} stopped answering`);
  e.frozenTab = tabId;
  return e;
}

// Is the page's main thread answering at all? injectImmediately runs the moment the renderer
// takes it, instead of waiting for the document to finish loading as a normal call does, so a
// slow page answers this and a frozen one does not.
async function probeAlive(tabId, budgetMs = 2000) {
  let timer;
  try {
    await Promise.race([
      chrome.scripting.executeScript({ target: { tabId }, injectImmediately: true, func: () => 1 }),
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('probe')), budgetMs); }),
    ]);
    return true;
  } catch (e) {
    // A refusal (a browser page, a frame being torn down) is an answer, not a freeze.
    return String(e && e.message) !== 'probe';
  } finally {
    clearTimeout(timer);
  }
}

// Every page call goes through here, so a page that stops answering is noticed in seconds.
//
// A call that runs past its budget is not proof of a freeze: an ordinary call waits for the
// document to finish loading, and a slow site can take longer than that. Closing it would be
// wrong, and reopening it would only start the same slow load again. So the page is asked
// directly first, and only a page that does not answer even that counts as frozen.
async function runInPage(injection, budgetMs = PAGE_BUDGET_MS) {
  const tabId = injection.target.tabId;
  const job = chrome.scripting.executeScript(injection);
  for (let round = 0; ; round++) {
    let timer;
    const outcome = await Promise.race([
      job.then((value) => ({ value }), (error) => ({ error })),
      new Promise((resolve) => { timer = setTimeout(() => resolve({ late: true }), budgetMs); }),
    ]);
    clearTimeout(timer);
    if (outcome.error) throw outcome.error;
    if (!outcome.late) return outcome.value;
    if (round >= 2 || !(await probeAlive(tabId))) throw frozenError(tabId);
  }
}

// One recovery per tab, however many commands were waiting on it when it froze.
const recovering = new Map();

function recoverFrozen(tabId) {
  if (!recovering.has(tabId)) {
    recovering.set(tabId, (async () => {
      let url = null;
      try { url = (await chrome.tabs.get(tabId)).url; } catch (_) {}
      try {
        await Promise.race([chrome.tabs.remove(tabId), new Promise((r) => setTimeout(r, 5000))]);
      } catch (_) {}
      managedTabs.delete(tabId);
      agentOpenedTabs.delete(tabId);
      let fresh = null;
      if (url && /^https?:/i.test(url)) {
        // Reopened under the commit-time guard (v3.3 has no debugger).
        try { fresh = await openManagedTab(url, true, {}); } catch (_) {}
      }
      return {
        oldTabId: tabId,
        newTabId: fresh ? fresh.tabId : null,
        url,
        reason: `The page stopped answering for ${PAGE_BUDGET_MS / 1000} s: a native dialog the guard could not intercept, or a script that never yields.`,
        note: fresh
          ? 'The frozen tab was closed and its address reopened in a new managed tab. Anything typed there and not saved is gone. Continue in newTabId.'
          : 'The frozen tab was closed. Its address could not be reopened, so open it again with newTab.',
      };
    })().finally(() => setTimeout(() => recovering.delete(tabId), 2000)));
  }
  return recovering.get(tabId);
}

// ===== PAGE PRIMITIVES (recipes) =====
//
// The generic reading and acting the adapters build on, so that no site's code has to live in
// the extension. An adapter, or the agent itself, describes WHAT to find and read as plain
// JSON; this function does the finding. It runs through executeScript({func}), never eval, so
// a page CSP that forbids unsafe-eval does not stop it.
//
// One function, all operations: chrome.scripting serialises a function on its own, so every
// helper has to live inside it, and keeping them in one place keeps the copies at one.
//
//   op 'extract'  { fields: { name: field } }        -> { fields, missing }
//   op 'locate'   { by, limit, visible }              -> { matches: [{ ref, tag, label, rect, ... }], count }
//   op 'read'     { ref, what, name, match }          -> { value }
//   op 'act'      { ref, do, value }                  -> what was done, read back
//   op 'rect'     { ref }                             -> where it is after scrolling it into view
//
//   by     { selector?, text?, role?, label?, exact?, visible? }  any combination, all must hold
//   field  { find?: by, all?, limit?, up?, read?, match?, fields? }   (no find: the enclosing element)
//   read   'text' | 'value' | 'html' | 'exists' | 'count' | 'rect' | 'json'
//          | { attr: name } | { json: 'a.b.0.c' } | { each: selector, read? }
//   ref    what locate returned, or 'css:<selector>'
//
// Searches go through open shadow roots and same-origin iframes. Closed shadow roots and
// cross-origin frames are beyond any extension and are reported as not found.
function fnPrimitive(op, p) {
  p = p || {};
  const SKIP = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, HEAD: 1, TITLE: 1 };

  const rootsOf = (start) => {
    const out = [start];
    const queue = [start];
    while (queue.length) {
      const r = queue.shift();
      let all;
      try { all = r.querySelectorAll('*'); } catch (_) { continue; }
      for (const el of all) {
        if (el.shadowRoot) { out.push(el.shadowRoot); queue.push(el.shadowRoot); }
        if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
          let d = null;
          try { d = el.contentDocument; } catch (_) {}
          if (d) { out.push(d); queue.push(d); }
        }
      }
    }
    return out;
  };
  const queryAll = (selector, within) => {
    const found = [];
    for (const r of rootsOf(within || document)) {
      try { r.querySelectorAll(selector).forEach((el) => found.push(el)); } catch (e) { throw new Error('Bad selector: ' + selector); }
    }
    return found;
  };
  const allElements = (within) => {
    const found = [];
    for (const r of rootsOf(within || document)) {
      try { r.querySelectorAll('*').forEach((el) => found.push(el)); } catch (_) {}
    }
    return found;
  };
  const isVisible = (el) => {
    try {
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return false;
      const cs = (el.ownerDocument.defaultView || window).getComputedStyle(el);
      return cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0;
    } catch (_) { return false; }
  };
  const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
  const has = (hay, needle, exact) => {
    const h = norm(hay).toLowerCase(), n = norm(needle).toLowerCase();
    return exact ? h === n : h.includes(n);
  };
  const nameOf = (el) => {
    const parts = [];
    const add = (v) => { if (v) parts.push(v); };
    add(el.getAttribute && el.getAttribute('aria-label'));
    const lb = el.getAttribute && el.getAttribute('aria-labelledby');
    if (lb) lb.split(/\s+/).forEach((id) => { const t = el.ownerDocument.getElementById(id); if (t) add(t.textContent); });
    if (el.id) {
      try { const l = el.ownerDocument.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) add(l.textContent); } catch (_) {}
    }
    const wrap = el.closest && el.closest('label');
    if (wrap) add(wrap.textContent);
    add(el.getAttribute && el.getAttribute('placeholder'));
    add(el.getAttribute && el.getAttribute('title'));
    add(el.getAttribute && el.getAttribute('alt'));
    // An icon-only control is named one level down: an svg title or a child's aria-label.
    const inner = el.querySelector && el.querySelector('[aria-label], svg title');
    if (inner) add(inner.getAttribute('aria-label') || inner.textContent);
    if (/^(BUTTON|A|SUMMARY|OPTION|LABEL)$/.test(el.tagName) || /^(button|link|tab|menuitem|option)$/.test(el.getAttribute && el.getAttribute('role'))) {
      add(el.textContent);
    }
    return norm(parts.join(' | '));
  };
  const IMPLICIT = {
    button: 'button, input[type=button], input[type=submit], input[type=reset]',
    link: 'a[href]',
    textbox: 'input:not([type]), input[type=text], input[type=email], input[type=search], input[type=tel], input[type=url], input[type=password], input[type=number], textarea, [contenteditable=""], [contenteditable=true]',
    checkbox: 'input[type=checkbox]',
    radio: 'input[type=radio]',
    combobox: 'select',
    heading: 'h1, h2, h3, h4, h5, h6',
    img: 'img',
    dialog: 'dialog[open], [aria-modal=true]',
    list: 'ul, ol',
    listitem: 'li',
  };
  // Text: the tightest elements holding it, the way a person points at it. A React page splits
  // a sentence over a dozen nested nodes, and matching every ancestor would report <body>.
  const byText = (text, exact, within) => {
    const out = [];
    for (const el of allElements(within)) {
      if (SKIP[el.tagName]) continue;
      if (!has(el.textContent, text, false)) continue;
      let child = false;
      for (const c of el.children) { if (!SKIP[c.tagName] && has(c.textContent, text, false)) { child = true; break; } }
      if (child) continue;
      if (exact && !has(el.textContent, text, true)) continue;
      out.push(el);
    }
    return out;
  };
  const findBy = (by, within, limit) => {
    by = by || {};
    let set;
    if (by.selector) set = queryAll(by.selector, within);
    else if (by.role) set = queryAll('[role="' + by.role + '"]' + (IMPLICIT[by.role] ? ', ' + IMPLICIT[by.role] : ''), within);
    else if (by.text != null) set = byText(by.text, by.exact, within);
    else if (by.label != null) set = allElements(within).filter((el) => has(nameOf(el), by.label, by.exact) && nameOf(el));
    else return [];
    if (by.selector || by.role) {
      if (by.text != null) set = set.filter((el) => has(el.textContent, by.text, by.exact));
      if (by.label != null) set = set.filter((el) => has(nameOf(el), by.label, by.exact));
    } else if (by.text != null && by.label != null) {
      set = set.filter((el) => has(nameOf(el), by.label, by.exact));
    }
    if (by.visible) set = set.filter(isVisible);
    // Several roots can hand back the same node only through a bug, but a duplicate would turn
    // one match into an ambiguity, so drop them.
    set = [...new Set(set)];
    return limit ? set.slice(0, limit) : set;
  };

  const refOf = (el) => {
    let id = el.getAttribute('data-op-ref');
    if (!id) { id = 'r' + Math.random().toString(36).slice(2, 9); el.setAttribute('data-op-ref', id); }
    return id;
  };
  const resolve = (ref) => {
    if (!ref) throw new Error('ref is required');
    const sel = String(ref).startsWith('css:') ? String(ref).slice(4) : '[data-op-ref="' + ref + '"]';
    const el = queryAll(sel)[0];
    if (!el) throw new Error('Nothing on the page for ref ' + ref + '. The page may have re-rendered; locate it again.');
    return el;
  };
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    // Inside an iframe the rect is relative to that frame; add the frame's own offset so a
    // trusted click lands where the element actually is in the tab.
    let x = r.x, y = r.y;
    let win = el.ownerDocument.defaultView;
    while (win && win.frameElement) {
      const fr = win.frameElement.getBoundingClientRect();
      x += fr.x; y += fr.y;
      win = win.parent;
    }
    return [Math.round(x), Math.round(y), Math.round(r.width), Math.round(r.height)];
  };
  const textOf = (el) => norm(el.innerText != null && el.tagName !== 'SCRIPT' ? el.innerText : el.textContent);
  const dig = (obj, path) => {
    if (!path) return obj;
    for (const k of String(path).split('.')) {
      if (obj == null) return undefined;
      obj = obj[/^\d+$/.test(k) ? Number(k) : k];
    }
    return obj;
  };
  const read = (el, what) => {
    what = what || 'text';
    // A password's value is never read out, by any path (test S4).
    if (el && el.tagName === 'INPUT' && String(el.type).toLowerCase() === 'password'
        && (what === 'value' || (typeof what === 'object' && what.attr === 'value'))) return '';
    if (typeof what === 'object') {
      if (what.attr) {
        if (/^(href|src|action)$/.test(what.attr) && typeof el[what.attr] === 'string') return el[what.attr];
        return el.getAttribute(what.attr);
      }
      if (what.json != null) return dig(JSON.parse(el.textContent), what.json);
      if (what.each) return queryAll(what.each, el).map((c) => read(c, what.read || 'text'));
    }
    switch (what) {
      case 'text': return textOf(el);
      case 'value': return el.isContentEditable ? textOf(el) : String(el.value == null ? '' : el.value);
      case 'html': return el.innerHTML.slice(0, 20000);
      case 'exists': return true;
      case 'rect': return rectOf(el);
      case 'json': return JSON.parse(el.textContent);
      default: throw new Error('Unknown read: ' + JSON.stringify(what));
    }
  };
  const applyMatch = (v, match) => {
    if (match == null || v == null) return v;
    if (Array.isArray(v)) return v.map((x) => applyMatch(x, match));
    const m = String(v).match(new RegExp(match));
    return m ? (m[1] !== undefined ? m[1] : m[0]) : null;
  };
  const field = (spec, within) => {
    // A field without `find` reads the element it is nested in: the card a list item climbed
    // to with `up`, say, whose own text is the thing wanted.
    const matches = !spec.find && within ? [within] : findBy(spec.find, within, spec.all ? spec.limit : 1);
    if (spec.read === 'count') return { found: true, value: findBy(spec.find, within).length };
    if (spec.read === 'exists') return { found: true, value: matches.length > 0 };
    if (!matches.length) return { found: false, value: spec.all ? [] : null };
    const one = (el) => {
      const ctx = spec.up ? (el.closest(spec.up) || el) : el;
      if (spec.fields) {
        const o = {};
        for (const [k, s] of Object.entries(spec.fields)) o[k] = field(s, ctx).value;
        return o;
      }
      return applyMatch(read(ctx, spec.read), spec.match);
    };
    return { found: true, value: spec.all ? matches.map(one) : one(matches[0]) };
  };

  // Where the viewport's top-left sits on the screen, in device pixels. outer minus inner
  // gives the browser's own frame: toolbar and tab strip above, equal borders at the sides.
  function screenOrigin() {
    const scale = window.devicePixelRatio || 1;
    const side = Math.max(0, (outerWidth * scale - innerWidth * scale) / 2) / scale;
    const top = Math.max(0, outerHeight - innerHeight - side);
    return { x: Math.round((screenX + side) * scale), y: Math.round((screenY + top) * scale), scale };
  }
  switch (op) {
    case 'extract': {
      const fields = {}, missing = [];
      for (const [k, s] of Object.entries(p.fields || {})) {
        const r = field(s, null);
        fields[k] = r.value;
        if (!r.found) missing.push(k);
      }
      return { fields, missing };
    }
    case 'locate': {
      const by = Object.assign({ visible: true }, p.by || {});
      const all = findBy(by, null);
      const limit = Math.min(Math.max(p.limit || 10, 1), 50);
      // v3.3: acting is real input from outside the browser, so every match says where it is
      // on the SCREEN (device pixels) and whether something else is on top of its centre.
      // Matches that can actually be clicked come first: with the same text on the page and
      // in an open dialog, the dialog's one leads (the page's is covered by the backdrop).
      const o = screenOrigin();
      const info = all.map((el, idx) => {
        const r = el.getBoundingClientRect();
        // Aim at the centre of the part that is on screen: an element cut by the viewport edge
        // has its full centre off the page, where a real click lands on something else.
        const vl = Math.max(r.left, 0), vt = Math.max(r.top, 0);
        const vr = Math.min(r.right, innerWidth), vb = Math.min(r.bottom, innerHeight);
        const inView = vr - vl >= 4 && vb - vt >= 4;
        const cx = inView ? (vl + vr) / 2 : r.left + r.width / 2;
        const cy = inView ? (vt + vb) / 2 : r.top + r.height / 2;
        let coveredBy;
        if (inView) {
          const hit = document.elementFromPoint(cx, cy);
          if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
            coveredBy = (hit.tagName.toLowerCase() + (hit.id ? '#' + hit.id : '') + ' ' + (hit.getAttribute('role') || '')).trim();
          }
        }
        const want = String(by.text || by.label || '').replace(/\s+/g, ' ').trim().toLowerCase();
        const name = String(nameOf(el) || textOf(el) || '').replace(/\s+/g, ' ').trim().toLowerCase();
        const exact = !want || name === want;
        return { el, idx, inView, coveredBy, cx, cy, exact };
      });
      // Clickable first (in view, nothing on top), then exact label before partial.
      const rank = (m) => (m.inView ? 0 : 4) + (m.coveredBy ? 2 : 0) + (m.exact ? 0 : 1);
      info.sort((a, b) => rank(a) - rank(b) || a.idx - b.idx);
      return {
        count: all.length,
        screen: o,
        matches: info.slice(0, limit).map((m) => ({
          ref: refOf(m.el),
          tag: m.el.tagName.toLowerCase(),
          label: (nameOf(m.el) || textOf(m.el)).slice(0, 80),
          rect: rectOf(m.el),
          click: m.inView ? [Math.round(o.x + m.cx * o.scale), Math.round(o.y + m.cy * o.scale)] : undefined,
          coveredBy: m.coveredBy,
          disabled: m.el.disabled === true || m.el.getAttribute('aria-disabled') === 'true' || undefined,
          inView: m.inView,
        })),
      };
    }
    case 'atPoint': {
      // V2: what is at a viewport point, and is the element under it the one meant.
      const x = Number(p.x), y = Number(p.y);
      const stack = (document.elementsFromPoint ? document.elementsFromPoint(x, y) : [document.elementFromPoint(x, y)]).filter(Boolean);
      const top = stack[0];
      if (!top) return { x, y, element: null };
      const act = top.closest('a,button,input,select,textarea,label,summary,[role],[onclick],[tabindex]') || top;
      return {
        x, y,
        element: { ref: refOf(act), tag: act.tagName.toLowerCase(), label: (nameOf(act) || textOf(act)).slice(0, 80), rect: rectOf(act) },
        under: stack.slice(1, 4).map((e) => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '')),
      };
    }
    case 'viewRead': {
      // V1: the text a person sees right now, not the whole document.
      const out = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let n, total = 0;
      while ((n = walker.nextNode()) && total < (p.limit || 6000)) {
        const t = n.textContent.replace(/\s+/g, ' ').trim();
        if (!t) continue;
        const el = n.parentElement;
        if (!el || el.closest('script,style,noscript')) continue;
        const r = el.getBoundingClientRect();
        if (r.bottom <= 0 || r.top >= innerHeight || r.right <= 0 || r.left >= innerWidth) continue;
        const cs = getComputedStyle(el);
        if (cs.visibility === 'hidden' || cs.display === 'none' || Number(cs.opacity) === 0) continue;
        if (el.closest('input[type=password]')) continue;
        out.push(t); total += t.length + 1;
      }
      const sh = document.documentElement.scrollHeight;
      return { text: out.join(' | ').slice(0, p.limit || 6000), scrollY: Math.round(scrollY),
               viewport: [innerWidth, innerHeight], pageHeight: sh,
               below: Math.max(0, Math.round(sh - scrollY - innerHeight)) };
    }
    case 'read': {
      const el = resolve(p.ref);
      const what = p.what === 'attr' ? { attr: p.name } : (p.what || 'text');
      return { ref: p.ref, value: applyMatch(read(el, what), p.match) };
    }
    case 'rect': {
      const el = resolve(p.ref);
      el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
      const [x, y, w, h] = rectOf(el);
      return { x, y, w, h, cx: Math.round(x + w / 2), cy: Math.round(y + h / 2),
               disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true' };
    }
    case 'act': {
      const el = resolve(p.ref);
      const doc = el.ownerDocument, win = doc.defaultView;
      const what = p.do;
      if ((what === 'click' || what === 'fill' || what === 'select') &&
          (el.disabled === true || el.getAttribute('aria-disabled') === 'true')) {
        return { error: 'The element is disabled, so nothing was done', disabled: true };
      }
      el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
      if (what === 'click' || what === 'hover') {
        const r = el.getBoundingClientRect();
        const opts = { view: win, bubbles: true, cancelable: true, composed: true,
                       clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
        const types = what === 'hover' ? ['mouseover', 'mouseenter', 'mousemove'] : ['mouseover', 'mousedown', 'mouseup', 'click'];
        for (const t of types) el.dispatchEvent(new win.MouseEvent(t, opts));
        return { done: what };
      }
      if (what === 'focus') { el.focus(); return { done: 'focus' }; }
      if (what === 'scroll') return { done: 'scroll', rect: rectOf(el) };
      if (what === 'fill') {
        const value = String(p.value == null ? '' : p.value);
        el.focus();
        if (el.isContentEditable) {
          // Through the editor's own input pipeline, so a rich editor's model hears about it.
          const sel = win.getSelection();
          const range = doc.createRange();
          range.selectNodeContents(el);
          sel.removeAllRanges(); sel.addRange(range);
          doc.execCommand('delete');
          if (!doc.execCommand('insertText', false, value)) el.textContent = value;
        } else if ('value' in el) {
          // The native setter, so a framework that keeps the value in its own state sees it.
          const proto = el.tagName === 'TEXTAREA' ? win.HTMLTextAreaElement : win.HTMLInputElement;
          const set = Object.getOwnPropertyDescriptor(proto.prototype, 'value');
          if (set && set.set) set.set.call(el, value); else el.value = value;
        } else {
          return { error: 'This element takes no text: ' + el.tagName.toLowerCase() };
        }
        el.dispatchEvent(new win.Event('input', { bubbles: true }));
        el.dispatchEvent(new win.Event('change', { bubbles: true }));
        const got = el.isContentEditable ? textOf(el) : String(el.value);
        return { done: 'fill', value: got.slice(0, 200), landed: got.includes(value) };
      }
      if (what === 'select') {
        if (el.tagName !== 'SELECT') return { error: 'select needs a <select>, this is ' + el.tagName.toLowerCase() };
        const want = String(p.value);
        const opt = Array.from(el.options).find((o) => o.value === want || norm(o.text) === norm(want));
        if (!opt) return { error: 'No option ' + JSON.stringify(want), options: Array.from(el.options).map((o) => norm(o.text)).slice(0, 30) };
        el.value = opt.value;
        el.dispatchEvent(new win.Event('input', { bubbles: true }));
        el.dispatchEvent(new win.Event('change', { bubbles: true }));
        return { done: 'select', value: opt.value };
      }
      return { error: 'Unknown act: ' + JSON.stringify(what) + '. Use click, fill, select, focus, hover or scroll.' };
    }
    default:
      return { error: 'Unknown primitive: ' + op };
  }
}

// ===== WEBSOCKET TO BRIDGE =====

// Who is answering the bridge. Deliberately no `identity` permission: naming the Google
// account would re-prompt every install, and the question a human actually asks is not
// "which account" but "which of my open browsers", which the marked tabs answer better than
// an email would. The id survives an extension reload because it lives in storage.
async function describeThisBrowser() {
  let instanceId = null;
  try {
    const stored = await chrome.storage.local.get('instanceId');
    instanceId = stored.instanceId;
    if (!instanceId) {
      instanceId = Math.random().toString(36).slice(2, 10);
      await chrome.storage.local.set({ instanceId });
    }
  } catch (_) {}

  const ua = navigator.userAgent;
  const browser = /Edg\//.test(ua) ? 'Edge'
    : /OPR\//.test(ua) ? 'Opera'
    : /Brave/.test(ua) ? 'Brave'
    : 'Chrome';

  let windows = 0, tabs = 0;
  try {
    const all = await chrome.windows.getAll({ populate: true });
    windows = all.length;
    for (const w of all) tabs += (w.tabs || []).length;
  } catch (_) {}

  // The one field that answers "is this the browser I meant". People mark tabs in the browser
  // they are working in, so the instance holding them is almost always the one wanted.
  const managed = managedTabs ? managedTabs.size : 0;

  return { instanceId, browser, windows, tabs, managedTabs: managed };
}

function connect() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  if (ws) { try { ws.close(); } catch (_) {} ws = null; }

  const url = `${WS_SCHEME}://${WS_HOST}:${WS_PORT}${WS_PATH}` + (WS_TOKEN ? `?token=${encodeURIComponent(WS_TOKEN)}` : '');
  try { ws = new WebSocket(url); } catch (_) { scheduleReconnect(); return; }

  ws.onopen = () => {
    setBadge('ON', '#4CAF50');
    if (reconnectTimer) { clearInterval(reconnectTimer); reconnectTimer = null; }
    if (keepAliveTimer) clearInterval(keepAliveTimer);
    keepAliveTimer = setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send('{"type":"ping"}');
    }, 20000);
    // The hello has always been sent and always been thrown away. It now carries enough for
    // a human to recognise WHICH browser answered, because when two are running the bridge
    // serves whichever connected last and nothing says so. See ROADMAP-multi-browser.md.
    const sendHello = (extra) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'hello', client: 'operator-extension', version: VERSION, ...extra }));
      }
    };
    describeThisBrowser().then(sendHello).catch((e) => {
      // A hello with no fields used to be indistinguishable from an old extension. Say what
      // went wrong instead, so the next person is not left guessing at the silence.
      sendHello({ describeError: String((e && e.message) || e).slice(0, 200) });
    });
  };

  ws.onmessage = async (event) => {
    let msg;
    try { msg = JSON.parse(event.data); } catch (_) { return; }
    if (msg.type === 'pong') return;
    lastTarget = null;
    try {
      const result = await handleCommand(msg);
      // What the dialog guard answered rides alongside the result, not inside it: a result can
      // be an array, and the bridge collects these across every call an action makes.
      const dialogs = NO_DRAIN.has(msg.type) ? [] : await maybeDrain(msg.type, lastTarget);
      const modal = lastTarget != null ? lastModal.get(lastTarget) : undefined;
      sendReply({ type: 'response', id: msg.id, result, ...(dialogs.length ? { dialogs } : {}), ...(modal ? { modal } : {}) });
    } catch (err) {
      if (err && err.frozenTab != null && !managedTabs.has(err.frozenTab)) {
        sendReply({ type: 'error', id: msg.id, error: `Tab ${err.frozenTab} is not answering (a native dialog or a busy script). It is the person's own tab, so it was left as it is.` });
        return;
      }
      if (err && err.frozenTab != null) {
        // Not an error to the caller: the tab is dealt with and the reply says how.
        const frozen = await recoverFrozen(err.frozenTab);
        sendReply({ type: 'response', id: msg.id, result: { frozen: true }, frozen });
        return;
      }
      sendReply({ type: 'error', id: msg.id, error: String(err && err.message || err) });
    }
  };

  ws.onclose = () => {
    setBadge('OFF', '#F44336');
    if (keepAliveTimer) { clearInterval(keepAliveTimer); keepAliveTimer = null; }
    scheduleReconnect();
  };

  ws.onerror = () => {};
}

function sendReply(payload) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(payload));
}

function scheduleReconnect() {
  if (!reconnectTimer) reconnectTimer = setInterval(connect, 2000);
}

// A timer cannot outlive the service worker, and in MV3 the worker is unloaded once it goes
// quiet. So after the bridge restarted, the socket closed, the retry timer died with the
// worker, and nothing was left to reconnect: the agent spent a twenty-minute round being
// told "Chrome Extension not connected", and it took a person opening a tab to wake it.
// An alarm is delivered TO a sleeping worker, which is the whole point of using one here.
const RECONNECT_ALARM = 'operator-reconnect';
try {
  // Create it only if it is not already there. chrome.alarms.create with an existing name
  // RESTARTS the countdown, so a worker that wakes, recreates the alarm and goes back to
  // sleep pushes the next firing another half minute out - forever. The alarm that was meant
  // to revive the connection was the reason it never fired.
  chrome.alarms.get(RECONNECT_ALARM, (existing) => {
    if (!existing) chrome.alarms.create(RECONNECT_ALARM, { periodInMinutes: 0.5 });
  });
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name !== RECONNECT_ALARM) return;
    if (!ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) connect();
  });
} catch (_) { /* older browser without alarms: the interval above still covers a live worker */ }

function setBadge(text, color) {
  try {
    chrome.action.setBadgeText({ text });
    chrome.action.setBadgeBackgroundColor({ color });
  } catch (_) {}
}

// ===== MANAGED TABS PERSISTENCE =====
// chrome.storage.local survives both chrome.runtime.reload() AND browser restart.
// loadManagedTabs() validates each stored tabId via chrome.tabs.get() — tabs that
// don't exist anymore (e.g. after browser restart) are silently dropped.
// (chrome.storage.session was tried first but turns out to clear on extension reload.)

async function persistManagedTabs() {
  // Which tabs the agent opened itself is saved too. Without it, an extension reload turns
  // agent tabs into ordinary managed ones, they accumulate, and routing without an explicit
  // id has several to choose from again.
  try { await chrome.storage.local.set({ managedTabs: [...managedTabs], agentOpenedTabs: [...agentOpenedTabs] }); }
  catch (_) { /* storage unavailable, in-memory only */ }
  // With several browsers attached, the bridge chooses between them partly by how many tabs
  // a person has marked here. A count captured once at connect time goes stale the moment
  // they mark one, so re-introduce ourselves whenever it changes.
  announceSelf();
}

// Re-send `hello`. Cheap, and the bridge treats a repeat as an update rather than a new
// connection, because it keys clients by the id inside the message.
function announceSelf() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  describeThisBrowser().then((info) => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'hello', client: 'operator-extension', version: VERSION, ...info }));
    }
  }).catch(() => {});
}

async function loadManagedTabs() {
  try {
    const { managedTabs: stored, agentOpenedTabs: storedAgent } = await chrome.storage.local.get(['managedTabs', 'agentOpenedTabs']);
    if (Array.isArray(storedAgent)) {
      for (const id of storedAgent) {
        try { await chrome.tabs.get(id); agentOpenedTabs.add(id); } catch (_) { /* gone */ }
      }
    }
    if (!Array.isArray(stored)) return;
    for (const id of stored) {
      try {
        await chrome.tabs.get(id);  // verify tab still exists
        managedTabs.add(id);
        setManagedTitle(id, true);  // re-apply [A] prefix (page may have lost it)
        injectGuard(id);            // a reloaded extension left these pages unguarded
      } catch (_) { /* tab closed since last save */ }
    }
  } catch (_) { /* storage unavailable */ }
}

// ===== TAB TARGETING =====

// `read`: the caller only reads. A read may name any tab by id (a real-input tool
// reads the window the person picked, which is rarely marked). What changes a tab (navigate,
// reload, zoom, focus, close) still needs an agent tab, and nothing ever falls back to a tab
// that was not named.
async function getTargetTab(tabId, { read = false } = {}) {
  if (tabId) {
    if (read && !managedTabs.has(tabId)) {
      try { lastTarget = tabId; return await chrome.tabs.get(tabId); }
      catch (_) { throw new Error(`Tab ${tabId} no longer exists.`); }
    }
    // An explicit id is not a pass for changes. It used to be: any tab id reached any tab, so an
    // agent holding a stale or wrong number clicked and closed tabs in the person's own windows.
    if (!managedTabs.has(tabId)) {
      throw new Error(`Tab ${tabId} is not under agent control: it is the person's own tab. Open the same address with newTab (it opens in this same browser, with the same logins, and is yours at once), or ask the person to mark this tab in the Operator popup. Retrying this call fails the same way.`);
    }
    try { lastTarget = tabId; return await chrome.tabs.get(tabId); }
    catch (_) { managedTabs.delete(tabId); throw new Error(`Tab ${tabId} no longer exists.`); }
  }
  // Prefer the currently-active tab if it's managed — this is the predictable choice
  // when the user has multiple managed tabs and is working on one of them.
  const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (active && managedTabs.has(active.id)) { lastTarget = active.id; return active; }
  // Otherwise fall back to any managed tab (insertion order — last resort, may be wrong
  // if user has >1 managed tab and isn't focused on any of them; pass tabId explicitly to disambiguate).
  for (const id of managedTabs) {
    try { const t = await chrome.tabs.get(id); lastTarget = id; return t; }
    catch (_) { managedTabs.delete(id); }
  }
  // No fall back to "whatever the person is looking at". That fallback typed into unrelated
  // tabs and, when the focused tab happened to be a browser or extension page, produced
  // "Cannot access a chrome-extension:// URL of different extension" - which reads as a
  // broken tool and is really a command sent to the wrong window. Acting on a tab nobody
  // gave us is worse than doing nothing, so say plainly what is missing.
  throw new Error('No tab is under agent control. Open the page with newTab (it opens in this same browser, with the same logins, and is yours at once), or ask the person to mark their own tab in the Operator popup. Retrying this call fails the same way until one of those is done.');
}

// Pages no extension may touch. Targeting one is never useful and the raw Chrome refusal
// reads like our own failure.
const OFF_LIMITS = /^(chrome|edge|about|devtools|chrome-extension|moz-extension|view-source):/i;
function refuseOffLimits(tab) {
  if (tab && OFF_LIMITS.test(tab.url || '')) {
    throw new Error(`This tab is a browser or extension page (${(tab.url || '').slice(0, 40)}), which no extension may touch. Open the site itself with newTab.`);
  }
  return tab;
}

// `budget` is how long the page may take before the tab counts as frozen. Only calls that
// wait on purpose (waitFor, a slow extractor) get more than the default.
// `read`: true only for code that reads the page. Code that writes a field, scrolls, selects or
// fetches with the page's cookies needs an agent tab, like every command that changes a tab.
async function exec(func, args = [], tabId = null, budget = PAGE_BUDGET_MS, read = true) {
  const tab = refuseOffLimits(await getTargetTab(tabId, { read }));
  if (!tab) throw new Error('No target tab (no managed, no active)');
  const results = await runInPage({ target: { tabId: tab.id }, func, args }, budget);
  return results[0]?.result ?? { error: 'No result' };
}

async function execFiles(files, tabId = null) {
  const tab = refuseOffLimits(await getTargetTab(tabId, { read: true }));
  if (!tab) throw new Error('No target tab (no managed, no active)');
  const results = await runInPage({ target: { tabId: tab.id }, files });
  return results[0]?.result ?? { error: 'No result' };
}

// Extractors that legitimately take a while: they wait on rendering or the network.
const SLOW_EXTRACTORS = { captureRange: 60000, fetchAsBase64: 30000 };

// CSP-safe data extraction. Looks up a function by name in EXTRACTORS and runs it via
// executeScript({func, args}) — Chrome serializes the function via Function.prototype.toString,
// no eval involved, so this works on pages that block 'unsafe-eval'.
// Extractors that only read. Any other (setFieldValue and findInputByLabel fill a field; the
// scroll, select and capture ones move the page; fetchAsBase64 sends requests with the page's
// cookies) works only on an agent tab: a person's tab is read, never changed.
const READ_ONLY_EXTRACTORS = new Set(['pageSize', 'cookieButton', 'videoFrame', 'bodyInnerText',
  'pageFingerprint', 'pageText', 'findText', 'formValues', 'findPdfResources', 'canvasRenderMap',
  'dumpCanvasesByIndex', 'dumpCanvases', 'hasDataTable', 'findElementWithCloseByText', 'findVisiblePopups']);

async function extractData(name, args, tabId = null) {
  const fn = EXTRACTORS[name];
  if (!fn) return { error: 'Unknown extractor: ' + name + '. Available: ' + Object.keys(EXTRACTORS).join(', ') + '. Site-specific reading is done with extract and a recipe.' };
  const callArgs = args === undefined || args === null ? [] : [args];
  return exec(fn, callArgs, tabId, SLOW_EXTRACTORS[name] || PAGE_BUDGET_MS, READ_ONLY_EXTRACTORS.has(name))
    .then((r) => (r && r.error === 'No result' ? undefined : r));
}

// The recipe primitives. See fnPrimitive.
function primitive(op, payload, tabId) {
  // 'rect' scrolls the element into view and 'act' changes the page: agent tabs only.
  const read = op !== 'rect' && op !== 'act';
  return exec(fnPrimitive, [op, payload || {}], tabId, PAGE_BUDGET_MS, read);
}

// ===== COMMAND DISPATCH =====

// Commands after which there is no page of ours to ask about dialogs.
// Looking for answered dialogs costs a round trip into the page, and doing it after every
// command made each one a little slower (about 4% over a typical run, measured 2026-10-16).
// Only a command that can make a page raise a dialog is followed by a look. A read is followed
// by one only when a second has passed since the last, so a dialog the page raised by itself
// still surfaces on the next call, and a burst of reads (the fingerprint polling behind
// waitForStable and every verified click) pays for one look, not one each.
// v3.3: clicks and keys come from outside the browser, so a dialog they raise is reported by
// the next read (at most a second later), not by the command that caused it.
const MAY_RAISE_DIALOG = new Set(['navigate', 'newTab', 'reloadTab', 'waitFor']);
const DRAIN_EVERY_MS = 1000;
const lastDrain = new Map();     // tabId -> when we last looked

function maybeDrain(type, tabId) {
  if (tabId == null) return Promise.resolve([]);
  const due = MAY_RAISE_DIALOG.has(type) || Date.now() - (lastDrain.get(tabId) || 0) >= DRAIN_EVERY_MS;
  if (!due) return Promise.resolve([]);
  lastDrain.set(tabId, Date.now());
  return drainDialogs(tabId);
}

const NO_DRAIN = new Set(['ping', 'manageTab', 'unmanageTab', 'getManaged', 'reloadExtension',
                          'getTabs', 'closeTab', 'switchTab', 'focusWindow', 'agentTabs', 'closeAgentTabs']);

// v3.3: no CDP and no synthetic clicks or keys. These are refused before anything runs.
const OFF_COMMANDS = new Set(['click', 'type', 'press', 'scroll', 'scrollProgressive', 'select', 'execute', 'fillInput', 'act', 'actRef', 'clickPoint', 'uploadFile', 'uploadFileDialog', 'cdpClick', 'cdpDrag', 'cdpInsertText', 'cdpKey', 'cdpScrollWheel', 'typeText']);

async function handleCommand(msg) {
  if (OFF_COMMANDS.has(msg.type)) {
    throw new Error(`'${msg.type}' is turned off in v3.3: this extension only reads pages. `
      + 'Act with real input (an OS-level input tool, or xdotool on a desktop) at the rect that '
      + 'locate or getSemantics reports.');
  }
  switch (msg.type) {
    case 'ping':            return { pong: true };

    // Tab management (new in v3)
    // The owner marks agent tabs in the popup; over the bridge only giving a tab back works.
    case 'manageTab':       return { error: "manageTab is popup-only" };
    case 'unmanageTab':     return manageTab(msg.tabId, false);
    case 'getManaged':      return { managedTabs: [...managedTabs] };

    // Self-reload — picks up edits to extension code without manual chrome://extensions click.
    // managedTabs persist via chrome.storage.local, so user toggles survive the reload.
    case 'reloadExtension':
      // Schedule reload AFTER returning the response, so the caller sees success.
      setTimeout(() => chrome.runtime.reload(), 500);
      return { success: true, reloading: true, note: 'Extension will reload in 500ms; WS reconnects automatically.' };

    // Navigation + tabs
    case 'navigate':        return navigate(msg.url, msg.tabId);
    case 'getTabs':         return getTabs();
    case 'switchTab':       return switchTab(msg.tabId);
    case 'newTab':          return newTab(msg.url, msg.windowId);
    case 'closeTab':        return closeTab(msg.tabId);
    case 'agentTabs':       return agentTabs();
    case 'closeAgentTabs':  return closeAgentTabs(msg.keep || []);
    case 'reloadTab':       return reloadTab(msg.tabId, msg.bypassCache !== false);

    // Read
    case 'getPageInfo':     return getPageInfo(msg.tabId);
    case 'getSemantics':    return getSemantics(msg.compact !== false, msg.tabId, { all: !!msg.all });
    case 'getContent':      return exec(fnGetContent, [msg.selector], msg.tabId);
    case 'getContentAll':   return exec(fnGetContentAll, [msg.selector], msg.tabId);
    case 'screenshot':      return screenshot(msg.tabId, msg);
    case 'getUrl':          return getUrl(msg.tabId);
    case 'extractData':     return extractData(msg.extractor, msg.args, msg.tabId);

    // Generic primitives. Recipes from adapters and agents run through these.
    case 'extract':         return primitive('extract', msg.recipe, msg.tabId);
    case 'locate':          return primitive('locate', { by: msg.by, limit: msg.limit }, msg.tabId);
    case 'read':            return primitive('read', { ref: msg.ref, what: msg.what, name: msg.name, match: msg.match }, msg.tabId);
    case 'refRect':         return primitive('rect', { ref: msg.ref }, msg.tabId);
    case 'atPoint':         return primitive('atPoint', { x: msg.x, y: msg.y }, msg.tabId);
    case 'viewRead':        return primitive('viewRead', { limit: msg.limit }, msg.tabId);

    case 'readValue':       return exec(fnReadValue, [msg.selector], msg.tabId);
    case 'elementRect':     return exec(fnElementRect, [msg.selector], msg.tabId, PAGE_BUDGET_MS, false);  // scrolls: agent tab
    case 'fileInputs':      return exec(fnFileInputs, [], msg.tabId);
    case 'waitFor':         return exec(fnWaitFor, [msg.selector, msg.timeout || 10000], msg.tabId, (msg.timeout || 10000) + PAGE_BUDGET_MS);


    case 'setZoom':          return setZoom(msg.factor, msg.tabId);

    // Window
    case 'focusWindow': {
      const t = await getTargetTab(msg.tabId);
      if (t) await chrome.windows.update(t.windowId, { focused: true });
      return { success: true };
    }

    default:
      throw new Error('Unknown command: ' + msg.type);
  }
}

// ===== TAB MANAGEMENT =====

async function manageTab(tabId, enable) {
  if (!tabId) {
    const [t] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!t) return { error: 'No active tab to manage' };
    tabId = t.id;
  }
  try { await chrome.tabs.get(tabId); }
  catch (_) { return { error: 'Tab not found: ' + tabId }; }

  if (enable) {
    managedTabs.add(tabId);
    setManagedTitle(tabId, true);
    injectGuard(tabId);
  } else {
    managedTabs.delete(tabId);
    setManagedTitle(tabId, false);
  }

  persistManagedTabs();
  notifyPopup();
  return { success: true, tabId, managed: enable, allManaged: [...managedTabs] };
}

function setManagedTitle(tabId, on) {
  if (MODE === 'desktop') return;
  chrome.scripting.executeScript({
    target: { tabId },
    func: (mark) => {
      // Idempotent: strip ALL [A] occurrences first (handles prior doubling from races
      // with SPA frameworks like Polymer that rewrite title dynamically), then re-prefix once.
      const stripped = document.title.replace(/\[A\] /g, '');
      document.title = mark ? '[A] ' + stripped : stripped;
    },
    args: [on]
  }).catch(() => {});
}

function notifyPopup() {
  chrome.runtime.sendMessage({ type: 'managedUpdated', managedTabs: [...managedTabs] })
    .catch(() => {});
}

// ===== NAVIGATION + TABS + SCREENSHOT =====

async function navigate(url, tabId) {
  const tab = await getTargetTab(tabId);
  if (!tab) throw new Error('No target tab');
  await chrome.tabs.update(tab.id, { url });
  return { success: true, url, tabId: tab.id };
}

async function getTabs() {
  const tabs = await chrome.tabs.query({});
  return tabs.map(t => ({
    id: t.id,
    url: t.url,
    title: t.title,
    active: t.active,
    windowId: t.windowId,
    managed: managedTabs.has(t.id),
  }));
}

async function switchTab(id) {
  if (!managedTabs.has(id)) throw new Error(`Tab ${id} is not under agent control, so it is not the agent's to bring forward.`);
  const tab = await chrome.tabs.get(id);
  await chrome.tabs.update(id, { active: true });
  await chrome.windows.update(tab.windowId, { focused: true });
  return { success: true };
}

async function newTab(url, windowId) {
  let out;
  try {
    out = await openManagedTab(url, true, windowId ? { windowId } : {});
  } catch (e) {
    if (!e || e.frozenTab == null) throw e;
    // The page froze while loading: a dialog raised by its very first script, before the
    // guard could be put in. Hand back the replacement rather than the frozen tab.
    const frozen = await recoverFrozen(e.frozenTab);
    if (!frozen.newTabId) throw new Error(`The page froze while loading and could not be reopened: ${frozen.reason}`);
    out = { tabId: frozen.newTabId, url: frozen.url, managed: true, ready: true, replaced: frozen };
  }
  lastTarget = out.tabId;
  return out;
}

// Open a tab that is the agent's from its first document on.
//
// The tab is created blank and taken under control BEFORE it is sent to the site. Created
// straight on the URL, a fast page commits before the tab is in managedTabs, the dialog guard
// is not put in, and a page that raises an alert while loading stalls the very first command.
async function openManagedTab(url, agentOwned, opts = {}) {
  // opts.windowId: the window the caller wants the tab in (a real-input tool passes it so the tab does not
  // land in whichever window was last in front, which in the background is the person's own).
  const tab = await chrome.tabs.create(opts.windowId ? { url: 'about:blank', windowId: opts.windowId } : { url: 'about:blank' });
  // A tab the agent opened is the agent's. Leaving it unmanaged sent every later command
  // down the fallback path - "whatever is active in the current window" - which is any tab
  // the person happens to be looking at, an extension page included. That is where the
  // "Cannot access a chrome-extension:// URL of different extension" failures came from:
  // three sites in a row reported a broken fill tool while the calls were landing on the
  // wrong tab entirely.
  // A tab the agent opens is under its control straight away, without the person toggling it,
  // and it stays there alongside the others until the agent closes it. The earlier rule kept
  // only one agent tab at a time, so opening a second one silently took the first away; an
  // analysis across several sites could not be done that way. Routing without an explicit id
  // still picks among several managed tabs, so the agent passes tabId when it has more than one.
  if (agentOwned) agentOpenedTabs.add(tab.id);
  managedTabs.add(tab.id);
  persistManagedTabs();
  notifyPopup();
  const earlyGuard = url ? await guardUrlWhileOpening(url) : null;
  try {
  if (url) await chrome.tabs.update(tab.id, { url });
  // Wait for the tab to actually be on the site. chrome.tabs.create returns immediately,
  // while the tab is still the browser's own new-tab page - and a browser page is one no
  // extension may touch, so every command on the "opened" tab was refused. The tool promises
  // an open site; it should hand back one.
  //
  // A page still loading after a couple of seconds is asked whether it is alive. One that is
  // held by a dialog from its first script never finishes loading, and waiting out the full
  // ten seconds only to hand back a dead tab is what the first command then hung on.
  let settled = tab;
  let probed = false;
  if (url) {
    for (let i = 0; i < 100; i++) {
      await new Promise(r => setTimeout(r, 100));
      try { settled = await chrome.tabs.get(tab.id); } catch (_) { break; }
      if (/^https?:/i.test(settled.url || '') && settled.status === 'complete') break;
      if (!probed && i >= 10 && /^https?:/i.test(settled.url || '')) {
        probed = true;
        if (!(await probeAlive(tab.id))) throw frozenError(tab.id);
      }
    }
  }
  setManagedTitle(tab.id, true);
  return { tabId: tab.id, windowId: tab.windowId, url: settled.url || tab.url, managed: true, ready: /^https?:/i.test(settled.url || '') };
  } finally {
    unguardUrl(earlyGuard);
  }
}

async function reloadTab(tabId, bypassCache) {
  const tab = await getTargetTab(tabId);
  if (!tab) throw new Error('No target tab');
  await chrome.tabs.reload(tab.id, { bypassCache: !!bypassCache });
  return { success: true, tabId: tab.id, bypassCache: !!bypassCache };
}

// Only ever an agent's tab. With no id this used to close whatever was active, which on a
// shared browser is the person's own tab, and an explicit id closed any tab at all.
// The tabs the agent opened itself and still holds, with what is in them. Asked of Chrome, so a
// tab the person closed by hand drops out here rather than lingering as a stale id.
async function agentTabs() {
  const out = [];
  for (const id of [...agentOpenedTabs]) {
    try {
      const t = await chrome.tabs.get(id);
      out.push({ id, url: t.url, title: t.title, managed: managedTabs.has(id) });
    } catch (_) {
      agentOpenedTabs.delete(id);
      managedTabs.delete(id);
    }
  }
  return { tabs: out, count: out.length };
}

// Close every tab the agent opened, except the ids in `keep`. Only the agent's own tabs: a tab
// the person marked by hand is not one of these, and is never closed here.
async function closeAgentTabs(keep) {
  const kept = new Set((keep || []).map(Number));
  const closed = [], skipped = [];
  for (const id of [...agentOpenedTabs]) {
    if (kept.has(id)) { skipped.push(id); continue; }
    try { await chrome.tabs.remove(id); closed.push(id); } catch (_) { /* already gone */ }
    agentOpenedTabs.delete(id);
    managedTabs.delete(id);
  }
  persistManagedTabs();
  notifyPopup();
  return { success: true, closed, kept: skipped };
}

async function closeTab(id) {
  if (!id) {
    const [t] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!t || !managedTabs.has(t.id)) {
      throw new Error('The active tab is not under agent control, so it was not closed. Pass the tabId of the agent tab to close.');
    }
    id = t.id;
  } else if (!managedTabs.has(id)) {
    throw new Error(`Tab ${id} is not under agent control, so it was not closed.`);
  }
  await chrome.tabs.remove(id);
  return { success: true, tabId: id };
}

// What a screenshot is for. An agent reads words through getSemantics and readText; the picture
// is to see the layout and to check that an action did what it should. The browser's own
// capture is the window at full size, 2236 x 1198 and 230 to 330 KB on the owner's screen, and
// the image costs the model by the pixel. So by default it is cut to 1024 wide at quality 75:
// about a quarter of the bytes (57 to 96 KB measured on X and YouTube) with text, headings and
// buttons still legible. Pass maxWidth and quality when the detail matters.
const SHOT_DEFAULT_WIDTH = 1024;
const SHOT_DEFAULT_QUALITY = 75;

async function shrinkShot(dataUrl, maxWidth, quality) {
  const blob = await (await fetch(dataUrl)).blob();
  const bmp = await createImageBitmap(blob);
  // Read the size before the bitmap is closed: a closed bitmap reports 0 x 0.
  const srcW = bmp.width, srcH = bmp.height;
  const scale = Math.min(1, maxWidth / srcW);
  const w = Math.max(1, Math.round(srcW * scale));
  const h = Math.max(1, Math.round(srcH * scale));
  // Already small enough and no quality change wanted: hand the original back untouched.
  if (scale === 1 && quality >= 85) { bmp.close(); return { dataUrl, w: srcW, h: srcH }; }
  const canvas = new OffscreenCanvas(w, h);
  canvas.getContext('2d').drawImage(bmp, 0, 0, w, h);
  bmp.close();
  const out = await canvas.convertToBlob({ type: 'image/jpeg', quality: quality / 100 });
  const bytes = new Uint8Array(await out.arrayBuffer());
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return { dataUrl: 'data:image/jpeg;base64,' + btoa(bin), w, h };
}

async function screenshot(tabId, opts = {}) {
  const maxWidth = Math.min(Math.max(parseInt(opts.maxWidth, 10) || SHOT_DEFAULT_WIDTH, 200), 4000);
  const quality = Math.min(Math.max(parseInt(opts.quality, 10) || SHOT_DEFAULT_QUALITY, 10), 100);
  const raw = await captureTab(tabId);
  const small = await shrinkShot(raw.dataUrl, maxWidth, quality);
  return { screenshot: small.dataUrl, data: small.dataUrl, method: raw.method, width: small.w, height: small.h, quality };
}

async function captureTab(tabId) {
  const tab = await getTargetTab(tabId, { read: true });
  if (!tab) throw new Error('No target tab');
  // Path 1: captureVisibleTab — fast but only works for the ACTIVE tab in a VISIBLE window.
  // If our target tab isn't active in its window, or window is minimised/occluded, we'd
  // either get the wrong tab's image or "image readback failed". v3.3 has no fallback.
  if (tab.active) {
    try {
      const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: 'jpeg', quality: 85 });
      return { dataUrl, method: 'captureVisibleTab' };
    } catch (e) { /* reported below */ }
  }
  throw new Error('screenshot: the tab is not active in a visible window. v3.3 has no CDP '
    + 'fallback; bring the tab to front (switchTab) or take the picture from outside the browser.');
}

async function getUrl(tabId) {
  const tab = await getTargetTab(tabId, { read: true });
  return { url: tab?.url || null, title: tab?.title || null, tabId: tab?.id || null };
}

async function getPageInfo(tabId) {
  const tab = await getTargetTab(tabId, { read: true });
  if (!tab) throw new Error('No target tab');
  const result = await exec(fnPageInfo, [], tabId);
  return { url: tab.url, title: tab.title, tabId: tab.id, ...result };
}

// ===== SEMANTICS (rich, hierarchical) =====
// Lives in semantics.js as an IIFE that returns the compacted result.
// Loading the file every call adds ~1ms versus inlining; trades that for clarity.

async function getSemantics(compact, tabId, opts = {}) {
  // semantics.js ends with `return compactSemantics(parsePageSemantics());`
  // executeScript({files}) returns the value of the last statement.
  const data = await execFiles(['semantics.js'], tabId);
  if (compact === false && data && data._raw) return data._raw;
  return self.OperatorNarrow.shapeSemantics(data, opts);
}

async function setZoom(factor, tabId) {
  const tab = await getTargetTab(tabId);
  if (!tab) throw new Error('No target tab');
  const before = await chrome.tabs.getZoom(tab.id);
  if (typeof factor !== 'number') return { success: true, zoom: before, changed: false };
  await chrome.tabs.setZoom(tab.id, factor);
  const after = await chrome.tabs.getZoom(tab.id);
  // Chrome silently clamps, so report what it actually took rather than what was asked.
  return { success: true, asked: factor, zoom: after, before, changed: after !== before };
}

// ===== ON-DEMAND PAGE FUNCTIONS (read only) =====
// These run inside the page via chrome.scripting.executeScript.
// Self-contained: no closure access, all helpers nested.

function fnPageInfo() {
  const els = document.querySelectorAll('a,button,input,select,textarea,[role="button"],[onclick]');
  const elements = [];
  els.forEach((el, i) => {
    if (i >= 100) return;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) {
      elements.push({
        tag: el.tagName.toLowerCase(),
        id: el.id || null,
        text: (el.textContent || '').trim().substring(0, 50),
        type: el.type || null,
        href: el.href || null,
        rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }
      });
    }
  });
  const forms = [];
  document.querySelectorAll('form').forEach((f, i) => {
    forms.push({
      index: i,
      action: f.action || null,
      method: f.method || 'get',
      fields: f.querySelectorAll('input, textarea, select').length
    });
  });
  return {
    url: location.href,
    title: document.title,
    viewport: { width: innerWidth, height: innerHeight, scrollHeight: document.body.scrollHeight },
    elements,
    forms
  };
}

function fnGetContent(sel) {
  if (sel) {
    const el = document.querySelector(sel);
    if (!el) return { error: 'Not found: ' + sel };
    // A password's value never leaves the page (test S4), neither as the property nor as the
    // value attribute inside the html.
    const secret = el.tagName === 'INPUT' && String(el.type).toLowerCase() === 'password';
    let html = el.innerHTML;
    if (el.querySelector && el.querySelector('input[type=password]')) {
      const c = el.cloneNode(true);
      c.querySelectorAll('input[type=password]').forEach((p) => p.removeAttribute('value'));
      html = c.innerHTML;
    }
    return { text: el.innerText, html, value: secret ? null : (el.value || null) };
  }
  return { text: document.body.innerText.substring(0, 10000), title: document.title, url: location.href };
}

function fnGetContentAll(sel) {
  if (!sel) return { elements: [{ index: 0, text: document.body.innerText.substring(0, 50000), tag: 'body' }], count: 1 };
  const els = document.querySelectorAll(sel);
  const r = [];
  els.forEach((el, i) => {
    const t = el.innerText || '';
    if (t.trim()) r.push({ index: i, text: t.substring(0, 10000), tag: el.tagName.toLowerCase(), id: el.id || null });
  });
  return { elements: r, count: r.length, selector: sel };
}

function fnFileInputs() {
  // Same walk and same order as uploadFile: each element, then its shadow root, then its
  // children. A querySelectorAll here would not see an input uploadFile had just set.
  const found = [];
  const walk = (node) => {
    for (const el of node.children || []) {
      if (el.tagName === 'INPUT' && String(el.type).toLowerCase() === 'file') found.push(el);
      if (el.shadowRoot) walk(el.shadowRoot);
      walk(el);
    }
  };
  walk(document);
  return found.map((el, i) => ({
    index: i,
    count: el.files ? el.files.length : 0,
    names: el.files ? Array.from(el.files).map((f) => f.name) : [],
    accept: el.accept || null,
  }));
}

// Read back what a field actually holds (RFC-002). Typing used to report the length of
// the string it was asked to type, which is a description of the request, not of the
// result. `auto` mode needs the difference to decide whether to escalate.
function fnReadValue(sel) {
  const el = document.querySelector(sel);
  if (!el) return { error: 'Not found: ' + sel };
  const value = 'value' in el && el.tagName !== 'DIV'
    ? String(el.value || '')
    : (el.isContentEditable ? String(el.innerText || el.textContent || '') : String(el.textContent || ''));
  return { value, length: value.length, editable: el.isContentEditable === true };
}

// Where a selector actually is on screen, after scrolling it into view (RFC-002). Needed
// to escalate a swallowed click to a trusted one at real coordinates: the rect has to be
// read AFTER the scroll, or the click lands where the element used to be.
function fnElementRect(sel) {
  const el = document.querySelector(sel);
  if (!el) return { error: 'Not found: ' + sel };
  el.scrollIntoView({ behavior: 'instant', block: 'center' });
  const r = el.getBoundingClientRect();
  return {
    x: Math.round(r.left), y: Math.round(r.top),
    w: Math.round(r.width), h: Math.round(r.height),
    cx: Math.round(r.left + r.width / 2), cy: Math.round(r.top + r.height / 2),
    disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
  };
}

// mode: 'keys' | 'insert'. The bridge drives the 'auto' ladder; this function does one
// honest attempt of whichever kind it was asked for (RFC-002).
//
// Everything it needs is inline on purpose: this runs through chrome.scripting in page
// context, where a call to any other function defined in this file is a ReferenceError
// that surfaces only as a useless "No result".
function fnWaitFor(sel, timeout) {
  return new Promise(resolve => {
    const start = Date.now();
    const check = () => {
      if (document.querySelector(sel)) {
        resolve({ success: true, found: true, selector: sel, took: Date.now() - start });
      } else if (Date.now() - start > timeout) {
        resolve({ success: false, found: false, error: 'Timeout', selector: sel, took: Date.now() - start });
      } else {
        setTimeout(check, 100);
      }
    };
    check();
  });
}

// ===== EVENT LISTENERS =====

// Re-apply [A] title once after page load completes. NOT on changeInfo.title — that fires
// recursively when we set the title ourselves AND when the SPA rewrites it, causing [A] doubling.
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (managedTabs.has(tabId) && changeInfo.status === 'complete') {
    setTimeout(() => setManagedTitle(tabId, true), 300);
  }
});

// The dialog guard goes into every document a managed tab commits, top frame and subframes,
// at commit, which is before the page's own scripts in practice. Unmanaged tabs are never
// touched.
chrome.webNavigation.onCommitted.addListener((details) => {
  if (managedTabs.has(details.tabId)) injectGuard(details.tabId, details.frameId);
});

// A tab opened from one of the agent's tabs (a window.open, or a link followed into a new tab)
// is the agent's from the start, the same as a tab it opens with newTab.
// Only tabs opened by a tab already under control qualify: a tab the person opens
// on their own, in any other window, is never touched.
chrome.tabs.onCreated.addListener((tab) => {
  if (MODE === 'desktop') { managedTabs.add(tab.id); agentOpenedTabs.add(tab.id); persistManagedTabs(); return; }
  if (tab.openerTabId == null || !managedTabs.has(tab.openerTabId)) return;
  managedTabs.add(tab.id);
  agentOpenedTabs.add(tab.id);
  persistManagedTabs();
  notifyPopup();
});

// Cleanup on tab close.
chrome.tabs.onRemoved.addListener((tabId) => {
  managedTabs.delete(tabId);
  // A closed tab is no longer the agent's either. It stayed in this set, was saved, and only
  // a later reload filtered it out.
  agentOpenedTabs.delete(tabId);
  lastDrain.delete(tabId);
  lastModal.delete(tabId);
  persistManagedTabs();
  notifyPopup();
});

// ===== POPUP MESSAGING =====

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === 'getState') {
    // This window's tabs to choose from, plus managed tabs wherever they are. The popup used
    // to count managed tabs across every window and list only this one, so "3 managed" sat
    // over a list showing one, with no way to release the other two.
    chrome.tabs.query({}).then(all => {
      return chrome.windows.getLastFocused().then((w) => {
        const tabs = all.filter((t) => t.windowId === w.id || managedTabs.has(t.id));
        sendResponse({
          managedTabs: [...managedTabs],
          agentOpened: [...agentOpenedTabs],
          connected: !!(ws && ws.readyState === WebSocket.OPEN),
          tabs: tabs.map(t => ({ id: t.id, title: t.title, url: t.url, active: t.active && t.windowId === w.id,
                                 otherWindow: t.windowId !== w.id })),
        });
      });
    }).catch(() => sendResponse({ managedTabs: [...managedTabs], connected: false, tabs: [] }));
    return true;
  }
  if (msg.type === 'toggleTab') {
    manageTab(msg.tabId, msg.enable).then(r => sendResponse(r));
    return true;
  }
  if (msg.type === 'reconnect') {
    if (ws) { try { ws.close(); } catch (_) {} }
    loadConfig().then(() => connect());
    sendResponse({ ok: true });
    return true;
  }
});

// ===== INIT =====

async function init() {
  await loadConfig();
  await loadManagedTabs();
  if (MODE === 'desktop') await adoptAllTabs();
  connect();
}

// Desktop mode: every tab there is, and every tab that appears, is under agent control.
async function adoptAllTabs() {
  for (const t of await chrome.tabs.query({})) {
    if (managedTabs.has(t.id)) continue;
    managedTabs.add(t.id);
    if (/^https?:/i.test(t.url || '')) injectGuard(t.id);
  }
  persistManagedTabs();
}

chrome.runtime.onInstalled.addListener(init);
chrome.runtime.onStartup.addListener(init);
init();
