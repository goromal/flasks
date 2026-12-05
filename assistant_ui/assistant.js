// Assistant UI: full-page console for repo-rooted agent sessions (second-brain).
// Terminal controls are budget_ui's plain-JS port of Folio/Agent UI's.
(function () {
  const app = document.getElementById('app');
  const base = app.dataset.base;
  const side = document.getElementById('side');
  const newBox = document.getElementById('new');
  const list = document.getElementById('list');
  const main = document.getElementById('main');
  const repoChip = document.getElementById('repo');
  const SESSION_KEY = 'assistant.session';
  let csrf = '';
  let agents = [];
  let sessions = [];
  let current = null;
  let timers = [];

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
  // Terminal controls for the current view; torn down on any view change.
  let teardown = null;
  const show = (...nodes) => {
    if (teardown) { teardown(); teardown = null; }
    main.replaceChildren(...nodes);
  };

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json' };
    if (opts.method && opts.method !== 'GET') headers['X-CSRF-Token'] = csrf;
    const res = await fetch(base + path, { credentials: 'same-origin', ...opts, headers });
    if (!res.ok) throw Object.assign(new Error(res.statusText), { status: res.status });
    return res.status === 204 ? null : res.json();
  }

  const AGENT_LABELS = { claude: 'Claude', codex: 'Codex' };
  const label = (agent) => AGENT_LABELS[agent] || agent;
  const shortId = (name) => name.split('--').pop();
  function age(created) {
    const s = Math.max(0, Math.floor(Date.now() / 1000) - created);
    if (s < 60) return 'just now';
    if (s < 3600) return Math.floor(s / 60) + ' min ago';
    if (s < 86400) return Math.floor(s / 3600) + ' h ago';
    return Math.floor(s / 86400) + ' d ago';
  }

  // ---- repo status chip -------------------------------------------------
  async function refreshRepo() {
    let st;
    try { st = await api('/status'); } catch { return; }
    let cls = 'ok';
    let text;
    if (!st.present) {
      cls = 'warn';
      text = 'second-brain: not cloned yet (a new session clones it)';
    } else if (st.error) {
      cls = 'bad';
      text = 'second-brain: ' + st.error;
    } else {
      const parts = [st.branch || '?'];
      if (!st.upstream) { cls = 'bad'; parts.push('no upstream'); }
      if (st.ahead) { cls = 'bad'; parts.push(st.ahead + ' unpushed'); }
      if (st.behind) { if (cls === 'ok') cls = 'warn'; parts.push(st.behind + ' behind'); }
      if (st.dirty) { if (cls === 'ok') cls = 'warn'; parts.push(st.dirty + ' changed'); }
      if (cls === 'ok') parts.push('synced');
      text = parts.join(' · ');
      if (st.last) repoChip.title = `Last commit ${st.last.hash} (${st.last.when}): ${st.last.subject}`;
    }
    repoChip.className = 'sb-status ' + cls;
    // The prefix is dropped on narrow screens (CSS) so the state stays visible.
    repoChip.replaceChildren(el('span', { className: 'pre', textContent: 'second-brain · ' }),
      text.replace(/^second-brain: /, ''));
  }
  repoChip.addEventListener('click', refreshRepo);

  // ---- session list -----------------------------------------------------
  function renderNew() {
    newBox.replaceChildren(...agents.map((agent) => {
      const b = el('button', { type: 'button', textContent: '+ ' + label(agent) });
      b.title = 'Start a new ' + label(agent) + ' session in second-brain';
      b.addEventListener('click', async () => {
        b.disabled = true;
        try {
          const { name } = await api('/sessions', { method: 'POST', body: JSON.stringify({ agent }) });
          await refreshSessions();
          open(name);
        } catch {
          show(el('p', { className: 'msg error', textContent: 'Could not start a session.' }));
        } finally { b.disabled = false; }
      });
      return b;
    }));
  }

  function renderList() {
    if (!sessions.length) {
      list.replaceChildren(el('li', { className: 'empty', textContent: 'No sessions yet.' }));
      return;
    }
    list.replaceChildren(...sessions.map((s) => {
      const fallback = label(s.agent) + ' · ' + shortId(s.name);
      const openBtn = el('button', { type: 'button', className: 'open' },
        el('b', { textContent: s.title || fallback }),
        el('small', { textContent: (s.title ? fallback + ' · ' : '') + age(s.created) + (s.attached ? ' · attached' : '') }));
      openBtn.title = s.title ? s.title + ' (' + fallback + ')' : fallback;
      openBtn.addEventListener('click', () => open(s.name));
      const renameBtn = el('button', { type: 'button', className: 'rename', textContent: '✎' });
      renameBtn.title = 'Rename this session';
      renameBtn.setAttribute('aria-label', 'Rename session ' + (s.title || shortId(s.name)));
      renameBtn.addEventListener('click', () => rename(s));
      const kill = el('button', { type: 'button', className: 'kill', textContent: '✕' });
      kill.title = 'End this session';
      kill.setAttribute('aria-label', 'End session ' + shortId(s.name));
      kill.addEventListener('click', async () => {
        if (!window.confirm('End this ' + label(s.agent) + ' session? Its conversation is lost; pushed second-brain work is safe.')) return;
        kill.disabled = true;
        try { await api('/sessions/' + encodeURIComponent(s.name), { method: 'DELETE' }); } catch { /* refresh anyway */ }
        if (current === s.name) { current = null; store.del(SESSION_KEY); }
        await refreshSessions();
        if (!current) idle();
        refreshRepo();
      });
      return el('li', { className: s.name === current ? 'active' : '' }, openBtn, renameBtn, kill);
    }));
  }

  // window.prompt is the native text dialog on both desktop and phones.
  async function rename(s) {
    const title = window.prompt('Session title (leave empty to reset):', s.title || '');
    if (title === null || title.trim() === (s.title || '')) return;
    try {
      const res = await api('/sessions/' + encodeURIComponent(s.name) + '/title',
        { method: 'PUT', body: JSON.stringify({ title }) });
      s.title = res.title;
      renderList();
    } catch {
      window.alert('Could not rename the session.');
    }
    refreshSessions();
  }

  async function refreshSessions() {
    try { sessions = await api('/sessions'); } catch (err) {
      if (err.status === 401) { stop(); loginView(); }
      return;
    }
    if (current && !sessions.some((s) => s.name === current)) {
      current = null;
      store.del(SESSION_KEY);
      idle();
    }
    renderList();
  }

  // ---- main pane views --------------------------------------------------
  function idle() {
    document.body.classList.remove('in-session');
    const hints = el('div', { className: 'center' },
      el('p', { textContent: sessions.length ? 'Pick a session, or start a new one.' : 'Start a session to work in second-brain.' }),
      el('p', { textContent: 'Try: "weekly triage", "migrate church", "triage faith", "kathleen: ask about the trip", "help me draft an essay on …".' }));
    show(hints);
  }

  function open(name) {
    current = name;
    store.set(SESSION_KEY, name);
    renderList();
    document.body.classList.add('in-session');
    const frame = el('iframe', { className: 'frame', title: 'Agent terminal', src: base + '/terminal/?arg=' + encodeURIComponent(name) });
    // Key bar + touch controls (shared flasks/shared/agent_terminal.js).
    const terminal = AgentTerminal.mount(frame, { className: 'keys' });
    // Composer (shared flasks/shared/agent_composer.js): typed text is posted
    // to the backend, which pastes it into the tmux pane via agent-send.
    const composerHost = el('div', { className: 'agent-composer-host' });
    AgentComposer.mount(composerHost, {
      draftKey: 'assistant-agent-draft:' + name,
      send: (text) => api('/sessions/' + encodeURIComponent(name) + '/send', {
        method: 'POST', body: JSON.stringify({ text }),
      }),
    });
    show(frame, composerHost, terminal.nav);
    teardown = terminal.cleanup;
  }

  function httpsView() {
    const url = 'https://' + location.host + location.pathname + location.search;
    show(el('div', { className: 'center' },
      el('p', { textContent: 'The Assistant needs HTTPS.' }),
      el('a', { href: url, textContent: 'Open this page over HTTPS' })));
  }

  function loginView(error) {
    side.hidden = true;
    document.body.classList.remove('in-session');
    const input = secretInput('Agent password');
    const button = el('button', { type: 'button', textContent: 'Unlock' });
    const form = el('div', { className: 'login' }, input, button);
    if (error) form.append(el('p', { className: 'error', textContent: error }));
    const submit = async () => {
      if (button.disabled) return;
      button.disabled = true;
      try {
        const cfg = await api('/login', { method: 'POST', body: JSON.stringify({ password: input.secret }) });
        csrf = cfg.csrf; agents = cfg.agents;
        await start();
      } catch (err) {
        loginView(err.status === 401 ? 'Invalid password' : 'Login failed. Try again.');
      }
    };
    button.addEventListener('click', submit);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    show(form);
    input.focus();
  }

  function stop() { timers.forEach(clearInterval); timers = []; }

  async function start() {
    side.hidden = false;
    renderNew();
    await refreshSessions();
    refreshRepo();
    stop();
    timers = [setInterval(refreshSessions, 10000), setInterval(refreshRepo, 15000)];
    const stored = store.get(SESSION_KEY);
    if (stored && sessions.some((s) => s.name === stored)) open(stored);
    else { store.del(SESSION_KEY); idle(); }
  }

  async function init() {
    if (location.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(location.hostname)) {
      httpsView(); return;
    }
    try {
      const cfg = await api('/config');
      csrf = cfg.csrf; agents = cfg.agents;
    } catch { loginView(); return; }
    await start();
  }
  init();
})();
