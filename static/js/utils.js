// Shared utilities loaded on every page

const PKT = 'Asia/Karachi';

function fmtPrice(v) {
  if (v == null || isNaN(v)) return '—';
  return 'Rs ' + Number(v).toLocaleString('en-PK', {
    minimumFractionDigits: 2, maximumFractionDigits: 2
  });
}

function fmtVol(v) {
  if (v == null || isNaN(v)) return '—';
  if (v >= 1e7) return (v / 1e7).toFixed(2) + ' Cr';
  if (v >= 1e5) return (v / 1e5).toFixed(2) + ' Lac';
  return Number(v).toLocaleString('en-PK');
}

function fmtPct(v) {
  if (v == null || isNaN(v)) return '—';
  const sign = v >= 0 ? '+' : '';
  return sign + Number(v).toFixed(2) + '%';
}

function changeClass(v) {
  if (v > 0) return 'text-green';
  if (v < 0) return 'text-red';
  return 'text-dim';
}

// Update PKT clock in sidebar
function startClock() {
  const el = document.getElementById('pkt-clock');
  if (!el) return;
  function tick() {
    const now = new Date();
    el.textContent = now.toLocaleTimeString('en-PK', {
      timeZone: PKT, hour: '2-digit', minute: '2-digit', second: '2-digit'
    }) + ' PKT';
  }
  tick();
  setInterval(tick, 1000);
}

// Update market status badge
function setMarketStatus(status) {
  const badge = document.getElementById('market-status-badge');
  if (!badge) return;
  badge.className = 'market-status ' + status;
  const labels = { open: 'Market Open', pre: 'Pre-Open', closed: 'Market Closed' };
  badge.querySelector('.status-text').textContent = labels[status] || status;
}

startClock();
