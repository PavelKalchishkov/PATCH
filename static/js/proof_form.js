(() => {
  const form = document.getElementById('proof-form');
  if (!form) return;
  const $ = (id) => document.getElementById(id);
  const input = $('id_photo');
  const preview = $('proof-preview');
  const error = $('photo-error');
  const camera = $('proof-camera');
  const video = $('proof-video');
  const capture = $('capture-photo');
  const messages = {
    camera: form.dataset.cameraError || '',
    missing: form.dataset.missingError || '',
  };
  let stream = null;

  function showError(text) {
    error.replaceChildren(Object.assign(document.createElement('li'), {textContent: text || ''}));
    error.hidden = !text;
  }
  function closeCamera() {
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
    camera.hidden = true;
    capture.disabled = true;
  }
  function showPreview() {
    const file = input.files[0];
    if (preview.src) URL.revokeObjectURL(preview.src);
    preview.hidden = !file;
    if (file) {
      preview.src = URL.createObjectURL(file);
      showError('');
    }
  }

  $('upload-photo').addEventListener('click', () => { closeCamera(); input.click(); });
  input.addEventListener('change', showPreview);

  $('take-photo').addEventListener('click', async () => {
    closeCamera();
    showError('');
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: {facingMode: {ideal: 'environment'}, width: {ideal: 1920}, height: {ideal: 1080}},
      });
      camera.hidden = false;
      preview.hidden = true;
      video.srcObject = stream;
      await video.play();
      capture.disabled = false;
    } catch (err) {
      closeCamera();
      showError(messages.camera);
    }
  });
  $('close-camera').addEventListener('click', () => { closeCamera(); showPreview(); });

  capture.addEventListener('click', () => {
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    canvas.toBlob((blob) => {
      if (!blob) {
        closeCamera();
        showError(messages.missing);
        return;
      }
      const transfer = new DataTransfer();
      transfer.items.add(new File([blob], 'finished.jpg', {type: 'image/jpeg'}));
      input.files = transfer.files;
      closeCamera();
      showPreview();
    }, 'image/jpeg', 0.9);
  });

  form.addEventListener('submit', (event) => {
    if (input.files.length) return;
    event.preventDefault();
    showError(messages.missing);
  });
  window.addEventListener('pagehide', closeCamera);
})();
