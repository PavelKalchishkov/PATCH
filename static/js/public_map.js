(() => {
  const cfgEl = document.getElementById('public-map-config');
  if (!cfgEl) return;
  const {mapUrl, zonesUrl, text: T} = JSON.parse(cfgEl.textContent);

  const map = L.map('public-map').setView([43.84, 25.96], 12);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);

  const params = new URLSearchParams(window.location.search);
  const wantedReport = params.get('report');
  const zoneCount = document.getElementById('map-zone-count');
  const zoneOutside = document.getElementById('map-zone-outside');
  const zoneReset = document.getElementById('map-zone-reset');
  const zoneLegend = document.getElementById('map-zone-legend');
  const showBoundaries = document.getElementById('show-zone-boundaries');
  const activeZones = new Set(params.getAll('zone').filter((id) => id === 'outside' || /^[1-9]\d*$/.test(id)));
  const zoneShapes = new Map();
  showBoundaries.checked = params.get('boundaries') !== 'hidden';
  let zoneLayer = null;
  let zonesSeq = 0;
  let zonesLoaded = false;
  let loadSeq = 0;
  let reportsLoaded = false;
  let wantedHandled = !wantedReport;

  function maybeOpenWanted() {
    if (!reportsLoaded || (activeZones.size && !zonesLoaded) || wantedHandled) return false;
    wantedHandled = true;
    const wanted = featuresById[wantedReport]?.properties;
    const openWanted = wanted && inSelectedZones(wanted) && FILTERS[activeFilter](wanted);
    applyFilter(activeFilter, { fit: !openWanted });
    if (openWanted) {
      map.setView(markers[wantedReport].getLatLng(), 16, { animate: false });
      selectProblem(wantedReport, { pan: false });
    }
    return true;
  }

  function inSelectedZones(props) {
    return !activeZones.size || activeZones.has(props.zone_id == null ? 'outside' : String(props.zone_id));
  }

  function syncZoneControls() {
    zoneCount.textContent = activeZones.size;
    zoneReset.hidden = !activeZones.size;
    const outsideSelected = activeZones.has('outside');
    zoneOutside.classList.toggle('is-active', outsideSelected);
    zoneOutside.setAttribute('aria-pressed', String(outsideSelected));
    zoneShapes.forEach((layer, id) => {
      const selected = activeZones.has(id);
      const style = PatchZones.style(layer.feature.properties);
      if (activeZones.size) {
        Object.assign(style, selected ? { weight: 5, fillOpacity: 0.28 } : { opacity: 0.35, fillOpacity: 0.05 });
      }
      layer.setStyle(style);
      layer.getElement()?.setAttribute('aria-pressed', String(selected));
    });
  }

  function syncBoundaryLayer() {
    zoneLegend.hidden = !showBoundaries.checked || !zoneShapes.size;
    if (!zoneLayer) return;
    if (showBoundaries.checked) zoneLayer.addTo(map);
    else zoneLayer.remove();
  }

  function saveMapURL() {
    const url = new URL(window.location);
    if (activeFilter === 'all') url.searchParams.delete('show');
    else url.searchParams.set('show', activeFilter);
    url.searchParams.delete('zone');
    activeZones.forEach((id) => url.searchParams.append('zone', id));
    if (showBoundaries.checked) url.searchParams.delete('boundaries');
    else url.searchParams.set('boundaries', 'hidden');
    history.replaceState(null, '', url);
  }

  function toggleZone(id, { fit = false } = {}) {
    const key = String(id);
    if (activeZones.has(key)) activeZones.delete(key);
    else activeZones.add(key);
    syncZoneControls();
    applyFilter(activeFilter, { fit });
  }

  function bindZoneKeys(layer, id) {
    const path = layer.getElement();
    if (!path) return;
    path.setAttribute('tabindex', '0');
    path.setAttribute('role', 'button');
    path.setAttribute('aria-label', layer.feature.properties.name);
    path.setAttribute('aria-pressed', String(activeZones.has(id)));
    path.onkeydown = (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) toggleZone(id);
    };
  }

  zoneOutside.addEventListener('click', () => toggleZone('outside', { fit: true }));
  zoneReset.addEventListener('click', () => {
    if (!showBoundaries.disabled) showBoundaries.focus();
    activeZones.clear();
    syncZoneControls();
    applyFilter(activeFilter, { fit: false });
  });
  showBoundaries.addEventListener('change', () => {
    syncBoundaryLayer();
    saveMapURL();
  });

  function loadZones() {
    const seq = ++zonesSeq;
    const zoneError = document.getElementById('map-zone-error');
    zoneError.hidden = true;
    fetch(zonesUrl).then((r) => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.json();
    }).then((data) => {
      if (seq !== zonesSeq) return;
      if (zoneLayer) { zoneLayer.remove(); zoneLayer = null; }
      zoneShapes.clear();
      zoneLayer = PatchZones.draw(map, data, (zone) => toggleZone(zone.id));
      for (const layer of zoneLayer.getLayers()) {
        const id = String(layer.feature.properties.id);
        zoneShapes.set(id, layer);
        layer.on('add', () => bindZoneKeys(layer, id));
        bindZoneKeys(layer, id);
      }
      for (const id of [...activeZones]) {
        if (id !== 'outside' && !zoneShapes.has(id)) activeZones.delete(id);
      }
      showBoundaries.disabled = !zoneShapes.size;
      zonesLoaded = true;
      syncZoneControls();
      syncBoundaryLayer();
      if (!maybeOpenWanted()) applyFilter(activeFilter, { fit: activeZones.size > 0 && !selectedId && wantedHandled });
    }).catch(() => {
      if (seq !== zonesSeq) return;
      zonesLoaded = true;
      zoneError.hidden = false;
      maybeOpenWanted();
    });
  }

  const listEl = document.getElementById('problem-list');
  const detailEl = document.getElementById('problem-detail');
  const hintEl = document.getElementById('problem-hint');
  const problemHint = hintEl.textContent;
  const emptyEl = document.getElementById('filter-empty');
  const errorEl = document.getElementById('map-error');
  const markerLayer = L.layerGroup().addTo(map);
  const markers = {};
  const featuresById = {};
  const listItems = {};
  let selectedId = null;

  const FILTERS = {
    all: () => true,
    open: (p) => !p.repaired && !p.review,
    review: (p) => !!p.review,
    fixed: (p) => p.repaired,
  };
  let activeFilter = Object.hasOwn(FILTERS, params.get('show')) ? params.get('show') : 'all';

  function esc(value) {
    return String(value == null ? '' : value)
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#39;');
  }

  function titleFor(props) {
    return props.damage || T.roadReport;
  }

  function markerStyle(props, active) {
    let palette = { stroke: '#8a4a2b', fill: '#d0895a', fillActive: '#c45c2a' };
    if (props.repaired) palette = { stroke: '#1f5e41', fill: '#3f9b6e', fillActive: '#2f7a57' };
    if (props.review) palette = { stroke: '#244a86', fill: '#5b86c9', fillActive: '#3a63a8' };
    return {
      radius: active ? 11 : 8,
      color: palette.stroke,
      fillColor: active ? palette.fillActive : palette.fill,
      fillOpacity: active ? 0.95 : 0.85,
      weight: active ? 2.5 : 1,
      className: 'map-pin',
    };
  }

  function placeFor(props) {
    return [props.street_name, props.zone].filter(Boolean).join(' · ') || T.unnamed;
  }

  function badgeFor(props) {
    return `<span class="badge ${props.review ? 'processing' : esc(props.status)}">${esc(props.status_label)}</span>`;
  }

  function showDetail(props) {
    detailEl.hidden = !props;
    if (!props) return;
    detailEl.classList.toggle('is-repaired', props.repaired);
    const photo = props.photo
      ? `<a href="${esc(props.url)}"><img class="problem-thumb" src="${esc(props.photo)}" alt="${esc(T.photo)}"></a>` : '';
    let action = props.url
      ? `<a class="btn ${props.decide ? 'ghost' : ''}" href="${esc(props.url)}">${esc(T.wholeReport)}</a>`
      : `<p class="notice">${esc(T.notReviewed)}</p>`;
    if (props.decide) {
      const token = document.querySelector('#decide-token [name=csrfmiddlewaretoken]').value;
      action = `
        <form method="post" action="${esc(props.decide)}" class="decide">
          <input type="hidden" name="csrfmiddlewaretoken" value="${esc(token)}">
          <label for="decide-reason">${esc(T.reason)}</label>
          <textarea class="input" id="decide-reason" name="reason" rows="2" maxlength="2000"></textarea>
          <label class="decide-spam"><input type="checkbox" name="is_spam" value="1"> ${esc(T.markSpam)}</label>
          <div class="decide-buttons">
            <button class="btn decide-approve" type="submit" name="action" value="approve">✓ ${esc(T.approve)}</button>
            <button class="btn decide-reject" type="submit" name="action" value="reject">✕ ${esc(T.reject)}</button>
          </div>
        </form>` + action;
    }
    if (props.reserve) {
      action = `<a class="btn" href="${esc(props.reserve)}">${esc(T.reserve)}</a>`
        + action.replace('class="btn ', 'class="btn ghost ');
    }
    if (props.note) action = `<p class="notice">${esc(props.note)}</p>` + action;
    detailEl.innerHTML = `
      ${photo}
      <div class="problem-detail-head">
        <strong>${esc(titleFor(props))}</strong>
        ${badgeFor(props)}
      </div>
      <p class="muted">${esc(placeFor(props))}</p>
      ${props.description ? `<p>${esc(props.description)}</p>` : ''}
      ${action}
    `;
    // A photo that cannot be loaded should not leave a broken picture behind.
    const img = detailEl.querySelector('img');
    img?.addEventListener('error', () => img.parentElement.remove());
  }

  function setSelection(id) {
    const prevId = selectedId;
    selectedId = id;
    if (prevId && prevId !== id) {
      if (markers[prevId] && featuresById[prevId]) {
        markers[prevId].setStyle(markerStyle(featuresById[prevId].properties, false));
      }
      if (listItems[prevId]) {
        listItems[prevId].classList.remove('is-selected');
        listItems[prevId].setAttribute('aria-pressed', 'false');
      }
    }
    showDetail(id && featuresById[id]?.properties);
    if (id && markers[id] && featuresById[id]) {
      markers[id].setStyle(markerStyle(featuresById[id].properties, true));
    }
    if (id && listItems[id]) {
      listItems[id].classList.add('is-selected');
      listItems[id].setAttribute('aria-pressed', 'true');
    }
  }

  function selectProblem(id, { pan = true } = {}) {
    const marker = markers[id];
    if (!marker) return;
    setSelection(id);
    if (pan) map.setView(marker.getLatLng(), Math.max(map.getZoom(), 15), { animate: true });
    marker.bringToFront();
    detailEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function applyFilter(name, { fit = true } = {}) {
    activeFilter = name;
    const keep = (p) => FILTERS[name](p) && inSelectedZones(p);
    document.querySelectorAll('.map-filter[data-filter]').forEach((btn) => {
      const on = btn.dataset.filter === name;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });

    const visible = [];
    Object.entries(featuresById).forEach(([id, f]) => {
      const show = keep(f.properties);
      listItems[id].hidden = !show;
      if (show) {
        markerLayer.addLayer(markers[id]);
        visible.push(markers[id].getLatLng());
      } else {
        markerLayer.removeLayer(markers[id]);
      }
    });
    if (selectedId && !keep(featuresById[selectedId].properties)) setSelection(null);

    updateCounts();
    emptyEl.hidden = visible.length > 0 || !Object.keys(featuresById).length || (name === 'all' && !activeZones.size);
    emptyEl.textContent = activeZones.size ? T.emptyZone : T.emptyFilter[name] || '';
    if (fit) {
      const bounds = L.latLngBounds([]);
      if (showBoundaries.checked && !activeZones.has('outside')) {
        for (const id of activeZones) {
          const zone = zoneShapes.get(id);
          if (zone) bounds.extend(zone.getBounds());
        }
      }
      if (bounds.isValid()) map.fitBounds(bounds, { padding: [24, 24] });
      else if (visible.length) map.fitBounds(L.latLngBounds(visible), { padding: [32, 32], maxZoom: 16 });
    }
    saveMapURL();
  }

  document.querySelectorAll('.map-filter[data-filter]').forEach((btn) => {
    btn.addEventListener('click', () => applyFilter(btn.dataset.filter));
  });

  function updateCounts() {
    const props = Object.values(featuresById).map((f) => f.properties).filter(inSelectedZones);
    Object.entries(FILTERS).forEach(([name, test]) => {
      const el = document.querySelector(`[data-count="${name}"]`);
      if (el) el.textContent = props.filter(test).length;
    });
  }

  function load() {
    const seq = ++loadSeq;
    errorEl.hidden = true;
    fetch(mapUrl)
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((geo) => {
        if (seq !== loadSeq) return;
        markerLayer.clearLayers();
        for (const id of Object.keys(markers)) delete markers[id];
        for (const id of Object.keys(featuresById)) delete featuresById[id];
        for (const id of Object.keys(listItems)) delete listItems[id];
        selectedId = null;
        showDetail(null);

        const features = geo.features || [];
        hintEl.textContent = features.length ? problemHint : T.empty;
        const fragment = document.createDocumentFragment();
        features.forEach((f) => {
          const props = f.properties;
          const [lng, lat] = f.geometry.coordinates;
          const marker = L.circleMarker([lat, lng], markerStyle(props, false));
          marker.on('click', () => selectProblem(props.id, { pan: false }));
          marker.bindTooltip(esc(titleFor(props)), { direction: 'top', offset: [0, -8] });
          markers[props.id] = marker;
          featuresById[props.id] = f;

          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'problem-item' + (props.repaired ? ' is-repaired' : '') + (props.review ? ' is-review' : '');
          btn.dataset.id = props.id;
          btn.setAttribute('aria-pressed', 'false');
          btn.innerHTML = `
            <span class="problem-item-title">${esc(titleFor(props))}</span>
            <span class="muted">${esc(placeFor(props))}</span>
            ${badgeFor(props)}
          `;
          btn.addEventListener('click', () => selectProblem(props.id));
          fragment.appendChild(btn);
          listItems[props.id] = btn;
        });
        listEl.replaceChildren(fragment);
        reportsLoaded = true;
        if (!maybeOpenWanted()) applyFilter(activeFilter, { fit: wantedHandled });
      })
      .catch(() => {
        if (seq !== loadSeq) return;
        hintEl.textContent = '';
        errorEl.hidden = false;
      });
  }

  document.getElementById('map-retry').addEventListener('click', () => { load(); loadZones(); });
  syncZoneControls();
  applyFilter(activeFilter, { fit: false });
  load();
  loadZones();
})();
