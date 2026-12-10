(() => {
  const {saveUrl, deleteUrl, contentsUrl, text: T} = window.ZONE_EDITOR;
  const el = id => document.getElementById(id);
  const zones = JSON.parse(el('zone-data').textContent);
  const suggestions = JSON.parse(el('suggestion-data').textContent);
  const token = el('zone-csrf').querySelector('[name=csrfmiddlewaretoken]').value;

  const map = L.map('zone-map', {doubleClickZoom: false}).setView([43.84, 25.96], 13);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
  }).addTo(map);
  const shapes = L.layerGroup().addTo(map);
  const sketch = L.layerGroup().addTo(map);
  const guide = L.polyline([], {color: '#c2410c', weight: 3, dashArray: '6 8', interactive: false});

  // null while browsing; otherwise the zone being drawn or edited. Points are [lat, lng].
  let draft = null;
  let nameTimer = null;
  const latlng = p => [p[1], p[0]];

  // Only a single outline without holes can be reshaped by hand.
  function ringOf(feature) {
    const g = feature.geometry;
    const polygons = g.type === 'Polygon' ? [g.coordinates] : g.coordinates;
    if (polygons.length !== 1 || polygons[0].length !== 1) return null;
    return polygons[0][0].slice(0, -1).map(latlng);
  }

  // Fallback for multi-part or holed suggestions: extract the outer ring of the largest part.
  function largestRingOf(feature) {
    const g = feature?.geometry;
    if (!g) return [];
    const polygons = g.type === 'Polygon' ? [g.coordinates] : g.coordinates;
    if (!Array.isArray(polygons) || !polygons.length) return [];
    const ring = polygons
      .map(poly => poly?.[0])
      .filter(r => Array.isArray(r) && r.length >= 4)
      .sort((a, b) => b.length - a.length)[0];
    return ring ? ring.slice(0, -1).map(latlng) : [];
  }

  function checkpoint() {
    draft.history.push(JSON.stringify({points: draft.points, closed: draft.closed}));
  }

  // What the server should hold for a draft. An unfinished outline is never sent.
  function payload(d) {
    return {name: d.name.trim(), points: d.closed && !d.fixed ? d.points.map(p => [p[1], p[0]]) : null,
            reports_closed: d.reportsClosed};
  }

  // Why the draft isn't saved yet, or '' when nothing is stopping it.
  function blocker(d) {
    if (d.suggestion) return T.notAdded;
    if (d.id === null && !d.closed) return T.notClosed;
    if (!d.name.trim()) return T.needName;
    return '';
  }

  function setState(d, state, message) {
    d.state = state;
    d.message = message;
    if (d === draft) renderStatus();
    else if (state === 'error') notify(T.leftUnsaved.replace('{name}', d.name) + ' ' + message, true);
  }

  async function push(d) {
    const waiting = blocker(d);
    if (waiting) return setState(d, 'waiting', waiting);
    const body = payload(d), key = JSON.stringify(body);
    const outlinePending = !d.closed;
    if (key !== d.savedKey && !(outlinePending && body.name === d.savedName && body.reports_closed === d.savedClosed)) {
      setState(d, 'saving', T.saving);
      try {
        const {zone} = await post(saveUrl, {id: d.id, ...body});
        d.id = zone.properties.id;
        d.savedKey = key;
        d.savedName = body.name;
        d.savedClosed = body.reports_closed;
        const at = zones.features.findIndex(f => f.properties.id === d.id);
        if (at < 0) zones.features.push(zone); else zones.features[at] = zone;
        refresh();
      } catch (error) {
        return setState(d, 'error', error instanceof TypeError ? T.failed : error.message);
      }
    }
    if (outlinePending) setState(d, 'waiting', T.notClosed);
    else setState(d, 'saved', T.saved);
  }

  // Redrawing the lists and zones between press and release would swallow the click, so wait for release.
  let pressed = false, stale = false;
  function refresh() {
    stale = pressed;
    if (pressed) return;
    renderForm();
    renderShapes();
    renderLists();
  }
  const release = () => { pressed = false; if (stale) setTimeout(refresh); };
  document.addEventListener('pointerdown', () => { pressed = true; }, true);
  document.addEventListener('pointerup', release, true);
  document.addEventListener('pointercancel', release, true);

  // Saves run one after another, so a new zone is only ever created once.
  function save(d = draft) {
    if (!d) return Promise.resolve();
    clearTimeout(nameTimer);
    d.queue = d.queue.then(() => push(d));
    return d.queue;
  }

  // Finish with the current zone before showing another one; say so if something is lost.
  function leave() {
    const d = draft;
    if (!d) return;
    save(d);
    const lost = d.id === null ? !d.suggestion && d.points.length > 0 && !d.closed : !d.closed;
    const reason = lost ? T.notClosed : d.id !== null && !d.name.trim() ? T.needName : '';
    if (reason) notify(T.leftUnsaved.replace('{name}', d.name.trim() || d.savedName || T.newTitle) + ' ' + reason, true);
    draft = null;
    guide.setLatLngs([]).remove();
  }

  function open(values) {
    leave();
    draft = {id: null, name: '', shape: 'free', points: [], closed: false, fixed: false, suggestion: false,
             history: [], queue: Promise.resolve(), savedKey: '', savedName: '', reportsClosed: false, savedClosed: false,
             ...values};
    if (draft.id !== null) {
      draft.savedKey = JSON.stringify(payload(draft));
      draft.savedName = draft.name;
      draft.savedClosed = draft.reportsClosed;
    }
    const waiting = blocker(draft);
    draft.state = waiting ? 'waiting' : 'saved';
    draft.message = waiting || T.autosaveOn;
    el('zone-name').value = draft.name;
    el('zone-closed').checked = draft.reportsClosed;
    render();
    el('zone-panel').scrollTop = 0;
    if (draft.bounds) map.fitBounds(draft.bounds, {padding: [40, 40]});
  }

  // Choosing from the list moves the map to the zone; clicking it on the map leaves the view alone.
  function edit(feature, move = true) {
    if (draft && draft.id === feature.properties.id) return;
    notify('');
    const points = ringOf(feature);
    open({id: feature.properties.id, name: feature.properties.name, points: points || [], closed: true,
          fixed: !points, reportsClosed: feature.properties.reports_closed, bounds: move ? L.geoJSON(feature).getBounds() : null});
  }

  function close() { leave(); render(); }

  function notify(message, isProblem = false) {
    el('zone-saved').textContent = message;
    el('zone-saved').classList.toggle('is-problem', isProblem);
    el('zone-saved').hidden = !message;
  }

  function defaultName() {
    const taken = new Set(zones.features.map(f => f.properties.name.toLowerCase()));
    let n = zones.features.length + 1;
    while (taken.has(T.defaultName.replace('{n}', n).toLowerCase())) n += 1;
    return T.defaultName.replace('{n}', n);
  }

  function listItem(name, swatch, active, onClick) {
    const li = document.createElement('li');
    const button = document.createElement('button');
    const dot = document.createElement('i');
    dot.className = 'dot';
    dot.style.background = swatch;
    button.type = 'button';
    button.classList.toggle('is-active', active);
    button.append(dot, document.createTextNode(name));
    button.onclick = onClick;
    li.append(button);
    return li;
  }

  function renderLists() {
    zones.features.sort((a, b) => a.properties.name.localeCompare(b.properties.name, 'bg'));
    el('zone-count').textContent = zones.features.length;
    el('zone-empty').hidden = zones.features.length > 0;
    el('zone-list').replaceChildren(...zones.features.map(f => listItem(PatchZones.title(f.properties),
      PatchZones.color(f.properties.id), draft?.id === f.properties.id, () => edit(f))));
    const names = new Set(zones.features.map(f => f.properties.name.toLowerCase()));
    const unused = suggestions.features.filter(f => !names.has(f.properties.name.toLowerCase()));
    el('suggestion-box').hidden = !unused.length;
    el('suggestion-list').replaceChildren(...unused.map(f => listItem(f.properties.name, '#94a3b8',
      !!draft?.suggestion && draft.name === f.properties.name, () => {
        notify('');
        const points = ringOf(f) || largestRingOf(f);
        open({name: f.properties.name, points, closed: true, fixed: !points.length, suggestion: true,
              bounds: L.geoJSON(f).getBounds()});
      })));
  }

  // Every other zone stays on the map. While corners are being placed, clicks pass through them.
  function renderShapes() {
    shapes.clearLayers();
    for (const feature of zones.features) {
      if (draft && draft.id === feature.properties.id && !draft.fixed) continue;
      const layer = L.geoJSON(feature, {
        interactive: !draft || draft.closed,
        style: PatchZones.style(feature.properties),
      }).addTo(shapes);
      layer.eachLayer(l => PatchZones.label(l, PatchZones.title(feature.properties)));
      layer.on('click', () => edit(feature, false));
    }
  }

  function handle(position, className, size) {
    return L.marker(position, {icon: L.divIcon({className, iconSize: [size, size]}), draggable: true, keyboard: false});
  }

  function renderSketch() {
    sketch.clearLayers();
    if (!draft || draft.fixed || !Array.isArray(draft.points)) return;
    const {points, closed} = draft;
    if (!closed) {
      L.polyline(points, {color: '#c2410c', weight: 4, interactive: false}).addTo(sketch);
      points.forEach((p, i) => {
        const first = i === 0 && draft.shape === 'free';
        const ready = first && points.length >= 3;
        const dot = L.circleMarker(p, {radius: ready ? 15 : first ? 10 : 6, color: '#c2410c', weight: ready ? 5 : 3,
          fillColor: '#fff', fillOpacity: 1, interactive: first}).addTo(sketch);
        if (ready) dot.bindTooltip(T.closeHere, {permanent: true, direction: 'top', offset: [0, -14], className: 'zone-close-hint'});
        if (first) dot.on('click', event => { L.DomEvent.stop(event); finish(); });
      });
      return;
    }
    const outline = L.polygon(points, {color: '#c2410c', weight: 4, fillOpacity: 0.22, interactive: false}).addTo(sketch);
    points.forEach((p, i) => {
      const next = points[(i + 1) % points.length];
      handle([(p[0] + next[0]) / 2, (p[1] + next[1]) / 2], 'zone-midpoint', 12).addTo(sketch).on('dragend', event => {
        checkpoint();
        const at = event.target.getLatLng();
        points.splice(i + 1, 0, [at.lat, at.lng]);
        changed();
      });
      const corner = handle(p, 'zone-vertex', 18).addTo(sketch);
      corner.on('drag', event => {
        const at = event.target.getLatLng();
        const preview = points.slice();
        preview[i] = [at.lat, at.lng];
        outline.setLatLngs(preview);
      });
      corner.on('dragend', event => {
        checkpoint();
        const at = event.target.getLatLng();
        points[i] = [at.lat, at.lng];
        changed();
      });
      corner.on('click', () => {
        if (points.length <= 3) return;
        checkpoint();
        points.splice(i, 1);
        changed();
      });
    });
  }

  function renderStatus() {
    if (!draft) return;
    el('zone-status').textContent = draft.message;
    el('zone-status').dataset.state = draft.state;
    el('zone-retry').hidden = draft.state !== 'error' || draft.message !== T.failed;
  }

  function renderForm() {
    el('zone-form').hidden = !draft;
    el('zone-banner').hidden = !draft;
    el('zone-map').classList.toggle('is-drawing', !!draft && !draft.closed);
    el('zone-map').classList.toggle('is-editing', !!draft && draft.closed && !draft.fixed);
    if (!draft) return;
    const drawing = !draft.closed;
    el('zone-form-title').textContent = draft.id === null ? T.newTitle : T.editTitle;
    el('zone-shapes').hidden = !drawing;
    for (const button of el('zone-shapes').children) {
      const on = button.dataset.shape === draft.shape;
      button.classList.toggle('is-active', on);
      button.setAttribute('aria-pressed', String(on));
    }
    const steps = draft.fixed ? [T.fixedShape] : !drawing ? T.editSteps : draft.shape === 'box' ? T.boxSteps : T.freeSteps;
    el('zone-steps').replaceChildren(...steps.map(step => {
      const li = document.createElement('li');
      li.textContent = step;
      return li;
    }));
    let hint = T.editing;
    if (draft.fixed) hint = T.fixedShape;
    else if (draft.suggestion) hint = T.suggestion;
    else if (drawing && draft.shape === 'box') hint = draft.points.length ? T.drawingBox2 : T.drawingBox;
    else if (drawing) {
      hint = draft.points.length >= 3 ? T.closeHint : T.drawingFree.replace('{n}', draft.points.length);
    }
    if (drawing && draft.points.length) hint += ' ' + T.rightClick;
    el('zone-hint').textContent = hint;
    el('zone-add').hidden = !draft.suggestion;
    el('zone-undo').disabled = !draft.history.length;
    el('zone-redraw').hidden = draft.fixed || drawing;
    el('zone-done').textContent = draft.id === null ? T.cancel : T.done;
    el('zone-delete').hidden = draft.id === null;
    el('zone-closed-row').hidden = draft.id === null;
    renderStatus();
  }

  function render() {
    if (!draft || draft.closed) guide.setLatLngs([]).remove();
    renderForm();
    map.invalidateSize({pan: false}); // the banner above the map comes and goes
    renderShapes();
    renderSketch();
    renderLists();
  }

  // The outline changed: redraw it and save.
  function changed() {
    render();
    save();
  }

  function finish() {
    if (!draft || draft.closed || draft.points.length < 3) return;
    checkpoint();
    closeShape();
  }

  // A new zone gets a name right away so it can be saved; typing over it renames it.
  function closeShape() {
    draft.closed = true;
    const unnamed = !draft.name.trim();
    if (unnamed) {
      draft.name = defaultName();
      el('zone-name').value = draft.name;
    }
    changed();
    if (unnamed) el('zone-name').select();
  }

  map.on('click', event => {
    if (!draft || draft.closed) return;
    const point = [event.latlng.lat, event.latlng.lng];
    checkpoint();
    if (draft.shape === 'box' && draft.points.length === 1) {
      const [a, b] = [draft.points[0], point];
      if (a[0] === b[0] || a[1] === b[1]) return;
      draft.points = [a, [a[0], b[1]], b, [b[0], a[1]]];
      closeShape();
      return;
    }
    draft.points.push(point);
    changed();
  });

  // A dashed line follows the mouse, so it's obvious that you are drawing.
  function showGuide({lat, lng}) {
    if (!draft || draft.closed || !draft.points.length) return;
    const mouse = [lat, lng];
    const last = draft.points[draft.points.length - 1];
    const line = draft.shape === 'box'
      ? [last, [last[0], mouse[1]], mouse, [mouse[0], last[1]], last]
      : [last, mouse, ...(draft.points.length >= 2 ? [draft.points[0]] : [])];
    guide.setLatLngs(line).addTo(map);
  }
  map.on('mousemove', event => showGuide(event.latlng));

  // While drawing, right-click takes back the last point instead of opening the browser's menu.
  el('zone-map').addEventListener('contextmenu', event => {
    if (!draft || draft.closed) return;
    event.preventDefault();
    if (!draft.points.length) return;
    undo();
    showGuide(map.mouseEventToLatLng(event));
  });

  function undo() {
    if (!draft || !draft.history.length) return;
    Object.assign(draft, JSON.parse(draft.history.pop()));
    guide.setLatLngs([]);
    changed();
  }

  async function post(url, body) {
    // keepalive lets a save finish even if the page is closed straight after a change.
    const response = await fetch(url, {method: 'POST', keepalive: true, body: body && JSON.stringify(body),
      headers: {'X-CSRFToken': token, 'Content-Type': 'application/json'}});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || T.failed);
    return result;
  }

  el('zone-new').onclick = () => { notify(''); open({}); };
  el('zone-shapes').onclick = event => {
    const shape = event.target.dataset.shape;
    if (!shape || shape === draft.shape) return;
    Object.assign(draft, {shape, points: [], history: []});
    guide.setLatLngs([]);
    changed();
  };
  el('zone-undo').onclick = undo;
  el('zone-redraw').onclick = () => { checkpoint(); Object.assign(draft, {points: [], closed: false}); changed(); };
  el('zone-done').onclick = close;
  el('zone-add').onclick = () => { draft.suggestion = false; changed(); };
  el('zone-retry').onclick = () => { save(); };
  el('zone-name').oninput = () => {
    const d = draft;
    d.name = el('zone-name').value;
    clearTimeout(nameTimer);
    nameTimer = setTimeout(() => save(d), 800);
  };
  el('zone-name').onchange = () => { save(); };

  el('zone-closed').onchange = () => {
    draft.reportsClosed = el('zone-closed').checked;
    save();
  };

  async function remove(d, body) {
    try {
      await post(deleteUrl.replace('/0/', '/' + d.id + '/'), body);
      zones.features.splice(zones.features.findIndex(f => f.properties.id === d.id), 1);
      if (draft === d) { draft = null; guide.setLatLngs([]).remove(); }
      render();
      notify(T.deleted);
    } catch (error) {
      setState(d, 'error', error instanceof TypeError ? T.failed : error.message);
    }
  }

  // An unused zone needs a plain confirmation. Anything with data in it gets the full warning.
  el('zone-delete').onclick = async () => {
    const d = draft;
    await save(d);
    let contents;
    try {
      const response = await fetch(contentsUrl.replace('/0/', '/' + d.id + '/'));
      if (!response.ok) throw new Error();
      contents = await response.json();
    } catch (error) {
      return setState(d, 'error', T.failed);
    }
    if (!Object.values(contents).some(Boolean)) {
      if (window.confirm(T.confirmDelete)) await remove(d);
      return;
    }
    const name = d.savedName;
    el('danger-title').textContent = T.dangerTitle.replace('{name}', name);
    el('danger-list').replaceChildren(...Object.entries(T.danger).filter(([key]) => contents[key]).map(([key, line]) => {
      const li = document.createElement('li');
      li.textContent = line.replace('{n}', contents[key]);
      return li;
    }));
    el('danger-prompt').textContent = T.dangerType.replace('{name}', name);
    el('danger-name').value = '';
    el('danger-delete').disabled = true;
    el('danger-close-zone').hidden = d.reportsClosed;
    el('danger-name').oninput = () => { el('danger-delete').disabled = el('danger-name').value.trim() !== name; };
    el('danger-delete').onclick = () => { el('zone-danger').close(); remove(d, {confirm_name: name}); };
    el('danger-close-zone').onclick = () => {
      el('zone-danger').close();
      d.reportsClosed = true;
      if (draft === d) el('zone-closed').checked = true;
      save(d);
    };
    el('zone-danger').showModal();
  };
  el('danger-cancel').onclick = () => el('zone-danger').close();

  document.addEventListener('keydown', event => {
    if (!draft || el('zone-danger').open) return;
    if (event.target.matches('input')) {
      if (event.key === 'Enter') event.target.blur();
      return;
    }
    if (event.key === 'Escape') close();
    else if (event.key === 'Backspace') { event.preventDefault(); undo(); }
    else if (event.key === 'Enter' && !event.target.matches('button')) finish();
  });

  // Only a change that failed to save is worth stopping the person for.
  window.addEventListener('beforeunload', event => {
    if (!draft) return;
    if (draft.state === 'error') event.preventDefault();
    else save();
  });

  if (zones.features.length) map.fitBounds(L.geoJSON(zones).getBounds(), {padding: [24, 24]});
  render();
})();
