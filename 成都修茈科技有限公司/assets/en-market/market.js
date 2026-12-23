/* XCAGI international AI employee marketplace — live catalog integration */
(function () {
  'use strict';

  const SUPPORT_EMAIL = 'support@xiu-ci.com';
  const SHORTLIST_KEY = 'xcagi-en-shortlist-v2';
  const PAGE_SIZE = 12;
  const API_BASE = '';
  const MAX_LIMIT = 200;
  const EXCLUDED_PKG_IDS = new Set(['xcagi-host-foundation-employee']);

  const CATEGORY_LABELS = {
    customer: 'Customer & support',
    office: 'Office & documents',
    it: 'IT & data',
    manufacturing: 'Manufacturing & planning',
    quality: 'Quality & compliance',
    supply: 'Supply chain & inventory',
    finance: 'Finance & operations'
  };
  const CATEGORY_ORDER = ['manufacturing', 'quality', 'supply', 'finance', 'office', 'it', 'customer'];

  const INDUSTRY_MAP = {
    '制造业': { key: 'manufacturing', label: 'Manufacturing' },
    '通用': { key: 'general', label: 'General' },
    'AI/ERP governance': { key: 'ai-erp', label: 'AI/ERP governance' }
  };

  const LICENSE_LABELS = {
    personal: 'Personal',
    enterprise: 'Enterprise'
  };

  const ACRONYMS = {
    api: 'API', erp: 'ERP', mes: 'MES', oee: 'OEE', spc: 'SPC', cpk: 'CPK', ppk: 'PPK',
    fai: 'FAI', iqc: 'IQC', ecn: 'ECN', bom: 'BOM', sop: 'SOP', mrp: 'MRP', mps: 'MPS',
    rfq: 'RFQ', qms: 'QMS', jsa: 'JSA', ocr: 'OCR', iiot: 'IIoT', ai: 'AI', qa: 'QA',
    ppt: 'PPT', excel: 'Excel', csv: 'CSV', pdf: 'PDF', word: 'Word',
    iatf16949: 'IATF 16949', iso9001: 'ISO 9001', iso14001: 'ISO 14001', '8d': '8D'
  };

  const TITLE_OVERRIDES = {
    'ecommerce-after-sales-agent': 'E-commerce After-Sales Agent',
    'enterprise-knowledge-qa': 'Enterprise Knowledge QA',
    'autonomy-gap-analyst': 'Autonomy Gap Analyst',
    'xcagi-host-foundation-employee': 'XCAGI Host Foundation'
  };

  const EN_SUMMARIES = {
    'ecommerce-after-sales-agent': 'Answers order-tracking and seven-day return questions automatically, and hands refund, compensation, or upset-customer cases to a person.',
    'xcagi-host-foundation-employee': 'Pre-installed host foundation that provisions bridge Mods for chat, ERP, approvals, and customer service.',
    'enterprise-knowledge-qa': 'Answers questions using your company knowledge base.',
    'alert-summarizer': 'Aggregates alerts, removes noise, and assigns severity levels.',
    'api-log-analyst': 'Analyzes API errors and performance issues.',
    'report-automator': 'Designs scheduled reports and automated reporting workflows.',
    'data-quality-inspector': 'Defines and checks data-quality rules.',
    'iiot-onboarding': 'Plans equipment data collection and IIoT onboarding.',
    'erp-reconciler': 'Reconciles ERP records against business systems.',
    'mes-data-validator': 'Checks MES data for consistency and completeness.',
    'customer-audit-preparer': 'Prepares customer-audit documents and an on-site corrective-action checklist.',
    'cashflow-forecaster': 'Forecasts short-term cash flow and funding gaps.',
    'budget-execution-analyst': 'Tracks budget execution and variance.',
    'order-margin-analyst': 'Calculates order margin and contribution.',
    'labor-productivity-analyst': 'Analyzes labor productivity and staffing levels.',
    'scrap-loss-analyst': 'Analyzes scrap and rework losses.',
    'product-cost-breakdown': 'Breaks down product cost structure.',
    'cost-variance-analyst': 'Analyzes volume, price, and efficiency variances.',
    'standard-cost-accountant': 'Calculates standard product costs.',
    'regulation-compliance-checker': 'Checks compliance with safety and environmental regulations.',
    'carbon-accountant': 'Accounts for Scope 1, 2, and 3 carbon emissions.',
    'energy-consumption-analyst': 'Analyzes energy use and energy-saving opportunities.',
    'emission-analyst': 'Analyzes environmental emission data and compliance.',
    'material-price-tracker': 'Tracks raw-material prices and produces a briefing.',
    'procurement-cost-reducer': 'Identifies procurement cost-reduction opportunities.',
    'supplier-risk-profiler': 'Assesses supplier operating, delivery, and compliance risk.',
    'contract-clause-reviewer': 'Reviews key risk clauses in procurement contracts.',
    'supplier-performance': 'Evaluates supplier delivery, quality, and service performance.',
    'mrp-demand-aggregator': 'Aggregates net demand and produces purchase recommendations.',
    'slow-moving-analyst': 'Identifies slow-moving inventory and disposal options.',
    'customs-doc-writer': 'Prepares customs documents and checks consistency.',
    'transport-scheduler': 'Optimizes vehicle and transport-route scheduling.',
    'shipment-reconciler': 'Reconciles shipments, receipts, and invoicing data.',
    'barcode-label-verifier': 'Validates barcode content, format, and readability.',
    'pick-path-optimizer': 'Optimizes picking sequence and routes.',
    'slotting-optimizer': 'Optimizes bin and slotting allocation.',
    'safety-stock-calculator': 'Calculates safety stock and replenishment parameters.',
    'inventory-turnover-analyst': 'Analyzes inventory turnover and mix.',
    'maintenance-knowledge-base': 'Captures repair knowledge and answers maintenance questions.',
    'equipment-risk-rater': 'Rates equipment failure risk and impact.',
    'downtime-loss-analyst': 'Analyzes downtime causes and loss distribution.',
    'oee-analyst': 'Calculates OEE and breaks down losses.',
    'spare-parts-inventory': 'Sets spare-parts safety stock and replenishment recommendations.',
    'vibration-diagnostician': 'Interprets vibration spectra and identifies fault types.',
    'predictive-maintenance-analyst': 'Assesses equipment risk from history and sensor data.',
    'complaint-rootcause': 'Analyzes customer-complaint root causes and recommends closed-loop actions.',
    'quality-cost-analyst': 'Accounts for prevention, appraisal, internal, and external failure costs.',
    'defect-image-screener': 'Classifies defect images and flags suspected defects.',
    'cpk-analyst': 'Calculates and interprets process capability (CPK/PPK).',
    'spc-analyst': 'Generates control charts and flags out-of-control patterns.',
    'fai-comparator': 'Compares first-article measurements against drawings and specifications.',
    'material-substitution-advisor': 'Proposes material substitutions with risk notes.',
    'ecn-impact-analyst': 'Assesses ECN impact on materials, inventory, and production.',
    'drawing-ocr-reader': 'Extracts text, dimensions, and technical requirements from drawings.',
    'standard-time-analyst': 'Calculates and validates standard work hours.',
    'bottleneck-analyst': 'Finds production-line bottlenecks and improvement options.',
    'rush-order-impact': 'Assesses how rush orders affect existing orders.',
    'multi-plant-coordinator': 'Allocates orders and capacity across multiple plants.',
    'changeover-optimizer': 'Reduces changeover losses and optimizes changeover sequence.',
    'delivery-commitment': 'Evaluates order delivery commitments and risk.',
    'capacity-load-analyst': 'Calculates capacity load and locates bottlenecks.',
    'shopfloor-scheduler': 'Breaks MPS into machine and team schedules for daily execution.',
    'mps-planner': 'Builds monthly and weekly master production plans balancing demand, capacity, and inventory.',
    'data-dictionary': 'Maintains field dictionary, sources, and quality rules.',
    'metric-dictionary': 'Standardizes definitions for operating and production metrics.',
    'archive-clerk': 'Sets up archive classification, numbering, access, and disposal rules.',
    'policy-reviser': 'Compares policy versions and produces a revision draft.',
    'meeting-minutes-writer': 'Turns meeting notes into traceable minutes and action items.',
    'training-material-writer': 'Generates role training materials, cases, and exercises.',
    'management-review-writer': 'Summarizes management-review inputs into a report.',
    'nonconformity-ledger': 'Logs, tracks, and verifies corrective actions for nonconformities.',
    'iatf16949-doc-controller': 'Manages automotive quality-system documents and process-audit records.',
    'iso14001-doc-controller': 'Manages environmental-system documents, aspects, and regulation lists.',
    'iso9001-doc-controller': 'Manages quality-system document versions, distribution, and recall.',
    'ops-daily-report': 'Summarizes operating metrics, exceptions, and next-day plans.',
    'team-performance': 'Rates team performance on output, quality, safety, and attendance.',
    'emergency-drill-writer': 'Creates emergency drill plans, scripts, and evaluation forms.',
    'hazmat-ledger': 'Maintains hazardous-materials ledgers and stock movements.',
    'incident-report-writer': 'Drafts incident investigation reports and corrective-action closure.',
    'safety-trainer': 'Creates safety training slides and quizzes.',
    'jsa-writer': 'Creates job safety analyses (JSA).',
    'hazard-inspector': 'Inspects site hazards, grades risk, and drives corrective actions.',
    'supplier-auditor': 'Creates supplier audit plans, checklists, and conclusions.',
    'arrival-chaser': 'Tracks due orders and generates follow-up lists.',
    'rfq-writer': 'Creates structured requests for quotation.',
    'supplier-quote-compare': 'Normalizes and compares quotes from multiple suppliers.',
    'cycle-count-planner': 'Creates cycle-count plans and analyzes variances.',
    'maintenance-workorder': 'Turns repair requests into work orders and tracks them to acceptance.',
    'inspection-planner': 'Creates daily, weekly, and monthly inspection plans and routes.',
    'equipment-ledger': 'Maintains equipment files, service cycles, and spare parts.',
    'qms-doc-writer': 'Generates ISO 9001 procedures and record forms.',
    '8d-report-writer': 'Generates closed-loop quality reports in D1–D8 format.',
    'patrol-inspector': 'Creates patrol routes, records findings, and grades exceptions.',
    'iqc-recorder': 'Generates incoming-inspection records from sampling and inspection standards.',
    'sop-writer': 'Creates work instructions with clear, trainable steps.',
    'process-card-writer': 'Creates process cards covering steps, parameters, and inspection requirements.',
    'tooling-ledger': 'Maintains tooling records and tracks inspection, life, and ownership.',
    'routing-validator': 'Checks routing completeness, sequence, and resource matching.',
    'bom-diff-analyst': 'Compares two BOM versions and lists changes and impact.',
    'bom-structure-analyst': 'Parses BOM hierarchy, quantities, and scrap to output a structured BOM.',
    'team-dispatch': 'Breaks work orders into team-executable tasks and creates dispatch sheets.',
    'prod-daily-report': 'Summarizes output, yield, downtime, and exceptions in a daily production report.',
    'autonomy-gap-analyst': 'Analyzes autonomy scorecard evidence and identifies the highest-priority capability gap without fabricating completion.',
    'ppt-generate-employee': 'Creates multi-page presentations from scratch or enhances an uploaded PPTX with images and motion; outputs output.pptx.',
    'ppt-full-read-employee': 'Reads PPT outline, body text, tables, and notes into structured JSON, and exports embedded images and speaker notes.',
    'excel-generate-employee': 'Builds output.xlsx deterministically from uploaded JSON sheets or columns and rows without fabricating data.',
    'excel-full-read-employee': 'Reads .xlsx and .xlsm sheets with automatic header detection and outputs structured workbook JSON.',
    'csv-generate-employee': 'Writes output.csv deterministically from uploaded JSON columns and rows without fabricating data.',
    'csv-full-read-employee': 'Parses uploaded CSV files into structured data.json with columns, rows, counts, and metadata.',
    'pdf-generate-employee': 'Creates PDF documents from structured input.',
    'pdf-full-read-employee': 'Extracts native PDF text, exports embedded images, and records document metadata and sources.',
    'word-generate-employee': 'Generates generated_document.docx from structured JSON, plain text, or an optional template.',
    'word-full-read-employee': 'Extracts paragraphs, tables, and styles from uploaded .docx files into document_full.json.'
  };

  function englishTitle(pkgId) {
    if (TITLE_OVERRIDES[pkgId]) return TITLE_OVERRIDES[pkgId];
    if (pkgId.endsWith('-generate-employee')) {
      const base = pkgId.replace(/-generate-employee$/, '');
      return `${englishTitle(base)} Generator`;
    }
    if (pkgId.endsWith('-full-read-employee')) {
      const base = pkgId.replace(/-full-read-employee$/, '');
      return `${englishTitle(base)} Reader`;
    }
    return pkgId.split('-').map((word) => {
      const lower = word.toLowerCase();
      if (ACRONYMS[lower]) return ACRONYMS[lower];
      if (/^\d+[a-z]*$/i.test(word)) return word.toUpperCase();
      return word.charAt(0).toUpperCase() + word.slice(1);
    }).join(' ');
  }

  function categoryFor(pkgId) {
    if (['ecommerce-after-sales-agent', 'enterprise-knowledge-qa', 'complaint-rootcause'].includes(pkgId)) return 'customer';
    if (/^(ppt|excel|csv|pdf|word)-/.test(pkgId) || ['archive-clerk', 'policy-reviser', 'meeting-minutes-writer', 'training-material-writer', 'management-review-writer'].includes(pkgId)) return 'office';
    if (['alert-summarizer', 'api-log-analyst', 'report-automator', 'data-quality-inspector', 'iiot-onboarding', 'erp-reconciler', 'mes-data-validator', 'data-dictionary', 'metric-dictionary', 'autonomy-gap-analyst'].includes(pkgId)) return 'it';
    if (/(supplier|contract-clause|procurement|inventory|slow-moving|safety-stock|cycle-count|customs|transport|shipment|barcode|pick-path|slotting|arrival|rfq|mrp-demand|material-price)/.test(pkgId)) return 'supply';
    if (/(quality|defect|cpk|spc|fai|iqc|8d|sop|process-card|routing|bom|drawing|ecn|material-substitution|patrol|qms|iso9001|iso14001|iatf|nonconformity|management-review|customer-audit|regulation|hazmat|incident|emergency|safety|jsa|hazard)/.test(pkgId)) return 'quality';
    if (/(cashflow|budget|margin|labor-productivity|scrap-loss|product-cost|cost-variance|standard-cost|carbon|energy|emission|ops-daily-report|team-performance)/.test(pkgId)) return 'finance';
    return 'manufacturing';
  }

  function industryFor(raw) {
    const mapped = INDUSTRY_MAP[raw];
    if (mapped) return mapped;
    const slug = String(raw || 'Other').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '');
    return { key: `other-${slug || 'other'}`, label: raw || 'Other' };
  }

  function hashString(value) {
    let hash = 0;
    for (let i = 0; i < value.length; i += 1) {
      hash = ((hash << 5) - hash + value.charCodeAt(i)) | 0;
    }
    return Math.abs(hash);
  }

  function avatarFor(seed) {
    const number = (hashString(seed) % 100) + 1;
    return `assets/en-market/avatars/avatar-${String(number).padStart(3, '0')}.jpg`;
  }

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
    return `/market/catalog/${encodeURIComponent(item.id)}`;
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

  function normalizeItem(raw) {
    const pkgId = String(raw.pkg_id || raw.pkgId || '');
    const id = String(raw.id != null ? raw.id : pkgId);
    const price = Number(raw.price || 0);
    const industry = industryFor(raw.industry);
    const licenseKey = raw.security_level === 'enterprise' || raw.license_scope_label === '企业级' ? 'enterprise' : 'personal';
    const title = englishTitle(pkgId);
    return {
      id,
      pkgId,
      title,
      originalName: String(raw.name || title),
      summary: EN_SUMMARIES[pkgId] || String(raw.description || ''),
      originalDescription: String(raw.description || ''),
      avatar: avatarFor(pkgId),
      category: categoryFor(pkgId),
      categoryLabel: CATEGORY_LABELS[categoryFor(pkgId)],
      version: String(raw.version || ''),
      price,
      priceKey: price > 0 ? 'paid' : 'free',
      priceLabel: price > 0 ? `¥${price}` : 'Free',
      industryKey: industry.key,
      industryLabel: industry.label,
      licenseKey,
      licenseLabel: LICENSE_LABELS[licenseKey],
      approved: raw.compliance_status ? raw.compliance_status === 'approved' : true
    };
  }

  function loadCatalog() {
    state.loading = true;
    state.error = null;
    renderState();
    const url = `${API_BASE}/api/market/catalog?limit=${MAX_LIMIT}&offset=0&artifact=employee_pack`;
    fetch(url, { headers: { Accept: 'application/json' } })
      .then((response) => {
        if (!response.ok) throw new Error(`Catalog request failed (${response.status})`);
        return response.json();
      })
      .then((payload) => {
        const rawItems = Array.isArray(payload.items) ? payload.items : [];
        state.items = rawItems
          .filter((raw) => !EXCLUDED_PKG_IDS.has(String(raw.pkg_id || '')))
          .map(normalizeItem);
        state.loading = false;
        state.error = null;
        renderAll();
        renderHero();
      })
      .catch((error) => {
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
        <div class="guardrail">${icon('shield', 13)}<span>${esc(item.industryLabel)} · ${esc(item.priceLabel)} · Live listing #${esc(item.id)}</span></div>
        <div class="emp-footer">
          <button type="button" class="btn btn-secondary" data-action="view">View profile</button>
          <a class="btn btn-primary" href="${listingUrl(item)}" target="_blank" rel="noopener" data-action="open">Open listing ${icon('external', 11)}</a>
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
        <span class="board-state">${esc(item.priceLabel)}</span>
      </div>`).join('');

    const floatAvatar = el('floatAvatar');
    const floatTitle = el('floatTitle');
    const floatMeta = el('floatMeta');
    const featured = picks[0];
    if (floatAvatar) floatAvatar.src = featured.avatar;
    if (floatTitle) floatTitle.textContent = featured.title;
    if (floatMeta) floatMeta.textContent = `${featured.categoryLabel} · v${featured.version} · ${featured.priceLabel}`;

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
          <a class="btn btn-primary" href="${listingUrl(item)}" target="_blank" rel="noopener">Open in XCAGI Market ${icon('external', 12)}</a>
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
      ? detail.capabilities.map((entry) => entry && entry.label).filter(Boolean)
      : [];
    const author = detail.author && typeof detail.author === 'object' ? detail.author : {};
    const installs = Number(detail.install_count || 0);
    const saves = Number(detail.favorite_count || 0);
    const reviewCount = Number(detail.creator_stats && detail.creator_stats.review_count || 0);
    const rating = detail.creator_stats ? Number(detail.creator_stats.average_rating || 0) : 0;
    const reviewLine = reviewCount > 0
      ? `<div><dt>Rating</dt><dd>${rating ? `${rating.toFixed(1)} / 5` : 'Not rated'} · ${reviewCount} review${reviewCount === 1 ? '' : 's'}</dd></div>`
      : '';
    return `
      <section class="drawer-section">
        <h3>Included capabilities</h3>
        ${capabilities.length
          ? `<div class="capability-list" lang="zh-CN">${capabilities.map((label) => `<span class="capability-chip">${esc(label)}</span>`).join('')}</div>
             <p class="drawer-note">Capability labels are shown in the publisher’s original language until localized.</p>`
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
    fetch(`${API_BASE}/api/market/catalog/${encodeURIComponent(item.id)}`, { headers: { Accept: 'application/json' } })
      .then((response) => {
        if (!response.ok) throw new Error(`Detail request failed (${response.status})`);
        return response.json();
      })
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
    if (retryCatalog) retryCatalog.addEventListener('click', loadCatalog);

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
        if (action === 'open') return;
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
  loadCatalog();
})();
