const tabsEl = document.getElementById('tabs');
const countEl = document.getElementById('count');
const statusEl = document.getElementById('status');
const reconnectBtn = document.getElementById('reconnect');

function render(state) {
  const managed = new Set(state.managedTabs);
  countEl.textContent = managed.size + ' managed';
  statusEl.classList.toggle('off', !state.connected);
  statusEl.title = state.connected ? 'Bridge connected' : 'Bridge disconnected';

  tabsEl.innerHTML = '';
  for (const tab of state.tabs) {
    if (!tab.url || tab.url.startsWith('chrome://') || tab.url.startsWith('chrome-extension://')) continue;

    const isManaged = managed.has(tab.id);
    const div = document.createElement('div');
    div.className = 'tab' + (tab.active ? ' active' : '') + (isManaged ? ' managed' : '');

    const toggle = document.createElement('div');
    toggle.className = 'toggle' + (isManaged ? ' on' : '');

    const info = document.createElement('div');
    info.className = 'info';

    const title = document.createElement('div');
    title.className = 'title';
    title.textContent = (tab.title || '(untitled)').replace(/^\[A\] /, '');

    const url = document.createElement('div');
    url.className = 'url';
    try { url.textContent = new URL(tab.url).hostname; }
    catch (_) { url.textContent = tab.url; }

    info.appendChild(title);
    info.appendChild(url);
    div.appendChild(toggle);
    div.appendChild(info);
    if (state.agentOpened && state.agentOpened.includes(tab.id)) {
      const by = document.createElement('span');
      by.className = 'where';
      by.textContent = 'agent';
      div.appendChild(by);
    }
    if (tab.otherWindow) {
      const where = document.createElement('span');
      where.className = 'where';
      where.textContent = 'other window';
      div.appendChild(where);
    }

    div.addEventListener('click', () => {
      chrome.runtime.sendMessage({ type: 'toggleTab', tabId: tab.id, enable: !isManaged }, () => load());
    });

    tabsEl.appendChild(div);
  }

  if (tabsEl.children.length === 0) {
    tabsEl.innerHTML = '<div class="empty">No tabs</div>';
  }
}

function load() {
  chrome.runtime.sendMessage({ type: 'getState' }, (resp) => {
    if (resp) render(resp);
  });
}

reconnectBtn.addEventListener('click', () => {
  chrome.runtime.sendMessage({ type: 'reconnect' }, () => setTimeout(load, 500));
});

load();

chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type === 'managedUpdated') load();
});
