/* XCAGI international AI employee resume — generated from live catalog listing */
(function () {
  'use strict';

  const core = window.XCAGICatalog;
  const SUPPORT_EMAIL = 'support@xiu-ci.com';
  const params = new URLSearchParams(window.location.search);
  const listingId = (params.get('id') || '').trim();
  const root = document.getElementById('resumeRoot');
  const marketLink = document.getElementById('marketLink');

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function listingUrl(id) {
    return typeof core.marketListingUrl === 'function'
      ? core.marketListingUrl(id)
      : `/market/catalog/${encodeURIComponent(id)}?lang=en-US&currency=USD`;
  }

  function pilotMailto(item) {
    const subject = `AI employee pilot: ${item.title}`;
    const body = `Hi XCAGI team,\n\nI'd like to discuss a pilot for ${item.title} (listing #${item.id}, ${item.pkgId}).\n\nCompany:\nWorkflow I want to automate:\nTools involved:\nTimeline:\n`;
    return `mailto:${SUPPORT_EMAIL}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  }

  function formatDate(value) {
    if (!value) return '';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '';
    return date.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
  }

  function showToast(message) {
    const node = document.getElementById('resumeToast');
    if (!node) return;
    node.textContent = message;
    node.hidden = false;
    window.clearTimeout(showToast.timer);
    requestAnimationFrame(() => node.classList.add('is-open'));
    showToast.timer = window.setTimeout(() => {
      node.classList.remove('is-open');
      window.setTimeout(() => { node.hidden = true; }, 180);
    }, 1800);
  }

  function errorTemplate(message) {
    return `
      <section class="resume-state">
        <h1>Resume could not be loaded</h1>
        <p>${esc(message)}</p>
        <a class="resume-tool-btn resume-tool-btn--primary" href="en.html#employees">Back to AI employee marketplace</a>
      </section>`;
  }

  function sectionIcon(name) {
    const attrs = 'width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';
    if (name === 'profile') return `<svg ${attrs}><circle cx="12" cy="8" r="3.2"/><path d="M5 20c.7-3.3 3.5-5 7-5s6.3 1.7 7 5"/></svg>`;
    if (name === 'skills') return `<svg ${attrs}><rect x="3.5" y="6.5" width="17" height="12" rx="2"/><path d="M8 6.5V5a1.5 1.5 0 011.5-1.5h5A1.5 1.5 0 0116 5v1.5"/><path d="M3.5 11.5h17"/></svg>`;
    if (name === 'record') return `<svg ${attrs}><path d="M5 20V10"/><path d="M10 20V4"/><path d="M15 20v-7"/><path d="M20 20V7"/></svg>`;
    if (name === 'verify') return `<svg ${attrs}><circle cx="12" cy="9" r="5"/><path d="M9 13.5L8 21l4-2 4 2-1-7.5"/><path d="M10.2 9l1.2 1.2 2.4-2.4"/></svg>`;
    return '';
  }

  function resumeTemplate(item, detail) {
    const certEntry = core.CERTIFICATIONS && core.CERTIFICATIONS[item.pkgId];
    const certs = Array.isArray(certEntry) ? certEntry : (certEntry ? [certEntry] : []);
    const capabilities = Array.isArray(detail.capabilities)
      ? detail.capabilities
          .map((entry) => entry && entry.label)
          .filter((label, index, arr) => label && arr.indexOf(label) === index)
          .map((label) => (typeof core.translateCapability === 'function' ? core.translateCapability(label) : label))
      : [];
    const author = detail.author && typeof detail.author === 'object' ? detail.author : {};
    const publisher = author.username || 'XCAGI marketplace publisher';
    const created = formatDate(detail.created_at || detail.published_at || detail.updated_at);
    const installs = Number(detail.install_count || 0);
    const saves = Number(detail.favorite_count || 0);
    const reviewCount = Number(detail.creator_stats && detail.creator_stats.review_count || 0);
    const rating = detail.creator_stats ? Number(detail.creator_stats.average_rating || 0) : 0;
    const compliance = detail.compliance_status === 'approved' || !detail.compliance_status ? 'Approved' : String(detail.compliance_status);
    const security = String(detail.security_level || 'standard');
    const capabilityHtml = capabilities.length
      ? `<ol class="resume-skill-list">${capabilities.map((label) => `<li>${esc(label)}</li>`).join('')}</ol>`
      : `<p>The publisher did not provide structured capability labels for this listing. Open the live listing in XCAGI Market for the full scope.</p>`;
    const trial = typeof core.buildTrialSample === 'function' ? core.buildTrialSample(item) : null;
    const initialRun = trial && typeof core.runTrialSimulation === 'function' ? core.runTrialSimulation(item, trial.sampleInput) : null;

    return `
      <article class="resume-paper">
        <aside class="resume-side">
          <div class="resume-photo">
            <img src="${item.avatar}" alt="${esc(item.title)} avatar" />
          </div>

          <section class="side-section">
            <h2>${sectionIcon('profile')}Basic info</h2>
            <dl class="side-info">
              <div><dt>Listing ID</dt><dd>#${esc(item.id)}</dd></div>
              <div><dt>Package</dt><dd>${esc(item.pkgId)}</dd></div>
              <div><dt>Publisher</dt><dd>${esc(publisher)}</dd></div>
              <div><dt>Version</dt><dd>v${esc(item.version || '—')}</dd></div>
              <div><dt>License</dt><dd>${esc(item.licenseLabel)} use</dd></div>
              <div><dt>Price</dt><dd>${esc(item.priceLabel)}${item.price > 0 ? ` (${esc(item.priceCnyLabel)})` : ''}</dd></div>
              <div><dt>Purchase</dt><dd>Buyout license (Card / Alipay)</dd></div>
              ${certs.length ? `<div><dt>Certification</dt><dd>${certs.map((cert) => esc(cert.name)).join('<br>')}</dd></div>` : ''}
              <div><dt>Est. usage</dt><dd>≈ ${esc(item.estimate.tokensLabel)} tokens / month</dd></div>
              <div><dt>Ref. cost</dt><dd>≈ ${esc(item.estimate.costUsdLabel)}/mo (${esc(item.estimate.costCnyLabel)}/mo)</dd></div>
              <div><dt>Industry</dt><dd>${esc(item.industryLabel)}</dd></div>
              ${created ? `<div><dt>Published</dt><dd>${esc(created)}</dd></div>` : ''}
            </dl>
          </section>

          <section class="side-section">
            <h2>Profile</h2>
            <p class="side-profile-text">${esc(item.summary)}</p>
            <p class="side-profile-text side-profile-text--soft">Published as a live AI employee listing in the XCAGI marketplace. Scope, capabilities and permissions are defined before deployment; installing it still requires your authorization.</p>
          </section>

          <section class="side-section side-contact">
            <h2>Hiring</h2>
            <p>Ref. ≈ ${esc(item.estimate.tokensLabel)} tokens/mo · ≈ ${esc(item.estimate.costUsdLabel)}/mo compute. Buyout license (${esc(item.priceLabel)}) — Stripe &amp; Alipay checkout.</p>
            <a href="${pilotMailto(item)}">${SUPPORT_EMAIL}</a>
            <a href="${listingUrl(item.id)}" target="_blank" rel="noopener">Hire in XCAGI Market →</a>
          </section>
        </aside>

        <section class="resume-main">
          <header class="resume-head">
            <div class="resume-name-row">
              <h1>${esc(item.title)}</h1>
              <span class="resume-tag">AI employee resume</span>
            </div>
            <div class="resume-head-rule"></div>
            <p class="resume-objective"><strong>Objective:</strong> ${esc(item.categoryLabel)} · Listing code: ${esc(item.pkgId)}</p>
          </header>

          <section class="resume-section">
            <div class="resume-section-title">${sectionIcon('profile')}<h2>Role summary</h2></div>
            <p>${esc(item.summary)}</p>
          </section>

          <section class="resume-section">
            <div class="resume-section-title">${sectionIcon('skills')}<h2>Core capabilities</h2></div>
            ${capabilityHtml}
          </section>

          ${certs.map((cert) => `<section class="resume-section">
            <div class="resume-section-title">${sectionIcon('verify')}<h2>Certification &amp; exam result</h2></div>
            <div class="resume-meta-row">
              <strong>${esc(cert.name)}</strong>
              <span>${esc(cert.exam)}</span>
            </div>
            <dl class="resume-certs">
              ${cert.results.map((result) => `<div><dt>${esc(result.subject)}:</dt><dd>${esc(result.score)} raw score · ${esc(result.scaled)} / 100 scaled</dd></div>`).join('')}
              <div><dt>Pass reference:</dt><dd>${esc(cert.passLine)} / 100 in ${esc(cert.passScope || 'all subjects')}</dd></div>
            </dl>
            <p class="resume-note">${esc(cert.summary)}</p>
          </section>`).join('')}

          ${trial ? `
          <section class="resume-section resume-trial" id="resumeTrialSection">
            <div class="resume-section-title">${sectionIcon('skills')}<h2>Interactive trial sandbox · ${esc(trial.title)}</h2></div>
            <p class="resume-note">${esc(trial.hint)}</p>
            <textarea class="resume-trial-input" id="resumeTrialInput" rows="4" aria-label="Sample input for AI employee trial">${esc(trial.sampleInput)}</textarea>
            <div class="resume-trial-actions">
              <button type="button" class="resume-tool-btn resume-tool-btn--primary" id="resumeRunTrial">Run sandbox trial</button>
              <button type="button" class="resume-tool-btn" id="resumeResetTrial">Load preset sample</button>
            </div>
            <div class="resume-trial-output" id="resumeTrialOutput" aria-live="polite">
              ${initialRun ? `
                <strong>${esc(initialRun.summary)}</strong>
                <ul class="resume-bullets">${initialRun.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul>
                <p class="resume-note">${esc(initialRun.guardrails.join(' · '))}</p>
              ` : ''}
            </div>
          </section>` : ''}

          <section class="resume-section">
            <div class="resume-section-title">${sectionIcon('record')}<h2>Marketplace record</h2></div>
            <div class="resume-meta-row">
              <strong>${esc(publisher)}</strong>
              <span>Publisher</span>
              <span>${esc(created || 'Live catalog')}</span>
            </div>
            <ul class="resume-bullets">
              <li>Approved and publicly listed on the XCAGI marketplace as listing #${esc(item.id)}.</li>
              <li>Current version ${esc(item.version || '—')}; ${esc(item.licenseLabel)} license; listed at ${esc(item.priceLabel)}.</li>
              <li>Estimated usage: ≈ ${esc(item.estimate.tokensLabel)} tokens/month (~${esc(item.estimate.docsPerDay)} documents + ${esc(item.estimate.chatsPerDay)} chat turns/day); reference compute ≈ ${esc(item.estimate.costUsdLabel)}/mo. Buyout license; the reference cost is not charged monthly.</li>
              <li>Installs: ${installs}; saves: ${saves}; reviews: ${reviewCount}${rating ? ` · rating ${rating.toFixed(1)} / 5` : ''}.</li>
              <li>Security tier: ${esc(security)}; compliance status: ${esc(compliance)}.</li>
            </ul>
          </section>

          <section class="resume-section">
            <div class="resume-section-title">${sectionIcon('verify')}<h2>Skills &amp; verification</h2></div>
            <dl class="resume-certs">
              <div><dt>Job family:</dt><dd>${esc(item.categoryLabel)}</dd></div>
              <div><dt>Industry:</dt><dd>${esc(item.industryLabel)}</dd></div>
              <div><dt>Package ID:</dt><dd>${esc(item.pkgId)}</dd></div>
              <div><dt>Listing status:</dt><dd>Approved listing</dd></div>
              <div><dt>Data source:</dt><dd>Live XCAGI public catalog API</dd></div>
            </dl>
            <p class="resume-note">This resume is generated from the live public marketplace listing. No invented education, employment history or performance claims are added. Monthly token usage and reference compute cost are planning estimates, not the purchase price; listings are buyout licenses.</p>
          </section>

          <footer class="resume-footnote">
            XCAGI AI employee marketplace · Live listing #${esc(item.id)} · Resume generated from the public catalog API. Reference compute ≈ ${esc(item.estimate.costUsdLabel)}/mo (${esc(item.estimate.tokensLabel)} tokens/mo estimate); buyout license (${esc(item.priceLabel)}).
          </footer>
        </section>
      </article>`;
  }

  function renderResume(detail) {
    const item = core.normalizeItem(detail);
    const title = `${item.title} — AI Employee Resume | XCAGI`;
    document.title = title;
    const ogTitle = document.querySelector('meta[property="og:title"]');
    if (ogTitle) ogTitle.setAttribute('content', title);
    const canonical = document.getElementById('canonicalLink');
    if (canonical) canonical.setAttribute('href', `https://xiu-ci.com/en-resume.html?id=${encodeURIComponent(item.id)}`);
    if (marketLink) marketLink.href = listingUrl(item.id);
    root.innerHTML = resumeTemplate(item, detail);
    const runBtn = document.getElementById('resumeRunTrial');
    const resetBtn = document.getElementById('resumeResetTrial');
    const inputEl = document.getElementById('resumeTrialInput');
    const outputEl = document.getElementById('resumeTrialOutput');
    if (runBtn && inputEl && outputEl && typeof core.runTrialSimulation === 'function') {
      runBtn.addEventListener('click', () => {
        const result = core.runTrialSimulation(item, inputEl.value);
        outputEl.innerHTML = `<strong>${esc(result.summary)}</strong><ul class="resume-bullets">${result.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul><p class="resume-note">${esc(result.guardrails.join(' · '))}</p>`;
      });
    }
    if (resetBtn && inputEl && outputEl && typeof core.buildTrialSample === 'function' && typeof core.runTrialSimulation === 'function') {
      resetBtn.addEventListener('click', () => {
        const sample = core.buildTrialSample(item);
        inputEl.value = sample.sampleInput;
        const result = core.runTrialSimulation(item, sample.sampleInput);
        outputEl.innerHTML = `<strong>${esc(result.summary)}</strong><ul class="resume-bullets">${result.findings.map((f) => `<li>${esc(f)}</li>`).join('')}</ul><p class="resume-note">${esc(result.guardrails.join(' · '))}</p>`;
      });
    }
  }

  function bindActions() {
    const printBtn = document.getElementById('printResume');
    if (printBtn) printBtn.addEventListener('click', () => window.print());

    const copyBtn = document.getElementById('copyResumeLink');
    if (copyBtn) {
      copyBtn.addEventListener('click', () => {
        const url = window.location.href;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(url).then(() => showToast('Resume link copied')).catch(() => fallbackCopy(url));
        } else {
          fallbackCopy(url);
        }
      });
    }
  }

  function fallbackCopy(text) {
    try {
      const input = document.createElement('textarea');
      input.value = text;
      input.style.position = 'fixed';
      input.style.opacity = '0';
      document.body.appendChild(input);
      input.select();
      document.execCommand('copy');
      input.remove();
      showToast('Resume link copied');
    } catch (error) {
      showToast('Copy the address from your browser bar');
    }
  }

  function init() {
    bindActions();
    if (!core) {
      root.innerHTML = errorTemplate('The resume module could not be loaded. Please reload the page.');
      return;
    }
    if (!listingId) {
      root.innerHTML = errorTemplate('No listing ID was provided. Choose an AI employee from the marketplace to open its resume.');
      return;
    }
    if (marketLink) marketLink.href = listingUrl(listingId);
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = controller ? window.setTimeout(() => controller.abort(), 15000) : null;
    const options = { headers: { Accept: 'application/json' }, cache: 'no-store' };
    if (controller) options.signal = controller.signal;
    fetch(`/api/market/catalog/${encodeURIComponent(listingId)}`, options)
      .then((response) => {
        if (timer) window.clearTimeout(timer);
        if (!response.ok) throw new Error(`Listing request failed (${response.status})`);
        return response.json();
      })
      .then((detail) => {
        if (!detail || (!detail.id && !detail.pkg_id)) throw new Error('Listing data was incomplete.');
        renderResume(detail);
      })
      .catch((error) => {
        if (timer) window.clearTimeout(timer);
        const message = error && error.name === 'AbortError'
          ? 'The listing request timed out. Please check your connection and try again.'
          : 'We could not load this live listing right now. It may be unavailable, or the marketplace catalog could not be reached.';
        root.innerHTML = errorTemplate(message);
      });
  }

  init();
})();
