(() => {
  // Show "Save" only once the role picker actually differs from the saved role,
  // and confirm before handing out the powerful roles.
  document.querySelectorAll('.role-form').forEach((form) => {
    const select = form.querySelector('select');
    const save = form.querySelector('button');
    const promptTemplate = form.dataset.confirmRole || '';
    if (!select || !save) return;
    select.addEventListener('change', () => {
      save.hidden = select.value === select.dataset.current;
    });
    form.addEventListener('submit', (event) => {
      const label = select.options[select.selectedIndex].text;
      if (promptTemplate && !window.confirm(promptTemplate.replace('{role}', label))) {
        event.preventDefault();
      }
    });
  });
})();
