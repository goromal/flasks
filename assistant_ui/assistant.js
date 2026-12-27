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
  const views = new Map();
  const expanded = new Set();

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
    views.forEach((view) => view.cleanup());
    views.clear();
    main.classList.remove('split');
    main.replaceChildren(...nodes);
  };

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json' };
    if (opts.method && opts.method !== 'GET') headers['X-CSRF-Token'] = csrf;
    const res = await fetch(base + path, { credentials: 'same-origin', ...opts, headers });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw Object.assign(new Error(body.error || res.statusText), { status: res.status });
    }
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

  const sessionTitle = (s) => s.title || label(s.agent) + ' · ' + shortId(s.name);
  const parentOf = (s) => sessions.find((p) => p.name === s.parent);

  async function endSession(s) {
    const message = s.parent
      ? 'End this exploration? Copy any takeaway first. It will be removed from the UI.'
      : 'End this conversation? Any explorations will remain available separately.';
    if (!window.confirm(message)) return;
    try {
      await api('/sessions/' + encodeURIComponent(s.name), { method: 'DELETE' });
      const parent = parentOf(s);
      if (current === s.name) current = parent ? parent.name : null;
      await refreshSessions();
      if (current) open(current); else { store.del(SESSION_KEY); idle(); }
      refreshRepo();
    } catch (error) { window.alert('Could not end the conversation: ' + error.message); }
  }

  function renderList() {
    if (!sessions.length) {
      list.replaceChildren(el('li', { className: 'empty', textContent: 'No sessions yet.' }));
      return;
    }
    const rows = [];
    function row(s, child = false) {
      const openBtn = el('button', { type: 'button', className: 'open' },
        el('b', { textContent: sessionTitle(s) }),
        el('small', { textContent: label(s.agent) + ' · ' + age(s.created) }));
      openBtn.addEventListener('click', () => open(s.name));
      const renameBtn = el('button', { type: 'button', className: 'rename', textContent: '✎',
        title: 'Rename conversation' });
      renameBtn.setAttribute('aria-label', 'Rename ' + sessionTitle(s));
      renameBtn.addEventListener('click', () => rename(s));
      const kill = el('button', { type: 'button', className: 'kill', textContent: '✕', title: 'End conversation' });
      kill.setAttribute('aria-label', 'End ' + sessionTitle(s));
      kill.addEventListener('click', () => endSession(s));
      return el('li', { className: (s.name === current ? 'active ' : '') + (child ? 'exploration' : '') },
        openBtn, renameBtn, kill);
    }
    sessions.filter((s) => !parentOf(s)).forEach((s) => {
      rows.push(row(s));
      const children = sessions.filter((c) => c.parent === s.name);
      if (!children.length) return;
      const toggle = el('button', { type: 'button', className: 'explorations-toggle',
        textContent: (expanded.has(s.name) ? '▾ ' : '▸ ') + children.length + ' explorations' });
      toggle.setAttribute('aria-expanded', String(expanded.has(s.name)));
      toggle.addEventListener('click', () => {
        if (expanded.has(s.name)) expanded.delete(s.name); else expanded.add(s.name);
        renderList();
      });
      rows.push(el('li', { className: 'explorations-group' }, toggle));
      if (expanded.has(s.name)) children.forEach((child) => rows.push(row(child, true)));
    });
    list.replaceChildren(...rows);
  }

  // A real textarea supports pasted excerpts and phone dictation. Cancel never
  // touches either conversation; async errors keep the user's input in place.
  function textDialog(title, hint, action, submit) {
    const dialog = el('dialog', { className: 'exploration-dialog' });
    const heading = el('h2', { textContent: title, id: 'exploration-dialog-title' });
    dialog.setAttribute('aria-labelledby', heading.id);
    const input = el('textarea', { rows: 5, placeholder: 'Type or paste here…' });
    input.setAttribute('aria-label', title);
    const error = el('p', { className: 'error' });
    error.setAttribute('role', 'alert');
    const cancel = el('button', { type: 'button', textContent: 'Cancel' });
    cancel.addEventListener('click', () => dialog.close());
    const button = el('button', { type: 'button', textContent: action });
    button.addEventListener('click', async () => {
      if (!input.value.trim()) { input.focus(); return; }
      button.disabled = true;
      try { await submit(input.value.trim()); dialog.close(); }
      catch (err) { error.textContent = err.message; }
      finally { button.disabled = false; }
    });
    dialog.append(heading, el('p', { textContent: hint }), input, error,
      el('div', { className: 'dialog-actions' }, cancel, button));
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
    input.focus();
  }

  function explore(s) {
    textDialog('Explore separately',
      'Start from this conversation’s current context. What would you like to explore? Wait for the current response to finish for a complete snapshot.',
      'Start exploration', async (topic) => {
        const child = await api('/sessions/' + encodeURIComponent(s.name) + '/fork', {
          method: 'POST', body: JSON.stringify({ topic }),
        });
        expanded.add(s.name);
        await refreshSessions();
        // The launcher's metadata may arrive just after tmux creates the session.
        const session = sessions.find((item) => item.name === child.name);
        if (session) { session.parent = s.name; session.title = topic.slice(0, 80); open(child.name); }
        else throw new Error('The exploration could not start. Try again.');
      });
  }

  function takeaway(s) {
    const parent = parentOf(s);
    if (!parent) return;
    textDialog('Bring back takeaway', 'Write or paste the takeaway. It will be added to the main conversation’s draft for you to review and send.',
      'Add to main draft', async (text) => {
        open(parent.name);
        const input = views.get(parent.name).composer.textarea;
        input.value += (input.value.trim() ? '\n\n' : '') + 'Takeaway from “' + sessionTitle(s) + '”:\n' + text;
        input.dispatchEvent(new Event('input'));
        input.focus();
      });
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
    for (const [name, view] of views) {
      if (!sessions.some((s) => s.name === name)) { view.cleanup(); view.node.remove(); views.delete(name); }
    }
    renderList();
    if (current && views.has(current)) layoutViews();
  }

  // ---- main pane views --------------------------------------------------
  function idle() {
    document.body.classList.remove('in-session');
    const hints = el('div', { className: 'center' },
      el('p', { textContent: sessions.length ? 'Pick a session, or start a new one.' : 'Start a session to work in second-brain.' }),
      el('p', { textContent: 'Try: "weekly triage", "migrate church", "triage faith", "kathleen: ask about the trip", "help me draft an essay on …".' }));
    show(hints);
  }

  function renderToolbar(view, s) {
    const parent = parentOf(s);
    const signature = JSON.stringify([s.title, s.parent, s.fork_state, parent?.name]);
    if (view.toolbarSignature === signature) return;
    view.toolbarSignature = signature;
    view.composer.form.inert = s.fork_state === 'starting' || s.fork_state === 'failed';
    const actions = el('div', { className: 'conversation-actions' });
    const menu = el('button', { type: 'button', className: 'conversation-menu-toggle', textContent: '⋯' });
    menu.setAttribute('aria-label', 'Exploration actions');
    menu.setAttribute('aria-expanded', 'false');
    const closeMenu = () => { actions.classList.remove('open'); menu.setAttribute('aria-expanded', 'false'); };
    menu.addEventListener('click', () => {
      const opened = actions.classList.toggle('open');
      menu.setAttribute('aria-expanded', String(opened));
    });
    function button(text, handler, shortText) {
      const node = el('button', { type: 'button' });
      node.setAttribute('aria-label', text);
      if (shortText) node.append(el('span', { className: 'wide-label', textContent: text }),
        el('span', { className: 'phone-label', textContent: shortText }));
      else node.textContent = text;
      node.addEventListener('click', () => { closeMenu(); handler(); });
      return node;
    }
    const status = s.fork_state === 'starting' ? ' · Starting…'
      : s.fork_state === 'failed' ? ' · Failed to open' : '';
    const title = el('strong', { textContent: sessionTitle(s) + status, title: sessionTitle(s) + status });
    const nodes = [];
    if (parent) nodes.push(button('← Main conversation', () => open(parent.name), '←'));
    nodes.push(title);
    if (parent) actions.append(button('Bring back takeaway', () => takeaway(s)));
    if (s.parent) {
      actions.append(button('Keep as conversation', async () => {
        try {
          await api('/sessions/' + encodeURIComponent(s.name) + '/keep', { method: 'POST' });
          await refreshSessions();
          open(s.name);
        } catch (err) { window.alert(err.message); }
      }));
      actions.append(button('Done', () => endSession(s)));
      nodes.push(menu, actions);
    } else {
      nodes.push(button('Explore separately', () => explore(s), 'Explore'));
    }
    view.toolbar.onkeydown = (event) => { if (event.key === 'Escape') { closeMenu(); menu.focus(); } };
    view.toolbar.onfocusout = (event) => { if (!view.toolbar.contains(event.relatedTarget)) closeMenu(); };
    view.toolbar.replaceChildren(...nodes);
  }

  function layoutViews() {
    const selected = sessions.find((s) => s.name === current);
    if (!selected) return;
    const parent = parentOf(selected);
    main.classList.toggle('split', !!parent);
    views.forEach((view, name) => {
      view.node.hidden = name !== current && name !== parent?.name;
      view.node.classList.toggle('parent-context', name === parent?.name);
      const session = sessions.find((s) => s.name === name);
      if (session && !view.node.hidden) renderToolbar(view, session);
    });
  }

  function ensureView(s) {
    if (views.has(s.name)) return;
    if (!views.size) show();
    const name = s.name;
    const toolbar = el('div', { className: 'conversation-toolbar' });
    const frame = el('iframe', { className: 'frame', title: sessionTitle(s), src: base + '/terminal/?arg=' + encodeURIComponent(name) });
    const terminal = AgentTerminal.mount(frame, { className: 'keys' });
    const composerHost = el('div', { className: 'agent-composer-host' });
    const composer = AgentComposer.mount(composerHost, {
      draftKey: 'assistant-agent-draft:' + name,
      send: (text) => api('/sessions/' + encodeURIComponent(name) + '/send', {
        method: 'POST', body: JSON.stringify({ text }),
      }),
    });
    const node = el('section', { className: 'conversation-view' }, toolbar, frame, composerHost, terminal.nav);
    main.append(node);
    views.set(name, { node, toolbar, composer, cleanup: terminal.cleanup });
  }

  function open(name) {
    const selected = sessions.find((s) => s.name === name);
    if (!selected) return;
    current = name;
    store.set(SESSION_KEY, name);
    document.body.classList.add('in-session');
    const parent = parentOf(selected);
    if (parent) { expanded.add(parent.name); ensureView(parent); }
    ensureView(selected);
    // Keep terminal elements mounted when navigating: their scrollback and the
    // native composer draft survive the trip into an exploration and back.
    layoutViews();
    renderList();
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
    timers = [setInterval(refreshSessions, 3000), setInterval(refreshRepo, 15000)];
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
  AgentTerminal.keepAboveKeyboard(document.body);
  init();
})();
