/* XCAGI international AI employee marketplace — live catalog integration */
(function () {
  'use strict';

  const CORE_SRC = 'assets/en-market/catalog-core.js?v=20261224-loading1';
  const REQUEST_TIMEOUT_MS = 15000;

  function showBootError(message) {
    const loading = document.getElementById('loadingState');
    const error = document.getElementById('errorState');
    const grid = document.getElementById('employeeGrid');
    const count = document.getElementById('resultCount');
    if (loading) loading.hidden = true;
    if (grid) grid.hidden = true;
    if (error) error.hidden = false;
    const msg = document.getElementById('errorMessage');
    if (msg) msg.textContent = message;
    if (count) count.textContent = 'Live catalog unavailable';
    const retry = document.getElementById('retryCatalog');
    if (retry) retry.onclick = function () { window.location.reload(); };
  }

  function boot() {
    const core = window.XCAGICatalog;
    if (!core) {
      showBootError('The marketplace module could not be loaded. Please reload the page.');
      return;
    }
    try {
      startMarket(core);
    } catch (error) {
      showBootError('The live catalog could not be started. Please reload the page or contact our team.');
    }
  }

  function startMarket(core) {
  const CATEGORY_LABELS = core.CATEGORY_LABELS;
  const CATEGORY_ORDER = core.CATEGORY_ORDER;
  const LICENSE_LABELS = core.LICENSE_LABELS;
  const USAGE_NOTE = core.USAGE_NOTE;
  const normalizeItem = core.normalizeItem;

  function fetchJson(url, timeoutMs) {
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = controller ? window.setTimeout(function () { controller.abort(); }, timeoutMs || REQUEST_TIMEOUT_MS) : null;
    const options = { headers: { Accept: 'application/json' }, cache: 'no-store' };
    if (controller) options.signal = controller.signal;
    return fetch(url, options)
      .then(function (response) {
        if (timer) window.clearTimeout(timer);
        if (!response.ok) throw new Error('Catalog request failed (' + response.status + ')');
        return response.json();
      })
      .catch(function (error) {
        if (timer) window.clearTimeout(timer);
        if (error && error.name === 'AbortError') throw new Error('The marketplace catalog request timed out.');
        throw error;
      });
  }

  const SUPPORT_EMAIL = 'support@xiu-ci.com';
  const SHORTLIST_KEY = 'xcagi-en-shortlist-v2';
  const PAGE_SIZE = 12;
  const API_BASE = '';
  const MAX_LIMIT = 200;
  const EXCLUDED_PKG_IDS = new Set(['xcagi-host-foundation-employee']);

  function loadShortlist() {
    try {
      const parsed = JSON.parse(window.localStorage.getItem(SHORTLIST_KEY) || '[]');
      return new Set(Array.isArray(parsed) ? parsed : []);
    } catch (error) {
      return new Set();
    }
  }

  function saveShortlist() {
    try {
      window.localStorage.setItem(SHORTLIST_KEY, JSON.stringify(Array.from(state.shortlist)));
    } catch (error) {
      /* Storage can be unavailable in private or local-file contexts. */
    }
  }

  const state = {
    items: [],
    loading: true,
    error: null,
    category: 'all',
    query: '',
    price: new Set(),
    industry: new Set(),
    license: new Set(),
    shortlistOnly: false,
    sort: 'recommended',
    visible: PAGE_SIZE,
    shortlist: loadShortlist(),
    activeProfile: null,
    detailCache: {},
    lastFocus: null
  };

  const el = (id) => document.getElementById(id);

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function icon(name, size) {
    const s = size || 14;
    const attrs = `width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"`;
    if (name === 'shield') return `<svg ${attrs}><path d="M12 3l7 3v5c0 4.6-2.8 8.1-7 10-4.2-1.9-7-5.4-7-10V6l7-3z"/><path d="M9.5 12l1.8 1.8 3.4-3.4"/></svg>`;
    if (name === 'bookmark') return `<svg ${attrs}><path d="M6 4.5A1.5 1.5 0 017.5 3h9A1.5 1.5 0 0118 4.5V21l-6-3.8L6 21V4.5z"/></svg>`;
    if (name === 'close') return `<svg ${attrs}><path d="M6 6l12 12M18 6L6 18"/></svg>`;
    if (name === 'external') return `<svg ${attrs}><path d="M14 4h6v6"/><path d="M20 4l-9 9"/><path d="M18 14v4a2 2 0 01-2 2H6a2 2 0 01-2-2V8a2 2 0 012-2h4"/></svg>`;
    return '';
  }

  function mailto(subject, body) {
    return `mailto:${SUPPORT_EMAIL}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  }

  function listingUrl(item) {
    return typeof core.marketListingUrl === 'function'
      ? core.marketListingUrl(item.id)
      : `/market/catalog/${encodeURIComponent(item.id)}?lang=en-US&currency=USD`;
  }

  function pilotMailto(item) {
    const subject = `AI employee pilot: ${item.title}`;
    const body = `Hi XCAGI team,\n\nI'd like to discuss a pilot for ${item.title} (listing #${item.id}, ${item.pkgId}).\n\nCompany:\nWorkflow I want to automate:\nTools involved:\nTimeline:\n`;
    return mailto(subject, body);
  }

  function customMailto() {
    const subject = 'Custom AI employee request';
    const body = "Hi XCAGI team,\n\nHere's the work I'd like an AI employee to handle:\n\nCompany:\nWorkflow:\nTools involved:\nTimeline:\n";
    return mailto(subject, body);
  }

  function loadCatalog(attempt) {
    const tryNumber = attempt || 0;
    state.loading = true;
    state.error = null;
    renderState();
    const url = `${API_BASE}/api/market/catalog?limit=${MAX_LIMIT}&offset=0&artifact=employee_pack`;
    fetchJson(url, REQUEST_TIMEOUT_MS)
      .then((payload) => {
        const rawItems = payload && Array.isArray(payload.items) ? payload.items : [];
        state.items = rawItems
          .filter((raw) => !EXCLUDED_PKG_IDS.has(String(raw.pkg_id || '')))
          .map(normalizeItem);
        state.loading = false;
        state.error = null;
        renderAll();
        renderHero();
      })
      .catch((error) => {
        if (tryNumber < 1) {
          const count = el('resultCount');
          if (count) count.textContent = 'Retrying live catalog…';
          window.setTimeout(() => loadCatalog(tryNumber + 1), 600);
          return;
        }
        state.loading = false;
        state.error = error && error.message ? error.message : 'Unable to reach the marketplace catalog.';
        state.items = [];
        renderAll();
        renderHero();
      });
  }

  function filteredItems() {
    const tokens = state.query.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const list = state.items.filter((item) => {
      if (state.category !== 'all' && item.category !== state.category) return false;
      if (state.price.size && !state.price.has(item.priceKey)) return false;
      if (state.industry.size && !state.industry.has(item.industryKey)) return false;
      if (state.license.size && !state.license.has(item.licenseKey)) return false;
      if (state.shortlistOnly && !state.shortlist.has(item.id)) return false;
      if (tokens.length) {
        const haystack = [
          item.title,
          item.originalName,
          item.pkgId,
          item.summary,
          item.originalDescription,
          item.categoryLabel,
          item.industryLabel,
          item.licenseLabel
        ].join(' ').toLowerCase();
        if (!tokens.every((token) => haystack.includes(token))) return false;
      }
      return true;
    });

    if (state.sort === 'name') {
      list.sort((a, b) => a.title.localeCompare(b.title));
    } else if (state.sort === 'category') {
      list.sort((a, b) => CATEGORY_ORDER.indexOf(a.category) - CATEGORY_ORDER.indexOf(b.category) || a.title.localeCompare(b.title));
    }
    return list;
  }

  function countBy(items, getter) {
    const counts = {};
    items.forEach((item) => {
      const key = getter(item);
      counts[key] = (counts[key] || 0) + 1;
    });
    return counts;
  }

  function renderCategoryFilters() {
    const host = el('categoryFilters');
    if (!host) return;
    const counts = countBy(state.items, (item) => item.category);
    const rows = [{ key: 'all', label: 'All job families', count: state.items.length }].concat(
      CATEGORY_ORDER.filter((key) => counts[key]).map((key) => ({ key, label: CATEGORY_LABELS[key], count: counts[key] }))
    );
    host.innerHTML = rows.map((row) => `
      <button type="button" class="role-btn${state.category === row.key ? ' is-active' : ''}" data-category="${row.key}" aria-pressed="${state.category === row.key}">
        <span>${esc(row.label)}</span><em>${row.count}</em>
      </button>`).join('');
  }

  function checkGroupHtml(facet, options) {
    return options.map((option) => `
      <label class="check-row">
        <input type="checkbox" data-facet="${facet}" value="${esc(option.value)}"${state[facet].has(option.value) ? ' checked' : ''} />
        <span class="check-ui"></span>
        <span>${esc(option.label)}</span>
        <em>${option.count}</em>
      </label>`).join('');
  }

  function renderFacetFilters() {
    const priceHost = el('priceFilters');
    const industryHost = el('industryFilters');
    const licenseHost = el('licenseFilters');
    if (!priceHost || !industryHost || !licenseHost) return;
    const priceCounts = countBy(state.items, (item) => item.priceKey);
    priceHost.innerHTML = checkGroupHtml('price', [
      { value: 'free', label: 'Free', count: priceCounts.free || 0 },
      { value: 'paid', label: 'Paid', count: priceCounts.paid || 0 }
    ]);
    const industryMap = new Map();
    state.items.forEach((item) => {
      if (!industryMap.has(item.industryKey)) industryMap.set(item.industryKey, { value: item.industryKey, label: item.industryLabel, count: 0 });
      industryMap.get(item.industryKey).count += 1;
    });
    industryHost.innerHTML = checkGroupHtml('industry', Array.from(industryMap.values()).sort((a, b) => b.count - a.count));
    const licenseCounts = countBy(state.items, (item) => item.licenseKey);
    licenseHost.innerHTML = checkGroupHtml('license', [
      { value: 'personal', label: 'Personal', count: licenseCounts.personal || 0 },
      { value: 'enterprise', label: 'Enterprise', count: licenseCounts.enterprise || 0 }
    ]);
  }

  function renderSidebar() {
    renderCategoryFilters();
    renderFacetFilters();
    const shortlistBox = el('shortlistOnly');
    if (shortlistBox) shortlistBox.checked = state.shortlistOnly;
    const countHost = el('countShortlist');
    if (countHost) countHost.textContent = state.shortlist.size;
  }

  function activeChips() {
    const chips = [];
    if (state.query) chips.push({ facet: 'query', value: '', label: `Search: “${state.query}”` });
    if (state.category !== 'all') chips.push({ facet: 'category', value: state.category, label: CATEGORY_LABELS[state.category] });
    state.price.forEach((value) => chips.push({ facet: 'price', value, label: value === 'free' ? 'Free' : 'Paid' }));
    state.industry.forEach((value) => {
      const item = state.items.find((entry) => entry.industryKey === value);
      chips.push({ facet: 'industry', value, label: item ? item.industryLabel : value });
    });
    state.license.forEach((value) => chips.push({ facet: 'license', value, label: LICENSE_LABELS[value] || value }));
    if (state.shortlistOnly) chips.push({ facet: 'shortlist', value: '', label: 'Shortlisted only' });
    return chips;
  }

  function cardTemplate(item) {
    const saved = state.shortlist.has(item.id);
    return `
      <article class="emp-card" data-id="${esc(item.id)}" tabindex="0" aria-label="${esc(item.title)}, ${esc(item.categoryLabel)}">
        <div class="emp-top">
          <img class="emp-avatar" src="${item.avatar}" width="56" height="56" loading="lazy" alt="" />
          <div class="emp-ident">
            <h3 class="emp-name">${esc(item.title)}</h3>
            <p class="emp-role">${esc(item.originalName)}</p>
            <span class="status-pill status-pill--live">Approved</span>
          </div>
        </div>
        <p class="emp-outcome">${esc(item.summary)}</p>
        <div class="emp-tags">
          <span class="tag">${esc(item.categoryLabel)}</span>
          <span class="tag">v${esc(item.version)}</span>
          <span class="tag">${esc(item.licenseLabel)}</span>
        </div>
        <div class="emp-estimate">
          <strong>≈ ${esc(item.estimate.tokensLabel)} tokens / month</strong>
          <span>Ref. ${esc(item.estimate.costUsdLabel)}/mo* · Buyout license</span>
        </div>
        <div class="guardrail">${icon('shield', 13)}<span>${esc(item.industryLabel)} · Listing: ${esc(item.priceLabel)} · Live listing #${esc(item.id)}</span></div>
        <div class="emp-footer">
          <a class="btn btn-primary" href="en-resume.html?id=${encodeURIComponent(item.id)}" data-action="resume">View resume</a>
          <a class="btn btn-secondary" href="${listingUrl(item)}" target="_blank" rel="noopener" data-action="open">Open listing ${icon('external', 11)}</a>
          <button type="button" class="emp-save${saved ? ' is-saved' : ''}" data-action="save" aria-label="${saved ? 'Remove' : 'Save'} ${esc(item.title)} ${saved ? 'from' : 'to'} shortlist" aria-pressed="${saved}">
            ${icon('bookmark', 14)}
          </button>
        </div>
      </article>`;
  }

  function renderState() {
    const grid = el('employeeGrid');
    const loading = el('loadingState');
    const error = el('errorState');
    const empty = el('emptyState');
    const loadMore = el('loadMore');
    const count = el('resultCount');
    if (!grid) return;
    if (state.loading) {
      grid.innerHTML = '';
      grid.hidden = true;
      if (loading) loading.hidden = false;
      if (error) error.hidden = true;
      if (empty) empty.hidden = true;
      if (loadMore) loadMore.hidden = true;
      if (count) count.textContent = 'Loading live AI employees…';
      return;
    }
    if (state.error) {
      grid.innerHTML = '';
      grid.hidden = true;
      if (loading) loading.hidden = true;
      if (error) error.hidden = false;
      if (empty) empty.hidden = true;
      if (loadMore) loadMore.hidden = true;
      if (count) count.textContent = 'Live catalog unavailable';
      const message = el('errorMessage');
      if (message) message.textContent = state.error;
      return;
    }
    if (loading) loading.hidden = true;
    if (error) error.hidden = true;
  }

  function renderCards() {
    renderState();
    if (state.loading || state.error) return;
    const list = filteredItems();
    const grid = el('employeeGrid');
    const empty = el('emptyState');
    const loadMore = el('loadMore');
    const count = el('resultCount');
    const shown = list.slice(0, state.visible);
    grid.innerHTML = shown.map(cardTemplate).join('');
    grid.hidden = list.length === 0;
    empty.hidden = list.length !== 0;
    count.textContent = list.length === 0
      ? 'No matching AI employees'
      : `Showing ${Math.min(state.visible, list.length)} of ${list.length} AI employee${list.length === 1 ? '' : 's'}`;
    const remaining = list.length - state.visible;
    loadMore.hidden = remaining <= 0;
    if (remaining > 0) {
      loadMore.textContent = `Show ${Math.min(PAGE_SIZE, remaining)} more AI employee${remaining === 1 ? '' : 's'}`;
    }

    const chipsHost = el('activeChips');
    chipsHost.innerHTML = activeChips().map((chip) => `
      <span class="filter-chip">
        ${esc(chip.label)}
        <button type="button" data-clear="${chip.facet}" data-value="${esc(chip.value)}" aria-label="Remove filter ${esc(chip.label)}">×</button>
      </span>`).join('');

    const shortlistCount = state.shortlist.size;
    const countHost = el('countShortlist');
    if (countHost) countHost.textContent = shortlistCount;
    const navCount = el('shortlistNavCount');
    if (navCount) navCount.textContent = shortlistCount;
  }

  function renderAll() {
    renderSidebar();
    renderCards();
    const note = el('catalogNote');
    if (note) {
      if (state.loading) note.textContent = 'Loading live catalog…';
      else if (state.error) note.textContent = 'Live catalog unavailable';
      else note.textContent = `Live catalog · ${state.items.length} approved AI employees`;
    }
  }

  function renderHero() {
    const host = el('heroRoster');
    if (!host) return;
    if (state.loading) {
      host.innerHTML = '<div class="board-empty">Loading live listings…</div>';
      return;
    }
    if (state.error || state.items.length === 0) {
      host.innerHTML = '<div class="board-empty">Live catalog is temporarily unavailable.</div>';
      return;
    }
    const picks = state.items.slice(0, 3);
    host.innerHTML = picks.map((item) => `
      <div class="board-row">
        <img src="${item.avatar}" width="52" height="52" alt="" />
        <div>
          <strong title="${esc(item.title)}">${esc(item.title)}</strong>
          <small>${esc(item.categoryLabel)} · v${esc(item.version)}</small>
        </div>
        <span class="board-state" title="Reference monthly compute estimate, not the purchase price">Ref. ${esc(item.estimate.costUsdLabel)}/mo</span>
      </div>`).join('');

    const floatAvatar = el('floatAvatar');
    const floatTitle = el('floatTitle');
    const floatMeta = el('floatMeta');
    const featured = picks[0];
    if (floatAvatar) floatAvatar.src = featured.avatar;
    if (floatTitle) floatTitle.textContent = featured.title;
    if (floatMeta) floatMeta.textContent = `${featured.categoryLabel} · v${featured.version} · Ref. ${featured.estimate.costUsdLabel}/mo`;

    const statListings = el('statListings');
    const statCategories = el('statCategories');
    const statReviewed = el('statReviewed');
    if (statListings) statListings.textContent = String(state.items.length);
    if (statCategories) statCategories.textContent = String(new Set(state.items.map((item) => item.category)).size);
    if (statReviewed) statReviewed.textContent = String(state.items.filter((item) => item.approved).length);
  }

  function toast(message) {
    const node = el('toast');
    if (!node) return;
    node.textContent = message;
    node.hidden = false;
    window.clearTimeout(toast.timer);
    requestAnimationFrame(() => node.classList.add('is-open'));
    toast.timer = window.setTimeout(() => {
      node.classList.remove('is-open');
      window.setTimeout(() => { node.hidden = true; }, 200);
    }, 1900);
  }

  function updateShortlist(item, button) {
    if (!item) return;
    const saved = state.shortlist.has(item.id);
    if (saved) state.shortlist.delete(item.id);
    else state.shortlist.add(item.id);
    saveShortlist();
    renderCards();
    if (button) {
      const nowSaved = state.shortlist.has(item.id);
      button.classList.toggle('is-saved', nowSaved);
      button.setAttribute('aria-pressed', String(nowSaved));
    }
    if (state.activeProfile && state.activeProfile.id === item.id) {
      const drawerSave = document.querySelector('#drawerContent [data-save]');
      if (drawerSave) {
        const nowSaved = state.shortlist.has(item.id);
        drawerSave.classList.toggle('is-saved', nowSaved);
        drawerSave.setAttribute('aria-pressed', String(nowSaved));
        drawerSave.textContent = nowSaved ? 'Saved' : 'Save to shortlist';
      }
    }
    toast(`${saved ? 'Removed' : 'Saved'} ${item.title} ${saved ? 'from' : 'to'} shortlist`);
  }

  /* ---------- Live listing detail drawer ---------- */
  function drawerTemplate(item) {
    const saved = state.shortlist.has(item.id);
    return `
      <div class="drawer-topbar">
        <span class="drawer-kicker">Live listing #${esc(item.id)} · XCAGI catalog</span>
        <button type="button" class="icon-btn drawer-close" aria-label="Close listing">${icon('close', 16)}</button>
      </div>
      <header class="drawer-head">
        <div class="drawer-profile">
          <img class="drawer-avatar" src="${item.avatar}" width="96" height="96" alt="" />
          <div>
            <span class="status-pill status-pill--live">Approved listing</span>
            <h2 id="drawerTitle">${esc(item.title)}</h2>
            <p class="drawer-role">${esc(item.originalName)} · ${esc(item.pkgId)}</p>
            <p class="drawer-id">v${esc(item.version)} · ${esc(item.licenseLabel)} license · ${esc(item.priceLabel)}</p>
          </div>
        </div>
        <p class="drawer-outcome">${esc(item.summary)}</p>
        <div class="drawer-actions">
          <a class="btn btn-primary" href="en-resume.html?id=${encodeURIComponent(item.id)}">View full resume</a>
          <a class="btn btn-secondary" href="${listingUrl(item)}" target="_blank" rel="noopener">Open in XCAGI Market ${icon('external', 12)}</a>
          <a class="btn btn-secondary" href="${pilotMailto(item)}">Request a pilot</a>
          <button type="button" class="btn btn-secondary${saved ? ' is-saved' : ''}" data-save="${esc(item.id)}" aria-pressed="${saved}">${saved ? 'Saved' : 'Save to shortlist'}</button>
        </div>
        <p class="drawer-note">This English view reads the live public XCAGI catalog. Installation and checkout happen in the XCAGI marketplace workspace.</p>
      </header>
      <div id="detailExtras">
        <section class="drawer-section"><p class="drawer-note">Loading live listing details…</p></section>
      </div>`;
  }

  function detailExtrasTemplate(item, detail) {
    const capabilities = Array.isArray(detail.capabilities)
      ? detail.capabilities
          .map((entry) => entry && entry.label)
          .filter(Boolean)
          .map((label) => (typeof core.translateCapability === 'function' ? core.translateCapability(label) : label))
      : [];
    const author = detail.author && typeof detail.author === 'object' ? detail.author : {};
    const installs = Number(detail.install_count || 0);
    const saves = Number(detail.favorite_count || 0);
    const reviewCount = Number(detail.creator_stats && detail.creator_stats.review_count || 0);
    const rating = detail.creator_stats ? Number(detail.creator_stats.average_rating || 0) : 0;
    const reviewLine = reviewCount > 0
      ? `<div><dt>Rating</dt><dd>${rating ? `${rating.toFixed(1)} / 5` : 'Not rated'} · ${reviewCount} review${reviewCount === 1 ? '' : 's'}</dd></div>`
      : '';
    const trial = typeof core.buildTrialSample === 'function' ? core.buildTrialSample(item) : null;
    const initialRun = trial && typeof core.runTrialSimulation === 'function' ? core.runTrialSimulation(item, trial.sampleInput) : null;
    return `
      ${trial ? `
      <section class="drawer-section trial-sandbox">
        <div class="trial-head">
          <h3>Interactive Sandbox · ${esc(trial.title)}</h3>
          <span class="trial-badge">No sign-in required</span>
        </div>
        <p class="drawer-note">${esc(trial.hint)}</p>
        <textarea class="trial-input" id="drawerTrialInput" rows="4" aria-label="Sample input for AI employee trial">${esc(trial.sampleInput)}</textarea>
        <div class="trial-actions">
          <button type="button" class="btn btn-primary btn-small" data-run-trial="${esc(item.id)}">Run sandbox trial</button>
          <button type="button" class="btn btn-secondary btn-small" data-reset-trial="${esc(item.id)}">Load preset sample</button>
        </div>
        <div class="trial-output" id="drawerTrialOutput" aria-live="polite">
          ${initialRun ? `
            <strong>${esc(initialRun.summary)}</strong>
            <ul>${initialRun.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul>
            <p class="trial-guard">${esc(initialRun.guardrails.join(' · '))}</p>
          ` : ''}
        </div>
      </section>` : ''}
      <section class="drawer-section">
        <h3>Estimated monthly usage</h3>
        <dl class="access-list">
          <div><dt>Typical workload</dt><dd>≈ ${esc(item.estimate.docsPerDay)} documents + ${esc(item.estimate.chatsPerDay)} chat turns / day</dd></div>
          <div><dt>Tokens / month</dt><dd>≈ ${esc(item.estimate.tokensLabel)} (${esc(item.estimate.inputTokensLabel)} in + ${esc(item.estimate.outputTokensLabel)} out)</dd></div>
          <div><dt>Reference cost</dt><dd>≈ ${esc(item.estimate.costUsdLabel)}/mo (≈ ${esc(item.estimate.costCnyLabel)}/mo)</dd></div>
          <div><dt>Purchase model</dt><dd>Buyout license (${esc(item.priceLabel)}${item.price > 0 ? ` · ${esc(item.priceCnyLabel)}` : ''}) — one-time purchase; card checkout via Stripe / Alipay supported</dd></div>
        </dl>
        <p class="drawer-note">${esc(USAGE_NOTE)}</p>
      </section>
      <section class="drawer-section">
        <h3>Included capabilities</h3>
        ${capabilities.length
          ? `<div class="capability-list">${capabilities.map((label) => `<span class="capability-chip">${esc(label)}</span>`).join('')}</div>`
          : '<p class="drawer-note">No capability tags were published for this listing. Open the full listing in XCAGI Market for more detail.</p>'}
      </section>
      <section class="drawer-section">
        <h3>Publisher &amp; listing details</h3>
        <dl class="access-list">
          <div><dt>Publisher</dt><dd>${esc(author.username || 'XCAGI marketplace publisher')}</dd></div>
          <div><dt>License</dt><dd>${esc(item.licenseLabel)} use</dd></div>
          <div><dt>Review</dt><dd>${esc(detail.compliance_status === 'approved' || !detail.compliance_status ? 'Approved' : detail.compliance_status)} · ${esc(item.licenseKey === 'enterprise' ? 'Enterprise tier' : 'Personal tier')}</dd></div>
          <div><dt>Installs</dt><dd>${installs}</dd></div>
          <div><dt>Saves</dt><dd>${saves}</dd></div>
          ${reviewLine}
        </dl>
        <p class="drawer-note">These figures are returned live by the public marketplace catalog API.</p>
      </section>`;
  }

  function loadDetail(item) {
    const host = () => el('detailExtras');
    if (state.detailCache[item.id]) {
      const node = host();
      if (node) node.innerHTML = detailExtrasTemplate(item, state.detailCache[item.id]);
      return;
    }
    fetchJson(`${API_BASE}/api/market/catalog/${encodeURIComponent(item.id)}`, REQUEST_TIMEOUT_MS)
      .then((detail) => {
        state.detailCache[item.id] = detail;
        if (state.activeProfile && state.activeProfile.id === item.id) {
          const node = host();
          if (node) node.innerHTML = detailExtrasTemplate(item, detail);
        }
      })
      .catch(() => {
        if (state.activeProfile && state.activeProfile.id === item.id) {
          const node = host();
          if (node) node.innerHTML = `<section class="drawer-section"><p class="drawer-note">Full listing details could not be loaded right now. <a href="${listingUrl(item)}" target="_blank" rel="noopener">Open the listing in XCAGI Market</a> to see capabilities, publisher information and installation options.</p></section>`;
        }
      });
  }

  function openOverlay() {
    el('overlay').hidden = false;
    document.body.classList.add('no-scroll');
  }

  function maybeHideOverlay() {
    const drawer = el('profileDrawer');
    if (drawer.hidden) {
      el('overlay').hidden = true;
      document.body.classList.remove('no-scroll');
    }
  }

  function openDrawer(item, restoreFocus) {
    state.activeProfile = item;
    if (restoreFocus !== false) state.lastFocus = document.activeElement;
    const drawer = el('profileDrawer');
    el('drawerContent').innerHTML = drawerTemplate(item);
    drawer.hidden = false;
    openOverlay();
    requestAnimationFrame(() => drawer.classList.add('is-open'));
    const closeBtn = drawer.querySelector('.drawer-close');
    if (closeBtn) closeBtn.focus({ preventScroll: true });
    loadDetail(item);
  }

  function closeDrawer(restoreFocus) {
    const drawer = el('profileDrawer');
    if (!drawer || drawer.hidden) return;
    drawer.classList.remove('is-open');
    window.setTimeout(() => {
      drawer.hidden = true;
      state.activeProfile = null;
      maybeHideOverlay();
    }, 220);
    if (restoreFocus !== false && state.lastFocus && typeof state.lastFocus.focus === 'function') {
      state.lastFocus.focus({ preventScroll: true });
    }
  }

  function bindEvents() {
    document.addEventListener('scroll', () => {
      const header = document.querySelector('.en-header');
      if (header) header.classList.toggle('is-scrolled', window.scrollY > 8);
    }, { passive: true });

    const navToggle = el('navToggle');
    const mainNav = el('mainNav');
    if (navToggle && mainNav) {
      navToggle.addEventListener('click', () => {
        const open = mainNav.classList.toggle('is-open');
        navToggle.setAttribute('aria-expanded', String(open));
      });
      mainNav.querySelectorAll('a').forEach((link) => {
        link.addEventListener('click', () => {
          mainNav.classList.remove('is-open');
          navToggle.setAttribute('aria-expanded', 'false');
        });
      });
    }

    const heroForm = el('heroSearch');
    const heroInput = el('heroQuery');
    let queryTimer = null;
    if (heroForm && heroInput) {
      heroForm.addEventListener('submit', (event) => {
        event.preventDefault();
        state.query = heroInput.value.trim();
        state.visible = PAGE_SIZE;
        renderCards();
        el('employees').scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
      heroInput.addEventListener('input', () => {
        window.clearTimeout(queryTimer);
        queryTimer = window.setTimeout(() => {
          state.query = heroInput.value.trim();
          state.visible = PAGE_SIZE;
          renderCards();
        }, 140);
      });
    }

    document.querySelectorAll('.quick-searches button').forEach((button) => {
      button.addEventListener('click', () => {
        const query = button.dataset.search || '';
        state.query = query;
        if (heroInput) heroInput.value = query;
        state.visible = PAGE_SIZE;
        renderCards();
        el('employees').scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    });

    el('filters').addEventListener('click', (event) => {
      const categoryBtn = event.target.closest('[data-category]');
      if (!categoryBtn) return;
      state.category = categoryBtn.dataset.category;
      renderCategoryFilters();
      state.visible = PAGE_SIZE;
      renderCards();
    });

    el('filters').addEventListener('change', (event) => {
      const facetInput = event.target.closest('[data-facet]');
      if (facetInput) {
        const set = state[facetInput.dataset.facet];
        if (!set) return;
        if (facetInput.checked) set.add(facetInput.value);
        else set.delete(facetInput.value);
        state.visible = PAGE_SIZE;
        renderCards();
        return;
      }
      if (event.target.id === 'shortlistOnly') {
        state.shortlistOnly = event.target.checked;
        state.visible = PAGE_SIZE;
        renderCards();
      }
    });

    const shortlistNav = el('shortlistNav');
    if (shortlistNav) {
      shortlistNav.addEventListener('click', (event) => {
        event.preventDefault();
        state.shortlistOnly = true;
        state.visible = PAGE_SIZE;
        renderSidebar();
        renderCards();
        el('employees').scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    }

    function clearAllFilters() {
      state.category = 'all';
      state.query = '';
      state.price.clear();
      state.industry.clear();
      state.license.clear();
      state.shortlistOnly = false;
      if (heroInput) heroInput.value = '';
      state.visible = PAGE_SIZE;
      renderAll();
    }

    el('clearFilters').addEventListener('click', clearAllFilters);
    const emptyClear = el('emptyClear');
    if (emptyClear) emptyClear.addEventListener('click', clearAllFilters);
    const retryCatalog = el('retryCatalog');
    if (retryCatalog) retryCatalog.addEventListener('click', () => loadCatalog(0));

    el('sortSelect').addEventListener('change', (event) => {
      state.sort = event.target.value;
      state.visible = PAGE_SIZE;
      renderCards();
    });

    el('loadMore').addEventListener('click', () => {
      state.visible += PAGE_SIZE;
      renderCards();
    });

    function itemFromCard(card) {
      if (!card) return null;
      return state.items.find((item) => item.id === card.dataset.id) || null;
    }

    el('employeeGrid').addEventListener('click', (event) => {
      const card = event.target.closest('.emp-card');
      if (!card) return;
      const item = itemFromCard(card);
      if (!item) return;
      const actionBtn = event.target.closest('[data-action]');
      if (actionBtn) {
        const action = actionBtn.dataset.action;
        if (action === 'save') {
          event.stopPropagation();
          updateShortlist(item, actionBtn);
          return;
        }
        if (action === 'open' || action === 'resume') return;
      }
      openDrawer(item);
    });

    el('employeeGrid').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const card = event.target.closest('.emp-card');
      if (!card || event.target.closest('button, a')) return;
      event.preventDefault();
      const item = itemFromCard(card);
      if (item) openDrawer(item);
    });

    el('activeChips').addEventListener('click', (event) => {
      const btn = event.target.closest('[data-clear]');
      if (!btn) return;
      const facet = btn.dataset.clear;
      const value = btn.dataset.value;
      if (facet === 'query') {
        state.query = '';
        if (heroInput) heroInput.value = '';
      } else if (facet === 'category') {
        state.category = 'all';
      } else if (facet === 'price') {
        state.price.delete(value);
      } else if (facet === 'industry') {
        state.industry.delete(value);
      } else if (facet === 'license') {
        state.license.delete(value);
      } else if (facet === 'shortlist') {
        state.shortlistOnly = false;
      }
      state.visible = PAGE_SIZE;
      renderSidebar();
      renderCards();
    });

    el('drawerContent').addEventListener('click', (event) => {
      if (event.target.closest('.drawer-close')) {
        closeDrawer();
        return;
      }
      const saveBtn = event.target.closest('[data-save]');
      if (saveBtn) {
        const item = state.items.find((entry) => entry.id === saveBtn.dataset.save);
        if (item) updateShortlist(item, saveBtn);
        return;
      }
      const runBtn = event.target.closest('[data-run-trial]');
      if (runBtn && typeof core.runTrialSimulation === 'function') {
        const item = state.items.find((entry) => entry.id === runBtn.dataset.runTrial) || state.activeProfile;
        const inputEl = el('drawerTrialInput');
        const outputEl = el('drawerTrialOutput');
        if (item && inputEl && outputEl) {
          const result = core.runTrialSimulation(item, inputEl.value);
          outputEl.innerHTML = `<strong>${esc(result.summary)}</strong><ul>${result.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul><p class="trial-guard">${esc(result.guardrails.join(' · '))}</p>`;
        }
        return;
      }
      const resetBtn = event.target.closest('[data-reset-trial]');
      if (resetBtn && typeof core.buildTrialSample === 'function') {
        const item = state.items.find((entry) => entry.id === resetBtn.dataset.resetTrial) || state.activeProfile;
        const inputEl = el('drawerTrialInput');
        const outputEl = el('drawerTrialOutput');
        if (item && inputEl && outputEl) {
          const sample = core.buildTrialSample(item);
          inputEl.value = sample.sampleInput;
          const result = core.runTrialSimulation(item, sample.sampleInput);
          outputEl.innerHTML = `<strong>${esc(result.summary)}</strong><ul>${result.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul><p class="trial-guard">${esc(result.guardrails.join(' · '))}</p>`;
        }
      }
    });

    el('overlay').addEventListener('click', () => closeDrawer());

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeDrawer();
    });

    const mobileFilterBtn = el('mobileFilterBtn');
    const filters = el('filters');
    if (mobileFilterBtn && filters) {
      mobileFilterBtn.addEventListener('click', () => {
        const open = filters.classList.toggle('is-open');
        mobileFilterBtn.setAttribute('aria-expanded', String(open));
        mobileFilterBtn.textContent = open ? 'Hide filters' : 'Filters';
      });
    }
    const filtersDone = el('filtersDone');
    if (filtersDone && filters) {
      filtersDone.addEventListener('click', () => {
        filters.classList.remove('is-open');
        if (mobileFilterBtn) {
          mobileFilterBtn.setAttribute('aria-expanded', 'false');
          mobileFilterBtn.textContent = 'Filters';
        }
        el('resultCount').scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
    }

    document.querySelectorAll('[data-custom-link]').forEach((link) => {
      link.href = customMailto();
    });
  }

  renderHero();
  renderAll();
  bindEvents();
  loadCatalog(0);
  }

  if (window.XCAGICatalog) {
    boot();
  } else {
    const script = document.createElement('script');
    script.src = CORE_SRC;
    script.onload = boot;
    script.onerror = function () {
      showBootError('The marketplace module could not be loaded. Please check your connection and reload the page.');
    };
    document.head.appendChild(script);
  }
})();
