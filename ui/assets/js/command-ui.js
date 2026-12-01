(function () {
  'use strict';

  const COMPONENT_ICONS = {rw: 'wheel', torquer: 'magnet', css: 'sun', radio: 'link', eps: 'battery'};
  const STATUS_LABELS = {sent: 'Sent', rejected: 'Rejected', failed: 'Failed', skipped: 'Skipped'};

  function matches(query, ...fields) {
    const q = query.trim().toLowerCase();
    return !q || fields.some((f) => (f || '').toLowerCase().includes(q));
  }

  function searchHandler(component, stateKey) {
    return (e) => {
      const {id, value, selectionStart, selectionEnd} = e.target;
      component.setState({[stateKey]: value});
      const input = document.getElementById(id);
      if (input) {
        input.focus();
        input.setSelectionRange(selectionStart, selectionEnd);
      }
    };
  }

  function rerenderKeepingFocus(update) {
    setTimeout(() => {
      const el = document.activeElement;
      const id = el && el.id;
      const range = el && el.tagName === 'INPUT' ? [el.selectionStart, el.selectionEnd] : null;
      update();
      const next = id && document.getElementById(id);
      if (!next) return;
      next.focus();
      if (range && next.setSelectionRange) {
        try { next.setSelectionRange(range[0], range[1]); } catch (e) { /* not a text input */ }
      }
    }, 0);
  }

  function componentIcon(key) {
    return COMPONENT_ICONS[key] ? 'i i-' + COMPONENT_ICONS[key] : 'i-slot';
  }

  function hasIcon(key) {
    return !!COMPONENT_ICONS[key];
  }

  function valuesText(values) {
    return Object.entries(values || {}).map(([k, v]) => `${k}=${v}`).join(', ') || 'defaults';
  }

  window.COS3 = window.COS3 || {};
  window.COS3.commandUi = {STATUS_LABELS, matches, searchHandler, rerenderKeepingFocus, componentIcon, hasIcon, valuesText};
})();
