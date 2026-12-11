(() => {
  const section = document.getElementById('damage-heatmap');
  const T = section.dataset;
  const status = document.getElementById('heat-status');
  const retry = document.getElementById('heat-retry');
  const legend = document.getElementById('heat-legend');
  const viewButtons = [...section.querySelectorAll('[data-heat-view]')];
  const modeButtons = [...section.querySelectorAll('[data-mode]')];
  const viewSpecific = section.querySelectorAll('[data-heat-only]');
  const language = document.documentElement.lang || undefined;
  const number = new Intl.NumberFormat(language);
  const euro = new Intl.NumberFormat(language, {style: 'currency', currency: 'EUR'});
  const priorities = ['low', 'medium', 'high', 'critical'];
  const cellColors = ['#fff0aa', '#feb24c', '#f03b20', '#800026'];
  const streetColors = ['#b77816', '#df6324', '#c2342b', '#800026'];
  const neutral = '#84919c';
  const noEstimate = '#41648a';
  const pointColor = '#563286';
  const outsideDash = '6 5';
  const modes = {streets: 'active', cells: 'density'};

  const map = L.map('heat-map', {preferCanvas: true}).setView([43.84, 25.96], 13);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);

  function popup(p, kind) {
    const node = document.createElement('div');
    const report = kind === 'unmatched_report';
    const cells = kind === 'cells';
    const count = cells ? p.density : p.active;
    if (!cells) {
      const title = document.createElement('strong');
      title.textContent = report ? p.damage : p.street + ' · ' + p.zone;
      node.append(title);
    }
    const rows = [
      [T.priorityLabel, T[p.priority] || '—'],
      [cells ? T.costLabel : T.repairCostLabel, p.cost === null ? '—' : euro.format(p.cost)],
    ];
    if (!report) {
      rows.unshift([cells ? T.reportsLabel : T.activeLabel, number.format(count)]);
      rows.push([T.noEstimate, number.format(count - p.estimated)]);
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

  function makeLayer(features, kind) {
    return L.geoJSON(features, {
      pointToLayer(_feature, latlng) {
        return L.circleMarker(latlng, {radius: 6, color: '#fff', weight: 1.5, fillColor: pointColor, fillOpacity: 1});
      },
      onEachFeature(feature, shape) {
        shape.bindPopup(() => popup(feature.properties, kind));
      },
    });
  }

  const cells = JSON.parse(document.getElementById('heat-cells').textContent);
  const layers = {cells: {features: cells, layer: makeLayer(cells, 'cells')}};
  let view = 'streets';
  let currentLayer = null;
  let streetsRequest = null;
  let fitted = false;

  async function loadStreets() {
    const response = await fetch(T.streetsUrl);
    if (!response.ok) throw new Error(T.streetsError);
    const data = await response.json();
    const outside = data.features.filter(feature => feature.properties.kind === 'outside_street');
    const registered = data.features.filter(feature => feature.properties.kind === 'street');
    const unmatched = data.features.filter(feature => feature.properties.kind === 'unmatched_report');
    layers.streets = {
      features: [...outside, ...registered],
      hasOutside: outside.length > 0,
      hasUnmatched: unmatched.length > 0,
      layer: L.featureGroup([
        makeLayer(outside, 'outside_street'),
        makeLayer(registered, 'street'),
        makeLayer(unmatched, 'unmatched_report'),
      ]),
    };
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
  function scale(features, mode, streets) {
    const colors = streets ? streetColors : cellColors;
    const bands = [];
    if (streets) bands.push({label: T.noActive, color: neutral, matches: p => p.active === 0});
    if (mode === 'priority') {
      return bands.concat(priorities.map((key, index) => ({
        label: T[key], color: colors[index], matches: p => p.priority === key,
      })));
    }
    if (mode === 'cost' && (streets || features.some(f => f.properties.cost === null))) {
      bands.push({label: T.noEstimate, color: streets ? noEstimate : '#88919a', matches: p => p.cost === null});
    }

    const format = mode === 'cost' ? euro : number;
    let limits;
    if (streets) {
      if (mode === 'cost') {
        bands.push({label: euro.format(0), color: '#2f7a57', matches: p => p.cost === 0});
        limits = [500, 2500, 10000, Infinity];
      } else {
        limits = [1, 3, 7, Infinity];
      }
    } else {
      const values = features.map(f => f.properties[mode]).filter(value => value !== null);
      if (!values.length) return bands;
      const max = values.reduce((a, b) => Math.max(a, b), 0);
      const caps = [1, 2, 3, 4].map(n => mode === 'density' ? Math.ceil(max * n / 4) : Math.ceil(max * n * 25) / 100);
      limits = [...new Set(caps)];
    }
    return bands.concat(limits.map((limit, index) => ({
      label: limit === Infinity ? '> ' + format.format(limits[index - 1]) : '≤ ' + format.format(limit),
      color: colors[index],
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
    const mode = modes[view];
    for (const button of modeButtons) {
      setPressed(button, button.dataset.mode === mode);
    }
    legend.replaceChildren();
    const layerData = layers[view];
    if (!layerData) return;
    const streets = view === 'streets';
    const bands = layerData.features.length ? scale(layerData.features, mode, streets) : [];
    for (const band of bands) legendItem(band.label, band.color);
    if (layerData.hasOutside) legendItem(T.outsideStreets, neutral, true);
    if (layerData.hasUnmatched) legendItem(T.unmatchedReports, pointColor);
    layerData.layer.setStyle(({properties: p}) => {
      if (p.kind === 'unmatched_report') return {fillColor: pointColor};
      const color = bands.find(band => band.matches(p))?.color || neutral;
      if (streets) {
        return {color, weight: p.active ? 4 : 2, opacity: p.active ? 0.95 : 0.6,
                dashArray: p.kind === 'outside_street' ? outsideDash : null};
      }
      return {fillColor: color, color: '#555', weight: 1, fillOpacity: 0.72};
    });
  }

  async function showView(next) {
    view = next;
    if (currentLayer) {
      currentLayer.remove();
      currentLayer = null;
    }
    for (const button of viewButtons) setPressed(button, button.dataset.heatView === view);
    for (const element of viewSpecific) element.hidden = element.dataset.heatOnly !== view;
    showStatus('');
    display();

    if (view === 'streets' && !layers.streets) {
      showStatus(T.streetsLoading);
      streetsRequest ??= loadStreets();
      try {
        await streetsRequest;
      } catch {
        streetsRequest = null;
        if (view === next) showStatus(T.streetsError, true);
        return;
      }
      if (view !== next || currentLayer) return;
      display();
    }

    const {layer, features} = layers[view];
    showStatus(features.length ? '' : view === 'streets' ? T.noStreets : T.noCells);
    currentLayer = layer.addTo(map);
    if (!fitted) {
      const bounds = layer.getBounds();
      if (bounds.isValid()) {
        map.fitBounds(bounds, {padding: [24, 24], maxZoom: 16});
        fitted = true;
      }
    }
  }

  for (const button of viewButtons) button.addEventListener('click', () => showView(button.dataset.heatView));
  for (const button of modeButtons) button.addEventListener('click', () => {
    modes[view] = button.dataset.mode;
    display();
  });
  retry.addEventListener('click', () => showView('streets'));
  showView(view);
})();
