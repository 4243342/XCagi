/* XCAGI international AI employee marketplace — English only */
(function () {
  'use strict';

  const SUPPORT_EMAIL = 'support@xiu-ci.com';
  const SHORTLIST_KEY = 'xcagi-en-shortlist-v1';
  const PAGE_SIZE = 12;

  const NAMES = [
    'Mia', 'Daniel', 'Amara', 'Kenji', 'Lucia', 'Arjun', 'Claire', 'Omar', 'Marcus', 'Yuna',
    'Liam', 'Priya', 'Ethan', 'Nora', 'Sofia', 'Owen', 'Iris', 'Miles', 'Ava', 'Noah',
    'Elena', 'Leo', 'Maya', 'Lucas', 'Zara', 'Hana', 'Mateo', 'Chloe', 'Ravi', 'Aisha',
    'Felix', 'Ingrid', 'Devon', 'Leila', 'Hugo', 'Mei', 'Tariq', 'Elsa', 'Jonah', 'Nia',
    'Rafael', 'Sienna', 'Kofi', 'Anika', 'Tomas', 'Freya', 'Idris', 'Camille', 'Jae', 'Rosa',
    'Viktor', 'Amira', 'Samuel', 'Thandi', 'Ben', 'Keiko', 'Andres', 'Maren', 'Yusuf', 'Lena',
    'Oscar', 'Divya', 'Elias', 'Mila', 'Rowan', 'Zahra', 'Theo', 'Grace', 'Hiro', 'Selina',
    'Malik', 'Eva', 'Nico', 'Aria', 'Samir', 'June', 'Caleb', 'Lina', 'Nadia', 'Emil',
    'Talia', 'Bruno', 'Ines', 'Ade', 'Clara', 'Dario', 'Femi', 'Greta', 'Ilias', 'Jade',
    'Kiran', 'Lotte', 'Maha', 'Noel', 'Pia', 'Quinn', 'Rami', 'Suri', 'Teo', 'Uma'
  ];

  const ROLE_KEYS = ['order', 'support', 'inventory', 'finance', 'recruiting'];

  const ROLES = {
    order: {
      label: 'Order follow-up',
      title: 'Order Follow-up Agent',
      boardStatus: 'Draft ready',
      outcome: 'Finds unpaid orders, drafts polite reminders, and routes replies that need a human.',
      outcomeReadOnly: 'Reviews unpaid orders, flags collection risks, and prepares a read-only summary.',
      tools: ['Orders', 'Email', 'CRM'],
      reads: 'Open orders, payment status, customer email history',
      prepares: 'Reminder drafts, prioritised follow-up list, exception notes',
      approval: 'Required before any email is sent or an order is changed',
      approvalReadOnly: 'No external actions — analysis and summaries only',
      steps: [
        'Pull open orders and check payment status',
        'Group overdue accounts and flag exceptions',
        'Draft owner-specific reminder messages',
        'Wait for approval, then send and log the outcome'
      ],
      samplePrompt: 'Find this week’s unpaid orders and draft reminders for the sales team.',
      sampleResult: 'Reviewed the open order list, grouped overdue accounts, drafted four reminder messages and flagged two exceptions for a human. Nothing has been sent — the drafts are waiting for approval.',
      sampleReadOnlyResult: 'Reviewed the open order list and prepared a read-only summary of overdue accounts, collection risks and suggested next steps. No messages were drafted or sent.'
    },
    support: {
      label: 'Customer support',
      title: 'Customer Support Agent',
      boardStatus: 'Inbox triaged',
      outcome: 'Turns incoming tickets into policy-checked replies and hands edge cases to your team.',
      outcomeReadOnly: 'Tags incoming tickets, spots policy risks, and prepares a read-only triage digest.',
      tools: ['Inbox', 'Knowledge base', 'Handoff'],
      reads: 'Shared inbox, help-centre articles, open ticket history',
      prepares: 'Reply drafts, ticket tags, escalation summaries',
      approval: 'Required before replies are sent, refunds issued, or tickets closed',
      approvalReadOnly: 'No external actions — triage and summaries only',
      steps: [
        'Classify new tickets by topic and urgency',
        'Match the request against approved policy articles',
        'Draft a reply and attach internal notes',
        'Route refunds and exceptions to a human owner'
      ],
      samplePrompt: 'Draft a reply to a customer asking where their order is.',
      sampleResult: 'Checked the order status, matched the reply to the delivery policy, drafted a response with the tracking details, and marked the ticket for human review because the promised date had slipped. Nothing has been sent yet.',
      sampleReadOnlyResult: 'Checked the ticket against the delivery policy and prepared a triage summary with suggested next steps. No customer reply was drafted or sent.'
    },
    inventory: {
      label: 'Inventory & stock',
      title: 'Inventory Analyst',
      boardStatus: 'Stock check queued',
      outcome: 'Watches stock levels, flags at-risk SKUs, and prepares restock recommendations.',
      outcomeReadOnly: 'Audits stock cover, highlights at-risk SKUs, and prepares a read-only restock report.',
      tools: ['Inventory', 'Spreadsheets', 'Alerts'],
      reads: 'Stock on hand, recent movement, supplier lead times',
      prepares: 'Low-stock alerts, restock suggestions, exception notes',
      approval: 'Required before purchase orders or stock records are changed',
      approvalReadOnly: 'No external actions — analysis and summaries only',
      steps: [
        'Compare stock on hand with recent movement',
        'Estimate days of cover and supplier lead time',
        'Draft restock suggestions by SKU',
        'Send purchase recommendations for human approval'
      ],
      samplePrompt: 'Which SKUs are likely to run out in the next two weeks?',
      sampleResult: 'Compared stock on hand with recent movement and supplier lead times, flagged three SKUs below the target cover level, and prepared restock quantities for review. No purchase order was created.',
      sampleReadOnlyResult: 'Prepared a read-only stock-cover report with three at-risk SKUs, recent movement notes and questions for the purchasing owner. No stock records were changed.'
    },
    finance: {
      label: 'Finance operations',
      title: 'Finance Operations Agent',
      boardStatus: 'Reconciliation ready',
      outcome: 'Matches invoices to payments, groups exceptions, and prepares review-ready summaries.',
      outcomeReadOnly: 'Checks invoice and payment records, highlights exceptions, and prepares a read-only audit summary.',
      tools: ['Invoices', 'Bank feed', 'Ledger'],
      reads: 'Invoices, bank-feed transactions, payment references',
      prepares: 'Match suggestions, exception lists, review summaries',
      approval: 'Required before payments are initiated or ledger entries are posted',
      approvalReadOnly: 'No external actions — analysis and summaries only',
      steps: [
        'Collect invoices and incoming payment records',
        'Match amounts, references and dates',
        'Group unmatched items by likely reason',
        'Prepare an exception summary for finance review'
      ],
      samplePrompt: 'Match this week’s invoices against payments and list exceptions.',
      sampleResult: 'Matched invoices to incoming payments, grouped unmatched items by likely reason, and prepared an exception summary for the finance team. No ledger entries were posted.',
      sampleReadOnlyResult: 'Prepared a read-only reconciliation summary with suggested matches and grouped exceptions. No ledger entries or payment states were changed.'
    },
    recruiting: {
      label: 'Recruiting',
      title: 'Recruiting Coordinator',
      boardStatus: 'Candidates screened',
      outcome: 'Screens inbound applications, proposes interview slots, and keeps candidates updated.',
      outcomeReadOnly: 'Reviews inbound applications, scores fit against criteria, and prepares a read-only shortlist digest.',
      tools: ['Applications', 'Calendar', 'Email'],
      reads: 'Applications, role criteria, interviewer availability',
      prepares: 'Shortlists, interview slot options, candidate update drafts',
      approval: 'Required before rejections, offers, or candidate emails are sent',
      approvalReadOnly: 'No external actions — screening and summaries only',
      steps: [
        'Read inbound applications against role criteria',
        'Score fit and summarise evidence for each candidate',
        'Propose interview slots from team availability',
        'Wait for recruiter approval before sending updates'
      ],
      samplePrompt: 'Screen inbound applications for the operations role and propose interview slots.',
      sampleResult: 'Scored applications against the role criteria, shortlisted five candidates with evidence notes, and proposed interview slots from team availability. No candidate messages were sent before recruiter approval.',
      sampleReadOnlyResult: 'Prepared a read-only shortlist digest with evidence notes and open questions for the recruiter. No candidate records were changed and no messages were sent.'
    }
  };

  const PROFILES = NAMES.map((name, index) => {
    const number = index + 1;
    const num = String(number).padStart(3, '0');
    const roleKey = ROLE_KEYS[index % ROLE_KEYS.length];
    const readOnly = number % 4 === 0;
    const preview = number % 5 === 0;
    return {
      id: `emp-${num}`,
      num,
      name,
      roleKey,
      role: ROLES[roleKey],
      avatar: `assets/en-market/avatars/avatar-${num}.jpg`,
      readOnly,
      access: readOnly ? 'read-only' : 'approval',
      availability: preview ? 'preview' : 'pilot',
      seed: `emp-${num}`
    };
  });

  const TOOL_ORDER = [];
  const TOOL_COUNTS = {};
  PROFILES.forEach((profile) => {
    profile.role.tools.forEach((tool) => {
      if (!TOOL_COUNTS[tool]) {
        TOOL_COUNTS[tool] = 0;
        TOOL_ORDER.push(tool);
      }
      TOOL_COUNTS[tool] += 1;
    });
  });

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
    role: 'all',
    query: '',
    availability: new Set(),
    access: new Set(),
    tools: new Set(),
    shortlistOnly: false,
    sort: 'recommended',
    visible: PAGE_SIZE,
    shortlist: loadShortlist(),
    activeProfile: null,
    trialProfile: null,
    trialTimer: null,
    lastFocus: null
  };

  const el = (id) => document.getElementById(id);

  function esc(value) {
    return String(value)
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
    if (name === 'arrow') return `<svg ${attrs}><path d="M5 12h14"/><path d="M13 6l6 6-6 6"/></svg>`;
    if (name === 'close') return `<svg ${attrs} width="${s}" height="${s}"><path d="M6 6l12 12M18 6L6 18"/></svg>`;
    return '';
  }

  function outcomeFor(profile) {
    return profile.readOnly ? profile.role.outcomeReadOnly : profile.role.outcome;
  }

  function accessLabel(profile) {
    return profile.readOnly ? 'Read-only analysis' : 'Approval before sending';
  }

  function availabilityLabel(profile) {
    return profile.availability === 'pilot' ? 'Pilot open' : 'In preview';
  }

  function mailto(subject, body) {
    return `mailto:${SUPPORT_EMAIL}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  }

  function pilotMailto(profile) {
    const subject = `AI employee pilot: ${profile.name} — ${profile.role.title}`;
    const body = `Hi XCAGI team,\n\nI'd like to discuss a pilot for ${profile.name} (${profile.role.title}, profile ${profile.seed}).\n\nCompany:\nWorkflow I want to automate:\nTools involved:\nTimeline:\n`;
    return mailto(subject, body);
  }

  function customMailto() {
    const subject = 'Custom AI employee request';
    const body = "Hi XCAGI team,\n\nHere's the work I'd like an AI employee to handle:\n\nCompany:\nWorkflow:\nTools involved:\nTimeline:\n";
    return mailto(subject, body);
  }

  function renderHeroRoster() {
    const host = el('heroRoster');
    if (!host) return;
    const picks = [PROFILES[0], PROFILES[1], PROFILES[2]];
    host.innerHTML = picks.map((p) => `
      <div class="board-row">
        <img src="${p.avatar}" width="52" height="52" alt="${esc(p.name)}" />
        <div>
          <strong>${esc(p.name)}</strong>
          <small>${esc(p.role.title)}</small>
        </div>
        <span class="board-state">${esc(p.role.boardStatus)}</span>
      </div>`).join('');
  }

  function renderRoleFilters() {
    const host = el('roleFilters');
    if (!host) return;
    const rows = [{ key: 'all', label: 'All roles', count: PROFILES.length }].concat(
      ROLE_KEYS.map((key) => ({
        key,
        label: ROLES[key].label,
        count: PROFILES.filter((p) => p.roleKey === key).length
      }))
    );
    host.innerHTML = rows.map((row) => `
      <button type="button" class="role-btn${state.role === row.key ? ' is-active' : ''}" data-role="${row.key}" aria-pressed="${state.role === row.key}">
        <span>${esc(row.label)}</span><em>${row.count}</em>
      </button>`).join('');
  }

  function renderToolFilters() {
    const host = el('toolFilters');
    if (!host) return;
    host.innerHTML = TOOL_ORDER.map((tool) => `
      <label class="check-row">
        <input type="checkbox" class="tool-check" value="${esc(tool)}"${state.tools.has(tool) ? ' checked' : ''} />
        <span class="check-ui"></span>
        <span>${esc(tool)}</span>
        <em>${TOOL_COUNTS[tool]}</em>
      </label>`).join('');
  }

  function filteredProfiles() {
    const tokens = state.query.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const list = PROFILES.filter((profile) => {
      if (state.role !== 'all' && profile.roleKey !== state.role) return false;
      if (state.availability.size && !state.availability.has(profile.availability)) return false;
      if (state.access.size && !state.access.has(profile.access)) return false;
      if (state.shortlistOnly && !state.shortlist.has(profile.seed)) return false;
      if (state.tools.size) {
        const hasAllTools = Array.from(state.tools).every((tool) => profile.role.tools.includes(tool));
        if (!hasAllTools) return false;
      }
      if (tokens.length) {
        const haystack = [
          profile.name,
          profile.id,
          profile.roleKey,
          profile.role.label,
          profile.role.title,
          outcomeFor(profile),
          profile.role.tools.join(' ')
        ].join(' ').toLowerCase();
        if (!tokens.every((token) => haystack.includes(token))) return false;
      }
      return true;
    });

    if (state.sort === 'name') {
      list.sort((a, b) => a.name.localeCompare(b.name));
    } else if (state.sort === 'role') {
      list.sort((a, b) => ROLE_KEYS.indexOf(a.roleKey) - ROLE_KEYS.indexOf(b.roleKey) || a.name.localeCompare(b.name));
    } else {
      const order = new Map(PROFILES.map((p, i) => [p.seed, i]));
      list.sort((a, b) => order.get(a.seed) - order.get(b.seed));
    }
    return list;
  }

  function cardTemplate(profile) {
    const saved = state.shortlist.has(profile.seed);
    return `
      <article class="emp-card" data-profile="${profile.seed}" tabindex="0" aria-label="${esc(profile.name)}, ${esc(profile.role.title)}">
        <div class="emp-top">
          <img class="emp-avatar" src="${profile.avatar}" width="56" height="56" loading="lazy" alt="" />
          <div class="emp-ident">
            <h3 class="emp-name">${esc(profile.name)}</h3>
            <p class="emp-role">${esc(profile.role.title)}</p>
            <span class="status-pill status-pill--${profile.availability}">${availabilityLabel(profile)}</span>
          </div>
        </div>
        <p class="emp-outcome">${esc(outcomeFor(profile))}</p>
        <div class="emp-tags">
          ${profile.role.tools.map((tool) => `<span class="tag">${esc(tool)}</span>`).join('')}
        </div>
        <div class="guardrail">${icon('shield', 13)}<span>${esc(accessLabel(profile))}</span></div>
        <div class="emp-footer">
          <button type="button" class="btn btn-secondary" data-action="view">View profile</button>
          <button type="button" class="btn btn-primary" data-action="trial">Try a task</button>
          <button type="button" class="emp-save${saved ? ' is-saved' : ''}" data-action="save" aria-label="${saved ? 'Remove' : 'Save'} ${esc(profile.name)} ${saved ? 'from' : 'to'} shortlist" aria-pressed="${saved}">
            ${icon('bookmark', 14)}
          </button>
        </div>
      </article>`;
  }

  function activeChips() {
    const chips = [];
    if (state.query) chips.push({ facet: 'query', value: '', label: `Search: “${state.query}”` });
    if (state.role !== 'all') chips.push({ facet: 'role', value: state.role, label: ROLES[state.role].label });
    state.availability.forEach((value) => chips.push({ facet: 'availability', value, label: value === 'pilot' ? 'Pilot open' : 'In preview' }));
    state.access.forEach((value) => chips.push({ facet: 'access', value, label: value === 'read-only' ? 'Read-only analysis' : 'Approval before sending' }));
    state.tools.forEach((value) => chips.push({ facet: 'tool', value, label: `Tool: ${value}` }));
    if (state.shortlistOnly) chips.push({ facet: 'shortlist', value: '', label: 'Shortlisted only' });
    return chips;
  }

  function renderCards() {
    const list = filteredProfiles();
    const grid = el('employeeGrid');
    const empty = el('emptyState');
    const loadMore = el('loadMore');
    const count = el('resultCount');
    const shown = list.slice(0, state.visible);
    grid.innerHTML = shown.map(cardTemplate).join('');
    empty.hidden = list.length !== 0;
    grid.hidden = list.length === 0;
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
    el('countShortlist').textContent = shortlistCount;
    const navCount = el('shortlistNavCount');
    if (navCount) navCount.textContent = shortlistCount;
    document.querySelectorAll('[data-shortlist-count]').forEach((node) => {
      node.textContent = shortlistCount;
    });
  }

  function renderAll() {
    renderRoleFilters();
    renderToolFilters();
    syncFacetInputs();
    renderCards();
  }

  function syncFacetInputs() {
    document.querySelectorAll('[data-facet="availability"]').forEach((input) => {
      input.checked = state.availability.has(input.value);
    });
    document.querySelectorAll('[data-facet="access"]').forEach((input) => {
      input.checked = state.access.has(input.value);
    });
    const shortlistBox = el('shortlistOnly');
    if (shortlistBox) shortlistBox.checked = state.shortlistOnly;
    const heroInput = el('heroQuery');
    if (heroInput && heroInput.value !== state.query) heroInput.value = state.query;
  }

  function applyFilters() {
    state.visible = PAGE_SIZE;
    renderCards();
  }

  function updateShortlist(button) {
    const seed = button.dataset.save;
    const profile = PROFILES.find((p) => p.seed === seed);
    if (!profile) return;
    if (state.shortlist.has(seed)) {
      state.shortlist.delete(seed);
      showToast(`Removed ${profile.name} from shortlist`);
    } else {
      state.shortlist.add(seed);
      showToast(`Saved ${profile.name} to shortlist`);
    }
    saveShortlist();
    renderCards();
    if (state.activeProfile && state.activeProfile.seed === seed) {
      const drawerSave = document.querySelector('#drawerContent [data-save]');
      if (drawerSave) {
        const saved = state.shortlist.has(seed);
        drawerSave.classList.toggle('is-saved', saved);
        drawerSave.setAttribute('aria-pressed', String(saved));
        drawerSave.textContent = saved ? 'Saved' : 'Save to shortlist';
      }
    }
  }

  let toastTimer = null;
  function showToast(message) {
    const toast = el('toast');
    if (!toast) return;
    toast.textContent = message;
    toast.hidden = false;
    window.clearTimeout(toastTimer);
    requestAnimationFrame(() => toast.classList.add('is-open'));
    toastTimer = window.setTimeout(() => {
      toast.classList.remove('is-open');
      window.setTimeout(() => { toast.hidden = true; }, 200);
    }, 1900);
  }

  /* ---------- Profile drawer ---------- */
  function drawerTemplate(profile) {
    const role = profile.role;
    const saved = state.shortlist.has(profile.seed);
    const prompt = role.samplePrompt;
    const result = profile.readOnly ? role.sampleReadOnlyResult : role.sampleResult;
    return `
      <div class="drawer-topbar">
        <span class="drawer-kicker">Profile ${profile.id} · Preview catalog</span>
        <button type="button" class="icon-btn drawer-close" aria-label="Close profile">${icon('close', 16)}</button>
      </div>
      <header class="drawer-head">
        <div class="drawer-profile">
          <img class="drawer-avatar" src="${profile.avatar}" width="96" height="96" alt="${esc(profile.name)}" />
          <div>
            <span class="status-pill status-pill--${profile.availability}">${availabilityLabel(profile)}</span>
            <h2 id="drawerTitle">${esc(profile.name)}</h2>
            <p class="drawer-role">${esc(role.title)}</p>
            <p class="drawer-id">${esc(profile.seed)} · soft clay avatar</p>
          </div>
        </div>
        <p class="drawer-outcome">${esc(outcomeFor(profile))}</p>
        <div class="drawer-actions">
          <button type="button" class="btn btn-primary" data-trial="${profile.seed}">Try a sample task</button>
          <a class="btn btn-secondary" href="${pilotMailto(profile)}">Request a pilot</a>
          <button type="button" class="btn btn-secondary${saved ? ' is-saved' : ''}" data-save="${profile.seed}" aria-pressed="${saved}">${saved ? 'Saved' : 'Save to shortlist'}</button>
        </div>
      </header>
      <section class="drawer-section">
        <h3>How the work runs</h3>
        <ol class="workflow-list">
          ${role.steps.map((step) => `<li>${esc(step)}</li>`).join('')}
        </ol>
      </section>
      <section class="drawer-section">
        <h3>Access &amp; guardrails</h3>
        <dl class="access-list">
          <div><dt>Reads</dt><dd>${esc(role.reads)}</dd></div>
          <div><dt>Prepares</dt><dd>${profile.readOnly ? 'Analysis notes and summaries for review' : esc(role.prepares)}</dd></div>
          <div><dt>Approval</dt><dd>${esc(profile.readOnly ? role.approvalReadOnly : role.approval)}</dd></div>
        </dl>
      </section>
      <section class="drawer-section">
        <h3>Tools it works with</h3>
        <div class="tool-pills">${role.tools.map((tool) => `<span class="tool-pill">${esc(tool)}</span>`).join('')}</div>
      </section>
      <section class="drawer-section">
        <h3>Sample task</h3>
        <p class="sample-note">Scripted preview of the workflow shape — no company data is used.</p>
        <div class="sample-block">
          <span>You ask</span>
          <p>${esc(prompt)}</p>
        </div>
        <div class="sample-block sample-block--result">
          <span>${esc(profile.name)} prepares</span>
          <p>${esc(result)}</p>
        </div>
      </section>`;
  }

  function openOverlay() {
    const overlay = el('overlay');
    overlay.hidden = false;
    document.body.classList.add('no-scroll');
  }

  function maybeHideOverlay() {
    const drawer = el('profileDrawer');
    const modal = el('trialModal');
    if (drawer.hidden && modal.hidden) {
      el('overlay').hidden = true;
      document.body.classList.remove('no-scroll');
    }
  }

  function openDrawer(profile, restoreFocus) {
    state.activeProfile = profile;
    if (restoreFocus !== false) state.lastFocus = document.activeElement;
    const drawer = el('profileDrawer');
    el('drawerContent').innerHTML = drawerTemplate(profile);
    drawer.hidden = false;
    openOverlay();
    requestAnimationFrame(() => drawer.classList.add('is-open'));
    const closeBtn = drawer.querySelector('.drawer-close');
    if (closeBtn) closeBtn.focus({ preventScroll: true });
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

  /* ---------- Sample-task modal ---------- */
  function trialTemplate(profile) {
    const role = profile.role;
    return `
      <div class="modal-head">
        <img src="${profile.avatar}" width="44" height="44" alt="" />
        <div>
          <h2 id="trialTitle">Try a sample task with ${esc(profile.name)}</h2>
          <p>${esc(role.title)} · ${esc(profile.seed)}</p>
        </div>
        <button type="button" class="icon-btn modal-close" aria-label="Close sample task">${icon('close', 16)}</button>
      </div>
      <div class="modal-body" id="trialBody">
        <span class="preview-badge">Sample preview · no company data</span>
        <div class="trial-messages" id="trialMessages" aria-live="polite">
          <div class="trial-bubble trial-bubble--employee">
            Hi, I’m ${esc(profile.name)}. This is a scripted preview of how I handle ${esc(role.label.toLowerCase())}. Edit the task below and run it to see the shape of the output I prepare.
          </div>
        </div>
      </div>
      <form class="trial-form" id="trialForm">
        <label for="trialPrompt">Sample task</label>
        <textarea id="trialPrompt" rows="3">${esc(role.samplePrompt)}</textarea>
        <div class="trial-form-actions">
          <button type="submit" class="btn btn-primary" id="trialRun">Run sample preview</button>
          <a class="btn btn-secondary" href="${pilotMailto(profile)}">Request a pilot with ${esc(profile.name)}</a>
        </div>
        <p class="trial-form-note">This preview uses a scripted workflow template, not a live model or your tools. A real pilot runs inside the XCAGI host with your permissions and approval rules. <a href="${customMailto()}">Talk to our team</a>.</p>
      </form>`;
  }

  function openTrial(profile) {
    if (state.trialTimer) window.clearTimeout(state.trialTimer);
    state.trialProfile = profile;
    state.lastFocus = document.activeElement;
    const modal = el('trialModal');
    modal.innerHTML = trialTemplate(profile);
    modal.hidden = false;
    openOverlay();
    requestAnimationFrame(() => modal.classList.add('is-open'));
    const prompt = el('trialPrompt');
    if (prompt) {
      prompt.focus({ preventScroll: true });
      prompt.setSelectionRange(prompt.value.length, prompt.value.length);
    }
  }

  function closeTrial() {
    const modal = el('trialModal');
    if (!modal || modal.hidden) return;
    if (state.trialTimer) window.clearTimeout(state.trialTimer);
    modal.classList.remove('is-open');
    window.setTimeout(() => {
      modal.hidden = true;
      modal.innerHTML = '';
      state.trialProfile = null;
      maybeHideOverlay();
    }, 200);
    if (state.lastFocus && typeof state.lastFocus.focus === 'function') {
      state.lastFocus.focus({ preventScroll: true });
    }
  }

  function appendTrialMessage(html) {
    const host = el('trialMessages');
    if (!host) return;
    host.insertAdjacentHTML('beforeend', html);
    const body = el('trialBody');
    if (body) body.scrollTop = body.scrollHeight;
  }

  function runTrial(promptText) {
    const profile = state.trialProfile;
    if (!profile || !promptText.trim()) return;
    appendTrialMessage(`<div class="trial-bubble trial-bubble--user">${esc(promptText.trim())}</div>`);
    appendTrialMessage('<div class="trial-bubble trial-bubble--employee trial-typing" id="trialTyping">Preparing a sample response…</div>');
    const runBtn = el('trialRun');
    if (runBtn) runBtn.disabled = true;
    if (state.trialTimer) window.clearTimeout(state.trialTimer);
    state.trialTimer = window.setTimeout(() => {
      const typing = el('trialTyping');
      if (typing) typing.remove();
      const role = profile.role;
      const result = profile.readOnly ? role.sampleReadOnlyResult : role.sampleResult;
      const guardrail = profile.readOnly
        ? 'Preview only · read-only analysis · nothing changed.'
        : 'Preview only · nothing sent · human approval required before external actions.';
      appendTrialMessage(`
        <div class="trial-bubble trial-bubble--employee">
          ${esc(result)}
          <span class="trial-bubble-meta">${esc(guardrail)}</span>
        </div>`);
      const button = el('trialRun');
      if (button) button.disabled = false;
    }, 520);
  }

  /* ---------- Event wiring ---------- */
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

    el('roleFilters').addEventListener('click', (event) => {
      const btn = event.target.closest('[data-role]');
      if (!btn) return;
      state.role = btn.dataset.role;
      renderRoleFilters();
      applyFilters();
    });

    document.querySelectorAll('[data-facet]').forEach((input) => {
      input.addEventListener('change', () => {
        const set = state[input.dataset.facet];
        if (!set) return;
        if (input.checked) set.add(input.value);
        else set.delete(input.value);
        applyFilters();
      });
    });

    el('toolFilters').addEventListener('change', (event) => {
      const input = event.target.closest('.tool-check');
      if (!input) return;
      if (input.checked) state.tools.add(input.value);
      else state.tools.delete(input.value);
      applyFilters();
    });

    const shortlistBox = el('shortlistOnly');
    if (shortlistBox) {
      shortlistBox.addEventListener('change', () => {
        state.shortlistOnly = shortlistBox.checked;
        applyFilters();
      });
    }

    const shortlistNav = el('shortlistNav');
    if (shortlistNav) {
      shortlistNav.addEventListener('click', (event) => {
        event.preventDefault();
        state.shortlistOnly = true;
        state.visible = PAGE_SIZE;
        syncFacetInputs();
        renderCards();
        el('employees').scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    }

    function clearAllFilters() {
      state.role = 'all';
      state.query = '';
      state.availability.clear();
      state.access.clear();
      state.tools.clear();
      state.shortlistOnly = false;
      if (heroInput) heroInput.value = '';
      renderAll();
    }

    el('clearFilters').addEventListener('click', clearAllFilters);
    const emptyClear = el('emptyClear');
    if (emptyClear) emptyClear.addEventListener('click', clearAllFilters);

    el('sortSelect').addEventListener('change', (event) => {
      state.sort = event.target.value;
      state.visible = PAGE_SIZE;
      renderCards();
    });

    el('loadMore').addEventListener('click', () => {
      state.visible += PAGE_SIZE;
      renderCards();
    });

    el('employeeGrid').addEventListener('click', (event) => {
      const card = event.target.closest('.emp-card');
      if (!card) return;
      const profile = PROFILES.find((p) => p.seed === card.dataset.profile);
      if (!profile) return;
      const actionBtn = event.target.closest('[data-action]');
      const action = actionBtn ? actionBtn.dataset.action : 'view';
      if (action === 'save') {
        event.stopPropagation();
        const temp = { dataset: { save: profile.seed } };
        updateShortlist(temp);
        return;
      }
      if (action === 'trial') {
        event.stopPropagation();
        openTrial(profile);
        return;
      }
      openDrawer(profile);
    });

    el('employeeGrid').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const card = event.target.closest('.emp-card');
      if (!card || event.target.closest('button, a')) return;
      event.preventDefault();
      const profile = PROFILES.find((p) => p.seed === card.dataset.profile);
      if (profile) openDrawer(profile);
    });

    el('activeChips').addEventListener('click', (event) => {
      const btn = event.target.closest('[data-clear]');
      if (!btn) return;
      const facet = btn.dataset.clear;
      const value = btn.dataset.value;
      if (facet === 'query') {
        state.query = '';
        if (heroInput) heroInput.value = '';
      } else if (facet === 'role') {
        state.role = 'all';
        renderRoleFilters();
      } else if (facet === 'availability') {
        state.availability.delete(value);
      } else if (facet === 'access') {
        state.access.delete(value);
      } else if (facet === 'tool') {
        state.tools.delete(value);
      } else if (facet === 'shortlist') {
        state.shortlistOnly = false;
      }
      syncFacetInputs();
      if (facet === 'tool') renderToolFilters();
      applyFilters();
    });

    el('drawerContent').addEventListener('click', (event) => {
      if (event.target.closest('.drawer-close')) {
        closeDrawer();
        return;
      }
      const trialBtn = event.target.closest('[data-trial]');
      if (trialBtn) {
        const profile = PROFILES.find((p) => p.seed === trialBtn.dataset.trial);
        if (profile) {
          closeDrawer(false);
          window.setTimeout(() => openTrial(profile), 180);
        }
        return;
      }
      const saveBtn = event.target.closest('[data-save]');
      if (saveBtn) {
        const profile = PROFILES.find((p) => p.seed === saveBtn.dataset.save);
        if (!profile) return;
        if (state.shortlist.has(profile.seed)) state.shortlist.delete(profile.seed);
        else state.shortlist.add(profile.seed);
        saveShortlist();
        const saved = state.shortlist.has(profile.seed);
        saveBtn.classList.toggle('is-saved', saved);
        saveBtn.setAttribute('aria-pressed', String(saved));
        saveBtn.textContent = saved ? 'Saved' : 'Save to shortlist';
        state.activeProfile = profile;
        renderCards();
        showToast(saved ? `Saved ${profile.name} to shortlist` : `Removed ${profile.name} from shortlist`);
      }
    });

    el('trialModal').addEventListener('click', (event) => {
      if (event.target.closest('.modal-close')) {
        closeTrial();
        return;
      }
      if (event.target.closest('.trial-try-again')) {
        openTrial(state.trialProfile || PROFILES[0]);
      }
    });

    el('trialModal').addEventListener('submit', (event) => {
      if (!event.target.matches('#trialForm')) return;
      event.preventDefault();
      const prompt = el('trialPrompt');
      if (!prompt) return;
      runTrial(prompt.value);
    });

    el('overlay').addEventListener('click', () => {
      const modal = el('trialModal');
      if (!modal.hidden) closeTrial();
      else closeDrawer();
    });

    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      const modal = el('trialModal');
      if (modal && !modal.hidden) closeTrial();
      else closeDrawer();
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

  renderHeroRoster();
  renderAll();
  bindEvents();
})();
