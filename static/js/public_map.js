(() => {
  const cfgEl = document.getElementById('public-map-config');
  if (!cfgEl) return;
  const {mapUrl: markerUrl, listUrl, zonesUrl, text: T} = JSON.parse(cfgEl.textContent);

  const map = L.map('public-map', { worldCopyJump: true }).setView([43.84, 25.96], 13);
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
  const activeZones = new Set(params.getAll('zone').filter((id) => id === 'outside' || /^[1-9]\d{0,9}$/.test(id)));
  const zoneShapes = new Map();
  showBoundaries.checked = params.get('boundaries') !== 'hidden';
  let zoneLayer = null;
  let zonesSeq = 0;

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
        Object.assign(style, selected
          ? { weight: 3.5, opacity: 0.95, fillOpacity: 0.22 }
          : { weight: 1.5, opacity: 0.3, fillOpacity: 0.03 });
      } else {
        Object.assign(style, { weight: 2, opacity: 0.72, fillOpacity: 0.08 });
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
    if (Number(listPage) > 1) url.searchParams.set('page', listPage);
    else url.searchParams.delete('page');
    history.replaceState(null, '', url);
  }

  function toggleZone(id) {
    const key = String(id);
    if (activeZones.has(key)) activeZones.delete(key);
    else activeZones.add(key);
    syncZoneControls();
    applyFilter(activeFilter);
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

  zoneOutside.addEventListener('click', () => toggleZone('outside'));
  zoneReset.addEventListener('click', () => {
    if (!showBoundaries.disabled) showBoundaries.focus();
    activeZones.clear();
    syncZoneControls();
    applyFilter(activeFilter);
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
      const previousSize = activeZones.size;
      for (const id of [...activeZones]) {
        if (id !== 'outside' && !zoneShapes.has(id)) activeZones.delete(id);
      }
      showBoundaries.disabled = !zoneShapes.size;
      syncZoneControls();
      syncBoundaryLayer();
      if (previousSize !== activeZones.size) applyFilter(activeFilter);
      if (!wantedReport && !viewMoved) fitZones();
    }).catch(() => {
      if (seq !== zonesSeq) return;
      zoneError.hidden = false;
    });
  }

  const listEl = document.getElementById('problem-list');
  const detailEl = document.getElementById('problem-detail');
  const hintEl = document.getElementById('problem-hint');
  const problemHint = hintEl.textContent;
  const emptyEl = document.getElementById('filter-empty');
  const mapError = document.getElementById('map-error');
  const listError = document.getElementById('problem-error');
  const paginationEl = document.getElementById('problem-pagination');
  const markerLayer = L.layerGroup().addTo(map);
  const markers = new Map();
  let selected = null;
  let listPage = params.get('page') || 1;
  let listRequest = null;
  let markerRequest = null;
  let markerTimer;
  let viewMoved = false;
  let requestedPage = listPage;

  const FILTERS = {
    all: (p) => !p.repaired || p.recent,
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
    let palette = { fill: '#e05600', fillActive: '#be4700' };
    if (props.repaired) palette = { fill: '#2f7a57', fillActive: '#1f5e41' };
    if (props.review) palette = { fill: '#3a63a8', fillActive: '#244a86' };
    return {
      radius: active ? 11 : 8.5,
      color: '#ffffff',
      fillColor: active ? palette.fillActive : palette.fill,
      fillOpacity: 1,
      weight: active ? 3 : 2.5,
      className: 'map-pin',
    };
  }

  function placeFor(props) {
    return [props.street_name, props.zone].filter(Boolean).join(' · ') || T.unnamed;
  }

  function repairedFor(props) {
    return props.repaired_on ? `${T.repairedOn} ${props.repaired_on}` : '';
  }

  function badgeFor(props) {
    return `<span class="badge ${props.review ? 'processing' : esc(props.status)}">${esc(props.status_label)}</span>`;
  }

  const ICONS = document.documentElement.dataset.iconsUrl || '/static/img/icons.svg';
  const iconSvg = (name, cls = 'ui-icon') =>
    `<svg class="${cls}" aria-hidden="true" focusable="false"><use href="${ICONS}#${name}"></use></svg>`;

  function showDetail(props) {
    detailEl.hidden = !props;
    if (!props) return;
    detailEl.classList.toggle('is-repaired', !!props.repaired);
    detailEl.classList.toggle('is-review', !!props.review);
    detailEl.classList.toggle('is-open', !props.repaired && !props.review);

    const pinIcon = iconSvg('map-pin', 'ui-icon ui-icon-sm');
    const calendarIcon = iconSvg('calendar', 'ui-icon ui-icon-sm');
    const closeLabel = esc(T.close || 'Close');
    const closeBtn = `<button type="button" class="problem-detail-close" aria-label="${closeLabel}" title="${closeLabel}">${iconSvg('x', 'ui-icon')}</button>`;

    const media = props.photo
      ? `<div class="problem-detail-media">
          <a class="problem-detail-photo-link" href="${esc(props.url)}"><img class="problem-thumb" src="${esc(props.photo)}" alt="${esc(T.photo)}"></a>
          <div class="problem-detail-overlay">${badgeFor(props)}${closeBtn}</div>
        </div>`
      : '';
    const topBar = props.photo ? '' : `<div class="problem-detail-top">${badgeFor(props)}${closeBtn}</div>`;

    const btnTone = props.repaired ? 'btn-good' : (props.review ? 'btn-info' : '');
    const primaryIsOther = Boolean(props.decide || props.reserve);
    const wholeClass = primaryIsOther ? 'btn ghost problem-detail-cta' : `btn ${btnTone} problem-detail-cta`.replace(/\s+/g, ' ');
    let action = props.url
      ? `<a class="${wholeClass}" href="${esc(props.url)}"><span>${esc(T.wholeReport)}</span>${iconSvg('arrow-right', 'ui-icon')}</a>`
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
            <button class="btn decide-approve" type="submit" name="action" value="approve">${iconSvg('check', 'ui-icon ui-icon-sm')}${esc(T.approve)}</button>
            <button class="btn decide-reject" type="submit" name="action" value="reject">${iconSvg('x', 'ui-icon ui-icon-sm')}${esc(T.reject)}</button>
          </div>
        </form>` + action;
    }
    if (props.reserve) {
      action = `<a class="btn" href="${esc(props.reserve)}">${esc(T.reserve)}</a>` + action;
    }
    if (props.note) action = `<p class="notice">${esc(props.note)}</p>` + action;

    const dateItem = props.created_at
      ? `<span class="problem-detail-meta-item">${calendarIcon}<span>${esc(props.created_at)}</span></span>`
      : '';
    const repairedItem = props.repaired_on
      ? `<span class="problem-detail-meta-item">${iconSvg('check', 'ui-icon ui-icon-sm')}<span>${esc(repairedFor(props))}</span></span>`
      : '';
    detailEl.innerHTML = `
      ${media}
      <div class="problem-detail-body">
        ${topBar}
        <div class="problem-detail-title">${esc(titleFor(props))}</div>
        <div class="problem-detail-meta">
          <span class="problem-detail-meta-item">${pinIcon}<span>${esc(placeFor(props))}</span></span>
          ${dateItem}
          ${repairedItem}
        </div>
        ${props.description ? `<p class="problem-detail-desc">${esc(props.description)}</p>` : ''}
        <div class="problem-detail-actions">${action}</div>
      </div>
    `;
    detailEl.querySelector('.problem-detail-close')?.addEventListener('click', () => setSelection(null));
    const img = detailEl.querySelector('img');
    img?.addEventListener('error', () => {
      const mediaEl = detailEl.querySelector('.problem-detail-media');
      const bodyEl = detailEl.querySelector('.problem-detail-body');
      if (mediaEl && bodyEl) {
        const fallbackTop = document.createElement('div');
        fallbackTop.className = 'problem-detail-top';
        const overlay = mediaEl.querySelector('.problem-detail-overlay');
        if (overlay) {
          while (overlay.firstChild) fallbackTop.appendChild(overlay.firstChild);
        }
        bodyEl.prepend(fallbackTop);
        mediaEl.remove();
      }
    });
  }

  function markListSelection() {
    for (const item of listEl.children) {
      const active = item.dataset.id === selected?.properties.id;
      item.classList.toggle('is-selected', active);
      item.setAttribute('aria-pressed', String(active));
    }
  }

  function setSelection(feature) {
    const old = selected?.properties;
    if (old) markers.get(old.id)?.setStyle(markerStyle(old, false));
    selected = feature;
    const props = selected?.properties;
    if (props) {
      const marker = markers.get(props.id);
      marker?.setStyle(markerStyle(props, true));
      marker?.bringToFront();
    }
    showDetail(props);
    markListSelection();
  }

  function selectProblem(feature, { pan = true } = {}) {
    setSelection(feature);
    if (pan) {
      const [lng, lat] = feature.geometry.coordinates;
      map.setView([lat, lng], Math.max(map.getZoom(), 15), { animate: true });
    }
    detailEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function filters() {
    const query = new URLSearchParams({ show: activeFilter });
    activeZones.forEach((id) => query.append('zone', id));
    return query;
  }

  async function fetchData(url, query, signal) {
    const response = await fetch(`${url}?${query}`, { signal });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  function clearMarkers() {
    markerLayer.clearLayers();
    markers.clear();
  }

  async function loadMarkers() {
    const request = new AbortController();
    markerRequest = request;
    const query = filters();
    query.set('bbox', map.getBounds().toBBoxString());
    mapError.hidden = true;
    try {
      const data = await fetchData(markerUrl, query, request.signal);
      if (request.signal.aborted) return;
      clearMarkers();
      for (const feature of data.features) {
        const props = feature.properties;
        const [lng, lat] = feature.geometry.coordinates;
        const active = selected?.properties.id === props.id;
        const marker = L.circleMarker([lat, lng], markerStyle(props, active)).addTo(markerLayer);
        marker.on('click', () => selectProblem(feature, { pan: false }));
        marker.bindTooltip(esc(titleFor(props)), { direction: 'top', offset: [0, -8] });
        markers.set(props.id, marker);
      }
      if (selected) markers.get(selected.properties.id)?.bringToFront();
    } catch (error) {
      if (!request.signal.aborted) mapError.hidden = false;
    }
  }

  function queueMarkers() {
    clearTimeout(markerTimer);
    markerRequest?.abort();
    markerTimer = setTimeout(loadMarkers, 140);
  }

  function reportButton(feature) {
    const props = feature.properties;
    const button = document.createElement('button');
    button.type = 'button';
    const stateClass = props.repaired ? ' is-repaired' : (props.review ? ' is-review' : ' is-open');
    button.className = 'problem-item' + stateClass;
    button.dataset.id = props.id;
    const pinIcon = '<svg class="problem-item-pin" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/></svg>';
    button.innerHTML = `
      <span class="problem-item-head">
        <span class="problem-item-title">${esc(titleFor(props))}</span>
        ${badgeFor(props)}
      </span>
      <span class="problem-item-place">${pinIcon}<span>${esc(placeFor(props))}</span></span>
      ${props.repaired_on ? `<span class="problem-item-place">${iconSvg('check', 'ui-icon problem-item-pin')}<span>${esc(repairedFor(props))}</span></span>` : ''}
    `;
    button.addEventListener('click', () => selectProblem(feature));
    return button;
  }

  function fitZones() {
    if (!showBoundaries.checked || activeZones.has('outside')) return;
    const bounds = L.latLngBounds([]);
    const shapes = activeZones.size
      ? [...activeZones].map((id) => zoneShapes.get(id)).filter(Boolean)
      : [...zoneShapes.values()];
    for (const shape of shapes) bounds.extend(shape.getBounds());
    if (bounds.isValid()) {
      map.fitBounds(bounds, { padding: [20, 20], maxZoom: activeZones.size ? 16 : 14 });
    }
  }

  async function loadList(page, { focus = false } = {}) {
    listRequest?.abort();
    const request = new AbortController();
    listRequest = request;
    requestedPage = page;
    const query = filters();
    query.set('page', page);
    listError.hidden = true;
    listEl.setAttribute('aria-busy', 'true');
    paginationEl.setAttribute('aria-busy', 'true');
    try {
      const data = await fetchData(listUrl, query, request.signal);
      if (request.signal.aborted) return;
      listPage = data.page;
      const fragment = document.createDocumentFragment();
      for (const feature of data.features) fragment.appendChild(reportButton(feature));
      listEl.replaceChildren(fragment);
      markListSelection();

      for (const [name, count] of Object.entries(data.counts)) {
        const el = document.querySelector(`[data-count="${name}"]`);
        if (el) el.textContent = count;
      }
      const hasReports = Boolean(data.counts.all || data.counts.fixed || activeZones.size);
      hintEl.textContent = hasReports ? problemHint : T.empty;
      emptyEl.hidden = data.features.length > 0 || !hasReports;
      emptyEl.textContent = activeZones.size ? T.emptyZone : T.emptyFilter[activeFilter] || T.empty;
      paginationEl.innerHTML = data.pagination;
      paginationEl.hidden = !data.pagination;
      if (focus) {
        listEl.firstElementChild?.focus({ preventScroll: true });
        listEl.firstElementChild?.scrollIntoView({ block: 'nearest' });
      }
      saveMapURL();
    } catch (error) {
      if (!request.signal.aborted) listError.hidden = false;
    } finally {
      if (!request.signal.aborted) {
        listEl.setAttribute('aria-busy', 'false');
        paginationEl.setAttribute('aria-busy', 'false');
      }
    }
  }

  function syncStatusControls() {
    document.querySelectorAll('.map-filter[data-filter]').forEach((button) => {
      const active = button.dataset.filter === activeFilter;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', String(active));
    });
  }

  function applyFilter(name) {
    activeFilter = name;
    listPage = 1;
    syncStatusControls();
    if (selected && !(FILTERS[name](selected.properties) && inSelectedZones(selected.properties))) {
      setSelection(null);
    }
    listEl.replaceChildren();
    paginationEl.hidden = true;
    emptyEl.hidden = true;
    clearMarkers();
    queueMarkers();
    loadList(1);
    saveMapURL();
  }

  async function openLinkedReport() {
    if (!wantedReport) return;
    const query = filters();
    const originalFilters = query.toString();
    query.set('report', wantedReport);
    try {
      const data = await fetchData(markerUrl, query);
      const feature = data.features[0];
      if (feature && !selected && originalFilters === filters().toString()) {
        const [lng, lat] = feature.geometry.coordinates;
        map.setView([lat, lng], 16, { animate: false });
        // An older repair is only on the map in the repair history.
        if (!FILTERS[activeFilter](feature.properties)) applyFilter('fixed');
        selectProblem(feature, { pan: false });
      }
    } catch (error) {
      // The visible map and the list can still load when the linked report is unavailable.
    }
  }

  document.querySelectorAll('.map-filter[data-filter]').forEach((button) => {
    button.addEventListener('click', () => applyFilter(button.dataset.filter));
  });
  document.getElementById('map-retry').addEventListener('click', () => { queueMarkers(); loadZones(); });
  document.getElementById('problem-retry').addEventListener('click', () => loadList(requestedPage));
  paginationEl.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-page]');
    if (button && paginationEl.getAttribute('aria-busy') !== 'true') {
      loadList(Number(button.dataset.page), { focus: true });
    }
  });
  map.on('movestart', () => { viewMoved = true; });
  map.on('moveend', queueMarkers);
  syncZoneControls();
  syncStatusControls();
  loadZones();
  loadList(listPage);
  queueMarkers();
  openLinkedReport();
})();
