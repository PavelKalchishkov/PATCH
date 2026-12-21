(() => {
  const box = document.getElementById('street-map');
  if (!box) return;
  const data = JSON.parse(document.getElementById('street-snapshot').textContent);
  const map = L.map(box, {scrollWheelZoom: false});
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors',
  }).addTo(map);
  const bounds = L.latLngBounds([]);
  if (data.line) {
    const road = L.geoJSON(data.line, {interactive: false, style: {color: '#1d4ed8', weight: 7, opacity: 0.55}}).addTo(map);
    bounds.extend(road.getBounds());
  }
  data.pins.forEach((pin) => {
    const number = Number(pin.number);
    const height = 36;
    const width = Math.max(height, 18 + String(number).length * 9);
    const icon = L.divIcon({
      className: 'street-marker',
      iconSize: [width, height],
      iconAnchor: [width / 2, height / 2],
      html: `<span class="street-pin ${pin.repaired ? 'repaired' : 'unrepaired'}">${number}</span>`,
    });
    const card = document.createElement('div');
    card.className = 'street-card';
    const image = document.createElement('img');
    image.src = pin.photo;
    image.alt = '';
    image.width = 168;
    image.height = 112;
    image.loading = 'lazy';
    const title = document.createElement('strong');
    title.textContent = `${pin.number}. ${pin.name}`;
    const status = document.createElement('span');
    status.textContent = pin.status;
    card.append(image, title, status);
    L.marker([pin.lat, pin.lng], {icon, title: `${number}. ${pin.name}`, riseOnHover: true})
      .bindTooltip(card, {direction: 'top', offset: [0, -height / 2]})
      .on('click', () => { location.href = pin.url; })
      .addTo(map);
    bounds.extend([pin.lat, pin.lng]);
  });
  if (bounds.isValid()) map.fitBounds(bounds, {padding: [30, 30], maxZoom: 18});
})();
