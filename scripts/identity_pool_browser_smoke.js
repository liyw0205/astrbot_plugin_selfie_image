#!/usr/bin/env node
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {CdpSession, findChromium, freePort, waitForCdp, stopProcess} = require('./mobile_smoke');
const root = path.resolve(__dirname, '..');
const output = fs.mkdtempSync(path.join(os.tmpdir(), 'selfie-identity-smoke-'));
const png = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf00AAAAASUVORK5CYII=';
// A real progressive JPEG with a key-like Base64 sequence in its comment.
const jpeg = 'data:image/jpeg;base64,/9j//gAOAIzaAAAAAAAAAAAA/+AAEEpGSUYAAQEAAAEAAQAA/9sAQwAHBQUGBQQHBgYGCAcHCAsSCwsKCgsWDxANEhoWGxoZFhkYHCAoIhweJh4YGSMwJCYqKy0uLRsiMjUxLDUoLC0s/9sAQwEHCAgLCQsVCwsVLB0ZHSwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCws/8IAEQgAEAAMAwEiAAIRAQMRAf/EABQAAQAAAAAAAAAAAAAAAAAAAAD/xAAUAQEAAAAAAAAAAAAAAAAAAAAF/9oADAMBAAIQAxAAAAEFw//EABQQAQAAAAAAAAAAAAAAAAAAACD/2gAIAQEAAQUCH//EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQMBAT8Bf//EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQIBAT8Bf//EABQQAQAAAAAAAAAAAAAAAAAAACD/2gAIAQEABj8CH//EABQQAQAAAAAAAAAAAAAAAAAAACD/2gAIAQEAAT8hH//aAAwDAQACAAMAAAAQ+//EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQMBAT8Qf//EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQIBAT8Qf//EABQQAQAAAAAAAAAAAAAAAAAAACD/2gAIAQEAAT8QH//Z';
const sdk = `<script>
if (parent !== window) {
  let serial = 0; const pending = new Map();
  addEventListener('message', event => {
    if (event.source !== parent) return;
    const resolve = pending.get(event.data.id); if (!resolve) return;
    pending.delete(event.data.id); resolve(event.data.result);
  });
  const call = (op, endpoint, body) => new Promise(resolve => {
    const id = ++serial; pending.set(id, resolve); parent.postMessage({id, op, endpoint, body}, '*');
  });
  window.AstrBotPluginPage = {ready:async()=>{}, apiGet:(url,body)=>call('GET',url,body), apiPost:(url,body)=>call('POST',url,body)};
}
</script>`;
const page = fs.readFileSync(path.join(root, 'pages/dashboard/index.source.html'), 'utf8')
  .replace('<body>', '<body class="authed">')
  .replace(/<script src="\/api\/plugin\/page\/bridge-sdk.js" defer><\/script>/, sdk)
  .replace(/<!-- dashboard-source: ([\w.-]+) -->/g, (_, name) => {
    const source = fs.readFileSync(path.join(root, 'pages/dashboard/source', name), 'utf8');
    return name === 'bootstrap.js' ? source.split('    (async function init()')[0] : source;
  });
const host = `<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
<body style="margin:0"><iframe src="/fixture" sandbox="allow-scripts" style="width:100%;height:100vh;border:0;display:block"></iframe><script>
addEventListener('message', async event => {
  if (event.source !== document.querySelector('iframe').contentWindow || !event.data.op) return;
  const {id, op, endpoint, body} = event.data;
  const query = op === 'GET' ? new URLSearchParams(body || {}).toString() : '';
  const response = await fetch('/api/' + endpoint + (query ? '?' + query : ''), op === 'POST' ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {});
  event.source.postMessage({id,result:await response.json()}, '*');
});</script>`;
let state, calls, failAdd, thumbnailFailure, holdIdentity, holdDaily, releaseIdentity, releaseDaily;
const nextSlot = pool => Array.from({length:10}, (_, i) => i + 1).find(slot => !pool.some(item => item.slot === slot));
const payload = () => ({...state, pool_limit:10, appearance_type:state.appearance_type || 'auto',
  has_image:state.identity_mode === 'image' && state.image_pool.length > 0,
  image:state.identity_mode === 'image' ? png : undefined, wardrobe:{items:[],selection_mode:'random'},
  daily_schedule:{schedule:{date:'2026-11-19',outfits:{},events:[{id:'day',start:'08:00',end:'18:00',title:'今日安排'}]}},
});

async function main() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'selfie-identity-browser-'));
  const server = http.createServer(async (request, response) => {
    const url = new URL(request.url, 'http://fixture');
    if (url.pathname === '/fixture' || url.pathname === '/host') {
      response.setHeader('Content-Type', 'text/html; charset=utf-8'); response.end(url.pathname === '/host' ? host : page); return;
    }
    if (!url.pathname.startsWith('/api/')) { response.end(); return; }
    const chunks = []; for await (const chunk of request) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    calls.push({path:url.pathname, method:request.method, body, view:url.searchParams.get('view')}); let error = '';
    if (request.method === 'GET' && url.pathname === '/api/selfie-identity-thumbnails') {
      response.setHeader('Content-Type', 'application/json');
      if (thumbnailFailure === 'request') {
        response.statusCode = 503;
        response.end(JSON.stringify({success:false,error:'fixture thumbnail unavailable'}));
      } else {
        const pool = thumbnailFailure === 'partial' ? state.image_pool.slice(0, 1) : state.image_pool;
        response.end(JSON.stringify({success:true,data:{items:pool.map(item => ({slot:item.slot,
          data_url:thumbnailFailure === 'decode' && item.slot === 2 ? 'data:image/jpeg;base64,broken' : jpeg}))}}));
      }
      return;
    }
    if (request.method === 'POST' && url.pathname === '/api/selfie-appearance-type') {
      state.appearance_type = body.appearance_type;
    } else if (request.method === 'POST' && url.pathname === '/api/selfie-reference') {
      const slot = nextSlot(state.image_pool);
      state.image_pool.push({slot,available:true,mime_type:'image/png'}); state.active_image_slot = slot;
    } else if (request.method === 'POST' && url.pathname === '/api/selfie-identity') {
      if (body.action === 'mode') state.identity_mode = body.identity_mode;
      if (body.action === 'image_select') state.active_image_slot = body.slot;
      if (body.action === 'image_remove') state.image_pool = state.image_pool.filter(item => item.slot !== body.slot);
      if (body.action === 'persona_add') {
        if (failAdd) error = 'fixture save failed';
        else state.persona_pool.push({slot:nextSlot(state.persona_pool),name:body.name,prompt:body.prompt});
      }
      if (body.action === 'persona_select') state.active_persona_slot = body.slot;
      if (body.action === 'persona_remove') state.persona_pool = state.persona_pool.filter(item => item.slot !== body.slot);
    }
    let data = payload();
    if (url.pathname === '/api/selfie-identity' && (url.searchParams.get('view') === 'summary' || body.view === 'summary')) {
      data = {...state, pool_limit:10, appearance_type:state.appearance_type || 'auto', has_image:state.identity_mode === 'image' && state.image_pool.length > 0};
    } else if (url.pathname === '/api/selfie-profile/ensure-today') {
      data = {daily_schedule:data.daily_schedule, wardrobe:data.wardrobe};
    } else if (url.pathname === '/api/selfie-reference' && url.searchParams.get('view') === 'preview') {
      data = {has_image:data.has_image, image:data.image};
    }
    if (request.method === 'GET' && url.pathname === '/api/selfie-identity' && holdIdentity) {
      await new Promise(resolve => { releaseIdentity = resolve; });
    }
    if (url.pathname === '/api/selfie-profile/ensure-today' && holdDaily) {
      await new Promise(resolve => { releaseDaily = resolve; });
    }
    response.statusCode = error ? 400 : 200; response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify(error ? {success:false,error} : {success:true,data}));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening'); let browser, cdp;
  try {
    const port = await freePort();
    browser = spawn(findChromium(), ['--headless=new','--no-sandbox','--disable-gpu','--disable-dev-shm-usage',
      '--disable-site-isolation-trials','--remote-allow-origins=*',`--remote-debugging-port=${port}`,`--user-data-dir=${profile}`,'about:blank'], {stdio:'ignore'});
    cdp = new CdpSession(await waitForCdp(port, 15000), 15000);
    await cdp.send('Page.enable'); await cdp.send('Runtime.enable'); let contextId; const exceptions = [];
    cdp.on('Runtime.executionContextCreated', ({context}) => { if (context.auxData?.isDefault) contextId = context.id; });
    cdp.on('Runtime.exceptionThrown', event => exceptions.push(event.exceptionDetails?.exception?.description || event.exceptionDetails?.text));
    const evaluate = async expression => {
      const result = await cdp.send('Runtime.evaluate', {expression,contextId,awaitPromise:true,returnByValue:true,userGesture:true});
      if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || 'browser exception'); return result.result?.value;
    };
    const until = async expression => {
      for (let attempt = 0; attempt < 120; attempt++) {
        if (await evaluate(expression)) return; await new Promise(resolve => setTimeout(resolve, 25));
      }
      throw new Error(`Timed out: ${expression}`);
    };
    const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click(); true`);
    for (const embedded of [false, true]) for (const width of [1280, 390, 320]) {
      state = {identity_mode:'persona',active_image_slot:1,active_persona_slot:1,
        image_pool:[1,2,4].map(slot => ({slot,available:true,mime_type:'image/png'})),
        persona_pool:[{slot:1,name:'小玉',prompt:'成年女性，柔和的椭圆脸、细长眉、大杏眼、小巧鼻尖。\n'.repeat(100)}]};
      calls = []; failAdd = false; thumbnailFailure = ''; holdIdentity = true; holdDaily = true;
      releaseIdentity = null; releaseDaily = null; contextId = undefined; const height = width === 1280 ? 900 : 844;
      await cdp.send('Emulation.setDeviceMetricsOverride', {width,height,deviceScaleFactor:1,mobile:width < 500});
      await cdp.send('Page.navigate', {url:`http://127.0.0.1:${server.address().port}/${embedded ? 'host' : 'fixture'}`});
      await new Promise(resolve => setTimeout(resolve, 250)); await until("typeof navigateToTab === 'function'");
      await evaluate("navigateToTab('selfie')");
      await until("$('selfiePersonaEnabled').disabled && $('selfiePersonaEnabled').indeterminate");
      for (let attempt = 0; attempt < 120 && (!releaseIdentity || !releaseDaily); attempt++) await new Promise(resolve => setTimeout(resolve, 25));
      assert(releaseIdentity && releaseDaily, 'identity and schedule were not requested independently');
      assert.equal(calls.length, 2, 'initial loading should request only summary and schedule');
      assert.equal(calls.find(call => call.path === '/api/selfie-identity').view, 'summary');
      assert.equal(await evaluate("$('selfieImagePoolPanel').hidden && $('selfiePersonaPoolPanel').hidden"), true);
      holdIdentity = false; releaseIdentity(); releaseIdentity = null;
      await until("$('selfiePersonaEnabled').checked && !$('selfiePersonaEnabled').disabled && !$('selfiePersonaPoolPanel').hidden");
      assert.equal(calls.length, 2, 'persona mode fetched image data');
      await click('#selfiePersonaEnabled');
      await until("!$('selfieImagePoolPanel').hidden && !$('selfiePersonaEnabled').disabled");
      holdDaily = false; releaseDaily(); releaseDaily = null;
      await until("$('selfieDailySchedule').textContent.includes('今日安排')");
      await until("$('selfieImagePoolCount').textContent === '3/10'");
      const readsAfterLoad = calls.length;
      await evaluate("navigateToTab('base'); navigateToTab('selfie');");
      assert.equal(calls.length, readsAfterLoad, 'quick tab switches refetched fresh state');
      assert.deepEqual(await evaluate("Array.from($('selfieAppearanceType').options, option => option.value)"), [
        'auto', 'real', 'real_emoji', 'real_white_circle', 'anime', 'anime_cel', 'anime_retro_cel',
        'anime_clean_line', 'anime_watercolor', 'anime_dreamy', 'anime_manga_ink', 'anime_painterly',
        'anime_cool_translucent', 'anime_refined_cel', 'anime_shinkai',
      ]);
      const dailyReads = calls.filter(call => call.path === '/api/selfie-profile/ensure-today').length;
      const poolBeforeAppearance = JSON.stringify(state.image_pool);
      const appearanceLabels = {real_emoji:'真人-emoji', real:'真人', real_white_circle:'真人-白色圆块', anime:'动漫-偏柔光京阿尼', anime_cel:'动漫-赛璐璐'};
      for (const kind of ['anime', 'anime_cel', 'real_emoji', 'real', 'real_white_circle']) {
        await evaluate(`$('selfieAppearanceType').value = ${JSON.stringify(kind)}; $('selfieAppearanceType').dispatchEvent(new Event('change', {bubbles:true}));`);
        await until(`SELFIE_IDENTITY_DATA.appearance_type === ${JSON.stringify(kind)}`);
        assert.equal(state.appearance_type, kind);
        assert.equal(await evaluate(`$('selfieStatus').textContent.includes(${JSON.stringify(appearanceLabels[kind])})`), true);
        const mutation = calls.filter(call => call.path === '/api/selfie-appearance-type').at(-1);
        assert.deepEqual(mutation.body, {appearance_type:kind});
      }
      await evaluate('refreshSelfieIdentity(true)');
      assert.equal(await evaluate("$('selfieAppearanceType').value"), 'real_white_circle');
      assert.equal(await evaluate("$('selfieStatus').textContent.includes('真人-白色圆块')"), true);
      assert.equal(JSON.stringify(state.image_pool), poolBeforeAppearance, 'appearance changed the identity pool');
      assert.equal(calls.filter(call => call.path === '/api/selfie-profile/ensure-today').length, dailyReads, 'appearance regenerated the schedule');
      assert.equal(await evaluate("document.querySelectorAll('[data-selfie-image-slot]').length"), 10);
      await until("document.querySelector('[data-selfie-identity-thumb=\"1\"] img')?.getAttribute('src') === " + JSON.stringify(jpeg));
      await until("document.querySelector('[data-selfie-identity-thumb=\"1\"] img')?.naturalWidth > 0");
      assert.equal(await evaluate("document.querySelector('[data-selfie-image-slot=\"3\"] .selfie-identity-copy').textContent.includes('空位')"), true);
      assert.equal(await evaluate("Array.from(document.querySelectorAll('#selfieImagePoolList .selfie-identity-copy')).every(node => !node.textContent.includes('image/png') && !node.textContent.includes('当前使用') && !node.textContent.includes('可用'))"), true);
      for (const failure of ['request', 'partial', 'decode']) {
        thumbnailFailure = failure;
        await evaluate('invalidateSelfieIdentityThumbnails(); renderSelfieIdentity(SELFIE_IDENTITY_DATA);');
        await until("document.querySelector('[data-selfie-identity-thumb=\"2\"] .selfie-identity-thumb-retry')");
        if (failure === 'decode') assert.equal(await evaluate('SELFIE_IDENTITY_THUMBNAILS.has(2)'), false, 'invalid image was retained in the cache');
        const beforeRetry = calls.filter(call => call.path === '/api/selfie-identity-thumbnails').length;
        thumbnailFailure = '';
        await click('[data-selfie-identity-thumb="2"] .selfie-identity-thumb-retry');
        await until("Array.from(document.querySelectorAll('#selfieImagePoolList img')).filter(img => img.naturalWidth > 0).length === 3");
        assert.equal(calls.filter(call => call.path === '/api/selfie-identity-thumbnails').length, beforeRetry + 1, 'retry sent duplicate requests');
      }
      const thumbnailReads = calls.filter(call => call.path === '/api/selfie-identity-thumbnails').length;
      await click('[data-selfie-image-slot="2"] .selfie-image-select'); await until('SELFIE_IDENTITY_DATA.active_image_slot === 2');
      await until("document.querySelector('[data-selfie-identity-thumb=\"2\"] img')?.naturalWidth > 0");
      assert.equal(calls.filter(call => call.path === '/api/selfie-identity-thumbnails').length, thumbnailReads, 'selection fetched cached thumbnails again');
      await click('[data-selfie-image-slot="2"] .selfie-image-remove'); await until("$('confirmModal').classList.contains('show')");
      assert(state.image_pool.some(item => item.slot === 2), 'removal occurred before confirmation');
      await click('#confirmProceedBtn'); await until("$('selfieImagePoolCount').textContent === '2/10'");
      const reads = calls.filter(call => call.method === 'GET' && call.path === '/api/selfie-identity').length;
      await evaluate(`{const transfer = new DataTransfer();transfer.items.add(new File([new Uint8Array([1])], 'new.png', {type:'image/png'}));$('selfieFile').files = transfer.files;}`);
      await click('#uploadSelfie'); await until("$('selfieImagePoolCount').textContent === '3/10'");
      assert.deepEqual(state.image_pool.map(item => item.slot).sort((a,b)=>a-b), [1,2,4]);
      assert.equal(calls.filter(call => call.method === 'GET' && call.path === '/api/selfie-identity').length, reads, 'upload triggered a duplicate state read');
      await click('#selfiePersonaEnabled'); await until("!$('selfiePersonaPoolPanel').hidden");
      assert.equal(await evaluate("$('selfieImagePoolPanel').hidden && $('selfiePreview').style.display === 'none' && $('useLogoWhenNoPersona').disabled"), true);
      assert.equal(await evaluate(`(() => {
        const row = document.querySelector('[data-selfie-persona-slot="1"]');
        const description = row.querySelector('.selfie-persona-description');
        if (!description || row.getBoundingClientRect().height > 220) return false;
        const copy = row.querySelector('.selfie-identity-copy');
        if (copy.getBoundingClientRect().width < row.clientWidth * 0.45) return false;
        description.scrollTop = description.scrollHeight;
        return description.clientHeight <= 96 && description.scrollHeight > description.clientHeight && description.scrollTop > 0;
      })()`), true, 'persona descriptions must use the available width and scroll inside a bounded row');
      await evaluate("document.querySelector('[data-selfie-persona-slot=\"1\"]').scrollIntoView({block:'center'});");
      const personaShot = await cdp.send('Page.captureScreenshot', {format:'png'});
      fs.writeFileSync(path.join(output, `${embedded ? 'embedded' : 'standalone'}-persona-${width}.png`), Buffer.from(personaShot.data, 'base64'));
      await evaluate("$('selfiePersonaName').value='第二人设';$('selfiePersonaPrompt').value='银色短发，成年女性';");
      failAdd = true; await click('#addSelfiePersona'); await until("$('toastWrap').textContent.includes('fixture save failed')");
      assert.equal(await evaluate("$('selfiePersonaPrompt').value"), '银色短发，成年女性');
      failAdd = false; await click('#addSelfiePersona'); await until('SELFIE_IDENTITY_DATA.persona_pool.length === 2');
      await click('[data-selfie-persona-slot="2"] .selfie-persona-select'); await until('SELFIE_IDENTITY_DATA.active_persona_slot === 2');
      await click('[data-selfie-persona-slot="1"] .selfie-persona-remove'); await until("$('confirmModal').classList.contains('show')");
      await click('#confirmProceedBtn'); await until('SELFIE_IDENTITY_DATA.persona_pool.length === 1');
      await evaluate("$('selfiePersonaName').value='补位';$('selfiePersonaPrompt').value='黑色齐颈短发';");
      await click('#addSelfiePersona'); await until('SELFIE_IDENTITY_DATA.persona_pool.length === 2');
      assert(state.persona_pool.some(item => item.slot === 1 && item.name === '补位')); assert.equal(state.active_persona_slot, 2);
      await evaluate("$('toastWrap').innerHTML='';$('selfiePersonaEnabled').scrollIntoView({block:'start'});");
      assert.equal(await evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), true);
      await click('#selfiePersonaEnabled'); await until("!$('selfieImagePoolPanel').hidden");
      assert.equal(await evaluate("$('selfieDailySchedule').hidden"), false);
      const shot = await cdp.send('Page.captureScreenshot', {format:'png'});
      fs.writeFileSync(path.join(output, `${embedded ? 'embedded' : 'standalone'}-${width}.png`), Buffer.from(shot.data, 'base64'));
      console.log(`[identity-pool-browser] ${embedded ? 'embedded' : 'standalone'} ${width}: appearance save/reload, independent loading, mode state, cache reuse, pool operations, thumbnail retry and layout passed`);
    }
    assert.deepEqual(exceptions, []); console.log(`[identity-pool-browser] screenshots: ${output}`);
  } finally {
    if (releaseIdentity) releaseIdentity();
    if (releaseDaily) releaseDaily();
    if (cdp) cdp.close(); await stopProcess(browser); await new Promise(resolve => server.close(resolve));
    fs.rmSync(profile, {recursive:true,force:true,maxRetries:3,retryDelay:100});
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
