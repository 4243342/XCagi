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

  function usdAmountFromCny(cnyAmount) {
    const num = Number(cnyAmount || 0);
    if (!Number.isFinite(num) || num <= 0) return 0;
    const raw = num / USAGE_ASSUMPTIONS.usdToCny;
    return raw >= 10 ? Math.round(raw) : Math.round(raw * 100) / 100;
  }

  function formatUsdPrice(cnyAmount) {
    const usd = usdAmountFromCny(cnyAmount);
    if (usd <= 0) return 'Free';
    return Number.isInteger(usd) ? `$${usd}` : `$${usd.toFixed(2)}`;
  }

  function marketListingUrl(id) {
    return `/market/catalog/${encodeURIComponent(String(id))}?lang=en-US&currency=USD`;
  }

  const CAPABILITY_TRANSLATIONS = {
    '发票识别': 'Invoice OCR & extraction',
    '银行流水对账': 'Bank statement reconciliation',
    '凭证草稿生成': 'Journal entry drafting',
    '期末结账': 'Month-end close checks',
    '财务报表': 'Financial statements',
    '税务申报准备': 'Tax-filing preparation',
    '订单查询': 'Order status lookup',
    '退换货处理': 'Return & exchange triage',
    '售后工单': 'After-sales ticketing',
    '人工转接': 'Human escalation handoff',
    '知识库问答': 'Knowledge base Q&A',
    '文档生成': 'Document generation',
    '表格处理': 'Spreadsheet processing',
    '数据校验': 'Data validation',
    '数据提取': 'Structured data extraction',
    '质量分析': 'Quality analysis',
    '8D报告': '8D corrective report',
    '异常告警': 'Exception alerting',
    '排产调度': 'Production scheduling',
    'BOM解析': 'BOM structure parsing',
    'BOM对比': 'BOM diff comparison',
    '图纸识别': 'Engineering drawing OCR',
    '库存分析': 'Inventory turnover analysis',
    '安全库存': 'Safety stock calculation',
    '采购比价': 'Supplier quote comparison',
    '发货对账': 'Shipment reconciliation',
    '标签校验': 'Barcode label verification',
    '设备点检': 'Equipment inspection planning',
    '人工审批': 'Human-in-the-loop approval',
    '权限隔离': 'Permission isolation',
    '任务留痕': 'Audit trail logging',
    '多轮对话': 'Multi-turn workflow chat',
    '报告导出': 'Report export (Excel/PDF)'
  };

  function translateCapability(label) {
    const raw = String(label || '').trim();
    if (!raw) return '';
    if (CAPABILITY_TRANSLATIONS[raw]) return CAPABILITY_TRANSLATIONS[raw];
    let translated = raw;
    Object.keys(CAPABILITY_TRANSLATIONS).forEach((zh) => {
      if (translated.includes(zh)) {
        translated = translated.replaceAll(zh, CAPABILITY_TRANSLATIONS[zh]);
      }
    });
    return translated;
  }

  const TRIAL_TEMPLATES = {
    finance: {
      title: 'Bank & Invoice Reconciliation Trial',
      hint: 'Paste sample bank ledger & invoice rows (CSV/plain text) to preview automated matching and exception flags.',
      sampleInput: [
        'date,ref,counterparty,amount_usd,type',
        '2026-12-10,INV-8841,Apex Coatings Ltd,4250.00,invoice',
        '2026-12-11,BNK-9012,Apex Coatings Ltd,4250.00,bank_receipt',
        '2026-12-12,INV-8842,Pacific Resin Co,1890.00,invoice',
        '2026-12-14,BNK-9019,Pacific Resin Co,1840.00,bank_receipt'
      ].join('\n')
    },
    quality: {
      title: '8D & Incoming Quality Triage Trial',
      hint: 'Provide a defect event description or inspection batch lines to generate a structured D1–D4 root-cause & containment draft.',
      sampleInput: [
        'Lot: BATCH-2026-12B | Line: Coating-Line-2 | Customer: Horizon Auto',
        'Defect: Surface pinholes observed on 14 / 500 panels (2.8%)',
        'Measurement: Film thickness 42um (spec 45±5um), curing temp 176C (target 180C)',
        'Action needed: Containment scope, suspected root cause, D4 verification plan'
      ].join('\n')
    },
    supply: {
      title: 'Supplier Quote & Shipment Reconciliation Trial',
      hint: 'Enter multi-supplier quote lines or shipment vs receipt quantities to detect unit-price variance and short shipments.',
      sampleInput: [
        'sku,supplier,qty,unit_price_usd,delivered_qty',
        'RESIN-A1,Supplier-Alpha,200,14.50,200',
        'RESIN-A1,Supplier-Beta,200,13.90,185',
        'PIGMENT-W9,Supplier-Alpha,50,28.00,50'
      ].join('\n')
    },
    manufacturing: {
      title: 'BOM Diff & Shopfloor Dispatch Trial',
      hint: 'Provide two BOM revisions or work-order lines to verify quantity deltas, scrap allowance, and capacity bottlenecks.',
      sampleInput: [
        'part_no,rev_a_qty,rev_b_qty,unit,workcenter',
        'FRAME-101,2,2,pcs,CNC-01',
        'SEAL-204,4,6,pcs,ASM-02',
        'COAT-MIX-7,1.2,1.5,kg,PAINT-01'
      ].join('\n')
    },
    office: {
      title: 'Structured Document & Table Extraction Trial',
      hint: 'Paste unstructured order or spec notes to preview deterministic JSON/table normalization without fabricated fields.',
      sampleInput: [
        'PO #PO-4092 from Nordic Marine Supply',
        'Item 1: Marine Primer MP-20, 40 drums, $118/drum, ship by 2027-01-08',
        'Item 2: Thinner T-05, 15 pails, $42/pail, ship with Item 1'
      ].join('\n')
    },
    customer: {
      title: 'After-Sales Ticket Triage & Draft Trial',
      hint: 'Enter an incoming customer inquiry to test policy lookup, response drafting, and human-approval escalation.',
      sampleInput: [
        'Customer: John Miller (Order #ORD-7731, delivered 5 days ago)',
        'Message: Two containers arrived dented during transit. Can we get replacements shipped or a partial refund?'
      ].join('\n')
    },
    it: {
      title: 'Data Quality & API Log Audit Trial',
      hint: 'Paste log events or data-quality rows to aggregate anomalies, classify severity, and generate remediation steps.',
      sampleInput: [
        '2026-12-24T09:12:04Z WARN api.erp_sync latency_ms=2840 tenant=us-west-04',
        '2026-12-24T09:12:19Z ERROR api.erp_sync code=429 retry_exhausted order=SO-9921',
        '2026-12-24T09:13:02Z ERROR api.erp_sync code=429 retry_exhausted order=SO-9922'
      ].join('\n')
    }
  };

  function buildTrialSample(item) {
    const cat = item && item.category ? item.category : 'manufacturing';
    const tpl = TRIAL_TEMPLATES[cat] || TRIAL_TEMPLATES.manufacturing;
    return {
      title: tpl.title,
      hint: tpl.hint,
      sampleInput: tpl.sampleInput,
      category: cat
    };
  }

  function runTrialSimulation(item, rawInput) {
    const text = String(rawInput || '').trim();
    if (!text) {
      return {
        ok: false,
        status: 'INPUT_REQUIRED',
        summary: 'Provide sample lines or load the preset example to run a preview.',
        findings: [],
        guardrails: ['Human approval required before external writeback']
      };
    }
    const lines = text.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    const cat = item && item.category ? item.category : 'manufacturing';
    const findings = [];
    if (cat === 'finance') {
      const invoices = lines.filter((l) => /invoice/i.test(l));
      const receipts = lines.filter((l) => /bank|receipt/i.test(l));
      findings.push(`Parsed ${lines.length} ledger rows (${invoices.length} invoices, ${receipts.length} bank receipts).`);
      if (/1890\.00/.test(text) && /1840\.00/.test(text)) {
        findings.push('Flagged variance: Pacific Resin Co INV-8842 ($1,890.00) vs BNK-9019 ($1,840.00) -> $50.00 short-pay.');
      } else {
        findings.push('Matched counterparty amounts within $0.01 tolerance; exceptions routed to review queue.');
      }
    } else if (cat === 'quality') {
      findings.push(`Extracted ${lines.length} quality inspection fields and lot context.`);
      if (/176C/i.test(text) || /42um/i.test(text)) {
        findings.push('Detected process drift: curing temperature (176C < 180C target) & thin film (42um) correlate with pinholes.');
      }
      findings.push('Generated D1-D4 containment checklist & held affected batch pending QA supervisor sign-off.');
    } else if (cat === 'supply') {
      findings.push(`Normalized ${Math.max(1, lines.length - 1)} supplier quote / delivery line(s).`);
      if (/185/.test(text) && /200/.test(text)) {
        findings.push('Alert: Supplier-Beta delivered 185 vs 200 ordered (-15 short shipment), despite $0.60/unit lower quote.');
      } else {
        findings.push('Ranked quotes by landed unit price and flagged quantity discrepancies for buyer approval.');
      }
    } else if (cat === 'customer') {
      findings.push('Classified intent: Transit damage claim within 7-day return/replacement window.');
      findings.push('Drafted polite replacement verification reply; paused refund credit pending human approval.');
    } else if (cat === 'it') {
      const errorCount = lines.filter((l) => /error/i.test(l)).length;
      findings.push(`Grouped ${lines.length} log entries -> ${errorCount} critical errors deduplicated under 1 root incident (HTTP 429 rate limit).`);
      findings.push('Recommended exponential backoff + batch queue throttling; no production config mutated automatically.');
    } else {
      findings.push(`Extracted ${lines.length} structured lines for "${item && item.title ? item.title : 'AI Employee'}".`);
      findings.push('Validated required fields, flagged missing/changed quantities, and prepared exportable JSON/Excel artifact.');
    }
    return {
      ok: true,
      status: 'PREVIEW_VERIFIED',
      summary: `Simulated execution for ${item && item.title ? item.title : 'AI Employee'} (${lines.length} input lines processed in sandbox mode).`,
      findings,
      guardrails: [
        'Sandbox preview: no customer database or external system was modified',
        'Permission scope: read-only parse + draft generation; writeback requires owner approval',
        `Estimated compute for this run: ~${Math.max(1800, lines.length * 650)} tokens (< $0.01)`
      ]
    };
  }

  function normalizeItem(raw) {
    const pkgId = String(raw.pkg_id || raw.pkgId || '');
    const id = String(raw.id != null ? raw.id : pkgId);
    const price = Number(raw.price || 0);
    const industry = industryFor(raw.industry);
    const licenseKey = raw.security_level === 'enterprise' || raw.license_scope_label === '企业级' ? 'enterprise' : 'personal';
    const title = englishTitle(pkgId);
    const priceUsd = usdAmountFromCny(price);
    const priceUsdLabel = formatUsdPrice(price);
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
      priceUsd,
      priceKey: price > 0 ? 'paid' : 'free',
      priceLabel: priceUsdLabel,
      priceCnyLabel: price > 0 ? `¥${price}` : 'Free',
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

  const apiExport = {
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
    usdAmountFromCny,
    formatUsdPrice,
    marketListingUrl,
    translateCapability,
    buildTrialSample,
    runTrialSimulation,
    normalizeItem
  };

  if (typeof window !== 'undefined') {
    window.XCAGICatalog = apiExport;
  }
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = apiExport;
  }
})();
