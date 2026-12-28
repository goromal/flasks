// Password field shared by the agent companions (Assistant, Budget, Folio).
// iOS Safari offers to save a password whenever a form is submitted or a field
// looks secret (type="password" or a CSS -webkit-text-security mask). So this
// is a plain text field that only ever shows dots while the typed value lives
// in input.secret. Post it with fetch, and keep the field out of any <form>.
(function () {
  const ATTRS = {
    type: 'text', autocomplete: 'off', autocapitalize: 'off', autocorrect: 'off', spellcheck: 'false',
    'data-1p-ignore': 'true', 'data-lpignore': 'true', 'data-bwignore': 'true', 'data-form-type': 'other',
  };

  // Turns an <input> into a password field; read the typed value from input.secret.
  function mask(input) {
    Object.entries(ATTRS).forEach(([k, v]) => input.setAttribute(k, v));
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
  }

  window.AgentSecret = { mask };
})();
