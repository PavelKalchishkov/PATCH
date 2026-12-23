(() => {
  const cfgEl = document.getElementById('submit-report-config');
  if (!cfgEl) return;
  const config = JSON.parse(cfgEl.textContent);
  const {zonesUrl, geocodeUrl, nearbyUrl, maxPhotoAgeMs, blocked, text: T} = config;

  if (blocked) {
    const map = L.map('picker').setView([43.84, 25.96], 12);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);
    fetch(zonesUrl).then((r) => r.json()).then((data) => PatchZones.draw(map, data)).catch(() => {});
    return;
  }

  const FRESH_FIX_MS = 30 * 1000;
  const USABLE_FIX_MS = 2 * 60 * 1000;
  const MAX_PHOTO_SIDE = 2048;

  const $ = (id) => document.getElementById(id);
  const video = $('camera-video'), photo = $('camera-photo'), cameraStatus = $('camera-status');
  const shutter = $('camera-shutter'), retake = $('camera-retake'), switchBtn = $('camera-switch');
  const locationStatus = $('location-status'), locationText = $('location-text');
  const fileInput = $('id_original_image');
  const lat = $('id_latitude'), lng = $('id_longitude'), accuracy = $('id_location_accuracy'), capturedAt = $('id_captured_at');
  const form = $('report-form'), errorBox = $('form-error'), errorList = $('form-error-list');

  // A photo from an earlier, failed attempt is never kept, so neither is its location.
  [lat, lng, accuracy, capturedAt].forEach((input) => { input.value = ''; });

  // ---- Map: shows where you are; the pin can't be placed by hand ----
  const map = L.map('picker').setView([43.84, 25.96], 13);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);
  let hereMarker = null, accuracyCircle = null, photoMarker = null;

  // ---- Registered zones: shown on the map, with a warning when you're outside them ----
  const zoneNotice = $('zone-notice');
  let zones = null, framedOutside = false;

  function checkZone(fix) {
    if (!zones || !fix) return;
    const here = [fix.coords.latitude, fix.coords.longitude];
    const open = {features: zones.features.filter((f) => !f.properties.reports_closed)};
    const zone = PatchZones.find(open, ...here);
    const closed = !zone && PatchZones.find(zones, ...here);
    const state = zone ? 'inside' : closed ? 'outside' : 'unregistered';
    const text = zone ? T.zoneInside.replace('{zone}', zone.properties.name) : closed ? T.zoneClosed : T.zoneOutside;
    // Only rewrite when it changes, so screen readers aren't told again on every GPS update.
    if (zoneNotice.textContent !== text) zoneNotice.textContent = text;
    zoneNotice.dataset.state = state;
    zoneNotice.hidden = false;
    // The first time you're outside, zoom out far enough to show where the zones are.
    if (!zone && !framedOutside && zones.features.length) {
      framedOutside = true;
      map.fitBounds(L.geoJSON(zones).getBounds().extend(here), { padding: [24, 24], animate: false });
    }
  }

  fetch(zonesUrl)
    .then((r) => { if (!r.ok) throw new Error(); return r.json(); })
    .then((data) => {
      zones = data;
      PatchZones.draw(map, zones);
      checkZone(lastFix);
    })
    .catch(() => {}); // The server still checks the zone when the report is sent.

  function showHere(fix) {
    const ll = [fix.coords.latitude, fix.coords.longitude];
    if (!hereMarker) {
      hereMarker = L.circleMarker(ll, { radius: 7, color: '#fff', weight: 2, fillColor: '#3a63a8', fillOpacity: 1 }).addTo(map);
      accuracyCircle = L.circle(ll, { radius: fix.coords.accuracy, color: '#3a63a8', weight: 1, fillOpacity: 0.08 }).addTo(map);
      map.setView(ll, 17, { animate: false });
    } else {
      hereMarker.setLatLng(ll);
      accuracyCircle.setLatLng(ll).setRadius(fix.coords.accuracy);
    }
  }

  function showPhotoPin(fix, imageUrl) {
    const ll = [fix.coords.latitude, fix.coords.longitude];
    if (hereMarker) { map.removeLayer(hereMarker); hereMarker = null; }
    if (accuracyCircle) accuracyCircle.setLatLng(ll).setRadius(fix.coords.accuracy).setStyle({ color: '#c8693a' });
    else accuracyCircle = L.circle(ll, { radius: fix.coords.accuracy, color: '#c8693a', weight: 1, fillOpacity: 0.08 }).addTo(map);
    const icon = L.divIcon({
      className: 'photo-pin',
      html: `<span style="background-image:url('${imageUrl}')"></span>`,
      iconSize: [58, 66], iconAnchor: [29, 66],
    });
    photoMarker = L.marker(ll, { icon, interactive: false, keyboard: false }).addTo(map);
    map.setView(ll, 17);
  }

  function clearPhotoPin() {
    if (photoMarker) { map.removeLayer(photoMarker); photoMarker = null; }
    if (accuracyCircle) { map.removeLayer(accuracyCircle); accuracyCircle = null; }
  }

  // ---- Location ----
  let lastFix = null, watchId = null, fixWaiters = [];
  function setLocation(state, text) {
    locationStatus.dataset.state = state;
    locationText.textContent = text;
  }
  function metres(fix) { return Math.round(fix.coords.accuracy); }

  function gotFix(fix) {
    lastFix = fix;
    fixWaiters.splice(0).forEach((resolve) => resolve(fix));
    if (!photo.hidden) return;
    showHere(fix);
    checkZone(fix);
    setLocation('ok', T.located.replace('{m}', metres(fix)));
  }

  function startWatching() {
    if (!navigator.geolocation) { setLocation('error', T.locationFailed); return; }
    if (watchId !== null) return;
    setLocation('busy', T.locating);
    watchId = navigator.geolocation.watchPosition(gotFix, (err) => {
      if (err.code === err.PERMISSION_DENIED) {
        setLocation('error', T.locationBlocked);
        fixWaiters.splice(0).forEach((resolve) => resolve(null));
      } else if (!lastFix) {
        setLocation('busy', T.locating);
      }
    }, { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 });
  }
  function stopWatching() {
    if (watchId !== null) navigator.geolocation.clearWatch(watchId);
    watchId = null;
  }
  function requestFix(precise) {
    navigator.geolocation.getCurrentPosition(gotFix, (err) => {
      if (precise && err.code !== err.PERMISSION_DENIED) requestFix(false);
    }, { enableHighAccuracy: precise, maximumAge: FRESH_FIX_MS, timeout: precise ? 15000 : 20000 });
  }
  function freshFix(timeoutMs) {
    if (lastFix && Date.now() - lastFix.timestamp < FRESH_FIX_MS) return Promise.resolve(lastFix);
    return new Promise((resolve) => {
      fixWaiters.push(resolve);
      if (navigator.geolocation) requestFix(true);
      setTimeout(() => resolve(lastFix && Date.now() - lastFix.timestamp < USABLE_FIX_MS ? lastFix : null), timeoutMs);
    });
  }

  // ---- Camera ----
  let stream = null, facing = 'environment';
  function setCameraStatus(text) {
    cameraStatus.textContent = text || '';
    cameraStatus.hidden = !text;
  }
  function stopCamera() {
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
    shutter.disabled = true;
  }
  async function startCamera() {
    stopCamera();
    setCameraStatus(T.starting);
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: facing }, width: { ideal: 1920 }, height: { ideal: 1080 } },
      });
      video.srcObject = stream;
      await video.play();
      setCameraStatus('');
      shutter.disabled = false;
      const cams = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === 'videoinput');
      switchBtn.hidden = cams.length < 2;
    } catch (err) {
      const messages = {
        NotAllowedError: T.cameraBlocked, SecurityError: T.cameraBlocked, NotFoundError: T.noCamera,
        OverconstrainedError: T.noCamera, NotReadableError: T.cameraBusy,
      };
      setCameraStatus(messages[err.name] || T.cameraFailed);
    }
  }

  // ---- Photo quality: synced from reports/photo_quality.py ----
  const QUALITY = JSON.parse(document.getElementById('photo-quality-config').textContent);
  function photoProblem(source) {
    if (Math.min(source.width, source.height) < QUALITY.minSide) return 'too_small';
    const scale = Math.min(1, QUALITY.size / Math.max(source.width, source.height));
    const w = Math.max(1, Math.round(source.width * scale)), h = Math.max(1, Math.round(source.height * scale));
    const small = document.createElement('canvas');
    small.width = w; small.height = h;
    const ctx = small.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(source, 0, 0, w, h);
    const rgba = ctx.getImageData(0, 0, w, h).data;
    const gray = new Float32Array(w * h);
    let sum = 0, sumSq = 0;
    for (let i = 0; i < w * h; i++) {
      const v = (rgba[i * 4] * 299 + rgba[i * 4 + 1] * 587 + rgba[i * 4 + 2] * 114) / 1000;
      gray[i] = v; sum += v; sumSq += v * v;
    }
    const n = w * h, mean = sum / n, contrast = Math.sqrt(Math.max(0, sumSq / n - mean * mean));
    let edgeSum = 0;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = y * w + x;
        if (x === 0 || y === 0 || x === w - 1 || y === h - 1) { edgeSum += gray[i]; continue; }
        let e = 8 * gray[i];
        for (const d of [-w - 1, -w, -w + 1, -1, 1, w - 1, w, w + 1]) e -= gray[i + d];
        edgeSum += Math.min(255, Math.max(0, e));
      }
    }
    const sharpness = edgeSum / n;
    if (mean < QUALITY.minBrightness) return 'too_dark';
    if (mean > QUALITY.maxBrightness) return 'too_bright';
    if (contrast < QUALITY.minContrast) return 'blank';
    if (sharpness < QUALITY.minSharpness) return 'blurry';
    return null;
  }

  async function takePhoto() {
    if (!stream || !video.videoWidth) return;
    shutter.disabled = true;
    const scale = Math.min(1, MAX_PHOTO_SIDE / Math.max(video.videoWidth, video.videoHeight));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
    const takenAt = Date.now();

    const problem = photoProblem(canvas);
    if (problem) {
      stopCamera();
      photo.src = canvas.toDataURL('image/jpeg', 0.6);
      photo.hidden = false;
      video.hidden = true;
      shutter.hidden = true;
      switchBtn.hidden = true;
      retake.hidden = false;
      setCameraStatus(T.photoProblem[problem]);
      cameraStatus.classList.add('is-bad');
      return;
    }
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.9));
    if (!blob) {
      setCameraStatus(T.photoFailed);
      cameraStatus.classList.add('is-bad');
      shutter.disabled = false;
      return;
    }
    if (QUALITY.maxBytes && blob.size > QUALITY.maxBytes) {
      setCameraStatus(T.photoTooLarge);
      cameraStatus.classList.add('is-bad');
      shutter.disabled = false;
      return;
    }
    stopCamera();

    const file = new File([blob], `patch-${takenAt}.jpg`, { type: 'image/jpeg', lastModified: takenAt });
    const transfer = new DataTransfer();
    transfer.items.add(file);
    fileInput.files = transfer.files;
    capturedAt.value = String(takenAt);

    const imageUrl = URL.createObjectURL(blob);
    photo.src = imageUrl;
    photo.hidden = false;
    video.hidden = true;
    shutter.hidden = true;
    switchBtn.hidden = true;
    retake.hidden = false;

    setLocation('busy', T.waitingFix);
    const fix = await freshFix(40000);
    if (capturedAt.value !== String(takenAt)) return;
    stopWatching();
    if (!fix) {
      setLocation('error', T.locationFailed);
      return;
    }
    lat.value = fix.coords.latitude.toFixed(7);
    lng.value = fix.coords.longitude.toFixed(7);
    accuracy.value = fix.coords.accuracy.toFixed(1);
    setLocation('ok', T.photoLocated.replace('{m}', metres(fix)));
    showPhotoPin(fix, imageUrl);
    checkZone(fix);
    errorBox.hidden = true;
    lookupAddress();
  }

  function retakePhoto() {
    cameraStatus.classList.remove('is-bad', 'is-warn');
    fileInput.value = '';
    [lat, lng, accuracy, capturedAt].forEach((input) => { input.value = ''; });
    if (photo.src) URL.revokeObjectURL(photo.src);
    photo.hidden = true;
    photo.removeAttribute('src');
    video.hidden = false;
    shutter.hidden = false;
    retake.hidden = true;
    clearPhotoPin();
    clearZones();
    startWatching();
    if (lastFix && Date.now() - lastFix.timestamp < USABLE_FIX_MS) {
      showHere(lastFix);
      checkZone(lastFix);
      setLocation('ok', T.located.replace('{m}', metres(lastFix)));
    }
    startCamera();
  }

  shutter.addEventListener('click', takePhoto);
  retake.addEventListener('click', retakePhoto);
  switchBtn.addEventListener('click', () => {
    facing = facing === 'environment' ? 'user' : 'environment';
    startCamera();
  });
  document.addEventListener('visibilitychange', () => {
    if (!photo.hidden) return;
    if (document.hidden) stopCamera(); else startCamera();
  });

  if (!window.isSecureContext) {
    setCameraStatus(T.insecure);
    setLocation('error', T.insecure);
  } else if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.DataTransfer) {
    setCameraStatus(T.unsupported);
    startWatching();
  } else {
    startCamera();
    startWatching();
  }

  const zoneSelect = $('id_zone');
  const zoneChoice = $('zone-choice');
  const street = $('id_street');
  const streetChoice = $('street-choice');
  const statusText = $('address-status');
  const retryZone = $('retry-zone');
  const nearbyNotice = $('nearby-notice');
  const submitButton = $('report-submit');
  retryZone.addEventListener('click', lookupAddress);
  let lookupController;
  let streets = [];

  function showZoneStreets() {
    const candidates = streets.filter((item) => String(item.zone_id) === zoneSelect.value);
    street.replaceChildren();
    streetChoice.hidden = candidates.length < 2;
    if (candidates.length > 1) street.add(new Option(T.chooseStreet, ''));
    for (const item of candidates) street.add(new Option(item.street_type + ' ' + item.name_bg, item.id));
    const zoneName = zoneSelect.selectedOptions[0]?.textContent;
    statusText.textContent = candidates.length === 1 ? zoneName + ' · ' + street.options[0].textContent : zoneName;
  }
  zoneSelect.addEventListener('change', showZoneStreets);

  function clearNearby() {
    nearbyNotice.replaceChildren();
    nearbyNotice.hidden = true;
  }

  function renderNearby(items) {
    nearbyNotice.replaceChildren();
    if (!items || !items.length) {
      nearbyNotice.hidden = true;
      return;
    }
    const heading = document.createElement('strong');
    heading.textContent = T.nearbyTitle;
    nearbyNotice.appendChild(heading);

    const body = document.createElement('p');
    body.className = 'nearby-body';
    body.textContent = T.nearbyBody;
    nearbyNotice.appendChild(body);

    const list = document.createElement('ul');
    list.className = 'nearby-list';
    for (const item of items) {
      const li = document.createElement('li');
      li.className = 'nearby-item';

      const info = document.createElement('span');
      const parts = [item.damage, item.title, T.nearbyMeters.replace('{m}', item.distance_m), item.status_label];
      if (item.mine) parts.push(T.nearbyYours);
      info.textContent = parts.filter(Boolean).join(' · ');
      li.appendChild(info);

      if (item.url) {
        const link = document.createElement('a');
        link.href = item.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = T.nearbyView;
        li.appendChild(link);
      }
      list.appendChild(li);
    }
    nearbyNotice.appendChild(list);
    nearbyNotice.hidden = false;
  }

  async function checkNearby(latVal, lngVal, signal) {
    try {
      const params = new URLSearchParams({lat: latVal, lng: lngVal});
      const response = await fetch(`${nearbyUrl}?${params}`, {signal});
      if (!response.ok) return;
      const payload = await response.json();
      if (!signal.aborted) renderNearby(payload.reports || []);
    } catch (error) {
      if (error.name !== 'AbortError') clearNearby();
    }
  }

  function clearZones() {
    lookupController?.abort();
    clearNearby();
    zoneSelect.replaceChildren();
    streets = [];
    street.replaceChildren();
    streetChoice.hidden = true;
    zoneChoice.hidden = true;
    statusText.hidden = true;
    retryZone.hidden = true;
    submitButton.disabled = false;
  }

  async function lookupAddress() {
    clearZones();
    submitButton.disabled = true;
    lookupController = new AbortController();
    const {signal} = lookupController;
    checkNearby(lat.value, lng.value, signal);
    try {
      const params = new URLSearchParams({lat: lat.value, lng: lng.value});
      const response = await fetch(`${geocodeUrl}?${params}`, {signal});
      if (!response.ok) throw new Error();
      const location = await response.json();
      const {zones: covering} = location;
      streets = location.streets;
      if (covering.length > 1) zoneSelect.add(new Option(T.choose, ''));
      for (const item of covering) zoneSelect.add(new Option(item.name_bg, item.id));
      zoneChoice.hidden = covering.length < 2;
      submitButton.disabled = location.closed;
      if (covering.length) showZoneStreets();
      else {
        statusText.textContent = location.closed ? T.zoneClosed : T.outside;
        setCameraStatus(location.closed ? T.zoneClosed : T.photoOutside);
        cameraStatus.classList.add(location.closed ? 'is-bad' : 'is-warn');
      }
    } catch (error) {
      if (error.name === 'AbortError') return;
      statusText.textContent = T.lookupFailed;
      retryZone.hidden = false;
    }
    statusText.hidden = false;
  }

  form.addEventListener('submit', (event) => {
    const problems = [];
    if (!$('id_catalog').value) problems.push(T.catalog);
    if (!zoneChoice.hidden && !zoneSelect.value) problems.push(T.choose);
    if (!streetChoice.hidden && !street.value) problems.push(T.chooseStreet);
    if (!fileInput.files.length) problems.push(T.noPhoto);
    else if (!lat.value || !lng.value || !accuracy.value) problems.push(T.noLocation);
    else if (Date.now() - Number(capturedAt.value) > maxPhotoAgeMs) problems.push(T.tooOld);

    if (problems.length) {
      event.preventDefault();
      errorList.innerHTML = '';
      problems.forEach((text) => {
        const li = document.createElement('li');
        li.textContent = text;
        errorList.appendChild(li);
      });
      errorBox.hidden = false;
      errorBox.scrollIntoView({ behavior: 'smooth', block: 'center' });
      return;
    }
    submitButton.disabled = true;
    submitButton.textContent = T.sending;
  });
})();
