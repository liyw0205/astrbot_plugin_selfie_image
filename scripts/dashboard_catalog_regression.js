#!/usr/bin/env node
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const panels = new Map();
const persisted = new Map();
let apiCalls = 0;
function element(id) {
  if (!panels.has(id)) panels.set(id, {
    html: '', htmlWrites: 0,
    get innerHTML() { return this.html; },
    set innerHTML(value) { this.html = value; this.htmlWrites++; },
    classList: {add() {}, remove() {}},
    querySelector() { return null; }, querySelectorAll() { return []; },
  });
  return panels.get(id);
}
const context = vm.createContext({
  console, setTimeout:(callback, delay) => setTimeout(callback, delay === 15000 ? 50 : delay), clearTimeout, queueMicrotask, URLSearchParams, AbortController,
  $: element, escapeHtml: String, window: {__TEST_PRESET_OPEN: true, __TEST_COS_OPEN: true},
  STUDIO: {nodePresetOpen: true, nodeCosOpen: true},
  PICKER_PAGE_SIZE: 30, PAGE_PREFETCH_AHEAD: 0,
  PICKER_CATALOG_CACHE_TTL_MS: 30000, PICKER_CATALOG_CACHE_VERSION: 0,
  PICKER_PAGE_CACHE: new Map(), PICKER_PAGE_REQUEST_GENERATIONS: new Map(),
  MANAGED_PAGE_CACHE: new Map(), MANAGED_PAGE_REQUEST_GENERATIONS: new Map(),
  PRESET_MANAGER_FILTERS: {}, PRESET_MANAGER_REVISIONS: {}, COS_POOL_REVISION: 0,
  PICKER_PANEL_STATES: new Map(), PICKER_LOADING: new Set(), PICKER_SEARCH_TIMERS: new Map(),
  ensureDashboardPersistentCachesHydrated: async () => {},
  readDashboardPersistCacheEntry: (namespace, key) => persisted.get(namespace+key),
  writeDashboardPersistCache: (namespace, key, data) => persisted.set(namespace+key, {data}),
  removeDashboardPersistCache: (namespace, key) => persisted.delete(namespace+key),
  api: async () => { apiCalls++; return {data:{items:[],total:0}}; },
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../pages/dashboard/source/prompt_catalogs.js'), 'utf8'), context);

(async () => {
  // No CREATIVE_CANVAS global: the removed workspace must never block live pickers.
  for (const [panel, kind] of [['testPresetPanel', 'image'], ['testCosPanel', 'cos'], ['studioNodePresetPanel', 'image'], ['studioNodeCosPanel', 'cos']]) {
    await assert.doesNotReject(vm.runInContext(`loadCatalogPickerPage('${panel}', '${kind}')`, context));
    assert.equal(context.PICKER_LOADING.has(panel), false, `${panel} must leave the loading state`);
    assert.equal(context.PICKER_PANEL_STATES.get(panel).loaded, true);
  }
  for (const cache of [context.MANAGED_PAGE_CACHE]) {
    const fetch = 'fetchManagedCatalogPage';
    await vm.runInContext(`Promise.all(Array.from({length:8}, () => ${fetch}('image', '', 1)))`, context);
    const entry = [...cache.values()][0];
    assert(entry.data, 'successful pages must populate the memory cache');
    assert.equal(entry.request, null, 'settled requests must leave the pending cache');
    const calls = apiCalls;
    await vm.runInContext(`${fetch}('image', '', 1)`, context);
    assert.equal(apiCalls, calls, 'reopening a page should reuse memory cache');
    cache.clear();
    await vm.runInContext(`${fetch}('image', '', 1)`, context);
    assert.equal(apiCalls, calls, 'persisted pages should be reused after reload');
  }
  context.MANAGED_PAGE_CACHE.clear();
  for (const key of persisted.keys()) if (key.startsWith('managed-pagecos:')) persisted.delete(key);
  persisted.set('managed-pagecos:::1', {data:{items:[],total:0,series_options:['Old Series']}});
  context.api = async () => {
    apiCalls++;
    return {data:{items:[{id:'cos-one',title:'COS one',prompt:'outfit',cos_type:'Series A'}],total:74,
      series_options:['Series A','Series B'],series_counts:{'Series A':37,'Series B':37}}};
  };
  const callsBeforeCos = apiCalls;
  const cosPage = await vm.runInContext("fetchManagedCatalogPage('cos', '', 1)", context);
  assert.equal(apiCalls, callsBeforeCos + 1, 'old COS cache pages must refresh to include counts');
  assert.equal(cosPage.series_counts['Series A'], 37);
  context.MANAGED_PAGE_CACHE.clear();
  const persistedCosPage = await vm.runInContext("fetchManagedCatalogPage('cos', '', 1)", context);
  assert.equal(apiCalls, callsBeforeCos + 1, 'COS counts must survive persistent cache reuse');
  assert.equal(persistedCosPage.series_counts['Series B'], 37);
  await vm.runInContext("loadCatalogPickerPage('testCosPanel', 'cos')", context);
  const cosState = context.PICKER_PANEL_STATES.get('testCosPanel');
  assert.equal(cosState.seriesCounts['Series A'], 37);
  cosState.filter = 'Series A';
  cosState.query = 'match';
  await vm.runInContext("loadCatalogPickerPage('testCosPanel', 'cos', 2)", context);
  assert.equal(cosState.filter, 'Series A', 'count labels must not change the selected series value');
  assert.match(vm.runInContext("catalogPickerFilterMarkup(catalogPickerState('testCosPanel'), 'cos')", context),
    /value="Series A" selected>Series A（37）/);
  Object.assign(context, {COS_MANAGER_SERIES_OPTIONS:cosPage.series_options,
    COS_MANAGER_SERIES_COUNTS:cosPage.series_counts});
  context.PRESET_MANAGER_FILTERS.cos = 'Series A';
  vm.runInContext('renderCosManagerSeriesFilter()', context);
  assert.equal(element('presetCosManagerSeries').value, 'Series A');
  assert.match(element('presetCosManagerSeries').innerHTML, /value="Series B">Series B（37）/);
  assert.equal(vm.runInContext("cosSeriesOptionLabel('Series A', {})", context), 'Series A',
    'missing counts must not be fabricated from one page');
  context.PRESET_MANAGER_FILTERS.cos = '';
  context.api = async () => { throw new Error('fixture catalog failure'); };
  await vm.runInContext("loadCatalogPickerPage('testPresetPanel', 'image', 1, true)", context);
  assert.match(context.PICKER_PANEL_STATES.get('testPresetPanel').error, /fixture catalog failure/);
  assert.equal(context.PICKER_LOADING.has('testPresetPanel'), false);
  context.api = () => new Promise(() => {});
  await vm.runInContext("loadCatalogPickerPage('testCosPanel', 'cos', 1, true)", context);
  assert.match(context.PICKER_PANEL_STATES.get('testCosPanel').error, /超时/);
  assert.equal(context.PICKER_LOADING.has('testCosPanel'), false);
  context.api = async () => ({data:{items:[],total:0}});
  await vm.runInContext("loadCatalogPickerPage('testCosPanel', 'cos', 1, true)", context);
  assert.equal(context.PICKER_PANEL_STATES.get('testCosPanel').error, '');
  Object.assign(context, {
    PRESET_KIND:'nai', PRESET_MANAGE_ROWS:[{name:'A',prompt:'artist:a',enabled:false},{name:'B',prompt:'artist:b',enabled:true}],
    PRESET_LOAD_SEQ:0, PRESET_MANAGER_QUERIES:{}, PRESET_MANAGER_TOTALS:{nai:2}, PRESET_MANAGER_PAGES:{nai:1}, PRESET_MANAGER_REVISIONS:{nai:7},
    showToast:() => {},
  });
  vm.runInContext('renderManagedPromptPresets()', context);
  assert.match(element('presetManagerList').innerHTML, /data-nai-artist-toggle="0"[^>]*aria-pressed="false"[^>]*>启用/);
  assert.match(element('presetManagerList').innerHTML, /data-nai-artist-toggle="1"[^>]*aria-pressed="true"[^>]*>取消启用/);
  const exported=vm.runInContext('promptPresetFilePayload()', context);
  assert.equal(exported.presets[0].enabled, false);
  assert.equal(exported.presets[1].enabled, true);
  assert(!('enabled' in vm.runInContext("promptPresetFilePayload(PRESET_MANAGE_ROWS,'image')", context).presets[0]));
  let toggleWrites=0, invalidations=0;
  context.api=async (_path,options) => {
    toggleWrites++;
    const body=JSON.parse(options.body);
    assert.deepEqual(body,{kind:'nai',name:'A',enabled:true,revision:7});
    await new Promise(resolve => setTimeout(resolve,10));
    return {data:{revision:8}};
  };
  const originalManagedLoader=context.loadManagedPromptPresets;
  context.loadManagedPromptPresets=async () => {};
  context.clearPickerCache=kind => { assert.equal(kind,'nai'); invalidations++; };
  const writesBeforeToggle=element('presetManagerList').htmlWrites;
  await vm.runInContext('Promise.all([toggleNaiArtistPreset(PRESET_MANAGE_ROWS[0]),toggleNaiArtistPreset(PRESET_MANAGE_ROWS[0])])', context);
  assert.equal(toggleWrites,1,'duplicate clicks must not race the revision');
  assert.equal(invalidations,1);
  assert.equal(context.PRESET_MANAGER_REVISIONS.nai,8);
  assert.equal(element('presetManagerList').htmlWrites,writesBeforeToggle,'artist toggles must not replace the list');
  assert.equal(context.PRESET_MANAGE_ROWS[0].enabled,true,'successful toggles update the current row');
  vm.runInContext('renderManagedPromptPresets()',context);
  assert.equal(element('presetManagerList').htmlWrites,writesBeforeToggle,'enabled-only refreshes keep existing rows');
  context.api=async () => { throw new Error('stale revision'); };
  await vm.runInContext('toggleNaiArtistPreset(PRESET_MANAGE_ROWS[0])', context);
  assert.equal(invalidations,2,'failed toggles must discard stale pages');
  assert(!element('presetManagerList').innerHTML.includes('disabled'),'failed toggles must unlock controls');
  assert.equal(element('presetManagerList').htmlWrites,writesBeforeToggle,'failed toggles must retain the list');
  assert.equal(context.PRESET_MANAGE_ROWS[0].enabled,true,'failed toggles retain the last saved state');
  context.loadManagedPromptPresets=originalManagedLoader;
  context.fetchManagedCatalogPage=async () => { throw new Error('fixture refresh unavailable'); };
  const rowsBeforeRefresh=context.PRESET_MANAGE_ROWS;
  await vm.runInContext("loadManagedPromptPresets('nai',{quiet:true})",context);
  assert.equal(context.PRESET_MANAGE_ROWS,rowsBeforeRefresh,'failed silent refreshes retain the saved rows');
  assert.equal(context.PRESET_MANAGER_TOTALS.nai,2);
  assert.equal(element('presetManagerList').htmlWrites,writesBeforeToggle);
  assert.match(element('presetManagerStatus').textContent,/fixture refresh unavailable/);
  context.PRESET_MANAGE_ROWS[0].prompt='artist:changed';
  vm.runInContext('renderManagedPromptPresets()',context);
  assert.equal(element('presetManagerList').htmlWrites,writesBeforeToggle+1,'non-toggle edits must still render');
  assert.match(element('presetManagerList').innerHTML,/artist:changed/);
  context.PRESET_MANAGER_TOTALS.nai=61;
  vm.runInContext("renderPresetManagerPager('nai')",context);
  const pagerWrites=element('presetManagerPager').htmlWrites;
  vm.runInContext("renderPresetManagerPager('nai')",context);
  assert.equal(element('presetManagerPager').htmlWrites,pagerWrites,'unchanged paging controls keep their nodes');
  console.log('catalog regression: series counts, cache reuse, timeout, retry and artist repaint checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
