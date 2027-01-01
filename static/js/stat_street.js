(() => {
  const box = document.getElementById('street-map');
  if (!box) return;
  const data = JSON.parse(document.getElementById('street-snapshot').textContent);
  const map = L.map(box);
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
    const statusClass = pin.repaired ? 'repaired' : 'unrepaired';
    const height = 36;
    const width = Math.max(height, 18 + String(number).length * 9);
    const icon = L.divIcon({
      className: 'street-marker',
      iconSize: [width, height],
      iconAnchor: [width / 2, height / 2],
      html: `<span class="street-pin ${statusClass}">${number}</span>`,
    });
    const card = document.createElement('div');
    card.className = 'street-card';
    const image = document.createElement('img');
    image.className = 'street-card-image';
    image.addEventListener('error', () => { image.hidden = true; }, {once: true});
    image.alt = '';
    image.width = 216;
    image.height = 120;
    image.loading = 'lazy';
    image.src = pin.photo;

    const details = document.createElement('div');
    details.className = 'street-card-details';
    const heading = document.createElement('div');
    heading.className = 'street-card-heading';
    const index = document.createElement('span');
    index.className = 'street-card-number';
    index.textContent = number;
    const title = document.createElement('strong');
    title.className = 'street-card-title';
    title.textContent = pin.name;
    const status = document.createElement('span');
    status.className = `badge ${statusClass}`;
    status.textContent = pin.status;
    heading.append(index, title);
    details.append(heading, status);
    card.append(image, details);

    const marker = L.marker([pin.lat, pin.lng], {icon, riseOnHover: true})
      .bindTooltip(card, {
        className: 'street-report-tooltip',
        direction: 'top',
        offset: [0, -height / 2 - 8],
        opacity: 1,
      })
      .on('click', () => { location.href = pin.url; })
      .addTo(map);
    marker.getElement()?.setAttribute('aria-label', `${number}. ${pin.name}`);
    bounds.extend([pin.lat, pin.lng]);
  });
  if (bounds.isValid()) map.fitBounds(bounds, {padding: [30, 30], maxZoom: 18});
})();
