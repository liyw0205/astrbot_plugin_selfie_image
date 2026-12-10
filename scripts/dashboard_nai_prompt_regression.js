#!/usr/bin/env node
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const elements = new Map(), calls = [];
let now = Date.now(), revision = 'v1';
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value:'', textContent:'', innerHTML:'', hidden:false, style:{},
    classList:{add(){}, remove(){}, toggle(){}},
    setAttribute(){}, focus(){}, querySelector(){return element('retry');}, querySelectorAll(){return [];},
  });
  return elements.get(id);
}
const context = vm.createContext({
  console, setTimeout, clearTimeout, URLSearchParams, AbortController, Date:{now:()=>now},
  $:element, escapeHtml:String, copyIconSvg:()=>'<svg></svg>', PICKER_PAGE_SIZE:30,
  PRESET_KIND:'naiPrompts', PRESET_LOAD_SEQ:0, NAI_PROMPT_MODEL_FILTER:'',
  NAI_PROMPT_POOL:'sfw', NAI_NSFW_STATUS:null, NAI_NSFW_STATUS_REQUEST:null,
  NAI_NSFW_DOWNLOAD:null, NAI_NSFW_POLL_TIMER:null,
  safeStorageGet:()=>'', safeStorageSet:()=>{}, safeStorageRemove:()=>{}, showToast:()=>{},
  clearNaiPromptCache:()=>{}, naiPool:()=>'sfw', loadManagedNaiPrompts:async()=>{},
  PRESET_MANAGER_PAGES:{naiPrompts:1}, PRESET_MANAGER_TOTALS:{naiPrompts:0},
  PRESET_MANAGER_FILTERS:{naiPrompts:''}, PRESET_MANAGER_QUERIES:{naiPrompts:''},
  PRESET_MANAGER_SEARCH_TIMERS:{naiPrompts:null},
  ensureDashboardPersistentCachesHydrated:async()=>{},
  presetManagerStatus(){}, renderPresetManagerPager(){},
  api:async endpoint=>{
    if(endpoint.includes('/nsfw/status')) return {data:{installed:false,active:false,counts:{},files:0,error:''}};
    calls.push(endpoint);
    if(endpoint.includes('/index')) return {data:{revision,total:65,
      model_options:[{id:'nai4.5',title:'NAI 4.5',count:60},{id:'nai5',title:'NAI 5',count:5}],
      category_options:[{id:'maid',title:'Maid',count:65,model_counts:{'nai4.5':60,nai5:5}}]}};
    if(endpoint.includes('/detail?')) return {data:{revision,id:'one',title:'Title',model:'nai5',categories:['maid'],prompt:'positive\nnegative\ncharacter 1\n1.2::weighted tags::'}};
    return {data:{revision,total:65,items:[{id:'one',title:'Title',model:'nai5',categories:['maid'],preview:'preview',character_count:1}]}};
  },
});
for (const name of ['prompt_catalogs.js','nai_prompt_catalog.js']) {
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../pages/dashboard/source',name),'utf8'),context);
}
const run = source => vm.runInContext(source,context);
const flush = () => new Promise(resolve=>setTimeout(resolve,0));

(async()=>{
  assert.equal(calls.length,0,'catalog is lazy');
  await run('Promise.all(Array.from({length:8},()=>loadManagedNaiPrompts()))');
  assert.equal(calls.length,2,'index and page requests coalesce without prefetching bodies');
  await run('loadManagedNaiPrompts()');
  assert.equal(calls.length,2,'reopening uses cache');
  run("NAI_PROMPT_MODEL_FILTER='nai5';PRESET_MANAGER_FILTERS.naiPrompts='maid';PRESET_MANAGER_QUERIES.naiPrompts='detail';PRESET_MANAGER_PAGES.naiPrompts=2;");
  await run('loadManagedNaiPrompts()');
  const params=new URL(calls.at(-1),'http://fixture').searchParams;
  assert.equal(params.get('model'),'nai5');assert.equal(params.get('category'),'maid');
  assert.equal(params.get('search'),'detail');assert.equal(params.get('offset'),'30');
  assert.match(element('presetNaiPromptCategory').innerHTML,/Maid（5）/);
  await run("openNaiPromptDetail({id:'one',title:'Title'})");
  assert.match(element('naiPromptText').value,/character 1\n1.2::weighted tags::/);
  let copied;
  context.copyTextToClipboard=async text=>{copied=text;};context.showToast=()=>{};
  await run('copyNaiPromptDetail()');assert.equal(copied,element('naiPromptText').value);
  const detailCalls=calls.length;
  await run("fetchNaiPromptDetail('one')");assert.equal(calls.length,detailCalls);
  now+=10*60*1000+1;revision='v2';
  await run('loadManagedNaiPrompts()');
  assert.equal(run('NAI_PROMPT_INDEX.revision'),'v2');
  assert.equal(run('[...NAI_PROMPT_CACHE.keys()].some(key=>key.includes("v1"))'),false);
  context.api=async()=>({data:{value:'x'.repeat(20000)}});
  for(let i=0;i<80;i++)await run(`fetchNaiPromptCached('detail:${i}','/bounded')`);
  assert(run('NAI_PROMPT_CACHE.size')<=32);
  assert(run('[...NAI_PROMPT_CACHE.values()].reduce((sum,e)=>sum+e.size,0)')<=1024*1024);

  let resolveOld;
  context.api=()=>new Promise(resolve=>{resolveOld=resolve;});
  const pending=run("fetchNaiPromptCached('page:old','/old')");
  const rejected=assert.rejects(pending,error=>error.name==='AbortError');
  await flush();run('clearNaiPromptCache()');await rejected;
  resolveOld({data:{old:true}});await flush();
  assert.equal(run('NAI_PROMPT_CACHE.size'),0,'cancelled results cannot repopulate cache');

  context.api=async()=>{throw new Error('fixture failure');};
  await run('loadManagedNaiPrompts()');assert.match(element('presetManagerStatus').textContent,/fixture failure/);
  assert.equal(run('NAI_PROMPT_CACHE.size'),0);
  context.api=async()=>({data:{ok:true}});
  assert.equal((await run("fetchNaiPromptCached('index','/retry')")).ok,true);
  let resolveDetail;
  context.fetchNaiPromptDetail=()=>new Promise(resolve=>{resolveDetail=resolve;});
  const opening=run("openNaiPromptDetail({id:'one',title:'Title'})");
  await flush();run('closeNaiPromptDetail()');resolveDetail({prompt:'late'});await opening;
  assert.equal(element('naiPromptText').value,'');assert.equal(run('NAI_PROMPT_DETAIL'),null);

  let resolvePage;
  context.fetchNaiPromptIndex=async()=>({revision:'v3',model_options:[],category_options:[]});
  context.fetchNaiPromptCached=()=>new Promise(resolve=>{resolvePage=resolve;});
  run("NAI_PROMPT_MODEL_FILTER='';PRESET_MANAGER_FILTERS.naiPrompts='';NAI_PROMPT_INDEX={revision:'v3',model_options:[],category_options:[]};");
  const loading=run('loadManagedNaiPrompts()');await flush();
  run("PRESET_KIND='image';PRESET_LOAD_SEQ++;");
  resolvePage({revision:'v3',total:1,items:[{id:'late'}]});await loading;
  assert.equal(run('NAI_PROMPT_ROWS.length'),0,'late pages cannot overwrite another tab');
  console.log('NAI prompt regression: filters, lossless copy, bounded cache, cancellation, retry and stale responses passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
