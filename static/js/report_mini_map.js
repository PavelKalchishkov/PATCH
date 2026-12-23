(() => {
  const el = document.getElementById('mini-map');
  if (!el) return;
  const lat = Number(el.dataset.lat);
  const lng = Number(el.dataset.lng);
  if (!Number.isFinite(lat) || !Number.isFinite(lng)) return;
  const point = [lat, lng];
  const map = L.map(el).setView(point, 16);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);
  L.circleMarker(point, {radius: 10, color: '#8a4a2b', fillColor: '#c45c2a', fillOpacity: 0.9}).addTo(map);
})();
