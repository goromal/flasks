// Agent terminal controls shared by Agent UI, Assistant, Budget and Folio: the
// on-screen key bar (Select/Copy/Open URL/Paste, sticky Ctrl/Shift, Esc, Tab,
// arrows, Enter, ^C) plus touch scrolling and selection for a same-origin ttyd
// iframe. Folio uses this file too: anixpkgs builds its frontend with the
// current version (folio keeps a copy in frontend/src/agent/shared for
// standalone development; `npm run sync-shared` there refreshes it).
//
// Agent UI inlines this file with a Jinja include, so it must never contain
// Jinja delimiters or a closing script tag.
(function () {
  const el = (tag, props = {}, ...children) => {
    const node = Object.assign(document.createElement(tag), props);
    children.forEach((c) => node.append(c));
    return node;
  };

  function install(iframe, onSelectingChange) {
    let selecting = false;
    let selectionStart = null;
    let scrollY = null;
    let doc = null;

    function terminal() {
      try { return (iframe.contentWindow && iframe.contentWindow.term) || null; } catch { return null; }
    }
    function helperTextarea() {
      try {
        const d = iframe.contentDocument;
        return d && (d.querySelector('.xterm-helper-textarea') || d.querySelector('textarea'));
      } catch { return null; }
    }
    function sendKey(key, code, ctrl, shift) {
      const ta = helperTextarea();
      const win = iframe.contentWindow;
      if (!ta || !win) return;
      ta.focus();
      const event = new win.KeyboardEvent('keydown', { key, ctrlKey: !!ctrl, shiftKey: !!shift, bubbles: true, cancelable: true });
      Object.defineProperty(event, 'keyCode', { get: () => code });
      Object.defineProperty(event, 'which', { get: () => code });
      ta.dispatchEvent(event);
    }
    // Sticky Ctrl/Shift: the next key is sent with the armed modifiers held.
    // Ctrl also applies to letters typed on the phone keyboard, which arrive as
    // input/composition events rather than keydowns, so those are intercepted
    // ahead of xterm. Shift applies to bar keys (Shift+Tab, Shift+arrows); typed
    // text clears it, since the phone keyboard has its own shift.
    const CTRL_CODES = { ' ': 32, '[': 219, '\\': 220, ']': 221 };
    let ctrlArmed = false;
    let shiftArmed = false;
    let swallowComposition = false;
    const controls = {};
    function setCtrl(armed) {
      ctrlArmed = armed;
      if (controls.onCtrlChange) controls.onCtrlChange(armed);
    }
    function setShift(armed) {
      shiftArmed = armed;
      if (controls.onShiftChange) controls.onShiftChange(armed);
    }
    function ctrlCode(ch) {
      return /^[a-z]$/i.test(ch) ? ch.toUpperCase().charCodeAt(0) : CTRL_CODES[ch];
    }
    function pressKey(key, code, ctrl) {
      const withCtrl = !!ctrl || ctrlArmed;
      const withShift = shiftArmed;
      setCtrl(false);
      setShift(false);
      sendKey(key, code, withCtrl, withShift);
    }
    function sendCtrlChar(data) {
      const ch = data.slice(-1);
      const code = ctrlCode(ch);
      const withShift = shiftArmed;
      setCtrl(false);
      setShift(false);
      if (code) sendKey(ch.toLowerCase(), code, true, withShift);
    }
    function clearHelper() {
      const ta = helperTextarea();
      if (ta) ta.value = '';
    }
    function onCtrlKeydown(e) {
      if (shiftArmed && !ctrlArmed && e.isTrusted && e.key.length === 1) setShift(false);
      // Our own synthetic keydowns pass; 'Unidentified'/'Process' fall to onCtrlInput.
      if (!ctrlArmed || !e.isTrusted || e.ctrlKey || e.key.length !== 1 || !ctrlCode(e.key)) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      sendCtrlChar(e.key);
    }
    function onCtrlComposition(e) {
      if (e.type === 'compositionstart' && ctrlArmed) swallowComposition = true;
      if (!swallowComposition) return;
      e.stopImmediatePropagation();
      if (e.type === 'compositionend') {
        swallowComposition = false;
        clearHelper();
      }
      if (ctrlArmed && e.data) {
        sendCtrlChar(e.data);
        // Blur/refocus makes the IME commit, so its compositionend is swallowed.
        const ta = helperTextarea();
        if (ta && swallowComposition) { ta.blur(); ta.focus(); }
      }
    }
    function onCtrlInput(e) {
      if (shiftArmed && !ctrlArmed && e.data) setShift(false);
      if (!ctrlArmed && !swallowComposition) return;
      e.stopImmediatePropagation();
      if (ctrlArmed && e.data && !e.isComposing) {
        sendCtrlChar(e.data);
        clearHelper();
      }
    }
    function setSelecting(enabled) {
      selecting = enabled;
      selectionStart = null;
      onSelectingChange(enabled);
    }
    function touchCell(term, touch) {
      const screen = term.element && term.element.querySelector('.xterm-screen');
      if (!screen) return null;
      const rect = screen.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      const column = Math.max(0, Math.min(term.cols - 1, Math.floor((touch.clientX - rect.left) * term.cols / rect.width)));
      const viewportRow = Math.max(0, Math.min(term.rows - 1, Math.floor((touch.clientY - rect.top) * term.rows / rect.height)));
      return { column, row: term.buffer.active.viewportY + viewportRow };
    }
    function updateTouchSelection(term, end) {
      if (!selectionStart) return;
      const a = selectionStart.row * term.cols + selectionStart.column;
      const b = end.row * term.cols + end.column;
      const first = Math.min(a, b);
      const last = Math.max(a, b);
      term.select(first % term.cols, Math.floor(first / term.cols), last - first + 1);
    }
    function handleSelectionTouch(event, ending) {
      const term = terminal();
      const touches = ending ? event.changedTouches : event.touches;
      const cell = term && touches.length ? touchCell(term, touches[0]) : null;
      if (!term || !cell) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (!selectionStart) selectionStart = cell;
      updateTouchSelection(term, cell);
      if (ending) setSelecting(false);
    }
    // Touch scrollback sends tmux Ctrl+wheel mouse events (bindings in the
    // companion tmux config). tmux owns the copy-mode state -- wheel-up enters
    // it, scrolling back to the bottom leaves it, a wheel-down on the live pane
    // is dropped -- so a drag can never leak arrow keys to the agent as
    // prompt-history navigation. One event per line, one line per cell height,
    // so the text tracks the finger; a flick keeps coasting with momentum.
    const SCROLL_FRICTION = 0.997; // velocity kept per millisecond of coasting
    const SCROLL_MIN_VELOCITY = 0.05; // px/ms below which coasting stops
    let scrollRemainder = 0;
    let scrollSamples = [];
    let momentumFrame = null;
    function lineHeight(term) {
      const screen = term.element && term.element.querySelector('.xterm-screen');
      const height = screen ? screen.getBoundingClientRect().height / term.rows : 0;
      return Math.max(8, height || 16);
    }
    // px > 0 (finger moving down) scrolls up into history.
    function scrollPixels(px) {
      const term = terminal();
      if (!term || typeof term.input !== 'function') return;
      scrollRemainder += px;
      const step = lineHeight(term);
      const lines = Math.trunc(scrollRemainder / step);
      if (!lines) return;
      scrollRemainder -= lines * step;
      // Point at mid-screen: Codex ignores the wheel over its pinned prompt
      // header (top row) and over its input box (bottom rows).
      const at = Math.ceil(term.cols / 2) + ';' + Math.ceil(term.rows / 2);
      const seq = '\x1b[<' + (lines > 0 ? 80 : 81) + ';' + at + 'M';
      term.input(seq.repeat(Math.min(Math.abs(lines), 200)), false);
    }
    function stopMomentum() {
      if (momentumFrame !== null && iframe.contentWindow) iframe.contentWindow.cancelAnimationFrame(momentumFrame);
      momentumFrame = null;
    }
    function startMomentum(velocity) {
      const view = iframe.contentWindow;
      if (!view) return;
      let last = view.performance.now();
      function frame(now) {
        const dt = Math.min(now - last, 50);
        last = now;
        velocity *= Math.pow(SCROLL_FRICTION, dt);
        if (Math.abs(velocity) < SCROLL_MIN_VELOCITY) { momentumFrame = null; return; }
        scrollPixels(velocity * dt);
        momentumFrame = view.requestAnimationFrame(frame);
      }
      momentumFrame = view.requestAnimationFrame(frame);
    }
    function startScrollTouch(event) {
      stopMomentum();
      scrollRemainder = 0;
      scrollSamples = [];
      scrollY = event.touches.length === 1 ? event.touches[0].clientY : null;
    }
    function handleScrollTouch(event) {
      if (scrollY === null || event.touches.length !== 1) return;
      const y = event.touches[0].clientY;
      const now = event.timeStamp;
      scrollSamples.push({ y, t: now });
      while (scrollSamples.length && now - scrollSamples[0].t > 100) scrollSamples.shift();
      scrollPixels(y - scrollY);
      scrollY = y;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    function endScrollTouch() {
      if (scrollY !== null && scrollSamples.length > 1) {
        const first = scrollSamples[0];
        const last = scrollSamples[scrollSamples.length - 1];
        const dt = last.t - first.t;
        const velocity = dt > 0 ? (last.y - first.y) / dt : 0;
        if (Math.abs(velocity) > 0.3) startMomentum(velocity);
      }
      scrollY = null;
      scrollSamples = [];
    }
    function onStart(e) {
      if (selecting) handleSelectionTouch(e, false);
      else startScrollTouch(e);
    }
    function onMove(e) { if (selecting) handleSelectionTouch(e, false); else handleScrollTouch(e); }
    function onEnd(e) { if (selecting) handleSelectionTouch(e, true); else endScrollTouch(); }
    function onCancel() { if (selecting) setSelecting(false); else endScrollTouch(); }

    function detach() {
      stopMomentum();
      if (!doc) return;
      doc.removeEventListener('touchstart', onStart, true);
      doc.removeEventListener('touchmove', onMove, true);
      doc.removeEventListener('touchend', onEnd, true);
      doc.removeEventListener('touchcancel', onCancel, true);
      doc.removeEventListener('keydown', onCtrlKeydown, true);
      doc.removeEventListener('input', onCtrlInput, true);
      ['compositionstart', 'compositionupdate', 'compositionend'].forEach((t) => doc.removeEventListener(t, onCtrlComposition, true));
      doc = null;
    }
    function attach() {
      try {
        const next = iframe.contentDocument;
        if (!next || next === doc) return;
        detach();
        doc = next;
        // iOS zooms the page into a focused field whose text is under 16px, and
        // stays zoomed; xterm's hidden input is such a field.
        const style = doc.createElement('style');
        style.textContent = '.xterm-helper-textarea { font-size: 16px !important; }';
        (doc.head || doc.documentElement).append(style);
        const opts = { capture: true, passive: false };
        doc.addEventListener('touchstart', onStart, opts);
        doc.addEventListener('touchmove', onMove, opts);
        doc.addEventListener('touchend', onEnd, opts);
        doc.addEventListener('touchcancel', onCancel, { capture: true });
        doc.addEventListener('keydown', onCtrlKeydown, true);
        doc.addEventListener('input', onCtrlInput, true);
        ['compositionstart', 'compositionupdate', 'compositionend'].forEach((t) => doc.addEventListener(t, onCtrlComposition, true));
      } catch { /* iframe not ready */ }
    }

    const URL_START = /^\s*https?:\/\//i;
    function terminalText(term) {
      const selected = term.getSelection();
      if (selected) {
        // A URL selected across terminal rows can contain line breaks.
        return URL_START.test(selected) ? selected.replace(/\s+/g, '') : selected;
      }
      const buffer = term.buffer.active;
      const lines = [];
      const end = Math.min(buffer.length, buffer.viewportY + term.rows);
      for (let row = buffer.viewportY; row < end; row += 1) {
        const line = buffer.getLine(row);
        lines.push(line ? line.translateToString(true) : '');
      }
      while (lines.length && !lines[lines.length - 1]) lines.pop();
      return lines.join('\n');
    }
    // The selected URL, else the last URL anywhere in the buffer (Agent UI's
    // latestUrl). tmux redraws a long URL as separate full-width rows whose
    // isWrapped flag is false, so a URL reaching the row edge is joined too.
    function latestUrl(term) {
      const selected = term.getSelection();
      if (selected && URL_START.test(selected)) return selected.replace(/\s+/g, '');
      const buffer = term.buffer.active;
      let latest = null;
      for (let row = 0; row < buffer.length; row += 1) {
        const line = buffer.getLine(row);
        if (!line) continue;
        const text = line.translateToString(true);
        const urls = /https?:\/\/[^\s<>"']+/gi;
        let match;
        while ((match = urls.exec(text))) {
          let url = match[0];
          let part = text;
          let nextRow = row + 1;
          const atEnd = match.index + url.length === text.length;
          while (atEnd && nextRow < buffer.length) {
            const nextLine = buffer.getLine(nextRow);
            if (!nextLine) break;
            const nextText = nextLine.translateToString(true);
            if (!(nextLine.isWrapped || part.length >= term.cols) ||
                !/^[^\s<>"']+$/.test(nextText) || URL_START.test(nextText)) break;
            url += nextText;
            part = nextText;
            nextRow += 1;
          }
          latest = url.replace(/[.,;:!?)]*$/, '');
        }
      }
      return latest;
    }
    // Synchronous so window.open stays inside the click's user activation.
    function openUrl() {
      const term = terminal();
      if (!term) return 'Not ready';
      const url = latestUrl(term);
      if (!url) return 'No URL';
      window.open(url, '_blank', 'noopener,noreferrer');
      return null;
    }
    function legacyCopy(text) {
      const field = el('textarea', { value: text, readOnly: false });
      Object.assign(field.style, { position: 'fixed', top: '0', left: '0', opacity: '0' });
      document.body.appendChild(field);
      field.contentEditable = 'true';
      const range = document.createRange();
      range.selectNodeContents(field);
      const selection = window.getSelection();
      if (selection) { selection.removeAllRanges(); selection.addRange(range); }
      field.setSelectionRange(0, text.length);
      let copied = false;
      try { copied = document.execCommand('copy'); } catch { copied = false; }
      if (selection) selection.removeAllRanges();
      field.remove();
      return copied;
    }
    async function copy() {
      const term = terminal();
      if (!term) return 'Not ready';
      const text = terminalText(term);
      if (!text) { term.focus(); return 'Empty'; }
      try {
        if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        } else if (!legacyCopy(text)) {
          window.prompt('Copy the terminal text:', text);
        }
      } catch {
        if (!legacyCopy(text)) window.prompt('Copy the terminal text:', text);
      }
      term.focus();
      return 'Copied!';
    }
    async function paste() {
      const term = terminal();
      if (!term) return 'Not ready';
      let text;
      try {
        text = window.isSecureContext && navigator.clipboard && navigator.clipboard.readText
          ? await navigator.clipboard.readText()
          : window.prompt('Paste clipboard text into the terminal:');
      } catch {
        text = window.prompt('Paste clipboard text into the terminal:');
      }
      if (text === null) { term.focus(); return 'Cancelled'; }
      term.paste(text);
      term.focus();
      return 'Pasted!';
    }

    iframe.addEventListener('load', attach);
    attach();
    return {
      controls: Object.assign(controls, {
        copy, openUrl, paste, pressKey,
        toggleCtrl() { setCtrl(!ctrlArmed); },
        toggleShift() { setShift(!shiftArmed); },
        toggleSelection() {
          const term = terminal();
          if (!term) return 'Not ready';
          term.clearSelection();
          setSelecting(!selecting);
          return null;
        },
      }),
      cleanup() {
        iframe.removeEventListener('load', attach);
        detach();
        if (selecting) setSelecting(false);
        setCtrl(false);
        setShift(false);
      },
    };
  }

  function keyBar(controls, className) {
    const btn = (label, onClick, aria) => {
      const b = el('button', { type: 'button', textContent: label });
      if (aria) b.setAttribute('aria-label', aria);
      b.addEventListener('click', onClick);
      return b;
    };
    // Shows an action's result on its button for a moment (disabled meanwhile).
    const flash = async (b, action, original) => {
      const result = await action();
      if (!result) return;
      b.textContent = result;
      b.disabled = true;
      window.setTimeout(() => { b.textContent = original; b.disabled = false; }, 1200);
    };
    const select = btn('Select', () => flash(select, controls.toggleSelection, 'Select'));
    select.title = 'Drag across terminal text to select it';
    select.setAttribute('aria-pressed', 'false');
    const copyBtn = btn('Copy', () => flash(copyBtn, controls.copy, 'Copy'));
    copyBtn.title = 'Copy selected text, or the visible terminal';
    const openBtn = btn('Open URL', () => {
      // openUrl is synchronous so window.open keeps the click's user activation.
      const result = controls.openUrl();
      if (result) flash(openBtn, () => result, 'Open URL');
    });
    openBtn.title = 'Open the selected URL, or the latest URL in the terminal';
    const pasteBtn = btn('Paste', () => flash(pasteBtn, controls.paste, 'Paste'));
    pasteBtn.title = 'Paste clipboard text into the terminal';
    const nav = el('nav', { className }, select, copyBtn, openBtn, pasteBtn);
    nav.setAttribute('aria-label', 'Terminal keys');
    const modifier = (label, toggle, aria) => {
      const b = btn(label, toggle, aria);
      b.title = 'Hold ' + label + ' for the next key';
      b.setAttribute('aria-pressed', 'false');
      nav.append(b);
      return (on) => {
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', String(on));
      };
    };
    controls.onCtrlChange = modifier('Ctrl', () => controls.toggleCtrl(), 'Control (applies to next key)');
    controls.onShiftChange = modifier('Shift', () => controls.toggleShift(), 'Shift (applies to next key)');
    [['Esc', 'Escape', 27], ['Tab', 'Tab', 9], ['↑', 'ArrowUp', 38], ['↓', 'ArrowDown', 40],
      ['←', 'ArrowLeft', 37], ['→', 'ArrowRight', 39], ['↵', 'Enter', 13]]
      .forEach(([label, key, code]) => nav.append(btn(label, () => controls.pressKey(key, code), key)));
    nav.append(btn('^C', () => controls.pressKey('c', 67, true), 'Control C'));
    return { nav, select };
  }

  // install + keyBar, with the Select button reflecting drag-to-select mode.
  // className styles the bar (each UI has its own CSS); append nav anywhere.
  function mount(iframe, { className = 'keys' } = {}) {
    let select = null;
    const installed = install(iframe, (on) => {
      if (!select) return;
      select.classList.toggle('active', on);
      select.setAttribute('aria-pressed', String(on));
      select.textContent = on ? 'Drag text' : 'Select';
    });
    const bar = keyBar(installed.controls, className);
    select = bar.select;
    return { nav: bar.nav, controls: installed.controls, cleanup: installed.cleanup };
  }

  // Phone keyboards cover the page instead of resizing it (iOS always, Android
  // Chrome by default), which hides the composer and key bar at the bottom. Pad
  // the full-height host down to the part of the screen still visible, so its
  // flexible iframe shrinks and the controls sit just above the keyboard.
  // Returns a cleanup function.
  function keepAboveKeyboard(host) {
    const viewport = window.visualViewport;
    if (!viewport) return () => {};
    host.style.boxSizing = 'border-box';
    const pad = (side, px) => {
      const value = px > 1 ? Math.round(px) + 'px' : '';
      if (host.style[side] !== value) host.style[side] = value;
    };
    function update() {
      const rect = host.getBoundingClientRect();
      // Undo pinch zoom, which also shrinks the visual viewport.
      const visible = viewport.height * viewport.scale;
      const covered = rect.height > 0 && rect.bottom - visible > 1;
      // The browser may also pan the page up under the keyboard; while zoomed,
      // the pan is the user's own and is left alone.
      const pan = viewport.scale > 1.01 ? 0 : viewport.offsetTop;
      host.classList.toggle('keyboard-open', covered);
      pad('paddingTop', covered ? pan - rect.top : 0);
      pad('paddingBottom', covered ? rect.bottom - pan - visible : 0);
    }
    viewport.addEventListener('resize', update);
    viewport.addEventListener('scroll', update);
    window.addEventListener('scroll', update);
    update();
    return () => {
      viewport.removeEventListener('resize', update);
      viewport.removeEventListener('scroll', update);
      window.removeEventListener('scroll', update);
      host.classList.remove('keyboard-open');
      host.style.paddingTop = '';
      host.style.paddingBottom = '';
    };
  }

  window.AgentTerminal = { install, keyBar, mount, keepAboveKeyboard };
})();
