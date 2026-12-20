(() => {
  document.getElementById('add-entry-row')?.addEventListener('click', () => {
    const tpl = document.getElementById('entry-row-tpl');
    if (tpl) document.getElementById('entry-rows').appendChild(tpl.content.cloneNode(true));
  });
  document.getElementById('add-custom-row')?.addEventListener('click', () => {
    const tpl = document.getElementById('custom-row-tpl');
    if (tpl) document.getElementById('custom-rows').appendChild(tpl.content.cloneNode(true));
  });
  document.getElementById('boq-form')?.addEventListener('click', (event) => {
    const btn = event.target.closest('.boq-remove');
    if (!btn) return;
    const row = btn.closest('.boq-row, .boq-custom-row');
    const list = row.parentElement;
    if (list.children.length > 1) {
      row.remove();
    } else {
      row.querySelectorAll('input').forEach((el) => { el.value = ''; });
      row.querySelectorAll('select').forEach((el) => { el.selectedIndex = 0; });
    }
  });
})();
