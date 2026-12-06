#!/usr/bin/env node
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const elements = new Map();
const persisted = new Map();
const calls = [];
let now = Date.now();
let revision = 'library-v1';
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value:'', textContent:'', innerHTML:'', hidden:false, style:{},
    classList:{add(){}, remove(){}, toggle(){}},
    setAttribute(){}, focus(){}, querySelector(){return element('retry');}, querySelectorAll(){return [];},
  });
  return elements.get(id);
}
const context = vm.createContext({
  console, setTimeout, clearTimeout, queueMicrotask, URLSearchParams, AbortController,
  Date:{now:()=>now}, $:element, escapeHtml:String, copyIconSvg:()=>'<svg></svg>',
  PICKER_PAGE_SIZE:30, PAGE_PREFETCH_AHEAD:3, PICKER_CATALOG_CACHE_VERSION:0,
  PRESET_KIND:'random', PRESET_LOAD_SEQ:0,
  PRESET_MANAGER_PAGES:{random:1}, PRESET_MANAGER_TOTALS:{random:0},
  PRESET_MANAGER_FILTERS:{random:''}, PRESET_MANAGER_QUERIES:{random:''}, PRESET_MANAGER_SEARCH_TIMERS:{random:null},
  ensureDashboardPersistentCachesHydrated:async()=>{},
  readDashboardPersistCacheEntry:(namespace,key)=>persisted.get(namespace+key),
  writeDashboardPersistCache:(namespace,key,data)=>persisted.set(namespace+key,{data,storedAt:now}),
  removeDashboardPersistCache:(namespace,key)=>persisted.delete(namespace+key),
  clearDashboardPersistNamespace:(namespace,predicate)=>{
    for(const key of persisted.keys()) if(key.startsWith(namespace)&&(!predicate||predicate(key.slice(namespace.length)))) persisted.delete(key);
  },
  api:async endpoint=>{
    calls.push(endpoint);
    if(endpoint.endsWith('/index')) return {data:{revision,total:65,series_options:[{id:'portrait',title:'Portrait',count:65}]}};
    if(endpoint.includes('/detail?')) return {data:{id:'one',revision,title:'Title',category:'portrait',prompt:'full\nhttps://example.test/image.png'}};
    return {data:{revision,total:65,items:[{id:'one',title:'Title',category:'portrait',preview:'preview'}]}};
  },
});
for(const name of ['prompt_catalogs.js','random_prompts.js']) {
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../pages/dashboard/source',name),'utf8'),context);
}
const run = source => vm.runInContext(source,context);
const flush = () => new Promise(resolve=>setTimeout(resolve,0));

(async()=>{
  assert.equal(calls.length,0,'the new catalog must not eagerly load');
  await run('Promise.all(Array.from({length:8},()=>loadManagedRandomPrompts()))');
  assert.equal(calls.filter(url=>url.endsWith('/index')).length,1,'index requests must be coalesced');
  assert.equal(calls.filter(url=>url.startsWith('/api/random-prompts?')).length,1,'page requests must be coalesced');
  assert.equal(calls.filter(url=>url.includes('/detail')).length,0,'list view must not read full bodies');
  assert.equal(calls.length,2,'random catalog must not use the other catalogs three-page prefetch');
  await run('loadManagedRandomPrompts()');
  assert.equal(calls.length,2,'reopening a page must reuse memory');
  run('RANDOM_PROMPT_CACHE.clear()');
  await run('loadManagedRandomPrompts()');
  assert.equal(calls.length,3,'reload needs only a lightweight version check, not the persisted page');
  await run("fetchRandomPromptDetail('one')");
  const detailCalls=calls.length;
  await run("fetchRandomPromptDetail('one')");
  assert.equal(calls.length,detailCalls,'full bodies must reuse bounded memory');
  assert([...persisted.keys()].every(key=>!key.includes('detail:')),'full bodies must not be persisted');

  now += 10*60*1000+1;
  await run('loadManagedRandomPrompts()');
  assert.equal(calls.length,detailCalls+2,'original cache timestamps must expire without sliding hydration');
  now += 10*60*1000+1;
  revision='library-v2';
  await run('loadManagedRandomPrompts()');
  assert.equal(run('RANDOM_PROMPT_INDEX.revision'),'library-v2');
  assert([...persisted.keys()].every(key=>!key.includes('library-v1')),'changed revisions invalidate old pages');

  context.api=async()=>({data:{value:'x'.repeat(20000)}});
  for(let i=0;i<80;i++) await run(`fetchRandomPromptCached('detail:${i}','/bounded')`);
  assert(run('RANDOM_PROMPT_CACHE.size')<=32,'entry count must be capped');
  assert(run('[...RANDOM_PROMPT_CACHE.values()].reduce((sum,entry)=>sum+entry.size,0)')<=1024*1024,'cache bytes must be capped');

  let resolveOld;
  context.api=()=>new Promise(resolve=>{resolveOld=resolve;});
  const pending=run("fetchRandomPromptCached('page:old','/old')");
  const rejected=assert.rejects(pending,error=>error.name==='AbortError');
  await flush();
  run('clearRandomPromptCache()');
  await rejected;
  resolveOld({data:{old:true}});
  await flush();
  assert.equal(run('RANDOM_PROMPT_CACHE.size'),0,'cancelled results must not repopulate cleared caches');

  context.api=async()=>{throw new Error('fixture read failure');};
  await assert.rejects(run("fetchRandomPromptCached('detail:failed','/failure')"),/fixture read failure/);
  assert.equal(run('RANDOM_PROMPT_CACHE.size'),0,'failed responses must not be cached');
  context.api=async()=>({data:{prompt:'retry succeeded'}});
  assert.equal((await run("fetchRandomPromptCached('detail:failed','/failure')")).prompt,'retry succeeded');

  let resolveDetail;
  context.fetchRandomPromptDetail=()=>new Promise(resolve=>{resolveDetail=resolve;});
  const opening=run("openRandomPromptDetail({id:'one',title:'Title'})");
  await flush();
  run('closeRandomPromptDetail()');
  resolveDetail({prompt:'late body',title:'Late',category:'portrait'});
  await opening;
  assert.equal(element('randomPromptText').value,'','closed modals must reject late content');
  assert.equal(run('RANDOM_PROMPT_DETAIL'),null);
  console.log('random prompt regression: lazy paging, cache bounds, expiry, versions, cancellation and retry passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
