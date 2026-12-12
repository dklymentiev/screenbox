// semantics.js — page-side semantic parser. Run via chrome.scripting.executeScript({files:["semantics.js"]}).
// IIFE returns the compacted result so the extension gets it back as result[0].result.
//
// Ported verbatim from Operator v2's chrome-extension/background.js (parsePageSemantics +
// compactSemantics) so the wire-format consumed by adapters does not change.

(function () {
  function parsePageSemantics() {
    const SEMANTIC_TAGS = ['header', 'nav', 'main', 'aside', 'footer', 'article', 'section', 'form'];

    const ROLE_MAP = {
      'banner': 'header', 'navigation': 'navigation', 'main': 'main',
      'complementary': 'aside', 'contentinfo': 'footer', 'search': 'search',
      'form': 'form', 'dialog': 'modal', 'menu': 'menu', 'menubar': 'menu',
      'tablist': 'tabs', 'toolbar': 'toolbar'
    };

    const CLASS_PATTERNS = [
      { pattern: /sidebar|side-bar|sidenav/i, semantic: 'sidebar' },
      { pattern: /navbar|nav-bar|navigation|main-nav/i, semantic: 'navigation' },
      { pattern: /header|masthead|top-bar/i, semantic: 'header' },
      { pattern: /footer|bottom-bar/i, semantic: 'footer' },
      { pattern: /modal|dialog|popup|overlay/i, semantic: 'modal' },
      { pattern: /dropdown|drop-down|popover/i, semantic: 'dropdown' },
      { pattern: /menu|menulist/i, semantic: 'menu' },
      { pattern: /search|searchbar|search-form/i, semantic: 'search' },
      { pattern: /login|signin|sign-in|auth/i, semantic: 'login-form' },
      { pattern: /register|signup|sign-up/i, semantic: 'registration-form' },
      { pattern: /comment|comments/i, semantic: 'comments' },
      { pattern: /card|tile/i, semantic: 'card' },
      { pattern: /tabs|tab-/i, semantic: 'tabs' },
      { pattern: /toolbar/i, semantic: 'toolbar' },
      { pattern: /breadcrumb/i, semantic: 'breadcrumbs' }
    ];

    const INTERACTIVE_SELECTORS = [
      'input:not([type="hidden"])', 'button', 'a[href]', 'a[onclick]', 'select', 'textarea',
      'summary', 'details', '[contenteditable="true"]', 'label[for]',
      '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]',
      '[role="textbox"]', '[role="option"]', '[role="menuitem"]', '[role="tab"]',
      '[role="switch"]', '[role="slider"]', '[role="spinbutton"]', '[role="searchbox"]',
      '[role="combobox"]', '[role="listbox"]', '[role="treeitem"]', '[role="gridcell"]',
      '[role="menuitemcheckbox"]', '[role="menuitemradio"]',
      '[onclick]', '[tabindex]:not([tabindex="-1"])', '[draggable="true"]'
    ].join(', ');

    function deepQuerySelectorAll(root, selector) {
      const results = [];
      try { root.querySelectorAll(selector).forEach(el => results.push(el)); } catch (e) {}
      const allElements = root.querySelectorAll('*');
      allElements.forEach(el => {
        if (el.shadowRoot) results.push(...deepQuerySelectorAll(el.shadowRoot, selector));
      });
      return results;
    }

    function getAllElementsDeep(root) {
      const results = [];
      const allElements = root.querySelectorAll('*');
      allElements.forEach(el => {
        results.push(el);
        if (el.shadowRoot) results.push(...getAllElementsDeep(el.shadowRoot));
      });
      return results;
    }

    function isVisible(el) {
      if (!el) return false;
      const style = window.getComputedStyle(el);
      return style.display !== 'none' && style.visibility !== 'hidden' && parseFloat(style.opacity) !== 0;
    }

    function getScrollInfo(el) {
      if (!el) return null;
      const style = window.getComputedStyle(el);
      const overflowY = style.overflowY;
      const isScrollable = el.scrollHeight > el.clientHeight + 10 &&
        (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay' || overflowY === 'hidden');
      if (!isScrollable) return null;
      return { top: Math.round(el.scrollTop), height: Math.round(el.scrollHeight), visible: Math.round(el.clientHeight) };
    }

    function getDepth(el) {
      let depth = 0;
      while (el.parentElement) { depth++; el = el.parentElement; }
      return depth;
    }

    function extractBlockText(root, limit = 500) {
      let text = '';
      function walk(node) {
        if (text.length >= limit) return;
        if (node.nodeType === Node.TEXT_NODE) {
          const t = node.textContent.trim();
          if (t && t.length > 1) text += t + ' ';
        } else if (node.nodeType === Node.ELEMENT_NODE) {
          const style = window.getComputedStyle(node);
          if (style.display === 'none' || style.visibility === 'hidden') return;
          const tag = node.tagName.toLowerCase();
          if (['nav', 'button', 'time', 'script', 'style', 'svg'].includes(tag)) return;
          if (node.shadowRoot) for (const child of node.shadowRoot.childNodes) { if (text.length >= limit) break; walk(child); }
          for (const child of node.childNodes) { if (text.length >= limit) break; walk(child); }
        }
      }
      walk(root);
      return text.trim().substring(0, limit);
    }

    const CONTENT_SEMANTICS = ['article', 'section', 'comments', 'card'];

    function findSemanticContainers() {
      const containers = [];
      const seen = new Set();
      SEMANTIC_TAGS.forEach(tag => {
        document.querySelectorAll(tag).forEach(el => {
          if (!seen.has(el) && isVisible(el)) {
            seen.add(el);
            containers.push({ element: el, semantic: tag === 'nav' ? 'navigation' : tag, source: 'tag' });
          }
        });
      });
      Object.keys(ROLE_MAP).forEach(role => {
        document.querySelectorAll(`[role="${role}"]`).forEach(el => {
          if (!seen.has(el) && isVisible(el)) {
            seen.add(el);
            containers.push({ element: el, semantic: ROLE_MAP[role], source: 'role' });
          }
        });
      });
      document.querySelectorAll('div, section, aside, ul').forEach(el => {
        if (seen.has(el) || !isVisible(el)) return;
        const combined = `${el.className || ''} ${el.id || ''}`;
        for (const { pattern, semantic } of CLASS_PATTERNS) {
          if (pattern.test(combined)) {
            seen.add(el);
            containers.push({ element: el, semantic, source: 'class' });
            break;
          }
        }
      });
      containers.sort((a, b) => getDepth(b.element) - getDepth(a.element));
      return containers;
    }

    function extractLabel(el, targetEl) {
      if (el.placeholder) return el.placeholder;
      if (el.ariaLabel) return el.ariaLabel;
      const text = (targetEl.innerText || '').trim();
      if (text && text.length < 100) return text.substring(0, 50);

      // An icon-only control carries its name on the icon, not on itself. Instagram's entire
      // left navigation is <a href="#"><svg aria-label="New post"><title>New post</title>
      // </svg></a>: the anchor has no text and no aria-label of its own, and three of those
      // hrefs are the same "#", so seven distinct destinations came back as seven identical
      // anonymous links. Nothing on that page could be addressed by label, which is the only
      // way anything is meant to be addressed. The names were in the DOM the whole time, one
      // level down.
      const labelled = el.querySelector('[aria-label]');
      if (labelled) {
        const al = (labelled.getAttribute('aria-label') || '').trim();
        if (al) return al.substring(0, 50);
      }
      const svgTitle = el.querySelector('svg title');
      if (svgTitle) {
        const t = (svgTitle.textContent || '').trim();
        if (t) return t.substring(0, 50);
      }
      // aria-labelledby points at the text rather than carrying it, and a control named that
      // way is just as anonymous to a reader that does not follow the pointer.
      const by = el.getAttribute && el.getAttribute('aria-labelledby');
      if (by) {
        const src = document.getElementById(by.split(/\s+/)[0]);
        const t = src && (src.innerText || src.textContent || '').trim();
        if (t) return t.substring(0, 50);
      }

      if (el.value && el.type !== 'password') return el.value.substring(0, 50);
      if (el.title) return el.title;
      if (el.name) return el.name;
      if (el.tagName === 'INPUT' && el.id) {
        const label = document.querySelector(`label[for="${el.id}"]`);
        if (label) return label.innerText?.trim().substring(0, 50);
      }
      const parent = el.parentElement;
      if (parent) {
        const siblingLabel = parent.querySelector('label');
        if (siblingLabel && siblingLabel !== el) {
          const labelText = siblingLabel.innerText?.trim();
          if (labelText && labelText.length < 100) return labelText.substring(0, 50);
        }
        const prev = el.previousElementSibling;
        if (prev && prev.tagName !== 'INPUT' && prev.tagName !== 'BUTTON') {
          const prevText = prev.innerText?.trim();
          if (prevText && prevText.length > 0 && prevText.length < 50) return prevText;
        }
      }
      const grandparent = parent?.parentElement;
      if (grandparent) {
        const gpLabel = grandparent.querySelector('label');
        if (gpLabel) {
          const labelText = gpLabel.innerText?.trim();
          if (labelText && labelText.length < 100) return labelText.substring(0, 50);
        }
      }
      return '';
    }

    function extractContext(el, maxLen = 100) {
      const ownText = (el.innerText || '').trim();
      if (ownText.length > 30) return null;
      let dtParent = el.parentElement;
      for (let i = 0; i < 3 && dtParent; i++) {
        if (dtParent.tagName.toLowerCase() === 'dt') {
          const nextDd = dtParent.nextElementSibling;
          if (nextDd && nextDd.tagName.toLowerCase() === 'dd') {
            const titleEl = nextDd.querySelector('.list-title, .title, [class*="title"]');
            if (titleEl) {
              const titleText = titleEl.innerText?.trim().replace(/^Title:\s*/i, '');
              if (titleText && titleText.length > 5) return titleText.substring(0, maxLen);
            }
            const firstDiv = nextDd.querySelector('div');
            if (firstDiv) {
              const text = firstDiv.innerText?.trim();
              if (text && text.length > 10) return text.substring(0, maxLen);
            }
          }
          break;
        }
        dtParent = dtParent.parentElement;
      }
      let container = el.parentElement;
      for (let i = 0; i < 5 && container; i++) {
        const tag = container.tagName.toLowerCase();
        const hasClass = container.className && container.className.length > 0;
        if (tag === 'dd' || tag === 'li' || tag === 'article' || (tag === 'div' && hasClass)) {
          const titleSelectors = '.list-title, .title, h1, h2, h3, h4, [class*="title"], [class*="name"], p:first-of-type';
          const titleEl = container.querySelector(titleSelectors);
          if (titleEl && titleEl !== el) {
            const titleText = titleEl.innerText?.trim();
            if (titleText && titleText.length > 5 && titleText.length < 200) return titleText.substring(0, maxLen);
          }
          let bestText = '';
          for (const child of container.children) {
            if (child === el || child.contains(el)) continue;
            const childTag = child.tagName.toLowerCase();
            if (['a', 'button', 'input', 'select', 'span'].includes(childTag)) continue;
            const text = child.innerText?.trim();
            if (text && text.length > bestText.length && text.length < 200) bestText = text;
          }
          if (bestText.length > 10) return bestText.substring(0, maxLen);
          break;
        }
        container = container.parentElement;
      }
      let prev = el.previousElementSibling;
      while (prev) {
        const prevTag = prev.tagName.toLowerCase();
        if (prevTag === 'span' && (prev.innerText?.length || 0) < 5) { prev = prev.previousElementSibling; continue; }
        if (['div', 'p', 'h1', 'h2', 'h3', 'h4', 'dt', 'strong', 'span'].includes(prevTag)) {
          const prevText = prev.innerText?.trim();
          if (prevText && prevText.length > 5 && prevText.length < 200) return prevText.substring(0, maxLen);
        }
        break;
      }
      let next = el.nextElementSibling;
      while (next) {
        const nextTag = next.tagName.toLowerCase();
        if (nextTag === 'span' && (next.innerText?.length || 0) < 5) { next = next.nextElementSibling; continue; }
        if (['div', 'p', 'dd', 'small', 'span'].includes(nextTag)) {
          const nextText = next.innerText?.trim();
          if (nextText && nextText.length > 10 && nextText.length < 200) return nextText.substring(0, maxLen);
        }
        break;
      }
      return null;
    }

    function extractElementData(el, index, processedElements) {
      if (processedElements.has(el)) return null;
      let targetEl = el;
      let rect = el.getBoundingClientRect();

      // A file input is exempt from every visibility rule below (RFC-002). Upload pages
      // hide the real <input type=file> behind a styled div on essentially every site, so
      // the 5x5 gate and the isVisible check drop the one element an upload depends on,
      // and the tree says the page has no way to take a file. It is reported with its
      // degenerate rect and `hidden`, because it must never be clicked at those
      // coordinates — uploadFile addresses it by index and never needs a point.
      const isFileInput = el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'file';

      if (!isFileInput) {
        if (rect.width < 5 || rect.height < 5) {
          if (el.tagName === 'INPUT' && el.id) {
            const label = document.querySelector(`label[for="${el.id}"]`);
            if (label) { targetEl = label; rect = label.getBoundingClientRect(); }
          }
          if (rect.width < 5 || rect.height < 5) return null;
        }
        if (!isVisible(targetEl)) return null;
        if (rect.bottom < 0 || rect.right < 0) return null;
      }
      let type = el.tagName.toLowerCase();
      if (type === 'input') {
        const inputType = (el.type || 'text').toLowerCase();
        if (['checkbox', 'radio', 'submit', 'button', 'search', 'email', 'password', 'tel', 'number', 'file'].includes(inputType)) type = inputType;
      }
      if (el.getAttribute('role') === 'button') type = 'button';
      const ariaRole = el.getAttribute('role');
      if (['combobox', 'listbox', 'option', 'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'slider', 'textbox'].includes(ariaRole)) type = ariaRole;
      if (el.getAttribute('role') === 'link') type = 'a';
      processedElements.add(el);
      const result = {
        id: index,
        type,
        label: extractLabel(el, targetEl),
        name: el.name || null,
        href: el.href || null,
        rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) }
      };

      // A greyed-out button and a missing button used to read identically (RFC-002). For a
      // flow that fills a form and stops before the final button, "present but not enabled
      // yet" is the whole signal: it means the upload is still processing, not that the
      // page is wrong. aria-disabled is included because custom widgets rarely use the
      // real attribute.
      if (el.disabled === true || el.getAttribute('aria-disabled') === 'true') result.disabled = true;

      if (isFileInput) {
        result.accept = el.accept || null;
        result.multiple = el.multiple === true;
        // Says plainly why the rect must not be clicked, rather than leaving a 0x0 box
        // that looks like an ordinary element with an unlucky layout.
        if (rect.width < 5 || rect.height < 5) {
          result.hidden = true;
          result.note = 'Hidden file input. Use uploadFile with its index, do not click the rect.';
        }
      }

      // A contenteditable is the caption box on every social composer, and it used to be
      // reported as a plain `div` (RFC-002). That is not just vague: `isControl` in the
      // bridge's trimmer keeps fields and buttons but drops divs, so on a busy page the one
      // element the run needs to fill was the one thrown away first.
      if (el.isContentEditable && type !== 'textarea' && type !== 'input') result.type = 'editor';
      if (el.tagName === 'SELECT' && el.options && el.options.length > 0) {
        result.options = Array.from(el.options).map(opt => opt.text).slice(0, 50);
      }
      // Checkbox/radio state. Without it an agent filling a form is blind to
      // whether the consent box or plan radio actually got ticked: it either skips the
      // step or clicks a second time and quietly toggles it back off.
      if (type === 'checkbox' || type === 'radio') result.checked = el.checked === true;
      if (type === 'a' && el.href) {
        const ctx = extractContext(el);
        if (ctx) result.ctx = ctx;
      }
      return result;
    }

    function guessRole(element, semantic, elements) {
      if (semantic === 'form' || element.tagName === 'FORM') {
        const types = elements.map(e => e.type);
        const labels = elements.map(e => e.label?.toLowerCase() || '');
        const combined = labels.join(' ');
        if (types.includes('password') || combined.includes('password')) {
          if (combined.includes('confirm') || combined.includes('repeat') || combined.includes('register') || combined.includes('sign up')) return 'registration-form';
          return 'login-form';
        }
        if (types.includes('search') || combined.includes('search')) return 'search-form';
        if (combined.includes('email') && combined.includes('message')) return 'contact-form';
        if (combined.includes('subscribe') || combined.includes('newsletter')) return 'subscribe-form';
      }
      if (semantic === 'navigation' || semantic === 'sidebar') {
        const linkCount = elements.filter(e => e.type === 'a').length;
        if (linkCount > 3) return 'navigation-menu';
      }
      return null;
    }

    function collectOverlays() {
      function getOverlayText(root, limit = 200) {
        let text = '';
        function walk(node) {
          if (text.length >= limit) return;
          if (node.nodeType === Node.TEXT_NODE) { const t = node.textContent.trim(); if (t) text += t + ' '; }
          else if (node.nodeType === Node.ELEMENT_NODE) {
            const style = window.getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden') return;
            if (node.shadowRoot) for (const child of node.shadowRoot.childNodes) { if (text.length >= limit) break; walk(child); }
            for (const child of node.childNodes) { if (text.length >= limit) break; walk(child); }
          }
        }
        walk(root);
        return text.trim().substring(0, limit);
      }
      const overlays = [];
      document.querySelectorAll('*').forEach(el => {
        const style = window.getComputedStyle(el);
        const position = style.position;
        if (position !== 'fixed' && position !== 'sticky') return;
        const rect = el.getBoundingClientRect();
        if (rect.width < 10 || rect.height < 10) return;
        if (style.display === 'none' || style.visibility === 'hidden') return;
        if (parseFloat(style.opacity) === 0) return;
        let zIndex = parseInt(style.zIndex) || 0;
        if (style.zIndex === 'auto') zIndex = 0;
        let text = null;
        if (el.shadowRoot) text = getOverlayText(el);
        overlays.push({
          rect: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)],
          z: zIndex, tag: el.tagName.toLowerCase(), position, text
        });
      });
      overlays.sort((a, b) => b.z - a.z);
      return overlays;
    }

    function isCoveredByOverlay(elRect, overlays) {
      const clickX = elRect.x;
      const clickY = elRect.y;
      for (const overlay of overlays) {
        const [ox, oy, ow, oh] = overlay.rect;
        if (clickX >= ox && clickX < ox + ow && clickY >= oy && clickY < oy + oh) return overlay;
      }
      return null;
    }

    const blocks = [];
    const processedElements = new Set();
    let globalIndex = 1;

    const overlays = collectOverlays();
    const containers = findSemanticContainers();

    containers.forEach(container => {
      const { element, semantic } = container;
      const rect = element.getBoundingClientRect();
      const elements = [];
      deepQuerySelectorAll(element, INTERACTIVE_SELECTORS).forEach(el => {
        const elData = extractElementData(el, globalIndex, processedElements);
        if (elData) { elements.push(elData); globalIndex++; }
      });
      if (elements.length > 0) {
        const role = guessRole(element, semantic, elements);
        const scroll = getScrollInfo(element);
        const block = {
          semantic: role || semantic, role,
          rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) },
          elements
        };
        if (scroll) block.scroll = scroll;
        const effectiveSemantic = role || semantic;
        if (CONTENT_SEMANTICS.includes(effectiveSemantic)) {
          const content = extractBlockText(element, 500);
          if (content && content.length > 10) block.content = content;
        }
        blocks.push(block);
      }
    });

    const orphans = [];
    deepQuerySelectorAll(document, INTERACTIVE_SELECTORS).forEach(el => {
      const elData = extractElementData(el, globalIndex, processedElements);
      if (elData) { orphans.push(elData); globalIndex++; }
    });
    if (orphans.length > 0) blocks.push({ semantic: 'other', role: null, rect: null, elements: orphans });

    // Experimental: cursor:pointer detection
    const experimentalElements = [];
    const allDeepElements = getAllElementsDeep(document.body);
    for (const el of allDeepElements) {
      if (processedElements.has(el)) continue;
      if (el.matches && el.matches(INTERACTIVE_SELECTORS)) continue;
      const style = window.getComputedStyle(el);
      if (style.cursor !== 'pointer') continue;
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      if (parseFloat(style.opacity) === 0) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      if (rect.right < 0 || rect.bottom < 0) continue;
      let label = '';
      for (const child of el.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) label += child.textContent;
        else if (child.nodeType === Node.ELEMENT_NODE && child.tagName === 'SPAN') label += child.textContent;
      }
      label = label.trim();
      if (label.length > 50) label = label.substring(0, 47) + '...';
      const textLen = label.length;
      const isSmall = rect.width <= 300 && rect.height <= 100;
      const hasShortText = textLen > 0 && textLen <= 30;
      if (!isSmall && !hasShortText) continue;
      if (rect.width > 600 || rect.height > 300) continue;
      const tag = el.tagName.toLowerCase();
      experimentalElements.push({
        id: globalIndex++, type: tag,
        rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) },
        label: label || null, exp: 1
      });
      processedElements.add(el);
    }
    if (experimentalElements.length > 0) {
      blocks.push({ semantic: 'experimental', role: 'cursor-pointer', rect: null, elements: experimentalElements });
    }

    // Mark covered elements
    if (overlays.length > 0) {
      blocks.forEach(block => {
        if (!block.elements) return;
        block.elements.forEach(el => {
          const coveringOverlay = isCoveredByOverlay(el.rect, overlays);
          if (coveringOverlay) el.covered = coveringOverlay.tag;
        });
      });
    }

    // Scrollable areas
    const scrollables = [];
    let scrollId = 1;
    const docScrollHeight = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
    const docClientHeight = window.innerHeight;
    if (docScrollHeight > docClientHeight + 10) {
      scrollables.push({
        id: scrollId++,
        rect: { x: 0, y: 0, w: window.innerWidth, h: docClientHeight },
        scroll: { top: Math.round(window.scrollY), height: Math.round(docScrollHeight), visible: Math.round(docClientHeight) }
      });
    }
    document.querySelectorAll('*').forEach(el => {
      const style = window.getComputedStyle(el);
      const overflowY = style.overflowY;
      if (overflowY !== 'auto' && overflowY !== 'scroll' && overflowY !== 'overlay') return;
      if (el.scrollHeight <= el.clientHeight + 10) return;
      const rect = el.getBoundingClientRect();
      if (rect.width < 50 || rect.height < 50) return;
      scrollables.push({
        id: scrollId++,
        rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) },
        scroll: { top: Math.round(el.scrollTop), height: Math.round(el.scrollHeight), visible: Math.round(el.clientHeight) }
      });
    });

    // Iframes
    const iframes = [];
    document.querySelectorAll('iframe').forEach((iframe, idx) => {
      const rect = iframe.getBoundingClientRect();
      if (rect.width < 10 || rect.height < 10) return;
      // Keep enough of a data: url to be navigable. Collapsing every one of them to
      // "data:..." threw away the only thing the entry is good for (RFC-002): the whole
      // point of listing a wall is being able to go around it by opening its src directly.
      let src = iframe.src || '';
      if (src.length > 300) src = src.slice(0, 300) + '...';
      iframes.push({
        id: idx + 1, src,
        rect: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)],
        name: iframe.name || null,
        crossOrigin: iframe.src && !iframe.src.startsWith(window.location.origin)
      });
    });

    return {
      url: window.location.href,
      title: document.title,
      viewport: { width: window.innerWidth, height: window.innerHeight, scrollHeight: document.body.scrollHeight },
      blocks, scrollables, overlays, iframes,
      totalElements: globalIndex - 1
    };
  }

  function compactSemantics(data) {
    const compact = { u: data.url, t: data.title, v: [data.viewport.width, data.viewport.height], n: data.totalElements, b: [] };
    const vw = data.viewport.width;
    const vh = data.viewport.height;
    data.blocks.forEach(block => {
      if (block.elements.length === 0) return;
      const compactBlock = {
        s: block.semantic,
        e: block.elements.map(el => {
          const [x, y, w, h] = [el.rect.x, el.rect.y, el.rect.w, el.rect.h];
          const inView = (y + h > 0 && y < vh && x + w > 0 && x < vw) ? 1 : 0;
          const ce = { i: el.id, t: el.type, r: [x, y, w, h] };
          if (!inView) ce.v = 0;
          if (el.label) ce.l = el.label;
          if (el.href) ce.h = el.href;
          if (el.name) ce.n = el.name;
          if (el.exp) ce.exp = el.exp;
          if (el.covered) ce.cov = el.covered;
          if (el.frameId) ce.f = el.frameId;
          if (el.ctx) ce.c = el.ctx;
          if (el.options) ce.opts = el.options;
          if (el.checked != null) ce.chk = el.checked ? 1 : 0;
          // RFC-002 fields. Flags stay short because they ride on every element; the note
          // is spelled out because file inputs are rare on a page and clicking one at its
          // 0x0 rect is the expensive mistake, not the extra tokens.
          if (el.disabled) ce.dis = 1;
          if (el.hidden) ce.hid = 1;
          if (el.accept) ce.acc = el.accept;
          if (el.multiple) ce.mul = 1;
          if (el.note) ce.note = el.note;
          return ce;
        })
      };
      if (block.role) compactBlock.r = block.role;
      if (block.rect) compactBlock.p = [block.rect.x, block.rect.y, block.rect.w, block.rect.h];
      if (block.scroll) compactBlock.sc = [block.scroll.top, block.scroll.height, block.scroll.visible];
      if (block.content) compactBlock.txt = block.content;
      compact.b.push(compactBlock);
    });
    if (data.scrollables && data.scrollables.length > 0) {
      compact.sc = data.scrollables.map(s => ([s.id, [s.rect.x, s.rect.y, s.rect.w, s.rect.h], [s.scroll.top, s.scroll.height, s.scroll.visible]]));
    }
    if (data.overlays && data.overlays.length > 0) {
      compact.ov = data.overlays.map(o => ([o.rect, o.z, o.tag, o.position, o.text || null]));
      const alertOverlay = data.overlays.find(o => o.z >= 1000 && o.text && o.text.length > 10 && !o.tag.includes('header') && !o.tag.includes('nav'));
      if (alertOverlay) compact.alert = { text: alertOverlay.text, tag: alertOverlay.tag, rect: alertOverlay.rect };
    }
    if (data.iframes && data.iframes.length > 0) {
      compact.if = data.iframes.map(f => ([f.id, f.src, f.rect, f.name, f.crossOrigin ? 1 : 0]));
      // The array alone reads as trivia. Said plainly, it answers the question an agent
      // actually has when an element it expected is missing (RFC-002): nothing inside these
      // rectangles is in the tree, and the way past them is their src, not another look.
      compact.ifNote = 'if = [id, src, [x,y,w,h], name, crossOrigin]. Elements inside an ' +
        'iframe are NOT in this tree and cannot be clicked. To act on one, navigate to its src.';
    }
    return compact;
  }

  return compactSemantics(parsePageSemantics());
})();
