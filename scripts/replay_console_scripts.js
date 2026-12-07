#!/usr/bin/env node
// Replay every inline <script> block of the console templates SEQUENTIALLY
// in a shared vm context — the cross-block TDZ gate from
// ~/sysinfo/visual-interaction-handbook/verification-checklist.md §1.
//
// Per-block `node --check` is NOT enough: a page's second script block
// consumes globals its first block defines (initialTab → setTab →
// loadProvenance), and a top-level call landing before a later block's
// declarations froze the console on deep-link refresh. This replays each
// PAGE (console_base.html + that page's template) in document order
// against stubbed DOM/browser globals, so top-level execution-order
// violations surface before a deploy does.
//
// Scope/limits:
// - One fresh context per page — pages each define their own globals and
//   must not share a realm (console_scopes' `OV` vs triage's `dismissed`).
// - Blocks containing Jinja (`{%`/`{{`) are SKIPPED with a note — their
//   JS is only valid post-render; replay the rendered page for those.
//
// Usage: node scripts/replay_console_scripts.js   (from the repo root)
// Exit 0 = no real failures (Jinja skips don't fail); 1 = any failure.
//
// History: 2026-12-07 — written after a template edit split a ternary and
// the per-block check passed while the page was dead (fa28213→d7936b8).

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const templatesDir = path.join(__dirname, '..', 'api', 'templates');
const BASE = 'console_base.html';

function extract(src) {
  const found = src.match(/<script(?![^>]*src=)[^>]*>([\s\S]*?)<\/script>/g) || [];
  return found
    .map(b => b.replace(/^<script[^>]*>/, '').replace(/<\/script>$/, ''))
    .map(code => ({ code, jinja: /\{%|\{\{/.test(code) }));
}

function makeContext() {
  const mkEl = () => ({
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {},
    querySelectorAll() { return []; }, querySelector() { return null; },
    appendChild() {}, removeChild() {}, focus() {}, blur() {}, click() {},
    style: {}, dataset: {}, value: '', textContent: '', innerHTML: '',
    checked: false, disabled: false, hidden: false,
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
  });
  const ctx = {
    document: {
      getElementById(id) {
        return ctx.document._els[id] || (ctx.document._els[id] = mkEl());
      },
      _els: {},
      querySelector() { return null; }, querySelectorAll() { return []; },
      addEventListener() {}, createElement() { return mkEl(); },
      body: mkEl(), documentElement: mkEl(), hidden: false,
    },
    // URLSearchParams carries a deep link so page-restore paths run.
    location: { search: '?tab=provenance', pathname: '/console/triage',
                href: '', protocol: 'http:', host: 'x', origin: 'http://x' },
    history: { replaceState() {}, pushState() {} },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    fetch() { return Promise.resolve({ ok: true, json() { return Promise.resolve({}); } }); },
    matchMedia() { return { matches: false, media: '', addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }; },
    ResizeObserver: class { observe() {} disconnect() {} unobserve() {} },
    IntersectionObserver: class { observe() {} disconnect() {} unobserve() {} },
    URLSearchParams, CustomEvent: class { constructor() {} }, Event: class { constructor() {} },
    console, setTimeout, clearTimeout, setInterval, clearInterval,
    navigator: { userAgent: 'replay-harness', clipboard: {} },
    alert() {}, confirm() { return true; },
  };
  ctx.window = ctx; ctx.globalThis = ctx; ctx.self = ctx;
  vm.createContext(ctx);
  return ctx;
}

const pages = fs.readdirSync(templatesDir)
  .filter(f => f.endsWith('.html') && f !== BASE)
  .sort();
const baseBlocks = extract(fs.readFileSync(path.join(templatesDir, BASE), 'utf8'));

let failed = 0, skipped = 0, replayed = 0;
for (const page of pages) {
  const pageBlocks = extract(fs.readFileSync(path.join(templatesDir, page), 'utf8'));
  if (!baseBlocks.length && !pageBlocks.length) continue;
  const ctx = makeContext();
  const run = (label, block) => {
    if (block.jinja) {
      skipped++;
      console.log(`${label}: SKIPPED (Jinja in script — replay the rendered page)`);
      return;
    }
    try {
      vm.runInContext(block.code, ctx, { filename: label });
      replayed++;
      console.log(`${label}: OK`);
    } catch (e) {
      failed++;
      console.log(`${label}: FAILED — ${e.constructor.name}: ${e.message}`);
    }
  };
  baseBlocks.forEach((b, i) => run(`${BASE}#${i}`, b));
  pageBlocks.forEach((b, i) => run(`${page}#${i}`, b));
}

console.log(`${replayed} replayed, ${skipped} jinja-skipped, ${failed} failed ` +
    `(${pages.length} pages + base)`);
process.exitCode = failed ? 1 : 0;
