// Operator: shaping a page read so an agent can use it (v3.3).
//
// Moved from server/start.js into the extension, so that every place that reads through this
// extension - the Operator bridge, real-input tools, screenbox - gets the same small answer, and the
// logic lives once, in one language. Loaded by background.js with importScripts, and by
// node (tests/static.js) through module.exports.
//
// Two passes, both of which only ever REMOVE from what semantics.js returned and say what
// they removed, so asking again with `all: true` is an honest fallback:
//   trimSemantics   a page with more than SEMANTICS_BUDGET elements keeps its controls and
//                   the first LINKS_KEPT labelled links.
//   narrowSemantics with a real dialog open, only the dialog (by geometry, not by label);
//                   off-screen elements dropped; long labels and hrefs capped.

(function (root) {
  'use strict';

  const SEMANTICS_BUDGET = 120;
  const LINKS_KEPT = 40;
  const LABEL_CAP = 60;
  const HREF_CAP = 120;
  const OVERLAYS_KEPT = 3;

  const countElements = (blocks) => blocks.reduce((n, b) => n + (Array.isArray(b.e) ? b.e.length : 0), 0);

  // `editor` is kept like every control (RFC-002): a contenteditable is the caption box on
  // every social composer, and while it was typed `div` the trimmer threw it away first.
  const isControl = (t) => /^(input|textarea|select|checkbox|radio|button|submit|email|tel|number|search|password|file|combobox|option|editor)$/i.test(t || '');

  function trimSemantics(tree) {
    if (!tree || !Array.isArray(tree.b)) return tree;
    const total = countElements(tree.b);
    if (total <= SEMANTICS_BUDGET) return tree;
    let links = 0, dropped = 0;
    const blocks = [];
    for (const block of tree.b) {
      if (!Array.isArray(block.e)) { blocks.push(block); continue; }
      const kept = [];
      for (const el of block.e) {
        if (isControl(el.t)) { kept.push(el); continue; }
        if (el.l && links < LINKS_KEPT) { kept.push(el); links++; continue; }
        dropped++;
      }
      if (kept.length) blocks.push({ ...block, e: kept });
    }
    return {
      ...tree, b: blocks, trimmed: { links: dropped },
      note: `This page has ${total} elements. You are seeing every field, button and choice on it, ` +
            `plus the first ${links} labelled links; ${dropped} further links and unlabelled items were left out. ` +
            'Ask for all: true if you truly need the whole page.',
    };
  }

  // The parser marks a block `modal` on evidence as thin as one hidden file input at 0x0
  // (YouTube Studio), so a modal has to look like something a person could act in.
  function looksLikeRealModal(block) {
    if (!block || block.s !== 'modal' || !Array.isArray(block.e) || block.e.length < 2) return false;
    const p = block.p;
    return Array.isArray(p) && p[2] > 0 && p[3] > 0;
  }

  // A toolbar pinned to a dialog's bottom edge lands a pixel outside it after rounding.
  function inside(inner, outer, tol = 4) {
    if (!Array.isArray(inner) || !Array.isArray(outer)) return false;
    const [ix, iy, iw, ih] = inner;
    const [ox, oy, ow, oh] = outer;
    if (!(iw > 0 && ih > 0 && ow > 0 && oh > 0)) return false;
    return ix >= ox - tol && iy >= oy - tol && ix + iw <= ox + ow + tol && iy + ih <= oy + oh + tol;
  }

  const cap = (text, limit) => (typeof text !== 'string' || text.length <= limit) ? text : text.slice(0, limit - 1) + '…';

  function narrowSemantics(tree, opts = {}) {
    if (opts.all || !tree || !Array.isArray(tree.b)) return tree;
    const totalElements = countElements(tree.b);
    const totalBlocks = tree.b.length;
    const dropped = { modalFocus: 0, experimental: 0, offscreen: 0 };
    let blocks = tree.b;

    // Geometry decides which blocks belong to a dialog, not the `modal` label: on X the
    // composer's own toolbar is a sibling `tabs` block sitting inside the composer.
    const modals = blocks.filter(looksLikeRealModal);
    if (modals.length > 0) {
      const keep = blocks.filter((b) => modals.includes(b) || modals.some((m) => inside(b.p, m.p)));
      for (const b of blocks) if (!keep.includes(b) && Array.isArray(b.e)) dropped.modalFocus += b.e.length;
      blocks = keep;
    }

    // A tab never rendered reports no viewport and marks everything out of view; off-screen
    // only means something when there is a screen.
    const viewport = Array.isArray(tree.v) ? tree.v : null;
    const viewportIsReal = !!viewport && viewport[0] >= 200 && viewport[1] >= 200;

    const out = [];
    for (const block of blocks) {
      if (block.s === 'experimental') {      // re-lists elements already emitted
        if (Array.isArray(block.e)) dropped.experimental += block.e.length;
        continue;
      }
      if (!Array.isArray(block.e)) { out.push(block); continue; }
      const kept = [];
      for (const el of block.e) {
        if (viewportIsReal && el.v === 0) { dropped.offscreen++; continue; }
        const ce = { ...el };
        if (ce.l) ce.l = cap(ce.l, LABEL_CAP);
        if (ce.h) ce.h = cap(ce.h, HREF_CAP);
        kept.push(ce);
      }
      if (kept.length) out.push({ ...block, e: kept });
    }

    const keptElements = countElements(out);
    // Removing everything has not narrowed the page, it has hidden it.
    if (keptElements === 0 && totalElements > 0) {
      return {
        ...tree,
        kept: { elements: totalElements, of: totalElements, blocks: totalBlocks, ofBlocks: totalBlocks },
        dropped: { modalFocus: 0, experimental: 0, offscreen: 0 },
        note: 'Narrowing would have left nothing, so the whole tree is returned. ' +
              (viewportIsReal ? 'Cause unknown.' : 'The tab reports no viewport; it has probably never been rendered.'),
      };
    }

    const narrowed = { ...tree, b: out };
    if (Array.isArray(narrowed.ov) && narrowed.ov.length > OVERLAYS_KEPT) narrowed.ov = narrowed.ov.slice(0, OVERLAYS_KEPT);
    narrowed.kept = { elements: keptElements, of: totalElements, blocks: out.length, ofBlocks: totalBlocks };
    narrowed.dropped = dropped;
    if (modals.length > 0) narrowed.focus = 'modal';
    if (!viewportIsReal && out.some((b) => Array.isArray(b.e) && b.e.some((e) => e.v === 0))) {
      narrowed.note = (narrowed.note ? narrowed.note + ' ' : '') +
        'The tab reports no viewport (probably never rendered), so nothing was left out as off screen.';
    }
    const removed = dropped.modalFocus + dropped.experimental + dropped.offscreen;
    if (removed > 0) {
      narrowed.note = (narrowed.note ? narrowed.note + ' ' : '') +
        `Showing ${keptElements} of ${totalElements} elements` +
        (modals.length ? ': the open dialog only' : '') +
        (dropped.offscreen ? `; ${dropped.offscreen} off screen left out` : '') +
        '. If what you need is missing, ask again with all: true.';
    }
    return narrowed;
  }

  // What getSemantics returns by default.
  function shapeSemantics(tree, opts = {}) {
    if (opts.all) return tree;
    return narrowSemantics(trimSemantics(tree));
  }

  const api = { trimSemantics, narrowSemantics, shapeSemantics };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.OperatorNarrow = api;
})(typeof self !== 'undefined' ? self : this);
