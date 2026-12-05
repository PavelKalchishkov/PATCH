(() => {
  const el = id => document.getElementById(id);
  const original = JSON.parse(el('starting-districts').textContent);
  const key = 'patch.ruse.district-drafts.v1';
  let data = original;
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if (saved?.type === 'FeatureCollection' && saved.features?.length) data = saved;
  } catch { /* The initial extract also works without browser storage. */ }
  const map = L.map('draft-map', {doubleClickZoom: false});
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
  }).addTo(map);
  const shapes = L.layerGroup().addTo(map);
  const handles = L.layerGroup().addTo(map);
  const picker = el('district-choice');
  const name = el('draft-name');
  const status = el('draft-status');
  let selected = data.features[0].id;
  let points = null;
  const history = [];
  const current = () => data.features.find(f => f.id === selected);
  const xy = latlng => [latlng.lng, latlng.lat];
  const latlng = point => [point[1], point[0]];
  function checkpoint() {
    history.push(JSON.stringify(data));
    if (history.length > 40) history.shift();
  }
  function save() {
    try { localStorage.setItem(key, JSON.stringify(data)); }
    catch { status.textContent = 'Браузърът не съхрани промените. Изтеглете GeoJSON преди затваряне.'; }
  }
  function edited() {
    current().properties.edited = true;
    render();
    save();
  }
  function render() {
    shapes.clearLayers();
    handles.clearLayers();
    picker.replaceChildren(...data.features.map(f => new Option(f.properties.name, f.id)));
    picker.value = selected;
    picker.disabled = points !== null;
    for (const id of ['finish-district','cancel-district']) el(id).hidden = points === null;
    for (const id of ['new-district','export-districts']) el(id).disabled = points !== null;
    el('undo-district').disabled = points !== null ? !points.length : !history.length;
    for (const feature of data.features) {
      const active = feature.id === selected && points === null;
      const polygon = L.geoJSON(feature, {style: {color: active ? '#d25a16' : '#276584', weight: active ? 3 : 1,
        fillOpacity: active ? 0.18 : 0.08}, interactive: points === null}).addTo(shapes);
      polygon.on('click', () => { selected = feature.id; render(); });
    }
    if (points !== null) {
      L.polyline(points.map(latlng), {interactive: false}).addTo(handles);
      points.forEach(p => L.circleMarker(latlng(p), {radius: 3, interactive: false}).addTo(handles));
      status.textContent = 'Щраквайте последователно по границата. Добавени върхове: ' + points.length;
      return;
    }
    name.value = current().properties.name;
    status.textContent = 'Плъзнете връх за корекция. Кликнете с Shift върху карта до страна, за да добавите връх.';
    const ring = current().geometry.coordinates[0];
    ring.slice(0, -1).forEach((p, index) => {
      const icon = L.divIcon({className: 'district-vertex', iconSize: [10,10]});
      L.marker(latlng(p), {icon, draggable: true, keyboard: false}).addTo(handles).on('dragend', event => {
        checkpoint();
        ring[index] = xy(event.target.getLatLng());
        ring[ring.length - 1] = [...ring[0]];
        edited();
      });
    });
  }
  map.on('click', event => {
    if (points !== null) {
      points.push(xy(event.latlng));
      render();
    } else if (event.originalEvent.shiftKey) {
      const ring = current().geometry.coordinates[0];
      let segment = 0, distance = Infinity;
      for (let i = 1; i < ring.length; i++) {
        const d = L.LineUtil.pointToSegmentDistance(event.layerPoint,
          map.latLngToLayerPoint(latlng(ring[i-1])), map.latLngToLayerPoint(latlng(ring[i])));
        if (d < distance) { distance = d; segment = i; }
      }
      if (distance > 18) return;
      checkpoint();
      ring.splice(segment, 0, xy(event.latlng));
      edited();
    }
  });
  picker.onchange = () => { selected = picker.value; render(); map.fitBounds(L.geoJSON(current()).getBounds()); };
  name.onchange = () => {
    if (points !== null) return;
    const value = name.value.trim();
    if (!value) { name.value = current().properties.name; return; }
    checkpoint();
    current().properties.name = value;
    edited();
  };
  el('new-district').onclick = () => { points = []; name.value = ''; render(); name.focus(); };
  el('cancel-district').onclick = () => { points = null; render(); };
  el('finish-district').onclick = () => {
    if (!name.value.trim() || points.length < 3) { status.textContent = 'Въведете име и поне три върха.'; return; }
    checkpoint();
    selected = crypto.randomUUID();
    data.features.push({type: 'Feature', id: selected, properties: {name: name.value.trim(), status: 'draft',
      method: 'manually_drawn'}, geometry: {type: 'Polygon', coordinates: [[...points, [...points[0]]]]}});
    points = null;
    edited();
  };
  el('undo-district').onclick = () => {
    if (points !== null) { points.pop(); render(); return; }
    data = JSON.parse(history.pop());
    if (!current()) selected = data.features[0].id;
    render();
    save();
  };
  el('export-districts').onclick = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(data)], {type: 'application/geo+json'}));
    const link = document.createElement('a');
    link.href = url; link.download = 'ruse-neighbourhoods-draft.geojson'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  map.fitBounds(L.geoJSON(data).getBounds(), {padding: [16,16]});
  render();
})();
