# Operator 3.3 (vendored)

This directory is a copy of `chrome-extension/` from the Operator repository, branch
`v3.3`. Do not edit it here: change Operator, then copy it again.

- Build hash (`node build-hash.js` in the Operator repo): `ed7bc1363bd5aa92b9cf2db919f68105c0bb2f31641c4eb909bc5e32f60e1702` (commit 3ebaaca)
- `config.json` is written at desktop start by `docker/setup-extension.py`
  (bridge port, per-desktop token, `wsPath: /extension`, `mode: desktop`).
- The extension only reads pages and manages tabs. It has no `debugger` permission and sends no
  synthetic events; screenbox acts with real input (xdotool).
- License: GNU AGPL v3 (`LICENSE` in this directory), the same as Screenbox.
