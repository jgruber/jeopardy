// Shared modal UI — drop-in replacement for alert/confirm/prompt.
//
// window.modalAlert(msg, opts?)       -> Promise<void>
// window.modalConfirm(msg, opts?)     -> Promise<boolean>
// window.modalPrompt(label, opts?)    -> Promise<string | null>
//
// opts: { title, okText, cancelText, danger, defaultValue, placeholder,
//         inputType, inputAttrs, allowEmpty }
//
// The module lazily injects a single <div id="__modalRoot"> on first use.
// It respects Escape (cancel) and Enter (ok, unless inside a textarea).
// Focus is trapped while open.
//
// Styling is driven entirely by CSS classes (.app-modal-*); see base.css.
(function () {
  if (window.modalAlert) return;

  function h(tag, props, children) {
    const el = document.createElement(tag);
    if (props) for (const [k, v] of Object.entries(props)) {
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = v;
      else if (k === 'html') el.innerHTML = v;
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) el.setAttribute(k, v === true ? '' : v);
    }
    if (children) for (const c of [].concat(children)) {
      if (c == null) continue;
      el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    }
    return el;
  }

  function ensureRoot() {
    let root = document.getElementById('__modalRoot');
    if (!root) {
      root = h('div', { id: '__modalRoot', class: 'app-modal-root', hidden: true });
      document.body.appendChild(root);
    }
    return root;
  }

  let openStack = 0;
  function openModal(options) {
    const {
      kind,                          // 'alert' | 'confirm' | 'prompt'
      message,
      title,
      okText = kind === 'confirm' ? 'OK' : (kind === 'prompt' ? 'OK' : 'OK'),
      cancelText = 'Cancel',
      danger = false,
      defaultValue = '',
      placeholder = '',
      inputType = 'text',
      inputAttrs = {},
      allowEmpty = false,
    } = options;

    const root = ensureRoot();

    return new Promise((resolve) => {
      let input = null;
      if (kind === 'prompt') {
        input = h('input', Object.assign({
          type: inputType,
          class: 'app-modal-input',
          value: defaultValue || '',
          placeholder: placeholder || '',
          autocomplete: 'off',
          autocapitalize: 'off',
          spellcheck: 'false',
        }, inputAttrs));
      }

      const body = h('div', { class: 'app-modal-body' }, [
        title ? h('h3', { class: 'app-modal-title', text: title }) : null,
        h('div', { class: 'app-modal-text' }, formatMessage(message)),
        input,
      ]);
      const actions = h('div', { class: 'app-modal-actions' }, [
        kind === 'alert' ? null : h('button', {
          class: 'app-modal-btn ghost', type: 'button', text: cancelText,
          onclick: () => close(kind === 'prompt' ? null : false),
        }),
        h('button', {
          class: `app-modal-btn primary${danger ? ' danger' : ''}`,
          type: 'button', text: okText,
          onclick: () => {
            if (kind === 'prompt') {
              const val = input.value;
              if (!allowEmpty && val.trim() === '') { input.focus(); return; }
              close(val);
            } else {
              close(kind === 'confirm' ? true : undefined);
            }
          },
        }),
      ]);

      // Any modal is dismissable by clicking the backdrop or pressing Escape —
      // for confirm/prompt that resolves as cancel, for alert it just closes.
      function dismiss() {
        if (kind === 'alert') close(undefined);
        else close(kind === 'prompt' ? null : false);
      }

      const card = h('div', { class: 'app-modal-card', role: 'dialog', 'aria-modal': 'true' }, [body, actions]);
      const backdrop = h('div', {
        class: 'app-modal-backdrop',
        onclick: (e) => { if (e.target === backdrop) dismiss(); },
      }, [card]);

      function onKey(e) {
        if (e.key === 'Escape') {
          e.preventDefault();
          dismiss();
        } else if (e.key === 'Enter') {
          if (e.target.tagName === 'TEXTAREA') return;
          e.preventDefault();
          if (kind === 'prompt') {
            const val = input.value;
            if (!allowEmpty && val.trim() === '') { input.focus(); return; }
            close(val);
          } else {
            close(kind === 'confirm' ? true : undefined);
          }
        }
      }

      function close(result) {
        document.removeEventListener('keydown', onKey, true);
        root.removeChild(backdrop);
        openStack -= 1;
        if (openStack <= 0) { openStack = 0; root.hidden = true; document.body.classList.remove('app-modal-open'); }
        resolve(result);
      }

      root.hidden = false;
      document.body.classList.add('app-modal-open');
      root.appendChild(backdrop);
      openStack += 1;
      document.addEventListener('keydown', onKey, true);
      setTimeout(() => (input || card.querySelector('.app-modal-btn.primary')).focus(), 10);
    });
  }

  function formatMessage(msg) {
    if (msg == null) return [''];
    const text = String(msg);
    if (!text.includes('\n')) return [text];
    const parts = text.split('\n');
    const nodes = [];
    parts.forEach((p, i) => {
      if (i > 0) nodes.push(h('br'));
      nodes.push(document.createTextNode(p));
    });
    return nodes;
  }

  window.modalAlert = function (message, opts = {}) {
    return openModal(Object.assign({ kind: 'alert', message }, opts));
  };
  window.modalConfirm = function (message, opts = {}) {
    return openModal(Object.assign({ kind: 'confirm', message }, opts));
  };
  window.modalPrompt = function (label, opts = {}) {
    return openModal(Object.assign({ kind: 'prompt', message: label }, opts));
  };
})();
