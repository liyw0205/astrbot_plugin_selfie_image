    /* Unified dialog focus, dark theme, touch accessibility and save feedback.
     * Standalone module: never alters plugin business configuration. */
    const DIALOG_FOCUS_STACK = [];
    const FOCUSABLE_SELECTOR = [
      'a[href]', 'button:not(:disabled)', 'input:not(:disabled):not([type="hidden"])',
      'select:not(:disabled)', 'textarea:not(:disabled)', '[tabindex]:not([tabindex="-1"])',
    ].join(',');
    function dialogFocusable(modal) {
      return [...modal.querySelectorAll(FOCUSABLE_SELECTOR)].filter(el => {
        if (el.closest('[hidden]') || el.closest('[inert]')) return false;
        const style = getComputedStyle(el);
        return style.display !== 'none' && style.visibility !== 'hidden';
      });
    }
    function topVisibleModal() {
      const open = [...document.querySelectorAll('.modal-mask.show')].filter(el => getComputedStyle(el).display !== 'none');
      if (!open.length) return null;
      const rank = el => parseInt(getComputedStyle(el).zIndex || '50', 10) || 50;
      open.sort((a, b) => rank(a) - rank(b) || [...document.querySelectorAll('.modal-mask')].indexOf(a) - [...document.querySelectorAll('.modal-mask')].indexOf(b));
      return open.at(-1);
    }
    function syncDialogAccessibility() {
      const top = topVisibleModal();
      for (const modal of document.querySelectorAll('.modal-mask')) {
        const isOpen = modal.classList.contains('show') && modal === top;
        modal.setAttribute('aria-modal', String(isOpen));
        if (!modal.hasAttribute('role') && !modal.querySelector(':scope > [role="dialog"]')) modal.setAttribute('role', 'dialog');
        if (isOpen && modal.id === 'channelModal' && !modal.hasAttribute('aria-label')) {
          modal.setAttribute('aria-label', modal.querySelector('h3, .modal-head h3, .modal-title')?.textContent?.trim() || '编辑渠道');
        }
      }
      for (const el of document.querySelectorAll('body > *')) {
        if (el.matches('script, style, .toast-wrap')) continue;
        const shouldInert = Boolean(top && !el.contains(top) && !el.matches('.modal-mask'));
        if (shouldInert && !el.inert) { el.inert = true; el.dataset.dialogInert = '1'; }
        else if (!shouldInert && el.dataset.dialogInert === '1') { el.inert = false; delete el.dataset.dialogInert; }
      }
    }
    function activateDialog(modal) {
      if (!modal || !modal.classList.contains('show')) return;
      const existing = DIALOG_FOCUS_STACK.findIndex(item => item.modal === modal);
      if (existing >= 0) return;
      const active = document.activeElement;
      DIALOG_FOCUS_STACK.push({modal, returnFocus: active && active !== document.body ? active : null});
      syncDialogAccessibility();
      const currentFocus = document.activeElement;
      const dialogEl = modal.querySelector('[role="dialog"]') || modal;
      if (dialogEl && dialogEl !== modal && currentFocus && dialogEl.contains(currentFocus)) return;
      if (currentFocus && modal.contains(currentFocus)) return;
      const coarse = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
      const preferred = modal.querySelector('[autofocus]') || (!coarse && modal.querySelector('input:not([type="hidden"]):not(:disabled)')) || modal.querySelector('.modal-head button:not(:disabled), .modal-close') || dialogEl || modal;
      if (preferred && preferred.tabIndex < 0) preferred.setAttribute('tabindex', '-1');
      preferred.focus?.({preventScroll: true});
    }
    function deactivateDialog(modal) {
      const idx = DIALOG_FOCUS_STACK.findIndex(item => item.modal === modal);
      const entry = idx >= 0 ? DIALOG_FOCUS_STACK.splice(idx, 1)[0] : null;
      syncDialogAccessibility();
      if (!topVisibleModal() && entry?.returnFocus?.isConnected) {
        try { entry.returnFocus.focus({preventScroll: true}); } catch (_) {}
      } else if (topVisibleModal()) {
        const other = DIALOG_FOCUS_STACK.filter(item => item.modal.classList.contains('show')).at(-1);
        if (other && !other.modal.contains(document.activeElement)) {
          const target = dialogFocusable(other.modal)[0];
          target?.focus?.({preventScroll: true});
        }
      }
    }
    document.addEventListener('keydown', event => {
      const modal = topVisibleModal();
      if (!modal) return;
      if (event.key === 'Escape') {
        const pickerOpen = typeof SELECT_PICKER !== 'undefined' && Boolean(SELECT_PICKER);
        if (pickerOpen || modal.id === 'confirmModal' || modal.id === 'metricAlertSettingsModal') return; // own handlers
        event.preventDefault();
        event.stopImmediatePropagation();
        const closeBtn = modal.querySelector('.modal-close, [data-modal-close], .modal-head button, .modal-actions button.secondary');
        if (closeBtn && closeBtn.id !== 'selectPickerClose') closeBtn.click();
        else modal.classList.remove('show');
        if (!modal.classList.contains('show')) deactivateDialog(modal);
        return;
      }
      if (event.key !== 'Tab') return;
      if (typeof SELECT_PICKER !== 'undefined' && SELECT_PICKER && modal.id === 'selectPickerModal') return; // picker handles own Tab
      const focusable = dialogFocusable(modal);
      if (!focusable.length) { event.preventDefault(); modal.focus(); return; }
      const first = focusable[0], last = focusable.at(-1);
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !modal.contains(active))) {
        event.preventDefault(); last.focus({preventScroll: true});
      } else if (!event.shiftKey && (active === last || !modal.contains(active))) {
        event.preventDefault(); first.focus({preventScroll: true});
      }
    }, true);

    function currentDarkPreference() {
      const saved = safeStorageGet('selfieDashboardTheme');
      if (saved === 'dark' || saved === 'light') return saved;
      return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }
    function applyDashboardTheme(theme) {
      const value = theme === 'dark' ? 'dark' : 'light';
      document.documentElement.dataset.theme = value;
      document.documentElement.style.colorScheme = value;
      let metaTheme = document.querySelector('meta[name="theme-color"]');
      if (!metaTheme) {
        metaTheme = document.createElement('meta');
        metaTheme.setAttribute('name', 'theme-color');
        document.head.appendChild(metaTheme);
      }
      metaTheme.setAttribute('content', value === 'dark' ? '#141920' : '#f6f8fb');
      safeStorageSet('selfieDashboardTheme', value);
      const btn = document.getElementById('dashboardThemeToggle');
      if (btn) {
        btn.textContent = value === 'dark' ? '浅色' : '深色';
        btn.setAttribute('aria-label', value === 'dark' ? '切换为浅色模式' : '切换为深色模式');
        btn.setAttribute('aria-pressed', String(value === 'dark'));
      }
    }
    function toggleDashboardTheme() {
      applyDashboardTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
      showToast(document.documentElement.dataset.theme === 'dark' ? '已切换为深色模式' : '已切换为浅色模式', 'ok', {duration: 1800});
    }
    function installDashboardThemeToggle() {
      if (document.getElementById('dashboardThemeToggle')) return;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'dashboardThemeToggle';
      btn.className = 'secondary dashboard-theme-toggle';
      btn.onclick = toggleDashboardTheme;
      const target = document.querySelector('header.app-shell .header-actions') || document.querySelector('header.app-shell') || document.body;
      target.appendChild(btn);
      applyDashboardTheme(currentDarkPreference());
    }
    applyDashboardTheme(currentDarkPreference());

    function observeDashboardDialogsAndTables() {
      installDashboardThemeToggle();
      document.body.classList.toggle('dark-theme-ready', true);
      for (const table of document.querySelectorAll('table')) {
        if (table.closest('.table-scroll, .responsive-table')) continue;
        const wrap = document.createElement('div');
        wrap.className = 'table-scroll';
        table.parentNode.insertBefore(wrap, table);
        wrap.appendChild(table);
      }
      const observer = new MutationObserver(mutations => {
        let dirty = false;
        for (const mutation of mutations) {
          for (const node of mutation.addedNodes) {
            if (node.nodeType !== 1) continue;
            if (node.matches?.('table')) dirty = true;
            if (node.querySelector?.('table')) dirty = true;
          }
          if (mutation.type === 'attributes' && mutation.attributeName === 'class' && mutation.target.classList?.contains('modal-mask')) {
            const target = mutation.target;
            if (target.classList.contains('show')) activateDialog(target);
            else deactivateDialog(target);
          }
        }
        if (dirty) {
          for (const table of document.querySelectorAll('table')) {
            if (table.closest('.table-scroll')) continue;
            const wrap = document.createElement('div');
            wrap.className = 'table-scroll';
            table.parentNode.insertBefore(wrap, table);
            wrap.appendChild(table);
          }
        }
      });
      observer.observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ['class']});
      for (const modal of document.querySelectorAll('.modal-mask.show')) activateDialog(modal);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', observeDashboardDialogsAndTables, {once: true});
    else observeDashboardDialogsAndTables();
