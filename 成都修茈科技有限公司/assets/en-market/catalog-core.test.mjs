import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SITE_DIR = path.resolve(__dirname, '../..');
const catalogCore = require('./catalog-core.js');

test('USD pricing conversion formats paid and free listings without ¥', () => {
  assert.equal(catalogCore.formatUsdPrice(0), 'Free');
  assert.equal(catalogCore.formatUsdPrice(99), '$14');
  assert.equal(catalogCore.formatUsdPrice(3000), '$417');
  assert.equal(catalogCore.usdAmountFromCny(36), 5);

  const item = catalogCore.normalizeItem({
    id: 42,
    pkg_id: '8d-report-writer',
    name: '8D报告生成员工',
    price: 299,
    industry: '制造业',
    security_level: 'enterprise',
  });
  assert.equal(item.title, '8D Report Writer');
  assert.equal(item.priceLabel, '$42');
  assert.equal(item.priceUsd, 42);
  assert.equal(item.priceCnyLabel, '¥299');
  assert.equal(item.licenseLabel, 'Enterprise');
});

test('marketListingUrl appends English locale and USD currency params', () => {
  assert.equal(
    catalogCore.marketListingUrl(42),
    '/market/catalog/42?lang=en-US&currency=USD'
  );
});

test('translateCapability translates Chinese capability labels into English', () => {
  assert.equal(catalogCore.translateCapability('发票识别'), 'Invoice OCR & extraction');
  assert.equal(catalogCore.translateCapability('8D报告'), '8D corrective report');
  assert.equal(catalogCore.translateCapability('人工审批'), 'Human-in-the-loop approval');
  assert.equal(catalogCore.translateCapability('Custom API'), 'Custom API');
});

test('interactive trial sandbox generates presets and runs verification across categories', () => {
  const categories = ['finance', 'quality', 'supply', 'manufacturing', 'office', 'customer', 'it'];
  for (const cat of categories) {
    const item = { id: '1', title: `Test ${cat}`, category: cat };
    const sample = catalogCore.buildTrialSample(item);
    assert.ok(sample.sampleInput.length > 10, `expected sample input for ${cat}`);
    const result = catalogCore.runTrialSimulation(item, sample.sampleInput);
    assert.equal(result.ok, true);
    assert.equal(result.status, 'PREVIEW_VERIFIED');
    assert.ok(result.findings.length >= 1);
    assert.ok(result.guardrails.length >= 2);
  }

  const emptyResult = catalogCore.runTrialSimulation({ title: 'Empty' }, '   ');
  assert.equal(emptyResult.ok, false);
  assert.equal(emptyResult.status, 'INPUT_REQUIRED');
});

test('overseas pages link to English download, English privacy, and ?lang=en-US market', () => {
  const enHtml = fs.readFileSync(path.join(SITE_DIR, 'en.html'), 'utf8');
  const enResumeHtml = fs.readFileSync(path.join(SITE_DIR, 'en-resume.html'), 'utf8');
  const enDownloadHtml = fs.readFileSync(path.join(SITE_DIR, 'en-download.html'), 'utf8');
  const enPrivacyHtml = fs.readFileSync(path.join(SITE_DIR, 'en-privacy.html'), 'utf8');

  assert.match(enHtml, /href="en-download\.html"/);
  assert.match(enHtml, /href="en-privacy\.html"/);
  assert.doesNotMatch(enHtml, /href="\/privacy\.html"/);
  assert.match(enResumeHtml, /lang=en-US/);
  assert.match(enDownloadHtml, /\/download-release\.json/);
  assert.match(enPrivacyHtml, /GDPR/i);
});
