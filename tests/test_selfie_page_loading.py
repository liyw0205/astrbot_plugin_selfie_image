"""Exercise real dashboard loaders with delayed and reordered responses."""

from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "pages/dashboard/source/selfie_auth.js"

SCENARIOS = {
    "face_cover_load_and_save_preserve_identity_and_schedule": r"""
renderSelfieIdentity({...identity('persona'), appearance_type:'real_emoji'});
assert.equal(el('selfieAppearanceType').value, 'real_emoji');
assert.ok(el('selfieStatus').textContent.includes('真人-emoji'));
const pendingDaily = refreshSelfieDailySchedule();
for (const [kind, label] of [['real_emoji', '真人-emoji'], ['real_white_circle', '真人-白色圆块']]) {
el('selfieAppearanceType').value = kind;
const save = saveAppearanceType();
const mutation = take('/api/selfie-appearance-type');
assert.deepEqual(JSON.parse(mutation.options.body), {appearance_type:kind});
mutation.resolve({data:{...identity('persona'), appearance_type:kind}});
await save;
assert.equal(el('selfieAppearanceType').value, kind);
assert.ok(el('selfieStatus').textContent.includes(label));
}
respond('/api/selfie-profile/ensure-today', daily('same schedule'));
await pendingDaily;
assert.ok(el('selfieDailySchedule').innerHTML.includes('same schedule'));
assert.equal(el('selfieAppearanceType').value, 'real_white_circle');
assert.ok(el('selfieStatus').textContent.includes('真人-白色圆块'));
const oldRead = refreshSelfieIdentity(true);
const oldResponse = take('/api/selfie-identity?view=summary');
el('selfieAppearanceType').value = 'real';
const plainSave = saveAppearanceType();
respond('/api/selfie-appearance-type', {has_image:false, appearance_type:'real'});
await plainSave;
oldResponse.resolve({data:{...identity('persona'), appearance_type:'real_white_circle'}});
await oldRead;
assert.equal(el('selfieAppearanceType').value, 'real');
assert.ok(!el('selfieStatus').textContent.includes('白色圆块'));
""",
    "identity_ready_before_schedule_and_short_cache_reuses_requests": r"""
const first = refreshSelfie();
assert.equal(requests.length, 2);
assert.equal(el('selfiePersonaEnabled').disabled, true);
assert.equal(el('selfiePersonaEnabled').indeterminate, true);
assert.ok(modeButtons.every(button => button.disabled));
respond('/api/selfie-identity?view=summary', identity('persona'));
await flush();
assert.equal(el('selfiePersonaEnabled').checked, true);
assert.equal(el('selfiePersonaEnabled').disabled, false);
assert.equal(el('selfiePersonaPoolPanel').hidden, false);
assert.ok(modeButtons.every(button => !button.disabled));
assert.equal(modeButtons[0].attributes['aria-pressed'], 'true');
assert.equal(modeButtons[1].attributes['aria-pressed'], 'false');
assert.equal(requests.length, 2, 'persona mode must not fetch images');
respond('/api/selfie-profile/ensure-today', daily('today'));
await first;
assert.ok(el('selfieDailySchedule').innerHTML.includes('today'));
await refreshSelfie();
assert.equal(requests.length, 2, 'reopening a fresh page must reuse small state');
now += 10000;
await refreshSelfie();
now += 6000;
const second = refreshSelfie();
const duplicate = refreshSelfie();
assert.equal(requests.length, 4, 'expired state should refresh once per section');
respond('/api/selfie-identity?view=summary', identity('persona'));
respond('/api/selfie-profile/ensure-today', daily('new today'));
await Promise.all([second, duplicate]);
""",
    "schedule_ready_while_identity_slow_or_failing": r"""
const task = refreshSelfie();
respond('/api/selfie-profile/ensure-today', daily('automatic today'));
await flush();
assert.ok(el('selfieDailySchedule').innerHTML.includes('automatic today'));
assert.equal(el('selfiePersonaEnabled').disabled, true);
take('/api/selfie-identity?view=summary').reject(new Error('identity unavailable'));
await task;
assert.ok(el('selfieDailySchedule').innerHTML.includes('automatic today'));
assert.equal(el('selfiePersonaEnabled').disabled, true);
""",
    "late_read_cannot_revert_saved_mode_or_cancel_schedule": r"""
renderSelfieIdentity(identity('image'));
now += 16000;
const oldRead = refreshSelfie();
const oldIdentity = take('/api/selfie-identity?view=summary');
el('selfiePersonaEnabled').checked = true;
const save = saveSelfieIdentityMode();
const mutation = take('/api/selfie-identity');
assert.equal(JSON.parse(mutation.options.body).view, 'summary');
mutation.resolve({data: identity('persona')});
await save;
oldIdentity.resolve({data: identity('image')});
respond('/api/selfie-profile/ensure-today', daily('still loads today'));
await oldRead;
assert.equal(el('selfiePersonaEnabled').checked, true);
assert.equal(el('selfiePersonaPoolPanel').hidden, false);
assert.ok(el('selfieDailySchedule').innerHTML.includes('still loads today'));
""",
    "new_refresh_and_wardrobe_mutation_reject_older_responses": r"""
const first = refreshSelfieIdentity();
const oldIdentity = take('/api/selfie-identity?view=summary');
const second = refreshSelfieIdentity(true);
respond('/api/selfie-identity?view=summary', identity('persona'));
await second;
oldIdentity.resolve({data: identity('image')});
await first;
assert.equal(el('selfiePersonaEnabled').checked, true);
const oldDaily = refreshSelfieDailySchedule();
const oldRequest = take('/api/selfie-profile/ensure-today');
beginSelfieMutation();
const newDaily = refreshSelfieDailySchedule();
respond('/api/selfie-profile/ensure-today', daily('new wardrobe'));
await newDaily;
oldRequest.resolve({data: daily('old wardrobe')});
await oldDaily;
assert.ok(el('selfieDailySchedule').innerHTML.includes('new wardrobe'));
assert.ok(!el('selfieDailySchedule').innerHTML.includes('old wardrobe'));
""",
    "failed_schedule_can_retry_without_resetting_identity": r"""
const task = refreshSelfie();
respond('/api/selfie-identity?view=summary', identity('persona'));
take('/api/selfie-profile/ensure-today').reject(new Error('schedule unavailable'));
await task;
assert.ok(el('selfieDailySchedule').innerHTML.includes('schedule unavailable'));
const retry = retrySelfieDailySchedule();
respond('/api/selfie-profile/ensure-today', daily('recovered today'));
await retry;
assert.ok(el('selfieDailySchedule').innerHTML.includes('recovered today'));
assert.equal(el('selfiePersonaEnabled').checked, true);
assert.equal(requests.filter(r => r.path.includes('identity')).length, 1);
""",
    "login_does_not_restore_unrelated_page_caches": r"""
const login = enterApp();
assert.equal(requests[0]?.path, '/api/config');
assert.equal(hydrationCalls, 0, 'login must not wait for record/asset cache hydration');
respond('/api/config', {});
await login;
assert.equal(hydrationCalls, 0);
assert.equal(requests.length, 1, 'login must not preload unopened data pages');
""",
    "external_selection_invalidates_previous_preview": r"""
context.SELFIE_REFERENCE_DATA_URL = 'data:image/jpeg;base64,thumbnail';
renderSelfieIdentity({...identity('image'), has_image:true, active_image_slot:1,
  updated_at:'first', image:'data:image/png;base64,original'});
assert.equal(context.SELFIE_REFERENCE_DATA_URL, 'data:image/jpeg;base64,thumbnail');
assert.equal(el('selfiePreview').src, 'data:image/jpeg;base64,thumbnail');
assert.equal(el('selfiePreview').style.display, 'block');
renderSelfieIdentity({...identity('image'), has_image:true, active_image_slot:2, updated_at:'second'});
assert.equal(context.SELFIE_REFERENCE_DATA_URL, '');
assert.equal(el('selfiePreview').style.display, 'none');
""",
    "wardrobe_name_drafts_survive_refresh": r"""
rememberWardrobeNameDraft('a', '未保存的新名称A');
rememberWardrobeNameDraft('b', '未保存的新名称B');
renderWardrobe({items:[{id:'a', name:'已保存旧名称A', enabled:true}, {id:'b', name:'已保存旧名称B', enabled:true}]});
assert.ok(el('selfieWardrobeList').innerHTML.includes('未保存的新名称A'));
assert.ok(el('selfieWardrobeList').innerHTML.includes('未保存的新名称B'));
forgetWardrobeNameDraft('a', '未保存的新名称A');
renderWardrobe({items:[{id:'a', name:'已保存新名称A', enabled:true}, {id:'b', name:'已保存旧名称B', enabled:true}]});
assert.ok(el('selfieWardrobeList').innerHTML.includes('已保存新名称A'));
assert.ok(!el('selfieWardrobeList').innerHTML.includes('未保存的新名称A'));
assert.ok(el('selfieWardrobeList').innerHTML.includes('未保存的新名称B'));
""",
    "startup_readiness_refreshes_open_selfie_page": r"""
DASHBOARD_VISITED_TABS.add('selfie');
const ready = refreshDashboardAfterStartupReady();
await new Promise(resolve => setTimeout(resolve, 20));
assert.ok(requests.some(r => r.path === '/api/selfie-identity?view=summary'));
assert.ok(requests.some(r => r.path === '/api/selfie-profile/ensure-today'));
respond('/api/selfie-identity?view=summary', identity('persona'));
respond('/api/selfie-profile/ensure-today', daily('startup today'));
assert.equal(await ready, true);
assert.ok(el('selfieDailySchedule').innerHTML.includes('startup today'));
""",
    "scope_change_invalidates_memory_and_inflight_reads": r"""
const old = refreshSelfie();
const oldIdentity = take('/api/selfie-identity?view=summary');
const oldDaily = take('/api/selfie-profile/ensure-today');
scope = 'other-account';
const current = refreshSelfie();
respond('/api/selfie-identity?view=summary', identity('persona'));
respond('/api/selfie-profile/ensure-today', daily('current account'));
await current;
oldIdentity.resolve({data: identity('image')});
oldDaily.resolve({data: daily('previous account')});
await old;
assert.equal(el('selfiePersonaEnabled').checked, true);
assert.ok(el('selfieDailySchedule').innerHTML.includes('current account'));
""",
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_selfie_load_order_and_state(scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const previewShell = {};
const modeGroup = {dataset:{}};
const modeButtons = ['persona', 'image'].map(mode => ({
  disabled:true, dataset:{identityMode:mode}, parentElement:modeGroup, attributes:{},
  setAttribute(name, value) { this.attributes[name] = value; },
}));
function el(id) {
  if (!elements.has(id)) elements.set(id, {
    checked:false, disabled:false, hidden:true, value:'', textContent:'', innerHTML:'', style:{},
    setAttribute() {}, removeAttribute() {}, querySelectorAll:() => [],
    querySelector:selector => selector === 'details' ? {open:false} : null,
    classList:{contains:() => false},
    closest:selector => selector === '.media-zoom-shell' ? previewShell : null,
  });
  return elements.get(id);
}
const requests = [];
let now = 1000, scope = 'initial-account', hydrationCalls = 0;
const context = vm.createContext({
  $, window:{}, document:{body:{classList:{add(){},remove(){},contains:() => true}},querySelector:() => null,addEventListener(){},
    querySelectorAll:selector => selector === '[data-identity-mode]' ? modeButtons : []},
  get now() { return now; }, Date:{now:() => now},performance:{now:() => now},
  console, clearTimeout, setTimeout:callback => setTimeout(callback, 0),
  protectedMediaScope:() => scope, ensureProtectedMediaScope:() => {},
  SELFIE_REFERENCE_VERSION:0, SELFIE_REFERENCE_DATA_URL:'', SELFIE_REFERENCE_REQUEST:null,
  AUTH_TOKEN:'', CONFIG:{}, CONFIG_REVISION:0, DASHBOARD_VISITED_TABS:new Set(),
  showToast:() => {}, loadSelfieReferenceDataUrl:async () => '', isDashboardPage:() => false,
  ensureDashboardPersistentCachesHydrated:() => { hydrationCalls++; return new Promise(() => {}); },
  rememberConfigServerSnapshot(){}, markConfigLoaded(){}, fillForms(){},
  safeStorageSet(){}, safeStorageRemove(){}, checkHealth:async () => ({}), resumeImageTestTask:async () => {},
  api:(path, options = {}) => {
    if (path === '/api/health') return Promise.resolve({data:{startup:{status:'ready'}}});
    return new Promise((resolve, reject) => requests.push({path, options, resolve, reject, taken:false}));
  },
});
function $(id) { return el(id); }
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const identity = mode => ({identity_mode:mode, image_pool:[], persona_pool:[], has_image:false});
const daily = title => ({wardrobe:{items:[]}, daily_schedule:{schedule:{
  date:'2026-11-20', events:[{id:'event',title}],
}}});
function take(path) {
  const request = requests.find(r => !r.taken && r.path === path);
  assert.ok(request, `Missing ${path}`); request.taken = true; return request;
}
function respond(path, data) { take(path).resolve({data}); }
const flush = () => new Promise(resolve => setImmediate(resolve));
for (const name of ['refreshSelfie', 'refreshSelfieIdentity', 'renderSelfieIdentity',
  'refreshSelfieDailySchedule', 'retrySelfieDailySchedule', 'saveSelfieIdentityMode',
  'beginSelfieMutation', 'enterApp', 'refreshDashboardAfterStartupReady', 'saveAppearanceType',
  'rememberWardrobeNameDraft', 'forgetWardrobeNameDraft', 'renderWardrobe']) {
  globalThis[name] = vm.runInContext(name, context);
}
globalThis.DASHBOARD_VISITED_TABS = context.DASHBOARD_VISITED_TABS;
(async () => { SCENARIO })().catch(error => { console.error(error); process.exitCode = 1; });
""".replace("SCENARIO", SCENARIOS[scenario])
    result = subprocess.run(
        [node, "-e", script, str(SOURCE)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
