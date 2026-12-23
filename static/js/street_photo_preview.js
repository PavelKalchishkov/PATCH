(() => {
  const preview = document.getElementById('street-photo-preview');
  if (!preview || typeof preview.showModal !== 'function') return;
  const image = preview.querySelector('img');
  const status = preview.querySelector('.street-photo-status');

  function setStatus(message, isError = false) {
    status.textContent = message || '';
    status.classList.toggle('is-error', isError);
    status.hidden = !message;
  }

  image.addEventListener('load', () => {
    setStatus('');
    image.hidden = false;
    if (image.naturalHeight) {
      image.style.setProperty('--preview-photo-ratio', image.naturalWidth / image.naturalHeight);
    }
  });
  image.addEventListener('error', () => {
    if (!preview.open || !image.getAttribute('src')) return;
    image.hidden = true;
    setStatus(preview.dataset.error, true);
  });
  document.addEventListener('click', (event) => {
    const link = event.target.closest('.street-photo-link');
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    image.style.removeProperty('--preview-photo-ratio');
    image.hidden = true;
    setStatus(preview.dataset.loading);
    image.src = link.href;
    preview.showModal();
  });
  preview.addEventListener('click', (event) => {
    if (event.target === preview) preview.close();
  });
  preview.addEventListener('close', () => {
    if (!preview.open) {
      image.removeAttribute('src');
      image.hidden = false;
      setStatus('');
    }
  });
})();
