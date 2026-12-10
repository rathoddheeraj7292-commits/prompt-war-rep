/* Campus Lost & Found — DaisyUI & Chart.js Dashboard Controller */

const state = {
  userId: localStorage.getItem('lfd_user_id') || 'student_aria',
  adminToken: sessionStorage.getItem('lfd_admin_token') || '',
  bootstrap: null,
  activeTab: 'radar',
  itemFilter: 'all',
  searchQuery: '',
  compressedImageBase64: null,
  activeSession: null,
  activeRecovery: null,
  lastFocusedElement: null,
  zoneChart: null,
};

const MAX_CLIENT_IMAGE_BYTES = 145 * 1024;

function showToast(message, tone = 'info') {
  const container = document.getElementById('toast-container');
  const tones = {
    info: 'alert-info bg-white text-slate-900 border-slate-300',
    success: 'alert-success bg-emerald-50 text-emerald-900 border-emerald-300',
    warning: 'alert-warning bg-amber-50 text-amber-900 border-amber-300',
    error: 'alert-error bg-red-50 text-red-900 border-red-300',
  };
  const toast = document.createElement('div');
  toast.className = `pointer-events-auto alert shadow-md border text-xs font-medium py-2.5 px-3.5 ${tones[tone] || tones.info}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => toast.remove(), 4200);
}

async function apiFetch(url, options = {}) {
  const headers = {
    'X-User-Id': state.userId,
    ...(options.headers || {}),
  };
  if (state.adminToken) {
    headers['X-Admin-Token'] = state.adminToken;
  }
  const resp = await fetch(url, { ...options, headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `Request failed (${resp.status})`);
  }
  return data;
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

async function refreshAll() {
  try {
    const [health, boot] = await Promise.all([
      apiFetch('/api/health'),
      apiFetch(`/api/bootstrap?user_id=${encodeURIComponent(state.userId)}`),
    ]);
    state.bootstrap = boot;
    document.getElementById('ai-mode-badge').textContent =
      health.ai_mode === 'gemini_live' ? 'Gemini Connected' : 'Local Demo Mode';
    renderAll();
  } catch (err) {
    showToast(err.message, 'error');
  }
}

function matchesSearch(text) {
  if (!state.searchQuery) return true;
  return String(text || '').toLowerCase().includes(state.searchQuery);
}

function renderAll() {
  const boot = state.bootstrap;
  if (!boot) return;
  const user = boot.active_user;

  const switcher = document.getElementById('user-switcher');
  switcher.innerHTML = boot.users
    .map(
      (u) =>
        `<option value="${escapeHtml(u.id)}" ${u.id === user.id ? 'selected' : ''}>${escapeHtml(
          u.display_name
        )} (${u.role === 'custodian_admin' ? 'Admin' : u.squad})</option>`
    )
    .join('');

  document.getElementById('hud-summary').textContent =
    `${user.coins} Coins \u00B7 ${user.rank_title} \u00B7 ${user.streak_days}-Day Streak`;

  const zoneSel = document.getElementById('inp-zone');
  if (zoneSel && !zoneSel.dataset.loaded) {
    zoneSel.innerHTML = boot.zones
      .map((z) => `<option value="${escapeHtml(z.id)}">${escapeHtml(z.name)}</option>`)
      .join('');
    zoneSel.dataset.loaded = '1';
  }

  const openCount = boot.items.filter((i) => i.status === 'OPEN' || i.status === 'MATCHED').length;
  const verifiedCount = boot.items.filter(
    (i) => i.status === 'VERIFIED_READY_FOR_PICKUP' || i.status === 'RECOVERED'
  ).length;
  const bountyCount = boot.items.filter((i) => i.bounty_coins > 0 && i.status !== 'RECOVERED').length;
  const matchedOrDone = boot.items.filter((i) => i.status !== 'OPEN').length;
  const recoveryPct = boot.items.length ? Math.round((matchedOrDone / boot.items.length) * 100) : 0;

  document.getElementById('stat-open-items').textContent = String(openCount);
  document.getElementById('stat-matches').textContent = String(boot.matches.length);
  document.getElementById('stat-verified').textContent = String(verifiedCount);
  document.getElementById('stat-recovery-rate').textContent = `${recoveryPct}%`;

  document.getElementById('nav-badge-matches').textContent = String(boot.matches.length);
  document.getElementById('nav-badge-bounties').textContent = String(bountyCount);

  renderMatches();
  renderZoneChart();
  renderAgentLogs();
  renderItemsGrid();
  renderVaultAndLeaderboard();

  if (typeof lucide !== 'undefined') {
    lucide.createIcons();
  }
}

function renderMatches() {
  const list = document.getElementById('matches-list');
  const itemById = Object.fromEntries(state.bootstrap.items.map((i) => [i.id, i]));
  const matches = state.bootstrap.matches.filter((m) =>
    matchesSearch(`${m.lost_title} ${m.found_title} ${m.lost_zone_name} ${m.found_zone_name}`)
  );

  if (!matches.length) {
    list.innerHTML = `
      <div class="text-center py-8 text-slate-600 text-sm">
        No matching pairs found for the current filter. Click <strong>Reset / Reload Demo Data</strong> to restore scenarios.
      </div>`;
    return;
  }

  const badgeMap = {
    PENDING_VERIFICATION: 'badge-info',
    INTERROGATING: 'badge-warning',
    APPROVED: 'badge-success',
    COMPLETED: 'badge-success',
    LOCKED: 'badge-error',
  };

  list.innerHTML = matches
    .map((m) => {
      const lostItem = itemById[m.lost_item_id] || {};
      const foundItem = itemById[m.found_item_id] || {};
      const previewItem = foundItem.image_b64 ? foundItem : lostItem;
      const badgeCls = badgeMap[m.status] || 'badge-ghost';

      const thumbHtml = previewItem.image_b64
        ? `<div class="relative w-20 h-20 rounded-lg overflow-hidden bg-slate-100 border border-slate-200 shrink-0">
             <img src="${previewItem.image_b64}" alt="${escapeHtml(m.found_title)}" class="w-full h-full object-cover ${
               previewItem.pii_blurred ? 'pii-blur-img' : ''
             }" />
             ${
               previewItem.pii_blurred
                 ? `<div class="absolute inset-0 flex items-center justify-center bg-slate-900/45">
                      <span class="text-[9px] font-bold px-1.5 py-0.5 rounded bg-white text-slate-900">PII</span>
                    </div>`
                 : ''
             }
           </div>`
        : '';

      let actionBtn = '';
      if (m.status === 'APPROVED' || m.status === 'COMPLETED') {
        actionBtn = `<button type="button" onclick="openRecoveryFromMatch('${escapeHtml(m.id)}')" class="btn btn-sm btn-success text-white">View Pickup PIN</button>`;
      } else if (m.status === 'LOCKED') {
        actionBtn = `<span class="badge badge-error badge-outline text-xs">Locked for Custodian Review</span>`;
      } else {
        actionBtn = `<button type="button" onclick="startInterrogation('${escapeHtml(m.id)}')" class="btn btn-sm btn-primary">Verify Ownership</button>`;
      }

      return `
      <div class="rounded-xl p-4 bg-slate-50 border border-slate-200 space-y-3">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="flex items-start gap-3 min-w-0">
            ${thumbHtml}
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="badge badge-sm ${badgeCls}">${escapeHtml(m.status)}</span>
                ${
                  m.bounty_coins > 0
                    ? `<span class="badge badge-sm badge-warning">+${m.bounty_coins} Coins</span>`
                    : ''
                }
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 mt-1.5 text-xs">
                <div><span class="font-semibold text-amber-800">LOST:</span> <span class="font-medium text-slate-900">${escapeHtml(m.lost_title)}</span> <span class="text-slate-500">(${escapeHtml(m.lost_zone_name)})</span></div>
                <div><span class="font-semibold text-emerald-800">FOUND:</span> <span class="font-medium text-slate-900">${escapeHtml(m.found_title)}</span> <span class="text-slate-500">(${escapeHtml(m.found_zone_name)})</span></div>
              </div>
            </div>
          </div>
          <div class="text-right shrink-0">
            <div class="text-lg font-mono-code font-bold text-blue-900">${m.hybrid_score}%</div>
            <div class="text-[11px] text-slate-500">Match Score</div>
          </div>
        </div>

        <div class="grid grid-cols-3 gap-3 text-xs">
          <div>
            <div class="flex justify-between text-slate-600 mb-0.5"><span>Semantic</span><span>${m.semantic_score}%</span></div>
            <progress class="progress progress-primary h-1.5" value="${m.semantic_score}" max="100"></progress>
          </div>
          <div>
            <div class="flex justify-between text-slate-600 mb-0.5"><span>Location</span><span>${m.spatial_score}%</span></div>
            <progress class="progress progress-success h-1.5" value="${m.spatial_score}" max="100"></progress>
          </div>
          <div>
            <div class="flex justify-between text-slate-600 mb-0.5"><span>Time</span><span>${m.temporal_score}%</span></div>
            <progress class="progress progress-warning h-1.5" value="${m.temporal_score}" max="100"></progress>
          </div>
        </div>

        <div class="flex justify-end">${actionBtn}</div>
      </div>`;
    })
    .join('');
}

function renderZoneChart() {
  const canvas = document.getElementById('zone-chart');
  if (!canvas || typeof Chart === 'undefined') return;

  const zoneCounts = {};
  for (const item of state.bootstrap.items) {
    zoneCounts[item.zone_name] = (zoneCounts[item.zone_name] || 0) + 1;
  }
  const labels = Object.keys(zoneCounts);
  const data = Object.values(zoneCounts);

  if (state.zoneChart) {
    state.zoneChart.data.labels = labels;
    state.zoneChart.data.datasets[0].data = data;
    state.zoneChart.update();
    return;
  }

  state.zoneChart = new Chart(canvas.getContext('2d'), {
    type: 'doughnut',
    data: {
      labels,
      datasets: [
        {
          data,
          backgroundColor: ['#1e3a8a', '#059669', '#d97706', '#2563eb', '#0f766e', '#64748b'],
          borderWidth: 1,
          borderColor: '#ffffff',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: {
          position: 'right',
          labels: { boxWidth: 10, font: { size: 11 }, color: '#334155' },
        },
      },
    },
  });
}

function renderAgentLogs() {
  const container = document.getElementById('agent-logs-list');
  const logs = state.bootstrap.agent_logs;
  if (!logs.length) {
    container.innerHTML = `<div class="text-xs text-slate-600 text-center py-6">No pipeline events recorded yet.</div>`;
    return;
  }

  const labelMap = {
    intake_agent: 'Intake',
    matchmaker_agent: 'Matchmaker',
    detective_agent: 'Detective',
    coordinator_agent: 'Coordinator',
  };

  container.innerHTML = logs
    .map(
      (l) => `
    <div class="rounded-lg p-3 bg-slate-50 border border-slate-200 text-xs space-y-1">
      <div class="flex items-center justify-between gap-2">
        <span class="font-semibold text-blue-900">${escapeHtml(labelMap[l.agent_name] || l.agent_name)}</span>
        <span class="font-mono-code text-[11px] text-slate-500">${escapeHtml(l.status)} &middot; ${l.latency_ms}ms</span>
      </div>
      <p class="text-slate-700 leading-relaxed">${escapeHtml(l.summary)}</p>
    </div>`
    )
    .join('');
}

function renderItemsGrid() {
  const grid = document.getElementById('items-grid');
  let items = state.bootstrap.items.filter((i) =>
    matchesSearch(`${i.title} ${i.description} ${i.zone_name} ${i.category}`)
  );
  if (state.itemFilter === 'lost') items = items.filter((i) => i.item_type === 'lost');
  if (state.itemFilter === 'found') items = items.filter((i) => i.item_type === 'found');
  if (state.itemFilter === 'bounty') items = items.filter((i) => i.bounty_coins > 0);

  if (!items.length) {
    grid.innerHTML = `<div class="col-span-full text-center py-6 text-xs text-slate-600">No items match the current filter.</div>`;
    return;
  }

  grid.innerHTML = items
    .map((item) => {
      const typeBadge =
        item.item_type === 'lost' ? 'badge-warning badge-outline' : 'badge-success badge-outline';
      const thumbHtml = item.image_b64
        ? `<div class="relative h-32 rounded-lg overflow-hidden bg-slate-100 border border-slate-200 mb-3">
             <img src="${item.image_b64}" alt="${escapeHtml(item.title)}" class="w-full h-full object-cover ${
               item.pii_blurred ? 'pii-blur-img' : ''
             }" />
             ${
               item.pii_blurred
                 ? `<div class="absolute inset-0 flex items-center justify-center bg-slate-900/40">
                      <span class="badge bg-white text-slate-900 border-slate-300 text-[11px] font-semibold">PII Redacted</span>
                    </div>`
                 : ''
             }
           </div>`
        : '';

      const traits = (item.public_traits || [])
        .map((t) => `<span class="badge badge-sm badge-ghost text-slate-700">${escapeHtml(t)}</span>`)
        .join('');

      return `
      <div class="card bg-slate-50 border border-slate-200 p-4 flex flex-col justify-between">
        <div>
          ${thumbHtml}
          <div class="flex items-center justify-between gap-2 mb-1.5">
            <div class="flex items-center gap-1.5">
              <span class="badge badge-sm uppercase font-semibold ${typeBadge}">${escapeHtml(item.item_type)}</span>
              ${
                item.bounty_coins > 0
                  ? `<span class="badge badge-sm badge-warning font-semibold">+${item.bounty_coins} Bounty</span>`
                  : ''
              }
            </div>
            <span class="text-[11px] text-slate-600 font-mono-code">${escapeHtml(item.status)}</span>
          </div>
          <h3 class="text-sm font-semibold text-slate-900">${escapeHtml(item.title)}</h3>
          <p class="text-xs text-slate-600 mt-1 line-clamp-2">${escapeHtml(item.description)}</p>
          <div class="flex flex-wrap gap-1 mt-2.5">${traits}</div>
        </div>
        <div class="mt-3 pt-2.5 border-t border-slate-200 flex items-center justify-between text-xs text-slate-600">
          <span>${escapeHtml(item.zone_name)}</span>
          <span>${escapeHtml(item.reporter_name)}</span>
        </div>
      </div>`;
    })
    .join('');
}

function renderVaultAndLeaderboard() {
  const boot = state.bootstrap;
  const catalog = document.getElementById('rewards-catalog-grid');
  catalog.innerHTML = boot.rewards_catalog
    .map((r) => {
      const canAfford = boot.active_user.coins >= r.coin_cost && r.stock > 0;
      return `
      <div class="rounded-xl p-4 bg-slate-50 border border-slate-200 flex flex-col justify-between gap-3">
        <div>
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold text-blue-900">${escapeHtml(r.partner_name)}</span>
            <span class="font-mono-code text-xs font-bold text-slate-900">${r.coin_cost} Coins</span>
          </div>
          <div class="text-sm font-semibold text-slate-900 mt-1">${escapeHtml(r.title)}</div>
          <p class="text-xs text-slate-600 mt-1">${escapeHtml(r.description)}</p>
        </div>
        <div class="flex items-center justify-between pt-2 border-t border-slate-200">
          <span class="text-xs text-slate-500">${r.stock} available</span>
          <button type="button" onclick="redeemReward('${escapeHtml(r.id)}')" ${canAfford ? '' : 'disabled'}
                  class="btn btn-xs ${canAfford ? 'btn-primary' : 'btn-disabled'}">
            Redeem
          </button>
        </div>
      </div>`;
    })
    .join('');

  const vouchersEl = document.getElementById('my-vouchers-list');
  if (!boot.redeemed_vouchers.length) {
    vouchersEl.innerHTML = `<div class="text-xs text-slate-600">No redeemed vouchers yet.</div>`;
  } else {
    vouchersEl.innerHTML = boot.redeemed_vouchers
      .map(
        (v) => `
      <div class="rounded-lg p-3 bg-emerald-50 border border-emerald-200 flex items-center justify-between gap-2">
        <div>
          <div class="text-xs font-semibold text-slate-900">${escapeHtml(v.partner_name)} &mdash; ${escapeHtml(v.reward_title)}</div>
          <div class="text-xs font-mono-code text-emerald-800 font-bold mt-0.5">${escapeHtml(v.voucher_code)}</div>
        </div>
        <button type="button" aria-label="Copy voucher code ${escapeHtml(v.voucher_code)}" onclick="copyText('${escapeHtml(v.voucher_code)}')"
                class="btn btn-xs btn-outline">
          Copy
        </button>
      </div>`
      )
      .join('');
  }

  const maxSquadCoins = Math.max(1, ...boot.squad_leaderboard.map((s) => s.total_coins));
  document.getElementById('squad-leaderboard-list').innerHTML = boot.squad_leaderboard
    .map(
      (s, idx) => `
    <div class="space-y-1">
      <div class="flex items-center justify-between text-xs">
        <span class="font-semibold text-slate-900">#${idx + 1} ${escapeHtml(s.squad)}</span>
        <span class="font-mono-code text-slate-700">${s.total_coins} Coins &middot; ${s.total_returns} returns</span>
      </div>
      <progress class="progress progress-primary h-2" value="${Math.round((s.total_coins / maxSquadCoins) * 100)}" max="100"></progress>
    </div>`
    )
    .join('');

  document.getElementById('user-leaderboard-list').innerHTML = boot.leaderboard_users
    .map(
      (u, idx) => `
    <div class="flex items-center justify-between rounded-lg px-3 py-2 bg-slate-50 border border-slate-200 text-xs">
      <div>
        <span class="font-mono-code text-slate-500 mr-2">#${idx + 1}</span>
        <span class="font-semibold text-slate-900">${escapeHtml(u.display_name)}</span>
        <span class="text-slate-600 ml-1">(${escapeHtml(u.rank_title)})</span>
      </div>
      <span class="font-mono-code font-bold text-blue-900">${u.coins}</span>
    </div>`
    )
    .join('');
}

function setDirectoryFilter(filterName) {
  state.itemFilter = filterName;
  document.querySelectorAll('.filter-chip').forEach((c) => {
    c.classList.toggle('btn-active', c.dataset.filter === filterName);
  });
  renderItemsGrid();
}

function switchTab(tabName, jumpBounty = false) {
  state.activeTab = tabName;
  document.querySelectorAll('.nav-tab').forEach((btn) => {
    const isBountyBtn = btn.dataset.bountyJump === '1';
    const isMatch = btn.dataset.tab === tabName && (jumpBounty ? isBountyBtn : !isBountyBtn);
    btn.classList.toggle('bg-blue-50', isMatch);
    btn.classList.toggle('text-blue-900', isMatch);
    btn.classList.toggle('text-slate-700', !isMatch);
  });
  document.querySelectorAll('.tab-view').forEach((sec) => {
    sec.classList.toggle('hidden', sec.id !== `view-${tabName}`);
  });
  if (jumpBounty) {
    setDirectoryFilter('bounty');
    document.getElementById('directory-section')?.scrollIntoView({ behavior: 'smooth' });
  }
  const drawer = document.getElementById('sidebar-drawer');
  if (drawer) drawer.checked = false;

  if (tabName === 'admin' && state.adminToken) {
    loadAdminQueue();
  }
}

window.switchTab = switchTab;

window.copyText = (txt) => {
  navigator.clipboard?.writeText(txt);
  showToast(`Copied code: ${txt}`, 'success');
};

window.redeemReward = async (rewardId) => {
  try {
    const res = await apiFetch('/api/rewards/redeem', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reward_id: rewardId }),
    });
    showToast(`Redeemed! Voucher code: ${res.voucher.voucher_code}`, 'success');
    await refreshAll();
  } catch (err) {
    showToast(err.message, 'error');
  }
};

window.startInterrogation = async (matchId) => {
  try {
    state.lastFocusedElement = document.activeElement;
    const res = await apiFetch('/api/interrogations/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ match_id: matchId }),
    });
    state.activeSession = res.session;
    state.activeRecovery = null;
    openDetectiveModal();
  } catch (err) {
    showToast(err.message, 'error');
  }
};

window.openRecoveryFromMatch = (matchId) => {
  const m = state.bootstrap.matches.find((x) => x.id === matchId);
  if (!m || !m.recovery_id) return;
  state.lastFocusedElement = document.activeElement;
  state.activeSession = {
    id: 'completed',
    status: 'APPROVED',
    confidence_score: 100,
    messages: [{ role: 'verifier', text: 'Ownership verified. Present your 6-digit PIN at the Custodian Desk.' }],
  };
  state.activeRecovery = {
    id: m.recovery_id,
    custodian_desk: m.custodian_desk,
    locker_code: m.locker_code,
    handover_pin: m.handover_pin || '••••••',
    mystery_perk_code: m.mystery_perk_code || '',
    mystery_perk_title: m.mystery_perk_title || 'Partner Perk',
    mystery_revealed: Boolean(m.mystery_revealed),
  };
  openDetectiveModal();
};

function openDetectiveModal() {
  const modal = document.getElementById('detective-modal');
  modal.classList.remove('hidden');
  modal.classList.add('flex');
  renderDetectiveModal();
  document.getElementById('btn-close-detective').focus();
}

function closeDetectiveModal() {
  const modal = document.getElementById('detective-modal');
  modal.classList.add('hidden');
  modal.classList.remove('flex');
  if (state.lastFocusedElement && typeof state.lastFocusedElement.focus === 'function') {
    state.lastFocusedElement.focus();
  }
}

function renderDetectiveModal() {
  const sess = state.activeSession;
  if (!sess) return;
  const conf = Math.round(sess.confidence_score || 0);
  document.getElementById('detective-confidence-label').textContent = `${conf}%`;
  document.getElementById('detective-confidence-bar').value = conf;

  const msgBox = document.getElementById('detective-messages');
  msgBox.innerHTML = (sess.messages || [])
    .map((m) => {
      const isVerifier = m.role === 'verifier' || m.role === 'detective';
      return `
      <div class="chat ${isVerifier ? 'chat-start' : 'chat-end'}">
        <div class="chat-bubble text-xs ${
          isVerifier ? 'bg-slate-100 text-slate-900 border border-slate-200' : 'bg-blue-900 text-white'
        }">
          ${escapeHtml(m.text)}
        </div>
      </div>`;
    })
    .join('');
  msgBox.scrollTop = msgBox.scrollHeight;

  document.getElementById('detective-form').classList.toggle('hidden', sess.status !== 'ACTIVE');

  const recPanel = document.getElementById('recovery-unlock-panel');
  const rec = state.activeRecovery;
  if (rec) {
    recPanel.classList.remove('hidden');
    document.getElementById('rec-desk-info').textContent = `${rec.custodian_desk} \u00B7 Locker ${rec.locker_code}`;
    document.getElementById('rec-pin').textContent = rec.handover_pin;
    document.getElementById('mystery-unrevealed').classList.toggle('hidden', Boolean(rec.mystery_revealed));
    document.getElementById('mystery-revealed-box').classList.toggle('hidden', !rec.mystery_revealed);
    if (rec.mystery_revealed) {
      document.getElementById('mystery-title').textContent = rec.mystery_perk_title;
      document.getElementById('mystery-code').textContent = rec.mystery_perk_code;
    }
  } else {
    recPanel.classList.add('hidden');
  }
}

async function compressImageFileClient(file) {
  if (file.size > 2 * 1024 * 1024) {
    throw new Error('Image exceeds 2 MB raw upload limit.');
  }
  const bitmap = await createImageBitmap(file);
  const canvas = document.createElement('canvas');
  let maxDim = 900;
  let quality = 0.78;
  let dataUrl = '';

  for (let i = 0; i < 6; i++) {
    const scale = Math.min(1, maxDim / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const ctx = canvas.getContext('2d');
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    dataUrl = canvas.toDataURL('image/jpeg', quality);
    const approxBytes = Math.round((dataUrl.length * 3) / 4);
    if (approxBytes < MAX_CLIENT_IMAGE_BYTES) break;
    quality = Math.max(0.35, quality - 0.12);
    maxDim = Math.round(maxDim * 0.75);
  }
  return dataUrl;
}

async function handleImageSelected(file) {
  try {
    const dataUrl = await compressImageFileClient(file);
    state.compressedImageBase64 = dataUrl;
    const kb = Math.round((dataUrl.length * 3) / 4 / 1024);
    document.getElementById('image-preview').src = dataUrl;
    document.getElementById('image-meta').textContent = `Compressed: ${kb} KB (EXIF stripped)`;
    document.getElementById('drop-prompt').classList.add('hidden');
    document.getElementById('image-preview-wrap').classList.remove('hidden');
  } catch (err) {
    showToast(err.message, 'error');
  }
}

async function loadAdminQueue() {
  const errBanner = document.getElementById('admin-error-banner');
  try {
    const data = await apiFetch('/api/admin/queue');
    errBanner.classList.add('hidden');
    renderAdminPanels(data);
  } catch (err) {
    errBanner.textContent = err.message;
    errBanner.classList.remove('hidden');
  }
}

function renderAdminPanels(data) {
  const pickups = document.getElementById('admin-pickups-list');
  if (!data.pending_pickups.length) {
    pickups.innerHTML = `<div class="text-xs text-slate-600">No active locker handovers.</div>`;
  } else {
    pickups.innerHTML = data.pending_pickups
      .map((p) => {
        const done = Boolean(p.completed_at);
        return `
        <div class="rounded-lg p-3.5 bg-slate-50 border border-slate-200 space-y-2">
          <div class="flex items-center justify-between">
            <div class="text-xs font-semibold text-slate-900">${escapeHtml(p.lost_title)}</div>
            <span class="badge badge-sm font-mono-code ${done ? 'badge-success' : 'badge-warning'}">${
              done ? 'RECOVERED' : `LOCKER ${escapeHtml(p.locker_code)}`
            }</span>
          </div>
          <div class="text-xs text-slate-600">Owner: ${escapeHtml(p.owner_name)} &middot; Finder: ${escapeHtml(p.finder_name)} &middot; PIN: <span class="font-mono-code text-blue-900 font-semibold">${escapeHtml(p.handover_pin)}</span></div>
          ${
            done
              ? ''
              : `<div class="flex gap-2">
                   <label for="pin-input-${escapeHtml(p.id)}" class="sr-only">6-digit pickup PIN</label>
                   <input id="pin-input-${escapeHtml(p.id)}" type="text" maxlength="6" placeholder="6-digit PIN" class="input input-bordered input-xs flex-1 font-mono-code bg-white text-slate-900" />
                   <button type="button" onclick="verifyHandoverPin('${escapeHtml(p.id)}')" class="btn btn-xs btn-success text-white">Confirm</button>
                 </div>`
          }
        </div>`;
      })
      .join('');
  }

  const locked = document.getElementById('admin-locked-list');
  if (!data.locked_claims.length) {
    locked.innerHTML = `<div class="text-xs text-slate-600">No locked claims pending review.</div>`;
  } else {
    locked.innerHTML = data.locked_claims
      .map(
        (c) => `
      <div class="rounded-lg p-3.5 bg-red-50 border border-red-200 space-y-2">
        <div class="text-xs font-semibold text-slate-900">${escapeHtml(c.lost_title)} &harr; ${escapeHtml(c.found_title)}</div>
        <div class="text-xs text-slate-700">Claimant: ${escapeHtml(c.claimant_name || 'Unknown')} &middot; Attempts: ${c.attempts || 2} &middot; Score: ${c.confidence_score || 0}%</div>
        <div class="text-xs text-blue-900 font-medium">Sealed Details: ${escapeHtml((c.hidden_traits || []).join(', '))}</div>
        <div class="flex gap-2">
          <button type="button" onclick="resolveLocked('${escapeHtml(c.id)}', 'approve')" class="btn btn-xs btn-success text-white">Approve In-Person</button>
          <button type="button" onclick="resolveLocked('${escapeHtml(c.id)}', 'reject')" class="btn btn-xs btn-error text-white">Reject &amp; Reopen</button>
        </div>
      </div>`
      )
      .join('');
  }
}

window.verifyHandoverPin = async (recoveryId) => {
  const input = document.getElementById(`pin-input-${recoveryId}`);
  try {
    await apiFetch('/api/admin/verify-pin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ recovery_id: recoveryId, pin: input.value.trim() }),
    });
    showToast('Handover PIN verified. Item marked RECOVERED.', 'success');
    await Promise.all([loadAdminQueue(), refreshAll()]);
  } catch (err) {
    showToast(err.message, 'error');
  }
};

window.resolveLocked = async (matchId, action) => {
  try {
    await apiFetch('/api/admin/resolve-locked', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ match_id: matchId, action }),
    });
    showToast(`Locked claim ${action}d.`, 'info');
    await Promise.all([loadAdminQueue(), refreshAll()]);
  } catch (err) {
    showToast(err.message, 'error');
  }
};

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.nav-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      switchTab(btn.dataset.tab, btn.dataset.bountyJump === '1');
    });
  });

  document.querySelectorAll('.filter-chip').forEach((chip) => {
    chip.addEventListener('click', () => setDirectoryFilter(chip.dataset.filter));
  });

  document.getElementById('global-search').addEventListener('input', (e) => {
    state.searchQuery = e.target.value.trim().toLowerCase();
    renderMatches();
    renderItemsGrid();
  });

  document.getElementById('user-switcher').addEventListener('change', async (e) => {
    state.userId = e.target.value;
    localStorage.setItem('lfd_user_id', state.userId);
    await refreshAll();
  });

  document.getElementById('btn-checkin').addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/rewards/checkin', { method: 'POST' });
      showToast(`Daily Check-in: +${res.coins_earned} Coins (${res.streak_multiplier}x streak).`, 'success');
      await refreshAll();
    } catch (err) {
      showToast(err.message, 'warning');
    }
  });

  document.getElementById('btn-seed-demo').addEventListener('click', async () => {
    try {
      await apiFetch('/api/demo/seed?reset=true', { method: 'POST' });
      showToast('Demo data reset and reloaded.', 'info');
      await refreshAll();
    } catch (err) {
      showToast(err.message, 'error');
    }
  });

  document.querySelectorAll('input[name="item_type"]').forEach((r) => {
    r.addEventListener('change', (e) => {
      document.getElementById('bounty-box').classList.toggle('hidden', e.target.value !== 'lost');
    });
  });
  document.getElementById('inp-bounty-toggle').addEventListener('change', (e) => {
    document.getElementById('bounty-fields').classList.toggle('hidden', !e.target.checked);
  });

  const dropZone = document.getElementById('drop-zone');
  const fileInp = document.getElementById('inp-image');
  dropZone.addEventListener('click', (e) => {
    if (e.target.id !== 'btn-clear-image') fileInp.click();
  });
  fileInp.addEventListener('change', (e) => {
    if (e.target.files?.[0]) handleImageSelected(e.target.files[0]);
  });
  dropZone.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropZone.classList.add('border-blue-800');
  });
  dropZone.addEventListener('dragleave', () => dropZone.classList.remove('border-blue-800'));
  dropZone.addEventListener('drop', (e) => {
    e.preventDefault();
    dropZone.classList.remove('border-blue-800');
    if (e.dataTransfer.files?.[0]) handleImageSelected(e.dataTransfer.files[0]);
  });
  document.getElementById('btn-clear-image').addEventListener('click', () => {
    state.compressedImageBase64 = null;
    fileInp.value = '';
    document.getElementById('drop-prompt').classList.remove('hidden');
    document.getElementById('image-preview-wrap').classList.add('hidden');
  });

  document.getElementById('report-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const statusBox = document.getElementById('intake-status');
    statusBox.classList.remove('hidden');
    try {
      const itemType = document.querySelector('input[name="item_type"]:checked').value;
      const bountyOn = itemType === 'lost' && document.getElementById('inp-bounty-toggle').checked;
      const tsInput = document.getElementById('inp-timestamp').value;
      const payload = {
        item_type: itemType,
        title: document.getElementById('inp-title').value,
        description: document.getElementById('inp-desc').value,
        zone_id: document.getElementById('inp-zone').value,
        event_timestamp: tsInput ? new Date(tsInput).toISOString() : new Date().toISOString(),
        hidden_clue: document.getElementById('inp-hidden-clue').value,
        bounty_coins: bountyOn ? Number(document.getElementById('inp-bounty-coins').value || 150) : 0,
        bounty_tag: bountyOn ? document.getElementById('inp-bounty-tag').value : '',
        image_base64: state.compressedImageBase64,
      };
      const res = await apiFetch('/api/items', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      e.target.reset();
      document.getElementById('btn-clear-image').click();
      const matchMsg = res.matches.length ? ` Matched ${res.matches.length} candidate(s).` : '';
      const coinMsg = res.coins_awarded ? ` +${res.coins_awarded} Coins earned.` : '';
      showToast(`Report submitted.${coinMsg}${matchMsg}`, 'success');
      await refreshAll();
      switchTab('radar');
    } catch (err) {
      showToast(err.message, 'error');
    } finally {
      statusBox.classList.add('hidden');
    }
  });

  document.getElementById('btn-close-detective').addEventListener('click', closeDetectiveModal);
  document.addEventListener('keydown', (e) => {
    const modal = document.getElementById('detective-modal');
    if (e.key === 'Escape' && !modal.classList.contains('hidden')) {
      closeDetectiveModal();
    }
  });

  document.getElementById('detective-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = document.getElementById('inp-detective-answer');
    const answer = inp.value.trim();
    if (!answer || !state.activeSession) return;
    inp.value = '';
    try {
      const res = await apiFetch(`/api/interrogations/${state.activeSession.id}/answer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ answer }),
      });
      state.activeSession = res.session;
      if (res.recovery) {
        state.activeRecovery = res.recovery;
        showToast(`Verified! Pickup PIN ${res.recovery.handover_pin} issued.`, 'success');
      } else if (res.session.status === 'LOCKED') {
        showToast('Verification locked after 2 unsuccessful attempts.', 'error');
      }
      renderDetectiveModal();
      await refreshAll();
    } catch (err) {
      showToast(err.message, 'error');
    }
  });

  document.getElementById('mystery-card').addEventListener('click', async () => {
    const rec = state.activeRecovery;
    if (!rec) return;
    if (rec.mystery_revealed) {
      if (rec.mystery_perk_code) window.copyText(rec.mystery_perk_code);
      return;
    }
    try {
      const res = await apiFetch(`/api/recoveries/${rec.id}/reveal`, { method: 'POST' });
      rec.mystery_revealed = true;
      rec.mystery_perk_code = res.mystery_perk_code;
      rec.mystery_perk_title = res.mystery_perk_title;
      renderDetectiveModal();
      showToast(`Partner Perk Unlocked: ${res.mystery_perk_code}`, 'success');
    } catch (err) {
      showToast(err.message, 'error');
    }
  });

  document.getElementById('btn-unlock-admin').addEventListener('click', async () => {
    state.adminToken = document.getElementById('inp-admin-token').value.trim();
    sessionStorage.setItem('lfd_admin_token', state.adminToken);
    await loadAdminQueue();
  });

  switchTab('radar');
  refreshAll();
});
