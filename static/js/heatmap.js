(() => {
  const section = document.getElementById('damage-heatmap');
  const T = section.dataset;
  const status = document.getElementById('heat-status');
  const retry = document.getElementById('heat-retry');
  const legend = document.getElementById('heat-legend');
  const modeButtons = [...section.querySelectorAll('[data-mode]')];
  const language = document.documentElement.lang || undefined;
  const number = new Intl.NumberFormat(language);
  const euroNumber = new Intl.NumberFormat(language, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const euro = {format: (value) => `${euroNumber.format(value)} €`};
  const priorities = ['low', 'medium', 'high', 'critical'];
  const streetColors = ['#b77816', '#df6324', '#c2342b', '#800026'];
  const neutral = '#84919c';
  const noEstimate = '#41648a';
  const pointColor = '#563286';
  const outsideDash = '6 5';
  const hoverStroke = {weight: 7, opacity: 1};
  let mode = 'active';
  let streets = null;
  let hoveredStreet = null;

  const map = L.map('heat-map', {preferCanvas: true}).setView([43.84, 25.96], 13);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);
  const selectionPane = map.createPane('heat-selection');
  selectionPane.style.zIndex = '450';
  selectionPane.style.pointerEvents = 'none';
  const selectionLayer = L.layerGroup().addTo(map);
  const selectionStyle = {pane: 'heat-selection', interactive: false};
  const outlineColor = '#1f2937';
  let selectedStreet = null;
  let selectedStroke = null;

  function clearSelection() {
    selectionLayer.clearLayers();
    selectedStreet = null;
    selectedStroke = null;
  }

  function selectStreet(shape, geometryType) {
    if (selectedStreet === shape) return;
    clearSelection();
    selectedStreet = shape;
    const latlngs = shape.getLatLngs();
    L.polyline(latlngs, {...selectionStyle, color: outlineColor, weight: 10}).addTo(selectionLayer);
    L.polyline(latlngs, {...selectionStyle, color: '#fff', weight: 7}).addTo(selectionLayer);
    selectedStroke = L.polyline(latlngs, {
      ...selectionStyle, color: shape.options.color, dashArray: shape.options.dashArray, weight: 4,
    }).addTo(selectionLayer);

    const parts = geometryType === 'MultiLineString' ? latlngs : [latlngs];
    for (const part of parts) {
      if (!part.length) continue;
      const start = part[0];
      const end = part[part.length - 1];
      for (const point of start.equals(end) ? [start] : [start, end]) {
        L.circleMarker(point, {
          ...selectionStyle, radius: 4, color: outlineColor, weight: 2, fillColor: '#fff', fillOpacity: 1,
        }).addTo(selectionLayer);
      }
    }
  }

  function popup(p, kind) {
    const node = document.createElement('div');
    const report = kind === 'unmatched_report';
    const title = document.createElement('strong');
    title.textContent = report ? p.damage : p.street + ' · ' + p.zone;
    node.append(title);
    const rows = [
      [T.priorityLabel, T[p.priority] || '—'],
      [T.repairCostLabel, p.cost === null ? '—' : euro.format(p.cost)],
    ];
    if (!report) {
      rows.unshift([T.activeLabel, number.format(p.active)]);
      rows.push([T.noEstimate, number.format(p.active - p.estimated)]);
    }
    for (const [label, value] of rows) {
      const line = document.createElement('div');
      line.textContent = label + ' · ' + value;
      node.append(line);
    }
    if (p.url) {
      const link = document.createElement('a');
      link.href = p.url;
      link.textContent = report ? T.reportDetails : T.streetStatistics;
      node.append(link);
    }
    return node;
  }

  function streetStroke(active) {
    return {weight: active ? 4 : 2, opacity: active ? 0.95 : 0.6};
  }

  function makeLayer(features, kind) {
    return L.geoJSON(features, {
      pointToLayer(_feature, latlng) {
        return L.circleMarker(latlng, {radius: 6, color: '#fff', weight: 1.5, fillColor: pointColor, fillOpacity: 1});
      },
      onEachFeature(feature, shape) {
        // Only clicks on the map background should clear the street selection.
        shape.options.bubblingMouseEvents = false;
        shape.bindPopup(() => popup(feature.properties, kind));
        if (kind === 'street' || kind === 'outside_street') {
          shape.on('mouseover', () => {
            hoveredStreet = shape;
            shape.setStyle(hoverStroke);
          });
          shape.on('mouseout', () => {
            hoveredStreet = null;
            shape.setStyle(streetStroke(feature.properties.active));
          });
          shape.on('click', () => selectStreet(shape, feature.geometry.type));
        }
      },
    });
  }

  async function loadStreets() {
    showStatus(T.streetsLoading);
    let features;
    try {
      const response = await fetch(T.streetsUrl);
      if (!response.ok) throw new Error(T.streetsError);
      ({features} = await response.json());
    } catch {
      showStatus(T.streetsError, true);
      return;
    }

    const outside = features.filter(feature => feature.properties.kind === 'outside_street');
    const registered = features.filter(feature => feature.properties.kind === 'street');
    const unmatched = features.filter(feature => feature.properties.kind === 'unmatched_report');
    streets = {
      hasRoads: outside.length + registered.length > 0,
      hasOutside: outside.length > 0,
      hasUnmatched: unmatched.length > 0,
      layer: L.featureGroup([
        makeLayer(outside, 'outside_street'),
        makeLayer(registered, 'street'),
        makeLayer(unmatched, 'unmatched_report'),
      ]),
    };
    display();
    showStatus(streets.hasRoads ? '' : T.noStreets);
    streets.layer.addTo(map);
    const bounds = streets.layer.getBounds();
    if (bounds.isValid()) map.fitBounds(bounds, {padding: [24, 24], maxZoom: 16});
  }

  function setPressed(button, pressed) {
    button.classList.toggle('is-active', pressed);
    button.setAttribute('aria-pressed', String(pressed));
  }

  function showStatus(message, failed = false) {
    status.textContent = message;
    status.hidden = !message;
    retry.hidden = !failed;
  }

  // The same bands drive both the legend and the map styling.
  function scale() {
    const bands = [{label: T.noActive, color: neutral, matches: p => p.active === 0}];
    if (mode === 'priority') {
      return bands.concat(priorities.map((key, index) => ({
        label: T[key], color: streetColors[index], matches: p => p.priority === key,
      })));
    }
    const costMode = mode === 'cost';
    if (costMode) {
      bands.push({label: T.noEstimate, color: noEstimate, matches: p => p.cost === null});
      bands.push({label: euro.format(0), color: '#2f7a57', matches: p => p.cost === 0});
    }

    const ranges = costMode
      ? [500, 2500, 10000, Infinity].map((limit, index, limits) => [
        limit, limit === Infinity ? '> ' + euro.format(limits[index - 1]) : '≤ ' + euro.format(limit),
      ])
      : [[1, '1'], [5, '2-5'], [9, '6-9'], [Infinity, '10+']];
    return bands.concat(ranges.map(([limit, label], index) => ({
      label,
      color: streetColors[index],
      matches: p => p[mode] !== null && p[mode] <= limit,
    })));
  }

  function legendItem(label, color, outside = false) {
    const item = document.createElement('span');
    const swatch = document.createElement('i');
    if (outside) {
      swatch.className = 'heat-outside-key';
      swatch.style.borderColor = color;
    } else {
      swatch.className = 'dot';
      swatch.style.backgroundColor = color;
    }
    item.append(swatch, label);
    legend.append(item);
  }

  function display() {
    for (const button of modeButtons) {
      setPressed(button, button.dataset.mode === mode);
    }
    legend.replaceChildren();
    if (!streets) return;
    const bands = streets.hasRoads ? scale() : [];
    for (const band of bands) legendItem(band.label, band.color);
    if (streets.hasOutside) legendItem(T.outsideStreets, neutral, true);
    if (streets.hasUnmatched) legendItem(T.unmatchedReports, pointColor);
    streets.layer.setStyle(({properties: p}) => {
      if (p.kind === 'unmatched_report') return {fillColor: pointColor};
      const color = bands.find(band => band.matches(p))?.color || neutral;
      return {color, ...streetStroke(p.active),
              dashArray: p.kind === 'outside_street' ? outsideDash : null};
    });
    hoveredStreet?.setStyle(hoverStroke);
    if (selectedStroke) selectedStroke.setStyle({color: selectedStreet.options.color});
  }

  map.on('click', clearSelection);
  for (const button of modeButtons) button.addEventListener('click', () => {
    mode = button.dataset.mode;
    display();
  });
  retry.addEventListener('click', loadStreets);
  loadStreets();
})();
