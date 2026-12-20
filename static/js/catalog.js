(() => {
  const notesEl = document.getElementById('catalog-notes');
  if (notesEl) {
    const NOTES = JSON.parse(notesEl.textContent);
    const form = document.getElementById('price-form');
    if (form) {
      const saveButton = document.getElementById('price-save');
      const status = document.getElementById('price-save-status');
      const inputs = [...form.querySelectorAll('.price-input')];
      const saved = new Map(inputs.map((input) => [input, input.value]));
      let saving = false;

      // A half-typed number can read as empty even though the input is invalid.
      const isDirty = (input) => !input.validity.valid || input.value !== saved.get(input);

      function render() {
        saveButton.disabled = saving || !inputs.some(isDirty) || inputs.some((input) => !input.validity.valid);
        for (const input of inputs) {
          const row = input.closest('tr');
          const note = row.querySelector('.price-note');
          const dirty = isDirty(input);
          let key = input.value ? 'custom' : input.dataset.hasBase ? 'base' : 'none';
          if (!input.validity.valid) key = 'invalid';
          else if (dirty) key = input.value ? 'typing' : 'removing';
          note.textContent = NOTES[key];
          input.classList.toggle('is-unsaved', dirty);
          note.classList.toggle('is-unsaved', dirty);
          row.querySelector('.base-price').classList.toggle('is-replaced', input.value !== '');
        }
      }

      function showStatus(message) {
        status.textContent = message;
        status.hidden = !message;
      }

      form.addEventListener('submit', (event) => event.preventDefault());
      form.addEventListener('input', () => {
        if (!saving) showStatus('');
        render();
      });

      saveButton.addEventListener('click', async () => {
        if (saveButton.disabled) return;
        const changes = inputs.filter(isDirty).map((input) => [input, input.value]);
        const body = new FormData();
        body.set('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
        for (const [input, value] of changes) body.set(input.name, value);

        saving = true;
        render();
        showStatus(NOTES.saving);
        try {
          const response = await fetch(location.pathname, {
            method: 'POST',
            body,
            headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'},
          });
          const contentType = response.headers.get('content-type') || '';
          const isJson = contentType.includes('application/json');
          if (response.redirected || response.status === 401 || response.status === 403 || !isJson) {
            throw new Error(NOTES.sessionExpired);
          }
          const result = await response.json();
          if (!response.ok) throw new Error(result.error || NOTES.failed);
          for (const [input, value] of changes) saved.set(input, value);
          showStatus(inputs.some(isDirty) ? '' : NOTES.saved);
        } catch (error) {
          showStatus(error instanceof TypeError ? NOTES.failed : error.message);
        } finally {
          saving = false;
          render();
        }
      });

      window.addEventListener('beforeunload', (event) => {
        if (!saving && !inputs.some(isDirty)) return;
        event.preventDefault();
        event.returnValue = true;
      });
      render();
    }
  }

  document.getElementById('price-book-filter')?.addEventListener('change', (event) => {
    const selected = event.target.value;
    document.querySelectorAll('.price-book-table tbody tr').forEach((tr) => {
      tr.hidden = Boolean(selected && tr.dataset.category !== selected);
    });
  });
})();
