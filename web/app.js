const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

const STAGES = ['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED'];

const state = {
  token: localStorage.getItem('twiggy-token') || null,
  sessionId: localStorage.getItem('twiggy-session') || ('sess_' + Math.random().toString(36).slice(2, 10)),
  profile: {
    name: 'Guest Foody',
    city: 'Bengaluru',
    address: 'Indiranagar, 12th Main, Bengaluru',
    lat: 12.9784,
    lng: 77.6408,
    diet: 'veg',
    allergens: [],
    budget: 500,
  },
  isGuest: true,
  email: null,
  cart: { items: [], total: 0, item_count: 0 },
  pendingPreview: null,
  orders: [],
  context: null,
  exploreRestaurants: [],
  activeCuisine: 'all',
  voiceReply: false,
  mcpTools: [],
  groupId: new URLSearchParams(window.location.search).get('group') || localStorage.getItem('twiggy-group') || null,
  orderEventSource: null,
  lastAnnouncedStages: {},
};

localStorage.setItem('twiggy-session', state.sessionId);

function toast(msg) {
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = msg;
  $('#toastContainer').appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function formatMarkdown(text) {
  return escapeHtml(text)
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/\n/g, '<br>');
}

async function apiFetch(path, options = {}, _retried = false) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  if (state.token) headers['Authorization'] = `Bearer ${state.token}`;
  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !_retried) {
    state.token = null;
    localStorage.removeItem('twiggy-token');
    await ensureToken();
    return apiFetch(path, options, true);
  }
  return { ok: res.ok, status: res.status, data };
}

async function mcpCall(name, args = {}) {
  await ensureToken();
  const { data } = await apiFetch('/mcp', {
    method: 'POST',
    body: JSON.stringify({
      jsonrpc: '2.0',
      id: Date.now(),
      method: 'tools/call',
      params: { name, arguments: args },
    }),
  });
  return data?.result?.structuredContent || { error: data?.error?.message || 'MCP request failed' };
}

async function ensureToken() {
  if (state.token) return state.token;
  const savedProfile = (() => {
    try { return JSON.parse(localStorage.getItem('twiggy-profile') || 'null'); } catch { return null; }
  })();
  if (savedProfile) state.profile = { ...state.profile, ...savedProfile };

  const res = await fetch('/api/eval/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(state.profile),
  });
  const data = await res.json();
  state.token = data.token;
  state.profile = { ...state.profile, ...(data.profile || {}) };
  state.isGuest = true;
  localStorage.setItem('twiggy-token', state.token);
  localStorage.setItem('twiggy-profile', JSON.stringify(state.profile));
  return state.token;
}

async function loadProfileAndContext() {
  await ensureToken();
  const profRes = await apiFetch('/api/profile');
  if (profRes.ok && profRes.data?.profile) {
    state.profile = profRes.data.profile;
    state.isGuest = profRes.data.is_guest;
    state.email = profRes.data.email;
    localStorage.setItem('twiggy-profile', JSON.stringify(state.profile));
  }

  const ctxRes = await apiFetch(`/api/context?city=${encodeURIComponent(state.profile.city)}`);
  if (ctxRes.ok) {
    state.context = ctxRes.data;
    renderContextBanner();
    populateProfileModal();
  }
  renderProfileIndicators();
}

function renderContextBanner() {
  const ctx = state.context;
  if (!ctx) return;
  $('#mealSlotLabel').textContent = `${ctx.meal_slot.toUpperCase()} · MCP FOOD COMPANION`;
  $('#heroTitle').innerHTML = `${escapeHtml(ctx.greeting)}, <em>let's eat well.</em>`;
  $('#weatherPill').textContent = ctx.weather_suggestion;
  $('#citySelect').value = state.profile.city;
  $('#welcomeHeading').textContent = `${ctx.meal_slot}: What sounds good?`;

  if (ctx.contextual_chips?.length) {
    const chipsHtml = [
      ...ctx.contextual_chips.map((c) => `<button data-prompt="${escapeHtml(c.prompt)}">✦ ${escapeHtml(c.label)}</button>`),
      `<button data-prompt="Kuch teekha 300 ke andar jaldi bhejo">🗣️ Hinglish: Kuch teekha jaldi</button>`,
      `<button data-prompt="Order my usual">⭐ My usual</button>`,
    ].join('');
    $('#suggestionChips').innerHTML = chipsHtml;
    bindChipButtons();
  }
}

function renderProfileIndicators() {
  const p = state.profile;
  const displayName = p.name || (state.email ? state.email.split('@')[0] : 'Guest Foody');
  $('#userDisplayName').textContent = displayName;
  $('#userAvatar').textContent = displayName.charAt(0).toUpperCase();
  const allergenTxt = p.allergens?.length ? `no ${p.allergens.join(', ')}` : 'no allergens';
  $('#userDietMeta').textContent = `${p.diet} · ${allergenTxt}`;
  $('#authBtnLabel').textContent = state.isGuest ? 'Sign in / Profile' : displayName;
  $('#stripDiet').textContent = p.diet;
  $('#stripAllergens').textContent = p.allergens?.length ? p.allergens.join(', ') : 'none';
  $('#stripBudget').textContent = `₹${p.budget}`;
  const dietEmoji = { veg: '🥗', jain: '🪷', eggetarian: '🥚', nonveg: '🍗' }[p.diet] || '🍽️';
  $('#topbarDietText').textContent = `${dietEmoji} ${p.diet}` + (p.allergens?.length ? ` · no ${p.allergens.join(', ')}` : '');
  updateMcpInspectorMeta();
  renderCart();
}

function renderCart() {
  const { items = [], total = 0, item_count = 0 } = state.cart;
  $('#cartCount').textContent = item_count;
  $('#cartTotal').textContent = `₹${total}`;
  $('#clearCartBtn').classList.toggle('hidden', !items.length);
  $('#reviewOrderBtn').disabled = !items.length;

  const budget = state.profile.budget || 500;
  const pct = Math.min(100, Math.round((total / budget) * 100));
  $('#budgetMeterLabel').textContent = `₹${total} / ₹${budget}`;
  const fill = $('#budgetBarFill');
  fill.style.width = `${pct}%`;
  fill.classList.toggle('over', total > budget);

  if (!items.length) {
    $('#cartItems').innerHTML = `
      <div class="empty-cart">
        <div class="empty-cart-icon">🛍️</div>
        <p>Your cart is waiting<br>for something delicious.</p>
      </div>`;
    return;
  }

  $('#cartItems').innerHTML = items.map((x) => `
    <div class="cart-row">
      <div class="cart-row-info">
        <b>${escapeHtml(x.dish.name)}</b>
        <small>${escapeHtml(x.restaurant.name)} · ₹${x.dish.price}</small>
      </div>
      <div class="qty-controls">
        <button class="qty-btn" data-cart-dec="${x.dish.id}" data-qty="${x.quantity}">−</button>
        <span>${x.quantity}</span>
        <button class="qty-btn" data-cart-inc="${x.dish.id}">+</button>
      </div>
      <div class="cart-line-total">₹${x.line_total}</div>
    </div>
  `).join('');

  $$('[data-cart-inc]').forEach((b) => (b.onclick = () => addDishToCart(b.dataset.cartInc, 1, 'add')));
  $$('[data-cart-dec]').forEach((b) => {
    b.onclick = () => {
      const q = Number(b.dataset.qty) - 1;
      addDishToCart(b.dataset.cartDec, q, q <= 0 ? 'remove' : 'set');
    };
  });
}

async function refreshCart() {
  state.cart = await mcpCall('view_cart', {});
  renderCart();
}

async function addDishToCart(dishId, quantity = 1, mode = 'add') {
  const res = await mcpCall('add_to_cart', { dish_id: dishId, quantity, mode });
  if (res.error) {
    toast(res.error);
    return;
  }
  state.cart = res.cart;
  renderCart();
  if (mode === 'add') toast(`Added ${res.dish.name} to cart`);
}

// --- Chat & SSE Streaming (G1) ---

function bindChipButtons() {
  $$('#suggestionChips button').forEach((btn) => {
    btn.onclick = () => {
      $('#chatInput').value = btn.dataset.prompt;
      $('#chatForm').requestSubmit();
    };
  });
}

function appendUserMessage(text) {
  $('#welcomeHero')?.classList.add('hidden');
  const wrap = document.createElement('div');
  wrap.className = 'msg-wrap user';
  wrap.innerHTML = `<div class="msg-bubble">${escapeHtml(text)}</div>`;
  $('#chatMessages').appendChild(wrap);
  scrollChat();
}

function createBotMessageSlot() {
  $('#welcomeHero')?.classList.add('hidden');
  const wrap = document.createElement('div');
  wrap.className = 'msg-wrap bot';
  wrap.innerHTML = `
    <details class="trace-details hidden">
      <summary></summary>
      <div class="trace-steps"></div>
    </details>
    <div class="msg-bubble">...</div>
    <div class="cards-slot"></div>
  `;
  $('#chatMessages').appendChild(wrap);
  scrollChat();
  return wrap;
}

function scrollChat() {
  const box = $('#chatMessages');
  box.scrollTop = box.scrollHeight;
}

function renderDishCards(dishes) {
  if (!dishes?.length) return '';
  return `<div class="dish-grid">${dishes.map((d) => {
    const spice = '🌶️'.repeat(Math.max(0, Math.min(3, Math.ceil((d.spice_level || 0) / 2))));
    const allergens = (d.allergens || []).map((a) => `<span class="tag allergen">${escapeHtml(a)}</span>`).join('');
    const jain = d.jain_friendly ? `<span class="tag jain">Jain</span>` : '';
    const closed = d.restaurant?.is_open === false;
    return `
      <div class="dish-card">
        <div class="dish-card-top">
          <div class="dish-title">
            <span class="veg-dot ${escapeHtml(d.veg_type)}"></span>
            <span>${escapeHtml(d.name)}</span>
          </div>
          <div class="dish-price">₹${d.price}</div>
        </div>
        <div class="dish-rest">${escapeHtml(d.restaurant?.name || '')} · ★ ${d.rating} · ${d.eta_minutes || d.prep_minutes} min</div>
        <div class="dish-tags">
          ${jain}
          ${spice ? `<span class="tag">${spice}</span>` : `<span class="tag">Mild</span>`}
          ${allergens}
          ${closed ? `<span class="tag closed">Closed</span>` : ''}
        </div>
        <div class="dish-card-foot">
          <span class="tag">${escapeHtml(d.restaurant?.cuisine || '')}</span>
          <button class="btn-sm add" data-add-dish="${d.id}" ${closed ? 'disabled' : ''}>+ Add</button>
        </div>
      </div>`;
  }).join('')}</div>`;
}

function renderInlinePreviewCard(prev) {
  if (!prev) return '';
  return `
    <div class="inline-card">
      <div class="inline-card-head">
        <div><div class="eyebrow">ORDER PREVIEW READY</div><strong>₹${prev.total} · ETA ~${prev.eta_minutes} min</strong></div>
        <button class="btn-primary" data-confirm-preview="${escapeHtml(prev.confirmation_id)}">Yes, place order →</button>
      </div>
      ${prev.items.map((x) => `<div class="preview-item"><span>${x.quantity}× ${escapeHtml(x.dish.name)} (${escapeHtml(x.restaurant.name)})</span><strong>₹${x.line_total}</strong></div>`).join('')}
    </div>`;
}

function renderInlineOrderCard(ord) {
  if (!ord) return '';
  const idx = STAGES.indexOf(ord.status);
  const segs = STAGES.map((st, i) => {
    const cls = ord.status === 'CANCELLED' ? '' : (i < idx || ord.status === 'DELIVERED' ? 'done' : (i === idx ? 'current' : ''));
    return `<div class="stage-seg ${cls}" title="${st}"></div>`;
  }).join('');
  const canCancel = !['OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED'].includes(ord.status);
  return `
    <div class="inline-card" data-inline-order="${escapeHtml(ord.order_id)}">
      <div class="inline-card-head">
        <div><strong>${escapeHtml(ord.order_id)}</strong> · ₹${ord.total}</div>
        <span class="status-pill ${escapeHtml(ord.status)}">${escapeHtml(ord.status.replace(/_/g, ' '))}</span>
      </div>
      <div class="stage-bar">${segs}</div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
        <small style="color:var(--muted)">ETA ~${ord.eta_minutes || 25} min</small>
        ${canCancel ? `<button class="btn-sm" data-cancel-order="${escapeHtml(ord.order_id)}">Cancel order</button>` : ''}
      </div>
    </div>`;
}

function speakText(text) {
  if (!state.voiceReply || !('speechSynthesis' in window)) return;
  window.speechSynthesis.cancel();
  const clean = text.replace(/\*\*/g, '');
  const utter = new SpeechSynthesisUtterance(clean);
  utter.lang = 'en-IN';
  utter.rate = 1.04;
  window.speechSynthesis.speak(utter);
}

async function sendChatMessage(text, _retried = false) {
  await ensureToken();
  if (!_retried) {
    appendUserMessage(text);
  }
  const slot = _retried ? $('#chatMessages .msg-wrap.bot:last-child') : createBotMessageSlot();
  const traceBox = slot.querySelector('.trace-details');
  const traceSummary = traceBox.querySelector('summary');
  const traceSteps = traceBox.querySelector('.trace-steps');
  const bubble = slot.querySelector('.msg-bubble');
  const cardsSlot = slot.querySelector('.cards-slot');

  $('#liveTraceBar').classList.remove('hidden');
  $('#liveTraceText').textContent = 'Genie is thinking...';

  const traces = [];
  let accumulated = '';

  try {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${state.token}`,
      },
      body: JSON.stringify({ message: text, session_id: state.sessionId, stream: true }),
    });

    if (res.status === 401 && !_retried) {
      state.token = null;
      localStorage.removeItem('twiggy-token');
      await ensureToken();
      return sendChatMessage(text, true);
    }

    if (!res.ok || !res.body) {
      const errData = await res.json().catch(() => ({}));
      bubble.textContent = errData.error || errData.detail || `Request failed (${res.status}). Please try again.`;
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n');
      buffer = parts.pop() || '';

      for (const part of parts) {
        const lines = part.split('\n');
        let evName = 'message';
        let evData = '';
        for (const line of lines) {
          if (line.startsWith('event:')) evName = line.slice(6).trim();
          else if (line.startsWith('data:')) evData += line.slice(5).trim();
        }
        if (!evData) continue;
        const parsed = JSON.parse(evData);

        if (evName === 'trace') {
          traces.push(parsed);
          $('#liveTraceText').textContent = `Calling MCP tool: ${parsed.tool}...`;
          traceBox.classList.remove('hidden');
          traceSummary.innerHTML = `✦ MCP Trace (${traces.length} calls) ` + traces.map((t) => `<span class="trace-pill">${escapeHtml(t.tool)} ${t.duration_ms}ms</span>`).join('');
          traceSteps.innerHTML = traces.map((t) => `
            <div class="trace-step">
              <span><strong>${escapeHtml(t.tool)}</strong>(${escapeHtml(JSON.stringify(t.args))})</span>
              <span class="${t.ok ? 'trace-ok' : 'trace-err'}">${t.ok ? '✓' : '✕'} ${t.duration_ms}ms</span>
            </div>
          `).join('');
        } else if (evName === 'token') {
          accumulated += parsed.delta;
          bubble.innerHTML = formatMarkdown(accumulated);
          scrollChat();
        } else if (evName === 'cards') {
          let html = '';
          if (parsed.dishes?.length) html += renderDishCards(parsed.dishes);
          if (parsed.preview) {
            state.pendingPreview = parsed.preview;
            html += renderInlinePreviewCard(parsed.preview);
          }
          if (parsed.order) {
            html += renderInlineOrderCard(parsed.order);
            refreshOrdersAndPrefs();
          }
          cardsSlot.innerHTML = html;
          bindDynamicCardHandlers(cardsSlot);
          scrollChat();
        } else if (evName === 'cart') {
          state.cart = parsed;
          renderCart();
        } else if (evName === 'done') {
          speakText(parsed.reply || accumulated);
        }
      }
    }
  } catch (err) {
    bubble.textContent = accumulated || 'Connection error while talking to Genie. Please check your network and try again.';
  } finally {
    $('#liveTraceBar').classList.add('hidden');
  }
}

function bindDynamicCardHandlers(root) {
  root.querySelectorAll('[data-add-dish]').forEach((btn) => {
    btn.onclick = () => addDishToCart(btn.dataset.addDish, 1, 'add');
  });
  root.querySelectorAll('[data-confirm-preview]').forEach((btn) => {
    btn.onclick = () => placeOrderWithId(btn.dataset.confirmPreview);
  });
  root.querySelectorAll('[data-cancel-order]').forEach((btn) => {
    btn.onclick = () => cancelOrderById(btn.dataset.cancelOrder);
  });
}

// --- Preview Modal & Order Placement ---

async function openPreviewModal() {
  const prev = await mcpCall('preview_order', { high_value_confirmed: false, budget_confirmed: false });
  if (prev.requires_reconfirmation || prev.requires_budget_confirmation) {
    state.pendingPreview = prev;
    renderPreviewModalContent(prev, Boolean(prev.requires_reconfirmation), Boolean(prev.requires_budget_confirmation));
    $('#previewModal').classList.remove('hidden');
    return;
  }
  if (prev.error) {
    toast(prev.error);
    return;
  }
  state.pendingPreview = prev;
  renderPreviewModalContent(prev, false, false);
  $('#previewModal').classList.remove('hidden');
}

function renderPreviewModalContent(prev, needsHighValue, needsBudgetOverride = false) {
  $('#previewModalBody').innerHTML =
    prev.items.map((x) => `
      <div class="preview-item">
        <span>${x.quantity}× ${escapeHtml(x.dish.name)}<br><small style="color:var(--muted)">${escapeHtml(x.restaurant.name)}</small></span>
        <strong>₹${x.line_total}</strong>
      </div>
    `).join('') +
    `<div class="preview-total"><span>Total</span><span>₹${prev.total}</span></div>`;

  const warn = $('#highValueWarning');
  const check = $('#highValueCheck');
  check.checked = false;
  if (needsHighValue || needsBudgetOverride) {
    warn.classList.remove('hidden');
    const budget = prev.profile_budget || state.profile.budget || 500;
    if (needsHighValue) {
      $('#previewGuardTitle').textContent = '⚠️ High-Value Safety Check (> ₹2,000)';
      $('#previewGuardDesc').textContent = needsBudgetOverride
        ? `This ₹${prev.total} order exceeds both ₹2,000 and your ₹${budget} budget. Please explicitly confirm before placing.`
        : 'This order exceeds ₹2,000. Please check the box below to explicitly re-confirm before placing.';
    } else {
      $('#previewGuardTitle').textContent = `⚠️ Budget Limit Check (> ₹${budget})`;
      $('#previewGuardDesc').textContent = `This ₹${prev.total} order exceeds your saved ₹${budget} budget. Check the box below to explicitly override your budget.`;
    }
    $('#previewGuardLabel').innerHTML = `Yes, I want to proceed with this ₹<span>${prev.total}</span> order.`;
  } else {
    warn.classList.add('hidden');
  }
}

async function placeOrderWithId(confirmationId) {
  const placed = await mcpCall('place_order', { confirmation_id: confirmationId });
  $('#previewModal').classList.add('hidden');
  state.pendingPreview = null;
  if (placed.error) {
    toast(placed.error);
    return;
  }
  toast(`Order ${placed.order_id} placed!`);
  await refreshCart();
  await refreshOrdersAndPrefs();
  const slot = createBotMessageSlot();
  slot.querySelector('.msg-bubble').innerHTML = formatMarkdown(
    `Order **${placed.order_id}** placed for **₹${placed.total}**! Live status updates will stream right here.`
  );
  slot.querySelector('.cards-slot').innerHTML = renderInlineOrderCard(placed);
  bindDynamicCardHandlers(slot.querySelector('.cards-slot'));
}

async function cancelOrderById(orderId) {
  const res = await mcpCall('cancel_order', { order_id: orderId });
  if (res.error) {
    toast(res.error);
    return;
  }
  toast(`Order ${orderId} cancelled.`);
  await refreshOrdersAndPrefs();
}

// --- G3 Live Order SSE Stream ---

function connectOrderStream() {
  if (state.orderEventSource) {
    state.orderEventSource.close();
  }
  if (!state.token) return;
  const es = new EventSource(`/api/orders/stream?token=${encodeURIComponent(state.token)}`);
  es.addEventListener('snapshot', (e) => {
    const data = JSON.parse(e.data);
    state.orders = data.orders || [];
    state.orders.forEach((o) => (state.lastAnnouncedStages[o.order_id] = o.status));
    renderLiveOrderSidebar();
    renderOrdersView();
  });
  es.addEventListener('order_update', (e) => {
    const ord = JSON.parse(e.data);
    const prevStatus = state.lastAnnouncedStages[ord.order_id];
    state.lastAnnouncedStages[ord.order_id] = ord.status;
    refreshOrdersAndPrefs();
    if (prevStatus && prevStatus !== ord.status) {
      const slot = createBotMessageSlot();
      slot.querySelector('.msg-bubble').innerHTML = formatMarkdown(
        `🔔 **Live Update for ${ord.order_id}**: Your order is now **${ord.status.replace(/_/g, ' ')}**!`
      );
      slot.querySelector('.cards-slot').innerHTML = renderInlineOrderCard(ord);
      bindDynamicCardHandlers(slot.querySelector('.cards-slot'));
      speakText(`Order ${ord.order_id} is now ${ord.status.replace(/_/g, ' ')}`);
    }
  });
  state.orderEventSource = es;
}

function renderLiveOrderSidebar() {
  const active = state.orders.find((o) => !['DELIVERED', 'CANCELLED'].includes(o.status)) || state.orders[0];
  const badge = $('#activeOrdersBadge');
  const activeCount = state.orders.filter((o) => !['DELIVERED', 'CANCELLED'].includes(o.status)).length;
  badge.textContent = activeCount;
  badge.classList.toggle('hidden', activeCount === 0);

  if (!active) {
    $('#liveOrderCard').classList.add('hidden');
    return;
  }
  $('#liveOrderCard').classList.remove('hidden');
  $('#liveOrderId').textContent = `${active.order_id} · ₹${active.total}`;
  const stPill = $('#liveOrderStatus');
  stPill.textContent = active.status.replace(/_/g, ' ');
  stPill.className = `status-pill ${active.status}`;

  const idx = STAGES.indexOf(active.status);
  $('#liveOrderStages').innerHTML = STAGES.map((st, i) => {
    const cls = active.status === 'CANCELLED' ? '' : (i < idx || active.status === 'DELIVERED' ? 'done' : (i === idx ? 'current' : ''));
    return `<div class="stage-seg ${cls}" title="${st}"></div>`;
  }).join('');

  $('#liveOrderMeta').textContent = `ETA ~${active.eta_minutes} min · ${active.items.map((x) => x.dish.name).join(', ')}`;
  const cancelBtn = $('#liveCancelBtn');
  const canCancel = !['OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED'].includes(active.status);
  cancelBtn.classList.toggle('hidden', !canCancel);
  cancelBtn.onclick = () => cancelOrderById(active.order_id);
}

async function refreshOrdersAndPrefs() {
  const [ordRes, prefRes] = await Promise.all([apiFetch('/api/orders'), apiFetch('/api/preferences')]);
  if (ordRes.ok) {
    state.orders = ordRes.data.orders || [];
    renderLiveOrderSidebar();
    renderOrdersView();
  }
  if (prefRes.ok) renderPreferences(prefRes.data);
}

function renderPreferences(prefs) {
  if (!prefs || !prefs.order_count) {
    $('#prefTitle').textContent = 'No past orders yet';
    $('#prefSubtitle').textContent = 'Place your first order and Genie will remember your usual dishes & favourite kitchens.';
    $('#reorderUsualBtn').classList.add('hidden');
    return;
  }
  const usual = prefs.usual_dish;
  $('#prefTitle').textContent = usual ? `Your usual: ${usual.dish.name} from ${usual.restaurant.name}` : `${prefs.order_count} past orders`;
  $('#prefSubtitle').textContent = `Favourite cuisines: ${(prefs.favorite_cuisines || []).join(', ')} · Avg order ₹${prefs.avg_total}`;
  const btn = $('#reorderUsualBtn');
  if (usual) {
    btn.classList.remove('hidden');
    btn.onclick = () => {
      switchView('chat');
      sendChatMessage('Order my usual');
    };
  }
}

function renderOrdersView() {
  if (!state.orders.length) {
    $('#ordersList').innerHTML = `<div class="order-history-card"><p style="color:var(--muted);margin:0;">You haven't placed any orders yet.</p></div>`;
    return;
  }
  $('#ordersList').innerHTML = state.orders.map((o) => `
    <div class="order-history-card">
      ${renderInlineOrderCard(o)}
      <div style="margin-top:10px;font-size:12px;color:var(--muted);">
        ${o.items.map((x) => `${x.quantity}× ${escapeHtml(x.dish.name)} (₹${x.line_total})`).join(' · ')}
      </div>
    </div>
  `).join('');
  bindDynamicCardHandlers($('#ordersList'));
}

// --- Explore View ---

async function loadExplore() {
  const q = $('#exploreSearch').value.trim();
  const res = await apiFetch(`/api/restaurants?city=${encodeURIComponent(state.profile.city)}&cuisine=${encodeURIComponent(state.activeCuisine)}&q=${encodeURIComponent(q)}`);
  if (!res.ok) return;
  state.exploreRestaurants = res.data.restaurants || [];
  renderExplore();
  populateGroupDishSelect();
}

function renderExplore() {
  const list = state.exploreRestaurants;
  if (!list.length) {
    $('#exploreGrid').innerHTML = `<div class="loading-state">No restaurants match this filter in ${escapeHtml(state.profile.city)}.</div>`;
    return;
  }
  $('#exploreGrid').innerHTML = list.map((grp) => {
    const r = grp.restaurant;
    const dishes = grp.dishes.slice(0, 5);
    return `
      <div class="rest-card">
        <div class="rest-head">
          <div>
            <h4>${escapeHtml(r.name)}</h4>
            <div class="rest-meta">${escapeHtml(r.cuisine)} · ★ ${r.rating} · ${escapeHtml(r.open_hours)}</div>
          </div>
          <span class="tag ${r.is_open ? 'jain' : 'closed'}">${r.is_open ? 'Open' : 'Closed'}</span>
        </div>
        <div class="rest-mini-dishes">
          ${dishes.map((d) => `
            <div class="mini-dish ${!d.safe_for_user || !r.is_open ? 'blocked' : ''}">
              <div>
                <span class="veg-dot ${d.veg_type}"></span>
                <strong>${escapeHtml(d.name)}</strong>
                <div style="font-size:10.5px;color:var(--muted)">₹${d.price} · ${d.eta_minutes}m ${d.safety_reason ? '· ' + escapeHtml(d.safety_reason) : ''}</div>
              </div>
              <button class="btn-sm add" data-explore-add="${d.id}" ${!d.safe_for_user || !r.is_open ? 'disabled' : ''}>+ Add</button>
            </div>
          `).join('')}
        </div>
      </div>`;
  }).join('');

  $$('[data-explore-add]').forEach((b) => (b.onclick = () => addDishToCart(b.dataset.exploreAdd, 1, 'add')));
}

// --- Group Ordering (Bonus) ---

function populateGroupDishSelect() {
  const sel = $('#groupDishSelect');
  if (!sel) return;
  const safeDishes = state.exploreRestaurants
    .filter((g) => g.restaurant.is_open)
    .flatMap((g) => g.dishes.filter((d) => d.safe_for_user).slice(0, 3).map((d) => ({ ...d, rest: g.restaurant.name })));
  sel.innerHTML = safeDishes.map((d) => `<option value="${d.id}">${escapeHtml(d.name)} — ${escapeHtml(d.rest)} (₹${d.price})</option>`).join('');
}

async function refreshGroupOrder() {
  if (!state.groupId) return;
  const res = await fetch(`/api/groups/${encodeURIComponent(state.groupId)}`);
  if (!res.ok) return;
  const grp = await res.json();
  $('#groupActiveCard').classList.remove('hidden');
  $('#groupBanner').classList.remove('hidden');
  $('#activeGroupName').textContent = grp.title;
  $('#activeGroupCity').textContent = `${grp.city} · Host diet: ${grp.host_profile.diet}`;
  $('#groupBannerTitle').textContent = `Group Order: ${grp.title}`;
  $('#groupBannerMeta').textContent = `${grp.items.length} items · ₹${grp.total}`;
  const shareUrl = `${window.location.origin}/?group=${grp.group_id}`;
  $('#groupShareUrl').value = shareUrl;
  $('#groupTotal').textContent = `₹${grp.total}`;
  $('#groupItemsList').innerHTML = grp.items.length
    ? grp.items.map((x) => `
      <div class="preview-item">
        <span><strong>${escapeHtml(x.participant_name)}</strong> added ${x.quantity}× ${escapeHtml(x.dish.name)} (${escapeHtml(x.restaurant.name)})</span>
        <strong>₹${x.line_total}</strong>
      </div>`).join('')
    : '<p style="color:var(--muted);font-size:12.5px;">No items added yet. Share the link or add the first dish!</p>';
}

// --- MCP Inspector ---

async function loadMcpSchema() {
  const res = await fetch('/api/mcp/schema');
  const data = await res.json();
  state.mcpTools = data.tools || [];
  const sel = $('#mcpToolSelect');
  sel.innerHTML = state.mcpTools.map((t) => `<option value="${t.name}">${t.name}</option>`).join('');
  sel.onchange = () => {
    const defaults = {
      search_restaurants: { city: state.profile.city, veg: true, max_price: 300 },
      get_menu: { restaurant_id: 'R001' },
      add_to_cart: { dish_id: 'D0001', quantity: 1 },
      view_cart: {},
      preview_order: { high_value_confirmed: false },
      place_order: { confirmation_id: '' },
      track_order: { order_id: state.orders[0]?.order_id || '' },
      cancel_order: { order_id: state.orders[0]?.order_id || '' },
    };
    $('#mcpArgsInput').value = JSON.stringify(defaults[sel.value] || {}, null, 2);
  };
  sel.onchange();
  updateMcpInspectorMeta();
}

function updateMcpInspectorMeta() {
  const url = `${window.location.origin}/mcp`;
  $('#mcpEndpointText').textContent = url;
  $('#mcpTokenText').textContent = state.token || 'initializing...';
  $('#mcpConfigSnippet').textContent = JSON.stringify({
    mcpServers: {
      'twiggy-genie': {
        url,
        headers: { Authorization: `Bearer ${state.token || '<TOKEN>'}` },
      },
    },
  }, null, 2);
}

// --- Profile & Auth Modal ---

function populateProfileModal() {
  const p = state.profile;
  $('#profName').value = p.name || '';
  $('#profCity').value = p.city || 'Bengaluru';
  $('#profBudget').value = p.budget || 500;
  $('#profAddress').value = p.address || '';

  const radio = $(`input[name="diet"][value="${p.diet}"]`);
  if (radio) radio.checked = true;

  const known = state.context?.known_allergens || ['peanut', 'dairy', 'gluten', 'soy', 'egg', 'shellfish', 'tree_nut'];
  const active = new Set((p.allergens || []).map((x) => x.toLowerCase()));
  $('#allergenCheckboxes').innerHTML = known.map((a) => `
    <label class="allergen-chip">
      <input type="checkbox" value="${a}" ${active.has(a) ? 'checked' : ''}>
      <span>${a.replace('_', ' ')}</span>
    </label>
  `).join('');

  populateAreasForCity(p.city);
}

async function populateAreasForCity(city) {
  const res = await apiFetch(`/api/context?city=${encodeURIComponent(city)}`);
  const areas = res.data?.areas || [];
  $('#profArea').innerHTML = areas.map((a, i) => `<option value="${i}" data-lat="${a.lat}" data-lng="${a.lng}">${escapeHtml(a.label)}</option>`).join('');
}

// --- View Switching & Event Wiring ---

function switchView(name) {
  $$('.nav-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === name));
  $$('.view-pane').forEach((v) => v.classList.toggle('active', v.id === `view-${name}`));
  if (name === 'explore') loadExplore();
  if (name === 'orders') refreshOrdersAndPrefs();
  if (name === 'group') {
    if (!state.exploreRestaurants.length) loadExplore();
    refreshGroupOrder();
  }
  if (name === 'mcp') updateMcpInspectorMeta();
}

function initVoiceInput() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const mic = $('#micBtn');
  if (!SR) {
    mic.onclick = () => toast('Voice input requires Chrome/Edge Web Speech API.');
    return;
  }
  let rec = null;
  mic.onclick = () => {
    if (rec) {
      rec.stop();
      return;
    }
    rec = new SR();
    rec.lang = 'en-IN';
    rec.interimResults = false;
    mic.classList.add('listening');
    rec.onresult = (e) => {
      const transcript = e.results[0][0].transcript;
      $('#chatInput').value = transcript;
      $('#chatForm').requestSubmit();
    };
    rec.onerror = () => toast('Could not hear voice clearly — try again.');
    rec.onend = () => {
      mic.classList.remove('listening');
      rec = null;
    };
    rec.start();
  };
}

function wireEvents() {
  $$('.nav-btn').forEach((btn) => (btn.onclick = () => switchView(btn.dataset.view)));
  bindChipButtons();

  $('#chatForm').onsubmit = (e) => {
    e.preventDefault();
    const msg = $('#chatInput').value.trim();
    if (!msg) return;
    $('#chatInput').value = '';
    sendChatMessage(msg);
  };

  $('#newChatBtn').onclick = () => {
    state.sessionId = 'sess_' + Math.random().toString(36).slice(2, 10);
    localStorage.setItem('twiggy-session', state.sessionId);
    $$('#chatMessages .msg-wrap').forEach((el) => el.remove());
    $('#welcomeHero').classList.remove('hidden');
    toast('Started a fresh chat session');
  };

  $('#citySelect').onchange = async () => {
    const city = $('#citySelect').value;
    const res = await apiFetch('/api/profile', { method: 'PUT', body: JSON.stringify({ city }) });
    if (res.ok) {
      state.profile = res.data.profile;
      await loadProfileAndContext();
      if ($('#view-explore').classList.contains('active')) loadExplore();
      toast(`Switched delivery city to ${city}`);
    }
  };

  $('#voiceToggleBtn').onclick = () => {
    state.voiceReply = !state.voiceReply;
    $('#voiceToggleBtn').classList.toggle('active', state.voiceReply);
    $('#voiceToggleIcon').textContent = state.voiceReply ? '🔊' : '🔇';
    toast(state.voiceReply ? 'Voice replies enabled' : 'Voice replies muted');
  };

  $('#clearCartBtn').onclick = async () => {
    await apiFetch('/api/cart/clear', { method: 'POST' });
    await refreshCart();
  };

  $('#reviewOrderBtn').onclick = openPreviewModal;
  $('#closePreviewBtn').onclick = $('#keepBrowsingBtn').onclick = () => $('#previewModal').classList.add('hidden');
  $('#confirmPlaceBtn').onclick = async () => {
    if (!state.pendingPreview) return;
    if ((state.pendingPreview.requires_reconfirmation || state.pendingPreview.requires_budget_confirmation) && !state.pendingPreview.confirmation_id) {
      if (!$('#highValueCheck').checked) {
        toast('Please check the confirmation box first.');
        return;
      }
      const prev2 = await mcpCall('preview_order', {
        high_value_confirmed: Boolean(state.pendingPreview.requires_reconfirmation),
        budget_confirmed: Boolean(state.pendingPreview.requires_budget_confirmation || state.pendingPreview.requires_reconfirmation),
      });
      if (prev2.error) { toast(prev2.error); return; }
      await placeOrderWithId(prev2.confirmation_id);
      return;
    }
    await placeOrderWithId(state.pendingPreview.confirmation_id);
  };

  // Profile / Auth Modal
  const openProf = () => { populateProfileModal(); $('#profileModal').classList.remove('hidden'); };
  $('#openProfileBtn').onclick = $('#authActionBtn').onclick = $('#topbarDietPill').onclick = openProf;
  $('#closeProfileBtn').onclick = () => $('#profileModal').classList.add('hidden');

  $$('.tab-btn').forEach((b) => {
    b.onclick = () => {
      $$('.tab-btn').forEach((x) => x.classList.toggle('active', x === b));
      $$('.tab-pane').forEach((p) => p.classList.toggle('active', p.id === `tab-${b.dataset.tab}`));
    };
  });

  $('#profCity').onchange = () => populateAreasForCity($('#profCity').value);
  $('#profArea').onchange = () => {
    const opt = $('#profArea').selectedOptions[0];
    if (opt) $('#profAddress').value = `${opt.textContent}, ${$('#profCity').value}`;
  };

  $('#profileForm').onsubmit = async (e) => {
    e.preventDefault();
    const opt = $('#profArea').selectedOptions[0];
    const allergens = $$('#allergenCheckboxes input:checked').map((i) => i.value);
    const diet = $('input[name="diet"]:checked')?.value || 'veg';
    const body = {
      name: $('#profName').value.trim(),
      city: $('#profCity').value,
      address: $('#profAddress').value.trim(),
      budget: Number($('#profBudget').value) || 500,
      diet,
      allergens,
      ...(opt ? { lat: Number(opt.dataset.lat), lng: Number(opt.dataset.lng) } : {}),
    };
    const res = await apiFetch('/api/profile', { method: 'PUT', body: JSON.stringify(body) });
    if (res.ok) {
      state.profile = res.data.profile;
      localStorage.setItem('twiggy-profile', JSON.stringify(state.profile));
      $('#profileModal').classList.add('hidden');
      await loadProfileAndContext();
      await refreshCart();
      if ($('#view-explore').classList.contains('active')) loadExplore();
      toast('Profile & safety guardrails updated');
    }
  };

  $('#loginForm').onsubmit = async (e) => {
    e.preventDefault();
    $('#loginError').classList.add('hidden');
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: $('#loginEmail').value, password: $('#loginPassword').value }),
    });
    const data = await res.json();
    if (!res.ok) {
      $('#loginError').textContent = data.error || 'Login failed';
      $('#loginError').classList.remove('hidden');
      return;
    }
    state.token = data.token;
    state.profile = data.profile;
    state.email = data.email;
    state.isGuest = false;
    localStorage.setItem('twiggy-token', state.token);
    localStorage.setItem('twiggy-profile', JSON.stringify(state.profile));
    $('#profileModal').classList.add('hidden');
    await loadProfileAndContext();
    await refreshCart();
    await refreshOrdersAndPrefs();
    connectOrderStream();
    toast(`Welcome back, ${state.profile.name || state.email}!`);
  };

  $('#demoLoginBtn').onclick = () => {
    $('#loginEmail').value = 'demo@twiggy.ai';
    $('#loginPassword').value = 'twiggy-demo-2026';
    $('#loginForm').requestSubmit();
  };

  $('#signupForm').onsubmit = async (e) => {
    e.preventDefault();
    $('#signupError').classList.add('hidden');
    const res = await fetch('/api/signup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        email: $('#signupEmail').value,
        password: $('#signupPassword').value,
        profile: { ...state.profile, name: $('#signupName').value.trim() || state.profile.name },
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      $('#signupError').textContent = data.error || 'Signup failed';
      $('#signupError').classList.remove('hidden');
      return;
    }
    state.token = data.token;
    state.profile = data.profile;
    state.email = data.email;
    state.isGuest = false;
    localStorage.setItem('twiggy-token', state.token);
    localStorage.setItem('twiggy-profile', JSON.stringify(state.profile));
    $('#profileModal').classList.add('hidden');
    await loadProfileAndContext();
    await refreshCart();
    connectOrderStream();
    toast('Account created & signed in!');
  };

  // Explore Filters
  $('#exploreSearch').oninput = () => loadExplore();
  $$('#cuisinePills .pill').forEach((p) => {
    p.onclick = () => {
      $$('#cuisinePills .pill').forEach((x) => x.classList.toggle('active', x === p));
      state.activeCuisine = p.dataset.cuisine;
      loadExplore();
    };
  });

  // Group Order
  $('#createGroupBtn').onclick = async () => {
    const res = await apiFetch('/api/groups', { method: 'POST', body: JSON.stringify({ title: $('#groupTitleInput').value.trim() }) });
    if (res.ok) {
      state.groupId = res.data.group_id;
      localStorage.setItem('twiggy-group', state.groupId);
      await loadExplore();
      await refreshGroupOrder();
      toast('Group order link created!');
    }
  };
  $('#copyGroupUrlBtn').onclick = () => {
    navigator.clipboard.writeText($('#groupShareUrl').value);
    toast('Shareable group link copied!');
  };
  $('#addToGroupBtn').onclick = async () => {
    if (!state.groupId) return;
    const res = await fetch(`/api/groups/${encodeURIComponent(state.groupId)}/items`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        participant_name: $('#participantNameInput').value.trim() || 'Friend',
        dish_id: $('#groupDishSelect').value,
        quantity: Number($('#groupQtyInput').value) || 1,
        diet: state.profile.diet,
        allergens: state.profile.allergens,
      }),
    });
    const data = await res.json();
    if (!res.ok) { toast(data.error || 'Could not add item'); return; }
    await refreshGroupOrder();
    toast('Added to group cart!');
  };
  $('#mergeGroupBtn').onclick = async () => {
    if (!state.groupId) return;
    const res = await apiFetch(`/api/groups/${encodeURIComponent(state.groupId)}/merge`, { method: 'POST' });
    if (!res.ok) { toast(res.data?.error || 'Merge failed'); return; }
    await refreshCart();
    switchView('chat');
    openPreviewModal();
  };
  $('#viewGroupTabBtn').onclick = () => switchView('group');

  // MCP Inspector
  $('#copyTokenBtn').onclick = () => {
    navigator.clipboard.writeText(state.token || '');
    toast('Bearer token copied!');
  };
  $('#runMcpToolBtn').onclick = async () => {
    const tool = $('#mcpToolSelect').value;
    let args = {};
    try { args = JSON.parse($('#mcpArgsInput').value || '{}'); } catch { toast('Invalid JSON arguments'); return; }
    const { data } = await apiFetch('/mcp', {
      method: 'POST',
      body: JSON.stringify({ jsonrpc: '2.0', id: Date.now(), method: 'tools/call', params: { name: tool, arguments: args } }),
    });
    $('#mcpOutputBox').textContent = JSON.stringify(data, null, 2);
    if (['add_to_cart', 'place_order'].includes(tool)) refreshCart();
  };

  initVoiceInput();
}

async function boot() {
  wireEvents();
  await loadProfileAndContext();
  await refreshCart();
  await refreshOrdersAndPrefs();
  await loadMcpSchema();
  connectOrderStream();
  if (state.groupId) {
    await refreshGroupOrder();
  }
}

boot();
