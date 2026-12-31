// Registered zones on a Leaflet map, shared by the public map, the report page and the editor.
window.PatchZones = (() => {
  const COLORS = ['#c2410c', '#1d4ed8', '#15803d', '#7e22ce', '#be123c', '#0f766e', '#a16207', '#4338ca'];
  const color = id => COLORS[Math.abs(Number(id) || 0) % COLORS.length];

  // Closed zones are grey and dashed, with a lock before the name.
  const title = p => (p.reports_closed ? '🔒 ' : '') + p.name;
  const style = p => p.reports_closed
    ? {color: '#64748b', weight: 3, opacity: 0.95, fillOpacity: 0.22, dashArray: '8 8'}
    : {color: color(p.id), weight: 3, opacity: 0.95, fillOpacity: 0.16};

  // Zones sit in their own pane, under report pins and the user's location.
  function pane(map) {
    if (!map.getPane('zones')) map.createPane('zones').style.zIndex = 350;
    return 'zones';
  }

  function label(layer, name) {
    const text = document.createElement('span');
    if (name.startsWith('🔒 ')) {
      const iconsUrl = document.documentElement.dataset.iconsUrl || '/static/img/icons.svg';
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      svg.setAttribute('class', 'ui-icon zone-lock-icon');
      svg.setAttribute('aria-hidden', 'true');
      svg.setAttribute('focusable', 'false');
      const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
      use.setAttribute('href', `${iconsUrl}#lock`);
      svg.append(use);
      text.append(svg, document.createTextNode(name.slice(2).trimStart()));
    } else {
      text.textContent = name;
    }
    layer.bindTooltip(text, {permanent: true, direction: 'center', className: 'zone-label'});
    // Keep each name inside its own zone, and hide it when the zone is too small to hold it.
    const fit = () => {
      const tooltip = layer.getTooltip(), box = tooltip?.getElement();
      if (!box || !layer._map) return;
      const bounds = layer.getBounds();
      const width = layer._map.latLngToContainerPoint(bounds.getNorthEast()).x
        - layer._map.latLngToContainerPoint(bounds.getSouthWest()).x;
      box.style.display = width < 80 ? 'none' : '';
      box.style.maxWidth = `${width - 8}px`;
      tooltip.update();
    };
    let boundMap = null;
    const unwatch = () => {
      if (boundMap) {
        boundMap.off('zoomend', fit);
        boundMap = null;
      }
    };
    const watch = () => {
      unwatch();
      if (!layer._map) return;
      boundMap = layer._map;
      boundMap.on('zoomend', fit);
      fit();
    };
    layer.on('add', watch);
    layer.on('remove', unwatch);
    if (layer._map) watch();
  }

  // Zones only react to the mouse where a page passes onClick.
  function draw(map, data, onClick) {
    return L.geoJSON(data, {
      pane: pane(map),
      interactive: Boolean(onClick),
      style: f => style(f.properties),
      onEachFeature: (f, layer) => {
        label(layer, title(f.properties));
        if (onClick) layer.on('click', () => onClick(f.properties));
      },
    }).addTo(map);
  }

  function inRing(lng, lat, ring) {
    let inside = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const [xi, yi] = ring[i], [xj, yj] = ring[j];
      if ((yi > lat) !== (yj > lat) && lng < (xj - xi) * (lat - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }

  // The zone covering a point, or null. The server checks again when the report is sent.
  function find(data, lat, lng) {
    return data.features.find(f => {
      const polygons = f.geometry.type === 'Polygon' ? [f.geometry.coordinates] : f.geometry.coordinates;
      return polygons.some(([outer, ...holes]) => inRing(lng, lat, outer) && !holes.some(h => inRing(lng, lat, h)));
    }) || null;
  }

  return {color, draw, find, label, pane, style, title};
})();
