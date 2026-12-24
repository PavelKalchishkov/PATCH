(() => {
  // Highlight the nav link for the current page.
  document.querySelectorAll('.nav a, .account-menu-links a').forEach((a) => {
    if (a.pathname === window.location.pathname) {
      a.classList.add('active');
      a.setAttribute('aria-current', 'page');
    }
  });

  // Phone menu: the button opens and closes it; Escape, a tap outside or a link tap closes it.
  const bar = document.querySelector('.topbar');
  const toggle = bar?.querySelector('.menu-toggle');
  const accountMenu = bar?.querySelector('.account-menu');
  if (bar && toggle) {
    const setOpen = (open) => {
      bar.classList.toggle('menu-open', open);
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (!open && accountMenu) accountMenu.open = false;
    };
    toggle.addEventListener('click', () => setOpen(!bar.classList.contains('menu-open')));
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      const openExport = document.querySelector('.export-menu[open]');
      if (openExport) {
        openExport.open = false;
        openExport.querySelector('summary')?.focus();
      } else if (accountMenu?.open) {
        accountMenu.open = false;
        accountMenu.querySelector('summary')?.focus();
      } else if (bar.classList.contains('menu-open')) {
        setOpen(false);
        toggle.focus();
      }
    });
    document.addEventListener('click', (event) => {
      if (accountMenu?.open && !accountMenu.contains(event.target)) accountMenu.open = false;
      if (bar.classList.contains('menu-open') && !bar.contains(event.target)) setOpen(false);
    });
    bar.querySelectorAll('.site-menu a').forEach((link) => link.addEventListener('click', () => setOpen(false)));
    // Back on a wide screen, the menu is always shown, so drop the "open" state.
    window.matchMedia('(min-width: 861px)').addEventListener('change', (event) => { if (event.matches) setOpen(false); });
  } else {
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      const openExport = document.querySelector('.export-menu[open]');
      if (openExport) {
        openExport.open = false;
        openExport.querySelector('summary')?.focus();
      }
    });
  }

  // Make every row in a .click-row table open its link, not just the link text.
  function rowLink(event) {
    const row = event.target.closest('tr.click-row');
    if (!row || event.target.closest('a, button, input, select, textarea, label, form')) return null;
    if (window.getSelection && String(window.getSelection())) return null;
    return row.querySelector('a.row-cover');
  }
  document.addEventListener('click', (event) => {
    document.querySelectorAll('.export-menu[open]').forEach((menu) => {
      if (!menu.contains(event.target) || event.target.closest('.export-menu-links a')) {
        menu.open = false;
      }
    });
    const backBtn = event.target.closest('[data-history-back]');
    if (backBtn) {
      event.preventDefault();
      window.history.back();
      return;
    }
    const link = rowLink(event);
    if (!link) return;
    if (event.ctrlKey || event.metaKey || event.shiftKey) {
      window.open(link.href, '_blank', 'noopener,noreferrer');
    } else {
      window.location.href = link.href;
    }
  });
  document.addEventListener('auxclick', (event) => {
    const link = event.button === 1 && rowLink(event);
    if (link) window.open(link.href, '_blank', 'noopener,noreferrer');
  });

  // Declarative confirmation dialogs for forms instead of inline onsubmit handlers.
  document.addEventListener('submit', (event) => {
    const form = event.target.closest('form[data-confirm]');
    if (!form) return;
    if (!window.confirm(form.dataset.confirm)) {
      event.preventDefault();
    }
  });
})();
