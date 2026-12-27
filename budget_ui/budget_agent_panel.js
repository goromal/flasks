// Budget agent companion panel (plain-JS port of Folio's AgentPanel).
(function () {
  const panel = document.getElementById('agent-panel');
  const toggle = document.getElementById('agent-toggle');
  if (!panel || !toggle) return;
  const base = panel.dataset.base;
  const body = document.getElementById('agent-body');
  const handle = document.getElementById('agent-resize');
  const WIDTH_KEY = 'budget.agentWidth';
  const SESSION_KEY = 'budget.agentSession';
  let csrf = '';
  let agents = [];
  let initialized = false;

  // localStorage can throw (private mode, locked-down webview): best effort only.
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* non-fatal */ } },
    del(k) { try { localStorage.removeItem(k); } catch { /* non-fatal */ } },
  };

  const el = (tag, props = {}, ...children) => {
    const node = Object.assign(document.createElement(tag), props);
    children.forEach((c) => node.append(c));
    return node;
  };
  // iOS Safari offers to save a password whenever a form is submitted or a field
  // looks secret (type="password" or a CSS -webkit-text-security mask). So the
  // secret is a plain text field that only ever holds dots while the typed value
  // lives in input.secret, and login posts by fetch with no <form> involved.
  const secretInput = (placeholder) => {
    const input = el('input', {
      type: 'text', autocomplete: 'off', autocapitalize: 'off', spellcheck: false, placeholder,
    });
    const attrs = { autocorrect: 'off', 'data-1p-ignore': 'true', 'data-lpignore': 'true', 'data-bwignore': 'true', 'data-form-type': 'other' };
    Object.entries(attrs).forEach(([k, v]) => input.setAttribute(k, v));
    input.secret = '';
    input.addEventListener('input', () => {
      const shown = input.value, caret = input.selectionEnd;
      const typed = shown.replace(/\u2022/g, ''), start = caret - typed.length;
      const removed = input.secret.length + typed.length - shown.length;
      input.secret = input.secret.slice(0, start) + typed + input.secret.slice(start + removed);
      input.value = '\u2022'.repeat(input.secret.length);
      input.setSelectionRange(caret, caret);
    });
    return input;
  };
  // Terminal controls for the current session view; torn down on any view change.
  let teardown = null;
  const show = (...nodes) => {
    if (teardown) { teardown(); teardown = null; }
    body.replaceChildren(...nodes);
  };

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json' };
    if (opts.method && opts.method !== 'GET') headers['X-CSRF-Token'] = csrf;
    const res = await fetch(base + path, { credentials: 'same-origin', ...opts, headers });
    if (!res.ok) throw Object.assign(new Error(res.statusText), { status: res.status });
    return res.status === 204 ? null : res.json();
  }

  function httpsView() {
    const url = 'https://' + location.host + location.pathname + location.search;
    show(el('div', { className: 'agent-center' },
      el('p', { textContent: 'The agent companion needs HTTPS.' }),
      el('a', { href: url, textContent: 'Open this page over HTTPS' })));
  }

  function loginView(error) {
    const input = secretInput('Companion password');
    const button = el('button', { type: 'button', textContent: 'Unlock' });
    const form = el('div', { className: 'login' }, input, button);
    if (error) form.append(el('p', { className: 'agent-error', textContent: error }));
    const submit = async () => {
      if (button.disabled) return;
      button.disabled = true;
      try {
        const cfg = await api('/login', { method: 'POST', body: JSON.stringify({ password: input.secret }) });
        csrf = cfg.csrf; agents = cfg.agents;
        await pickerView();
      } catch (err) {
        loginView(err.status === 401 ? 'Invalid password' : 'Login failed. Try again.');
      }
    };
    button.addEventListener('click', submit);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    show(form);
    input.focus();
  }

  async function pickerView(error) {
    let live = [];
    try { live = await api('/sessions'); } catch { live = []; }
    const start = el('div', { className: 'agent-row' }, el('span', { textContent: 'New session:' }));
    agents.forEach((agent) => {
      const b = el('button', { type: 'button', textContent: agent });
      b.addEventListener('click', async () => {
        b.disabled = true;
        try {
          const { name } = await api('/sessions', { method: 'POST', body: JSON.stringify({ agent }) });
          sessionView(name);
        } catch { pickerView('Could not start session'); }
      });
      start.append(b);
    });
    const list = el('div', { className: 'agent-center' }, start);
    live.forEach((s) => {
      const open = el('button', { type: 'button', textContent: 'Open' });
      open.addEventListener('click', () => sessionView(s.name));
      const kill = el('button', { type: 'button', textContent: 'Kill' });
      kill.addEventListener('click', async () => {
        kill.disabled = true;
        try {
          await api('/sessions/' + encodeURIComponent(s.name), { method: 'DELETE' });
          if (store.get(SESSION_KEY) === s.name) store.del(SESSION_KEY);
          pickerView();
        } catch { pickerView('Could not close session. Please try again.'); }
      });
      list.append(el('div', { className: 'agent-row' }, el('code', { textContent: s.name }), open, kill));
    });
    if (error) list.append(el('p', { className: 'agent-error', textContent: error }));
    show(list);
  }


  function sessionView(name) {
    store.set(SESSION_KEY, name);
    const back = el('button', { type: 'button', textContent: 'Sessions' });
    back.addEventListener('click', () => pickerView());
    const close = el('button', { type: 'button', textContent: 'Close session' });
    close.addEventListener('click', async () => {
      close.disabled = true;
      try {
        await api('/sessions/' + encodeURIComponent(name), { method: 'DELETE' });
        store.del(SESSION_KEY);
        pickerView();
      } catch {
        close.disabled = false;
        const oldError = body.querySelector('.agent-error');
        if (oldError) oldError.remove();
        body.querySelector('.agent-bar').after(el('p', { className: 'agent-error', textContent: 'Could not close session. Please try again.' }));
      }
    });
    const frame = el('iframe', { className: 'agent-frame', title: 'Agent terminal', src: base + '/terminal/?arg=' + encodeURIComponent(name) });
    // Key bar + touch controls (shared flasks/shared/agent_terminal.js).
    const terminal = AgentTerminal.mount(frame, { className: 'agent-keys' });
    // Composer (shared flasks/shared/agent_composer.js): typed text is posted
    // to the backend, which pastes it into the tmux pane via agent-send.
    const composerHost = el('div', { className: 'agent-composer-host' });
    AgentComposer.mount(composerHost, {
      draftKey: 'budget-agent-draft:' + name,
      send: (text) => api('/sessions/' + encodeURIComponent(name) + '/send', {
        method: 'POST', body: JSON.stringify({ text }),
      }),
    });
    show(
      el('div', { className: 'agent-bar' }, el('span', { className: 'agent-name', textContent: name }), back, close),
      frame,
      composerHost,
      terminal.nav,
    );
    teardown = terminal.cleanup;
  }

  async function init() {
    if (location.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(location.hostname)) {
      httpsView(); return;
    }
    try {
      const cfg = await api('/config');
      csrf = cfg.csrf; agents = cfg.agents;
    } catch { loginView(); return; }
    const stored = store.get(SESSION_KEY);
    let live = [];
    try { live = await api('/sessions'); } catch { live = []; }
    if (stored && live.some((s) => s.name === stored)) sessionView(stored);
    else { store.del(SESSION_KEY); pickerView(); }
  }

  function setOpen(open) {
    panel.hidden = !open;
    document.body.classList.toggle('agent-open', open);
    toggle.setAttribute('aria-expanded', String(open));
    if (open && !initialized) { initialized = true; init(); }
  }
  toggle.addEventListener('click', () => setOpen(panel.hidden));
  AgentTerminal.keepAboveKeyboard(panel);

  const savedWidth = store.get(WIDTH_KEY);
  if (savedWidth) document.documentElement.style.setProperty('--agent-w', savedWidth);
  handle.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    // The iframe would swallow pointer events mid-drag.
    const frame = body.querySelector('iframe');
    if (frame) frame.style.pointerEvents = 'none';
    const move = (ev) => {
      const px = Math.min(Math.max(window.innerWidth - ev.clientX, 320), window.innerWidth * 0.85);
      document.documentElement.style.setProperty('--agent-w', px + 'px');
    };
    const up = () => {
      handle.removeEventListener('pointermove', move);
      handle.removeEventListener('pointerup', up);
      if (frame) frame.style.pointerEvents = '';
      store.set(WIDTH_KEY, getComputedStyle(document.documentElement).getPropertyValue('--agent-w').trim());
    };
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', up);
  });
})();
