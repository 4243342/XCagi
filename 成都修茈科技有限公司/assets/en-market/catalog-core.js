(function () {
  'use strict';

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
    'xc-smart-accountant': 'XC Smart Accountant',
    'xcagi-host-foundation-employee': 'XCAGI Host Foundation'
  };

  const EN_SUMMARIES = {
    'xc-smart-accountant': 'AI accountant for SMBs and bookkeeping teams: recognizes invoices and bank statements, drafts journal entries, reconciles accounts, supports month-end close, financial statements, and tax-filing preparation with human review.',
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
    if (pkgId === 'xc-smart-accountant') return 'finance';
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

  const WORKLOAD_PROFILES = {
    documents: { docs: 50, chats: 10 },
    support: { docs: 12, chats: 45 },
    knowledge: { docs: 15, chats: 50 },
    customer: { docs: 15, chats: 40 },
    office: { docs: 40, chats: 20 },
    it: { docs: 20, chats: 30 },
    finance: { docs: 30, chats: 20 },
    supply: { docs: 25, chats: 18 },
    quality: { docs: 28, chats: 15 },
    manufacturing: { docs: 22, chats: 18 }
  };

  /* Planning assumptions for the reference monthly token estimate. */
  const USAGE_ASSUMPTIONS = {
    workdaysPerMonth: 22,
    overheadFactor: 1.2,
    docInputTokens: 18000,
    docOutputTokens: 3000,
    chatInputTokens: 5000,
    chatOutputTokens: 500,
    blendedInputCnyPerM: 1.9,
    blendedOutputCnyPerM: 6.2,
    usdToCny: 7.2
  };

  const USAGE_NOTE = 'Reference estimate only: assumes 22 working days/month, 18k input + 3k output tokens per document, 5k input + 0.5k output tokens per chat turn, 20% retry/memory overhead, and 70/30 deepseek-chat/deepseek-reasoner routing at list prices. It is not the purchase price; listings are buyout licenses and the live listing sets the actual price.';

  function workloadProfileFor(pkgId) {
    if (/^(ppt|excel|csv|pdf|word)-/.test(pkgId)) return WORKLOAD_PROFILES.documents;
    if (pkgId === 'ecommerce-after-sales-agent') return WORKLOAD_PROFILES.support;
    if (pkgId === 'enterprise-knowledge-qa') return WORKLOAD_PROFILES.knowledge;
    return WORKLOAD_PROFILES[categoryFor(pkgId)] || WORKLOAD_PROFILES.manufacturing;
  }

  function millionLabel(tokens) {
    return `${(tokens / 1e6).toFixed(1)}M`;
  }

  function estimateUsage(pkgId) {
    const profile = workloadProfileFor(pkgId);
    const a = USAGE_ASSUMPTIONS;
    const days = a.workdaysPerMonth * a.overheadFactor;
    const monthlyInput = (profile.docs * a.docInputTokens + profile.chats * a.chatInputTokens) * days;
    const monthlyOutput = (profile.docs * a.docOutputTokens + profile.chats * a.chatOutputTokens) * days;
    const monthlyTokens = monthlyInput + monthlyOutput;
    const costCny = (monthlyInput / 1e6) * a.blendedInputCnyPerM + (monthlyOutput / 1e6) * a.blendedOutputCnyPerM;
    const costUsd = costCny / a.usdToCny;
    return {
      docsPerDay: profile.docs,
      chatsPerDay: profile.chats,
      tokensPerMonth: Math.round(monthlyTokens),
      tokensLabel: millionLabel(monthlyTokens),
      inputTokensLabel: millionLabel(monthlyInput),
      outputTokensLabel: millionLabel(monthlyOutput),
      costUsd: Math.round(costUsd * 10) / 10,
      costUsdLabel: `$${costUsd.toFixed(1)}`,
      costCny: Math.round(costCny * 10) / 10,
      costCnyLabel: `¥${costCny.toFixed(1)}`
    };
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
      approved: raw.compliance_status ? raw.compliance_status === 'approved' : true,
      estimate: estimateUsage(pkgId)
    };
  }

  const CERTIFICATIONS = {
    'xc-smart-accountant': [
      {
        name: 'AI Junior Accountant Certification',
        nameZh: 'AI初级会计认证',
        exam: '2026 Junior Accounting Professional Qualification Exam (both subjects)',
        results: [
          { subject: 'Junior Accounting Practice', score: '32 / 35', scaled: '91.4' },
          { subject: 'Economic Law Basics', score: '33 / 38', scaled: '86.8' }
        ],
        passLine: '60',
        passScope: 'both subjects',
        summary: 'Independent answers to both real exam papers; both subjects scored above the 60-point pass reference line. The raw answer sheet is available for verification.'
      },
      {
        name: 'AI Intermediate Accountant Certification',
        nameZh: 'AI中级会计认证',
        exam: '2026 Intermediate Accounting Professional Qualification Exam (three subjects)',
        results: [
          { subject: 'Intermediate Accounting Practice', score: '46.5 / 69.5', scaled: '66.9' },
          { subject: 'Financial Management', score: '75 / 85', scaled: '88.2' },
          { subject: 'Economic Law', score: '67 / 99', scaled: '67.7' }
        ],
        passLine: '60',
        passScope: 'all three subjects',
        summary: 'Independent answers to all three real exam papers with the built-in accounting knowledge base; all three subjects scored above the 60-point pass reference line. The raw answer sheet is available for verification.'
      }
    ]
  };

  window.XCAGICatalog = {
    EN_SUMMARIES,
    CATEGORY_LABELS,
    CATEGORY_ORDER,
    LICENSE_LABELS,
    CERTIFICATIONS,
    USAGE_NOTE,
    englishTitle,
    categoryFor,
    industryFor,
    hashString,
    avatarFor,
    estimateUsage,
    normalizeItem
  };
})();
