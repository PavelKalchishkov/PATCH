(() => {
  document.querySelectorAll('[role="tablist"][data-default-tab]').forEach((tablist) => {
    const buttons = [...tablist.querySelectorAll('[data-tab]')];
    if (!buttons.length) return;
    const defaultTab = tablist.dataset.defaultTab;
    const names = new Set(buttons.map((btn) => btn.dataset.tab));
    const panels = [...document.querySelectorAll('[data-tab-panel]')].filter((el) => names.has(el.dataset.tabPanel));
    const actions = [...document.querySelectorAll('[data-tab-action]')].filter((el) => names.has(el.dataset.tabAction));

    function selectTab(name, pushUrl = false, focusTab = false) {
      buttons.forEach((btn) => {
        const active = btn.dataset.tab === name;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
        btn.tabIndex = active ? 0 : -1;
        if (active && focusTab) btn.focus();
      });
      panels.forEach((panel) => { panel.hidden = panel.dataset.tabPanel !== name; });
      actions.forEach((el) => { el.hidden = el.dataset.tabAction !== name; });
      if (pushUrl && history.replaceState) {
        const url = new URL(location.href);
        if (name === defaultTab) url.searchParams.delete('tab');
        else url.searchParams.set('tab', name);
        history.replaceState(null, '', url);
      }
    }

    buttons.forEach((btn, index) => {
      btn.addEventListener('click', () => selectTab(btn.dataset.tab, true));
      btn.addEventListener('keydown', (event) => {
        let targetIndex = null;
        if (event.key === 'ArrowRight') targetIndex = (index + 1) % buttons.length;
        else if (event.key === 'ArrowLeft') targetIndex = (index - 1 + buttons.length) % buttons.length;
        else if (event.key === 'Home') targetIndex = 0;
        else if (event.key === 'End') targetIndex = buttons.length - 1;
        if (targetIndex === null) return;
        event.preventDefault();
        selectTab(buttons[targetIndex].dataset.tab, true, true);
      });
    });

    const initial = new URLSearchParams(location.search).get('tab');
    if (initial && names.has(initial) && initial !== defaultTab) {
      selectTab(initial);
    }
  });
})();
