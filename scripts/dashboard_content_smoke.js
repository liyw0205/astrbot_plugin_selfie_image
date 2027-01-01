#!/usr/bin/env node
'use strict';

// Render dashboard settings and long content with disposable HTTP fixtures.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {CdpSession, findChromium, freePort, waitForCdp, stopProcess} = require('./mobile_smoke');
const ROOT = path.resolve(__dirname, '..');
const markdownFocus = process.env.DASHBOARD_CONTENT_SMOKE_FOCUS === 'qq-markdown';
const naiPromptFocus = process.env.DASHBOARD_CONTENT_SMOKE_FOCUS === 'nai-prompts';
const imageGeometryFocus = process.env.DASHBOARD_CONTENT_SMOKE_FOCUS === 'image-geometry';
const output = process.env.DASHBOARD_CONTENT_SMOKE_OUTPUT || fs.mkdtempSync(path.join(os.tmpdir(), 'selfie-content-smoke-'));
const channelName = 'production_image_channel_'.repeat(6);
const modelName = 'image-model-long-identifier-'.repeat(6);
const longError = 'UPSTREAM_TIMEOUT_WITH_TRACE_'.repeat(12);
const config = {image_channels: [
  {id:'channel-main', name:channelName, provider_type:'openai', enabled:true, base_url:'https://example.test', enabled_models:[modelName], models_cache:[modelName,'cached-model']},
  {name:'生图备用渠道名称'.repeat(16), provider_type:'openai', enabled:false, enabled_models:[], models_cache:[]},
], audit_channels:[{id:'aux-one',name:'Auxiliary One',provider_type:'openai_chat',enabled:true,base_url:'https://auxiliary.test/v1',api_key:'******',enabled_models:['auxiliary-vision-'.repeat(8)]}], proxies:[{id:'download-proxy',name:'Result proxy',protocol:'http',host:'proxy.test',port:8080,enabled:true}]};
function mergeFixtureConfig(base, patch) {
  const result=structuredClone(base);
  for(const [key,value] of Object.entries(patch)) result[key]=value&&typeof value==='object'&&!Array.isArray(value)
    ? mergeFixtureConfig(result[key]&&typeof result[key]==='object'&&!Array.isArray(result[key])?result[key]:{},value)
    : structuredClone(value);
  return result;
}
const task = {
  task_id:'web-content-fixture', status:'succeeded', generation_success:true,
  delivery_success:null, delivery_unknown:true, source:'web-test', used_model:channelName+'/'+modelName,
  generation_stage_label:'等待投递回执确认'.repeat(12), error:longError,
  original_prompt:'长提示词包含中文与标识符：'+modelName, final_prompt:modelName.repeat(3),
  record_ids:Array.from({length:5},(_,i)=>`record-${i}-0123456789abcdef0123456789abcdef`),
  parameters:{model:modelName}, attempts:[{attempt:1,model:modelName,success:false,error:longError}],
};
const sdk = `
  if(parent!==window) {
    let next=0;const pending=new Map();
    addEventListener('message',event=>{
      if(event.source!==parent)return;
      const item=pending.get(event.data.id);if(!item)return;
      pending.delete(event.data.id);
      event.data.error?item.reject(new Error(event.data.error)):item.resolve(event.data.result);
    });
    const request=(method,endpoint,body)=>new Promise((resolve,reject)=>{const id=++next;pending.set(id,{resolve,reject});parent.postMessage({id,method,endpoint,body},'*');});
    window.AstrBotPluginPage={ready:async()=>{},apiGet:(endpoint,body)=>request('GET',endpoint,body),apiPost:(endpoint,body)=>request('POST',endpoint,body)};
  }
`;
const page = fs.readFileSync(path.join(ROOT,'pages/dashboard/index.source.html'),'utf8')
  .replace('<body>','<body class="authed">')
  .replace(/<script src="\/api\/plugin\/page\/bridge-sdk.js" defer><\/script>/,`<script>${sdk}</script>`)
  .replace(/<!-- dashboard-source: ([\w.-]+) -->/g,(_,name)=>{
    const source=fs.readFileSync(path.join(ROOT,'pages/dashboard/source',name),'utf8');
    return name==='bootstrap.js'?source.split('    (async function init()')[0]:source;
  });
const host = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
  <body style="margin:0"><iframe src="/fixture" sandbox="allow-scripts" style="display:block;width:100%;height:100vh;border:0"></iframe><script>
    addEventListener('message',async event=>{
      if(event.source!==document.querySelector('iframe').contentWindow||!event.data.endpoint)return;
      const {id,method,endpoint,body}=event.data;
      try {
        const url='/api/'+endpoint;
        const response=method==='POST'
          ? await fetch(url,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
          : await fetch(url+'?'+new URLSearchParams(body||{}));
        const result=await response.json();
        if(!response.ok)throw new Error(result.error||'fixture request failed');
        event.source.postMessage({id,result},'*');
      }catch(error){event.source.postMessage({id,error:error.message},'*');}
    });
  </script></body></html>`;

async function main() {
  fs.mkdirSync(output,{recursive:true});
  const profile=fs.mkdtempSync(path.join(os.tmpdir(),'selfie-content-browser-'));
  const failures=[];
  const configWrites=[];
  const recordCalls=[];
  const assetCalls=[];
  const mediaCalls=[];
  const catalogCalls=[];
  const naiArtists=new Map();
  const naiPromptCalls=[];
  const naiPromptRows=Array.from({length:65},(_,index)=>({
    id:`nai-recipe-${index}`,model:index<35?'nai4.5':'nai5',
    title:`Recipe ${index} ${'长标题服饰构图细节'.repeat(6)}`,author:'Fixture author',
    categories:index%2?['fullbody']:['maid','fullbody'],character_count:1,
    preview:'1.2::maid, full body, detailed background::, '+ 'weighted tags, '.repeat(30),truncated:true,
  }));
  let naiRevision=1,failNaiWrite=false;
  const identityCalls=[];
  const nodeWrites=[];
  let fixtureCanvas=null;
  const testWrites=[];
  const previewWrites=[];
  const auxiliaryProbes=[];
  let failAuxiliaryProbe=false;
  const groupWrites=[];
  let groupPermission={},groupConfig={},groupRevision=30;
  let failConfigWrite=false;
  let persistedConfig={};
  const platformFixtures=[
    {id:'qq-main',name:'qq_official',display_name:'',status:'running'},
    {id:'onebot-main',name:'aiocqhttp',display_name:'',status:'stopped'},
    {id:'<instance>',name:'telegram',display_name:'Telegram',status:'error'},
  ];
  let healthPlatforms=platformFixtures;
  let scheduleCalls=0;
  const dailyFixture=()=>({schedule:{date:'2026-11-29',source:'local',theme:'阅读与休息',outfits:{main:'白衬衫',sleep:'睡衣'},events:[
    {id:'reading',start:'08:00',end:'09:00',title:'晨间阅读',activity:'安静读书',location:'家中书桌旁',outfit_ref:'main'},
    {id:'walk',start:'09:10',end:'10:00',title:'出门散步',activity:'到附近散步',location:'社区花园',outfit_ref:'main'},
    {id:'bed',start:'23:00',end:'24:00',title:'睡前整理',activity:'收好书本准备休息',outfit_ref:'sleep'},
    {id:'sleep',start:'00:00',end:'05:00',day_offset:1,title:'夜间休息',activity:'在住处睡觉',location:'家中卧室',outfit_ref:'sleep'},
  ]},now:'2026-11-29T08:59:59+08:00',minute:539,business_date:'2026-11-29',business_day_start:'05:00',current_outfit:'白衬衫'});
  let recordRows=[];
  const recordFields={original_prompt:'Original fixture '.repeat(1200),request_prompt:'Request fixture',final_prompt:'Final fixture',request_prompt_en:'',request_data:{model:modelName},response_data:{result:'ok'}};
  const recordFixture=(id,overrides={})=>({id,image_code:id,time:'2026-11-26 12:00:00',source:'web-test',success:true,elapsed_seconds:12.5,model:modelName,request_data:{model:modelName},generated_image_paths:[],...overrides});
  const assetRows=['asset-one','asset-two','asset-three','asset-four','asset-five','asset-six'].map(id=>({...recordFixture(id),used_model:modelName,original_prompt:'Asset prompt',generated_image_paths:[id+'.png']}));
  const previewData=fs.readFileSync(path.join(ROOT,'logo.png')).toString('base64');
  let galleryPreviews={};
  const server=http.createServer(async (request,response)=>{
    const url=new URL(request.url,'http://fixture');
    if(url.pathname==='/fixture'||url.pathname==='/host') {
      response.setHeader('Content-Type','text/html; charset=utf-8');response.end(url.pathname==='/host'?host:page);return;
    }
    if(url.pathname==='/logo.png') {
      response.setHeader('Content-Type','image/png');response.end(fs.readFileSync(path.join(ROOT,'logo.png')));return;
    }
    if(url.pathname==='/api/framework-models') {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:[
        {id:'chat/deepseek-v4.1-flash-1017',model:'deepseek-v4.1-flash-1017'},
        {id:'WorkBuddy/hy4flash-free',model:'hy4flash-free'},
      ]}));return;
    }
    if(url.pathname==='/api/test-auxiliary-model'&&request.method==='POST') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      const payload=JSON.parse(Buffer.concat(chunks));auxiliaryProbes.push(payload);
      await new Promise(resolve=>setTimeout(resolve,900));
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{
        success:!failAuxiliaryProbe,elapsed_seconds:0.9,
        text:failAuxiliaryProbe?'fixture upstream failed':payload.mode==='vision'?'Logo: visible subject and colors':'hi <img src=x onerror=alert(1)>',
      }}));return;
    }
    if(url.pathname==='/api/health') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{status:'ok',platforms:healthPlatforms}}));return;
    }
    if(markdownFocus&&url.pathname==='/api/config'&&request.method==='GET') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:persistedConfig}));return;
    }
    if(url.pathname==='/api/selfie-profile/ensure-today') {
      scheduleCalls++;
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{daily_schedule:dailyFixture()}}));return;
    }
    if(url.pathname==='/api/qq-groups') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{groups:[{group_id:'10000',group_name:'群聊名单验证',config:groupConfig}],available:true,models:[],bot_ids:['99999'],permission:groupPermission,revision:groupRevision}}));return;
    }
    if(url.pathname==='/api/qq-groups/config'&&request.method==='POST') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      const payload=JSON.parse(Buffer.concat(chunks));
      groupWrites.push(payload);
      if(payload.revision!==groupRevision) {
        response.writeHead(409,{'Content-Type':'application/json'}).end(JSON.stringify({success:false,message:'stale group revision'}));return;
      }
      groupPermission={...groupPermission,...payload.permission};groupRevision++;
      groupConfig=payload.groups.find(row=>row.group_id==='10000')?.config||{};
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{group_chat_configs:Object.fromEntries(payload.groups.map(row=>[row.group_id,row.config])),permission:groupPermission,revision:groupRevision}}));return;
    }
    if(url.pathname==='/api/tasks/'+task.task_id||url.pathname==='/api/test-image-channel/tasks/'+task.task_id) {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:task}));return;
    }
    if(url.pathname==='/api/tasks') {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{tasks:[],summary:{total_active:3,queued:1,running:2}}}));return;
    }
    if(url.pathname==='/api/studio/gallery') {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{items:[
        {path:'gallery-original.png',record_id:'gallery-record',prompt:'方图'},
        {path:'gallery-portrait.png',record_id:'gallery-portrait',prompt:'9:16 竖图'},
        {path:'gallery-landscape.png',record_id:'gallery-landscape',prompt:'16:9 横图'},
      ]}}));return;
    }
    if(url.pathname==='/api/prompt-presets/manage/save'&&request.method==='POST') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      const payload=JSON.parse(Buffer.concat(chunks));
      assert.equal(payload.kind,'nai');
      assert.equal(typeof payload.enabled,'boolean');
      response.setHeader('Content-Type','application/json');
      if(failNaiWrite||payload.revision!==naiRevision) {
        failNaiWrite=false;
        response.writeHead(409);response.end(JSON.stringify({success:false,error:'fixture revision conflict'}));return;
      }
      naiArtists.set(payload.name,payload.enabled);naiRevision++;
      response.end(JSON.stringify({success:true,data:{revision:naiRevision}}));return;
    }
    if(url.pathname==='/api/prompt-packs') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{packs:{
        cos:{pack:'cos',label:'COS 池',installed:true,bundled_fallback:false,release:'prompt-packs-v1',files:68,command_hint:'/看看COS',download_task:null},
        random_image:{pack:'random_image',label:'随机提示词',installed:true,bundled_fallback:false,release:'prompt-packs-v1',files:18,command_hint:'/随机提示词、/随机生图',download_task:null},
        random_nai_sfw:{pack:'random_nai_sfw',label:'NAI 常规提示词',installed:true,bundled_fallback:false,release:'prompt-packs-v1',files:6,command_hint:'/随机nai提示词',download_task:null},
        anima_characters:{pack:'anima_characters',label:'Anima 角色库',installed:true,bundled_fallback:false,release:'prompt-packs-v1',files:5,command_hint:'/查看nai提示词 --anima',download_task:null},
      }}}));return;
    }
    if(url.pathname==='/api/nai-prompts/nsfw/status') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{installed:false,active:false,release:'',installed_at:'',
        total_bytes:0,counts:{},files:0,error:'',download_url:'',tag:'nai-prompt-pack-v1'}}));return;
    }
    if(url.pathname.startsWith('/api/nai-prompts')) {
      naiPromptCalls.push(url.pathname+url.search);
      const revision='nai-library-v1';
      const model=url.searchParams.get('model')||'',category=url.searchParams.get('category')||'',query=url.searchParams.get('search')||'';
      await new Promise(resolve=>setTimeout(resolve,query==='slow'?300:30));
      response.setHeader('Content-Type','application/json');
      if(query==='error') {response.writeHead(500).end(JSON.stringify({success:false,error:'NAI fixture read failed'}));return;}
      let data;
      if(url.pathname.endsWith('/index')) data={revision,total:65,
        model_options:[{id:'nai4.5',title:'NAI 4.5',count:35},{id:'nai5',title:'NAI 5',count:30}],
        category_options:[{id:'maid',title:'女仆',count:33,model_counts:{'nai4.5':18,nai5:15}},
          {id:'fullbody',title:'全身构图',count:65,model_counts:{'nai4.5':35,nai5:30}}]};
      else if(url.pathname.endsWith('/detail')) {
        const row=naiPromptRows.find(row=>row.id===url.searchParams.get('id'));
        data={...row,revision,collection:'Fixture collection',positive:'1.2::maid, full body::',negative:'bad hands, lowres',
          character_prompts:[{label:'Character A',prompt:'blue hair, white dress',negative:'extra fingers'}],
          prompt:'正向提示词：\n1.2::maid, full body::\n\n负向提示词：\nbad hands, lowres\n\n角色 1（Character A）正向：\nblue hair, white dress\n\n角色 1 负向：\nextra fingers'};
      } else {
        const rows=naiPromptRows.filter(row=>(!model||row.model===model)&&(!category||row.categories.includes(category))
          &&(!query||query==='slow'||row.title.toLowerCase().includes(query.toLowerCase())));
        const offset=Number(url.searchParams.get('offset')||0),limit=Number(url.searchParams.get('limit')||30);
        data={revision,total:rows.length,items:rows.slice(offset,offset+limit)};
      }
      response.end(JSON.stringify({success:true,data}));return;
    }
    if(url.pathname==='/api/random-prompts/index'||url.pathname==='/api/random-prompts') {
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:url.pathname.endsWith('/index')
        ? {revision:'random-v1',total:1,series_options:[{id:'portrait',title:'肖像',count:1}]}
        : {revision:'random-v1',total:1,items:[{id:'random-one',title:'Portrait',category:'portrait',preview:'portrait'}]}}));return;
    }
    if(['/api/prompt-presets','/api/prompt-presets/manage','/api/cos-pools'].includes(url.pathname)) {
      catalogCalls.push(url.pathname+url.search);
      const cos=url.pathname==='/api/cos-pools',query=(url.searchParams.get('search')||'').toLowerCase();
      const nai=url.searchParams.get('kind')==='nai';
      const filter=url.searchParams.get('preset_filter'),series=url.searchParams.get('series');
      const rows=Array.from({length:74},(_,index)=>({id:`fixture-${index}`,name:`Preset ${String(index).padStart(2,'0')}${index%4===0?' 长名称预设分类和按钮排列验证':''}`,title:`COS ${String(index).padStart(2,'0')}`,prompt:`${cos?'COS':'Preset'} prompt ${index}`,preset_group:index%3===0?'action':'',cos_type:index%2===0?'Series A':'Series B'}))
        .filter(item=>(!query||`${item.name} ${item.title} ${item.prompt}`.toLowerCase().includes(query))&&(!filter||item.preset_group===filter)&&(!series||item.cos_type===series))
        .map(item=>nai?{...item,prompt:item.prompt+'\n'+'1.2::artist:fixture::, detailed background\n'.repeat(8),enabled:naiArtists.get(item.name)===true}:item);
      const offset=Number(url.searchParams.get('offset')||0),limit=Number(url.searchParams.get('limit')||30);
      await new Promise(resolve=>setTimeout(resolve,60));
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{items:rows.slice(offset,offset+limit),total:rows.length,revision:nai?naiRevision:1,series_options:['Series A','Series B'],...(cos?{series_counts:{'Series A':37,'Series B':37}}:{})}}));return;
    }
    if(url.pathname==='/api/selfie-identity-thumbnails'||url.pathname==='/api/selfie-reference') {
      identityCalls.push(url.pathname+url.search);
      const data=url.pathname.endsWith('thumbnails')?{items:[{slot:1,data_url:'data:image/png;base64,'+previewData}]}:{has_image:true,image:'data:image/png;base64,'+previewData};
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data}));return;
    }
    if(url.pathname==='/api/proxies/test'||url.pathname==='/api/proxies/quality-check') {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{success:true,http_status:200,latency_ms:45,ip_address:'192.0.2.10',quality_grade:'A',quality_score:95,ok_count:1,total:1,results:[{label:'Fixture',http_status:200,reachable:true,latency_ms:45}]}}));return;
    }
    if(url.pathname==='/api/selfie-identity'&&request.method==='POST') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      const payload=JSON.parse(Buffer.concat(chunks));
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{identity_mode:payload.identity_mode,image_pool:[],persona_pool:[],pool_limit:3}}));return;
    }
    if(url.pathname==='/api/studio/sessions/canvas-fixture/canvas'&&request.method==='POST') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      const payload=JSON.parse(Buffer.concat(chunks));nodeWrites.push(payload);
      for(const update of payload.nodes||[]) {
        const node=fixtureCanvas.nodes.find(node=>node.id===update.id);
        if(!node)continue;
        if(update.image||update.image_path)node.result={media_path:update.image_path||'node-upload.png',thumbnail_path:update.image_path||'node-upload.png'};
        if(update.params)node.params=update.params;
        if(update.extra_refs)node.extra_refs=update.extra_refs.map(item=>item.image?{id:item.id,image_path:'extra-upload.png',source:'upload'}:item);
      }
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:fixtureCanvas}));return;
    }
    if(url.pathname==='/api/assets') {
      assetCalls.push(url.pathname);
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:assetRows,total:assetRows.length,filtered:assetRows.length}));return;
    }
    if(url.pathname==='/api/assets/tags'||url.pathname==='/api/assets/collections') {
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:[]}));return;
    }
    if(url.pathname==='/api/cache-image-thumbnail'||url.pathname==='/api/cache-image-preview') {
      assetCalls.push(url.pathname);
      mediaCalls.push({endpoint:url.pathname,path:url.searchParams.get('path')});
      const imagePath=url.searchParams.get('path')||'';
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:imagePath.startsWith('missing-')
        ? {available:false,message:'图片已清理'}
        : {available:true,mime_type:'image/png',data_url:galleryPreviews[imagePath]||'data:image/png;base64,'+previewData}}));return;
    }
    if(url.pathname==='/api/test-image-channel/preview') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      previewWrites.push(JSON.parse(Buffer.concat(chunks)));
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:{preview:true,prompt:'composed preview prompt',reference_count:0,variation_enabled:false,variations:[],request:{}}}));return;
    }
    if(url.pathname==='/api/test-image-channel/tasks') {
      const chunks=[];for await(const chunk of request)chunks.push(chunk);
      testWrites.push(JSON.parse(Buffer.concat(chunks)));
      response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:{task_id:task.task_id}}));return;
    }
    if(url.pathname==='/api/records') {
      recordCalls.push({path:url.pathname,known:url.searchParams.has('known_records')});
      const known=JSON.parse(url.searchParams.get('known_records')||'{}');
      const offset=Number(url.searchParams.get('offset')||0),limit=Number(url.searchParams.get('limit')||30);
      const rows=recordRows.slice(offset,offset+limit);
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:rows.filter(row=>known[row.id]!=='v1'),total:recordRows.length,filtered:recordRows.length,offset,limit,
        page_ids:rows.map(row=>row.id),record_revisions:Object.fromEntries(rows.map(row=>[row.id,'v1']))}));return;
    }
    if(url.pathname.startsWith('/api/records/')) {
      const field=url.searchParams.get('field');
      recordCalls.push({path:url.pathname,field,view:url.searchParams.get('view')});
      response.setHeader('Content-Type','application/json');
      response.end(JSON.stringify({success:true,data:field?{[field]:recordFields[field]}:recordFixture(url.pathname.split('/').at(-1),{generated_image_paths:['record-output.png'],request_image_paths:['record-input.png']})}));return;
    }
    if(url.pathname==='/api/config'&&request.method==='POST') {
      try {
        const chunks=[];
        for await(const chunk of request)chunks.push(chunk);
        const {config:patch}=JSON.parse(Buffer.concat(chunks));
        if(failConfigWrite) {
          response.writeHead(500,{'Content-Type':'application/json'}).end(JSON.stringify({success:false,message:'fixture save failure'}));return;
        }
        configWrites.push(patch);
        persistedConfig=mergeFixtureConfig(persistedConfig,patch);
        for(const rows of [persistedConfig.image_channels,persistedConfig.audit_channels]) {
          const seen=new Set();
          for(const row of rows||[]) {
            if(row.id&&seen.has(row.id))row.id='fixture-copy-'+configWrites.length+'-'+seen.size;
            if(row.id)seen.add(row.id);
          }
        }
        response.setHeader('Content-Type','application/json');response.end(JSON.stringify({success:true,data:persistedConfig}));return;
      } catch {
        response.writeHead(400).end();return;
      }
    }
    response.statusCode=404;response.end();
  });
  server.listen(0,'127.0.0.1');await once(server,'listening');
  let browser,cdp;
  try {
    const port=await freePort();
    browser=spawn(findChromium(),['--headless=new','--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--disable-site-isolation-trials',
      '--remote-allow-origins=*',`--remote-debugging-port=${port}`,`--user-data-dir=${profile}`,'about:blank'],{stdio:'ignore'});
    cdp=new CdpSession(await waitForCdp(port,15000),15000);
    await cdp.send('Page.enable');await cdp.send('Runtime.enable');
    let contextId;const exceptions=[];
    cdp.on('Runtime.executionContextCreated',({context})=>{if(context.auxData?.isDefault)contextId=context.id;});
    cdp.on('Runtime.exceptionThrown',event=>exceptions.push(event.exceptionDetails?.exception?.description||event.exceptionDetails?.text));
    const evaluate=async expression=>{
      const result=await cdp.send('Runtime.evaluate',{expression,contextId,awaitPromise:true,returnByValue:true,userGesture:true});
      if(result.exceptionDetails)throw new Error(result.exceptionDetails.exception?.description||'browser exception');
      return result.result?.value;
    };
    const until=async expression=>{
      for(let i=0;i<100;i++){if(await evaluate(expression))return;await new Promise(resolve=>setTimeout(resolve,30));}
      const shot=await cdp.send('Page.captureScreenshot',{format:'png'});
      fs.writeFileSync(path.join(output,'timeout.png'),Buffer.from(shot.data,'base64'));
      throw new Error('Timed out: '+expression);
    };
    const click=async (selector,block='center',touch=false)=>{
      await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();");
      const point=await evaluate(`(async()=>{const el=document.querySelector(${JSON.stringify(selector)});el.scrollIntoView({block:${JSON.stringify(block)}});await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));const r=el.getBoundingClientRect();const x=r.x+r.width/2,y=r.y+r.height/2;const hit=document.elementFromPoint(x,y);if(!hit||!(el.contains(hit)||hit.contains(el)))throw new Error('Click target obstructed: '+${JSON.stringify(selector)}+' by '+hit?.outerHTML.slice(0,300));return {x,y};})()`);
      const frame=await cdp.send('Runtime.evaluate',{expression:"(()=>{const r=document.querySelector('iframe')?.getBoundingClientRect();return r?{x:r.x,y:r.y}:{x:0,y:0};})()",returnByValue:true});
      point.x+=frame.result.value.x;point.y+=frame.result.value.y;
      if(touch) {
        await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{...point,id:1}]});
        await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
      } else {
        await cdp.send('Input.dispatchMouseEvent',{type:'mousePressed',...point,button:'left',clickCount:1});
        await cdp.send('Input.dispatchMouseEvent',{type:'mouseReleased',...point,button:'left',clickCount:1});
      }
    };
    const screenshot=async name=>{
      const shot=await cdp.send('Page.captureScreenshot',{format:'png'});
      fs.writeFileSync(path.join(output,name+'.png'),Buffer.from(shot.data,'base64'));
    };
    const check=async (label,expression)=>{
      const result=await evaluate(expression);
      if(result!==true)failures.push({label,result});
    };
    const modalFits=id=>`(()=>{const modal=$('${id}').querySelector('.modal'),body=modal.querySelector('.modal-body'),r=modal.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth+1&&r.top>=0&&r.bottom<=innerHeight+1&&body.scrollWidth<=body.clientWidth+1;})()`;
    const catalogLayoutFits=panelId=>`(()=>{
      const panel=$('${panelId}'),controls=panel.querySelector('.catalog-picker-controls'),list=panel.querySelector('.catalog-picker-items'),pager=panel.querySelector('.catalog-pager');
      const c=controls.getBoundingClientRect(),l=list.getBoundingClientRect(),filter=controls.querySelector('label').getBoundingClientRect();
      if(c.bottom>l.top||filter.width<c.width-1||l.height<=0||list.scrollWidth>list.clientWidth+1)return false;
      if([...list.querySelectorAll('.preset-chip')].some(button=>button.getBoundingClientRect().height>90||button.scrollWidth>button.clientWidth+1))return false;
      if(pager){const p=pager.getBoundingClientRect(),body=panel.parentElement.getBoundingClientRect();if(l.bottom>p.top||p.bottom>body.bottom+1||p.right>body.right+1)return false;}
      return true;
    })()`;
    const galleryFits=id=>`(()=>{
      const grid=$('${id}').querySelector('.studio-gallery-grid'),cells=[...grid.children],images=cells.map(cell=>cell.querySelector('img'));
      return getComputedStyle(grid).gridTemplateColumns.trim().split(/\\s+/).length===3&&cells.length===3
        &&cells.every(cell=>Math.abs(cell.getBoundingClientRect().top-cells[0].getBoundingClientRect().top)<1)
        &&images.every(image=>image.naturalWidth>0&&getComputedStyle(image).objectFit==='cover'
          &&Math.abs(image.parentElement.getBoundingClientRect().width/image.parentElement.getBoundingClientRect().height-.75)<.02)
        &&images[1].naturalWidth/images[1].naturalHeight===9/16&&images[2].naturalWidth/images[2].naturalHeight===16/9
        &&grid.scrollWidth<=grid.clientWidth+1;
    })()`;
    const filtersFit=id=>`(()=>{
      const grid=$('${id}').closest('.dashboard-filter-grid');
      if(getComputedStyle(grid).gridTemplateColumns.trim().split(/\\s+/).length!==2)return false;
      const controls=[...grid.querySelectorAll('input, select')].filter(control=>
        control.getClientRects().length>0&&getComputedStyle(control).visibility==='visible');
      return controls.length>0&&controls.every(control=>{
        const field=control.parentElement.getBoundingClientRect(),box=control.getBoundingClientRect();
        const full=control.parentElement.classList.contains('filter-full');
        if(full&&Math.abs(field.width-grid.getBoundingClientRect().width)>1)return false;
        if(control.tagName==='INPUT'&&!full)return false;
        if(!full&&field.width>grid.getBoundingClientRect().width/2)return false;
        return box.width>0&&box.left>=field.left&&box.right<=field.right+1&&field.right<=innerWidth+1;
      });
    })()`;
    const tabsMatch=selector=>`(()=>{
      const buttons=[...document.querySelector(${JSON.stringify(selector)}).querySelectorAll(':scope > button')];
      return buttons.filter(button=>button.classList.contains('active')).length===1&&buttons.every(button=>{
        const active=button.classList.contains('active'),style=getComputedStyle(button);
        return style.backgroundColor==='rgb(255, 255, 255)'
          &&(!active||style.borderColor==='rgb(37, 99, 235)')
          &&style.color===(active?'rgb(37, 99, 235)':'rgb(26, 27, 39)')
          &&button.getAttribute('aria-selected')===String(active)&&button.tabIndex===(active?0:-1)
          &&button.scrollWidth<=button.clientWidth+1;
      });
    })()`;
    for(const embedded of [false,true])for(const [width,height] of [[1280,900],[390,844],[320,568]]) {
      const label=`${embedded?'embedded':'standalone'}-${width}`;contextId=undefined;
      naiArtists.clear();naiRevision=1;failNaiWrite=false;
      persistedConfig={};
      await cdp.send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:width<500});
      await cdp.send('Page.navigate',{url:`http://127.0.0.1:${server.address().port}/${embedded?'host':'fixture'}`});
      await new Promise(resolve=>setTimeout(resolve,350));await until("typeof navigateToTab==='function'");
      if(!galleryPreviews['gallery-portrait.png']) galleryPreviews=await evaluate(`(async()=>{
        const image=new Image();image.src='data:image/png;base64,${previewData}';await image.decode();
        const resize=(width,height)=>{const canvas=document.createElement('canvas');canvas.width=width;canvas.height=height;canvas.getContext('2d').drawImage(image,0,0,width,height);return canvas.toDataURL('image/png');};
        return {'gallery-portrait.png':resize(90,160),'gallery-landscape.png':resize(160,90)};
      })()`);
      if(embedded) {
        await check(label+' embedded login stays hidden',`document.documentElement.classList.contains('embedded-dashboard')&&getComputedStyle($('loginPage')).display==='none'`);
        await evaluate("document.documentElement.classList.add('embedded-dashboard-ready');");
      }
      await check(label+' schedule toggle stays disabled before config loads',"$('scheduleInjectIntoChat').disabled&&$('scheduleInjectIntoChat').checked");
      await evaluate('CONFIG={};fillForms();');
      if(imageGeometryFocus) {
        await evaluate(`CONFIG=${JSON.stringify(config)};CONFIG.image={default_aspect_ratio:'原比例',default_resolution:'8K',nai_size:'512x512'};fillForms();navigateToTab('image');`);
        await check(label+' original ratio and 8K reload without losing NAI size',"$('defaultAspect').value==='原比例'&&$('defaultResolution').value==='8K'&&$('testResolution').value==='8K'&&$('naiSize').value==='512x512'");
        await check(label+' output settings stay within viewport',filtersFit('defaultAspect'));
        await screenshot(label+'-image-geometry');
        await evaluate("$('defaultAspect').value='自动';$('defaultResolution').value='自动';collectForms();fillForms();");
        await check(label+' automatic choices preserve independent NAI size',"$('defaultAspect').value==='自动'&&$('defaultResolution').value==='自动'&&CONFIG.image.nai_size==='512x512'");
        await evaluate("navigateToTab('test');");
        await check(label+' non-NAI test displays global canvas controls',"$('testAspect').getClientRects().length>0&&$('testResolution').getClientRects().length>0&&$('testNaiSize').getClientRects().length===0");
        await evaluate("window.geometryChannel=CONFIG.image_channels.find(ch=>ch.name===$('testChannel').value);geometryChannel.model_provider_types={[$('testModel').value]:'novelai'};syncTestImageSettings();");
        await check(label+' NAI test displays only four supported sizes',"$('testAspect').getClientRects().length===0&&$('testResolution').getClientRects().length===0&&$('testNaiSize').value==='512x512'&&JSON.stringify([...$('testNaiSize').options].map(o=>o.value).sort())===JSON.stringify(['1024x1024','1216x832','512x512','832x1216'])");
        await check(label+' NAI controls stay within viewport',filtersFit('testChannel'));
        await screenshot(label+'-nai-geometry');
        console.log(`[content-smoke] ${label}: image geometry and independent NAI settings passed`);
        continue;
      }
      if(naiPromptFocus) {
        await evaluate("navigateToTab('presets');");
        await until("PRESET_KIND==='image'&&PRESET_MANAGE_ROWS.length===30");
        await evaluate("window.presetButtonPositions=[...document.querySelectorAll('#presetManagerTabs button,.preset-manager-file-actions button')].map(button=>{const r=button.getBoundingClientRect();return [r.x+scrollX,r.y+scrollY,r.width,r.height];});");
        const requestsBefore=naiPromptCalls.length;
        for(const [kind,loaded] of [
          ['Cos',"COS_MANAGE_ROWS.length===30"],['Random',"RANDOM_PROMPT_ROWS.length===1"],
          ['NaiPrompts',"NAI_PROMPT_ROWS.length===30"],['Nai',"PRESET_MANAGE_ROWS.length===30"],['Image',"PRESET_MANAGE_ROWS.length===30"],
        ]) {
          await click('#presetKind'+kind);
          await until(loaded);
          await check(label+' stable preset navigation '+kind,"[...document.querySelectorAll('#presetManagerTabs button,.preset-manager-file-actions button')].every((button,index)=>{const r=button.getBoundingClientRect();return [r.x+scrollX,r.y+scrollY,r.width,r.height].every((v,j)=>Math.abs(v-presetButtonPositions[index][j])<1);})");
          await check(label+' preset tab selection '+kind,tabsMatch('#presetManagerTabs'));
          const packKey={Cos:'Cos',Random:'Random',NaiPrompts:'NaiSfw'}[kind];
          if(packKey) {
            await until(`$('promptPack${packKey}Status').textContent.includes('已安装')`);
            await check(label+' prompt pack status visible '+kind,`!$('promptPack${packKey}Download').hidden===false`);
            await check(label+' installed external pack permits removal '+kind,`$('promptPack${packKey}Download').hidden&&$('promptPack${packKey}Cancel').hidden&&!$('promptPack${packKey}Delete').hidden`);
          }
          if(kind==='NaiPrompts') {
            await until("$('promptPackAnimaCharactersStatus').textContent.includes('已安装')");
            await check(label+' installed external anima pack permits removal',"$('promptPackAnimaCharactersDownload').hidden&&$('promptPackAnimaCharactersCancel').hidden&&!$('promptPackAnimaCharactersDelete').hidden");
          }
          if(kind==='Cos') {
            const cosLabelsFit="[...$('presetCosManagerSeries').options].slice(1).every(option=>option.text===option.value+'（37）')";
            await check(label+' COS series labels include full catalog counts',cosLabelsFit);
            await click('#presetCosManagerPager [data-manager-page="1"]');
            await until("PRESET_MANAGER_PAGES.cos===2&&COS_MANAGE_ROWS[0]?.id==='fixture-30'");
            await check(label+' COS series counts survive pagination',cosLabelsFit);
            await click('#presetCosManagerSeries');
            await check(label+' COS styled filter shows counts',"$('selectPickerOptions').textContent.includes('Series A（37）')&&$('selectPickerOptions').textContent.includes('Series B（37）')");
            await screenshot(label+'-cos-series-counts');
            await click('#selectPickerOptions [data-select-index="1"]');
            await until("PRESET_MANAGER_PAGES.cos===1&&PRESET_MANAGER_TOTALS.cos===37");
            await evaluate("$('presetCosManagerSearch').value='COS 02';$('presetCosManagerSearch').dispatchEvent(new Event('input',{bubbles:true}));");
            await until("PRESET_MANAGER_TOTALS.cos===1&&COS_MANAGE_ROWS[0]?.id==='fixture-2'");
            await check(label+' COS search keeps selected series and full counts',"$('presetCosManagerSeries').value==='Series A'&&"+cosLabelsFit);
            await evaluate("openCatalogPicker('cos','testPrompt','testCosBtn');");
            await until("catalogPickerState('catalogCosPanel').loaded&&!PICKER_LOADING.has('catalogCosPanel')");
            await check(label+' COS picker shares series count labels',"[...$('catalogCosPanel').querySelector('[data-picker-filter]').options].slice(1).every(option=>option.text===option.value+'（37）')");
            await click('#catalogPickerClose');
          }
        }
        assert.equal(naiPromptCalls.length-requestsBefore,2,'NAI initial view fetches only metadata and one bounded page');
        await click('#presetKindNaiPrompts');
        await until("$('presetNaiPromptList').getAttribute('aria-busy')==='false'");
        await check(label+' NAI view alone is visible',"!$('presetNaiPromptManager').hidden&&$('presetPromptManager').hidden&&$('presetRandomManager').hidden&&$('presetCosManager').hidden&&getComputedStyle($('presetImportBtn')).visibility==='hidden'&&getComputedStyle($('presetExportBtn')).visibility==='hidden'");
        await check(label+' NAI controls and text fit',"document.documentElement.scrollWidth<=innerWidth+1&&[...document.querySelectorAll('#presetManagerTabs button,.preset-manager-file-actions button,#presetNaiPromptList button,.nai-prompt-controls input')].every(el=>el.scrollWidth<=el.clientWidth+1)&&[...$('presetNaiPromptList').querySelectorAll('.pill')].every(el=>el.getBoundingClientRect().right<=innerWidth+1)");
        await evaluate("window.scrollTo(0,0);");
        await screenshot(label+'-nai-prompt-list');
        await check(label+' NAI pool switch visible',"!$('presetNaiPromptPool').hidden&&$('presetNaiPromptPool').value==='sfw'&&$('presetNaiNsfwDownload').hidden===false&&$('presetNaiNsfwDelete').hidden===true&&$('presetNaiNsfwCancel').hidden===true");
        await click('#presetNaiPromptPager [data-manager-page="1"]');
        await until("PRESET_MANAGER_PAGES.naiPrompts===2&&NAI_PROMPT_ROWS[0]?.id==='nai-recipe-30'");
        await evaluate("$('presetNaiPromptModel').value='nai5';$('presetNaiPromptModel').dispatchEvent(new Event('change',{bubbles:true}));");
        await until("PRESET_MANAGER_PAGES.naiPrompts===1&&PRESET_MANAGER_TOTALS.naiPrompts===30&&NAI_PROMPT_ROWS.every(row=>row.model==='nai5')");
        await evaluate("$('presetNaiPromptCategory').value='maid';$('presetNaiPromptCategory').dispatchEvent(new Event('change',{bubbles:true}));");
        await until("PRESET_MANAGER_TOTALS.naiPrompts===15&&NAI_PROMPT_ROWS.every(row=>row.categories.includes('maid'))");
        await evaluate("$('presetNaiPromptSearch').value='no-match';$('presetNaiPromptSearch').dispatchEvent(new Event('input',{bubbles:true}));");
        await until("PRESET_MANAGER_TOTALS.naiPrompts===0&&$('presetNaiPromptList').textContent.includes('没有匹配')");
        await evaluate("schedulePresetManagerSearch('naiPrompts','');");
        await until("PRESET_MANAGER_TOTALS.naiPrompts===15");
        await click('[data-nai-prompt-detail="0"]');
        await until("NAI_PROMPT_DETAIL!==null");
        await check(label+' NAI detail includes complete weighted recipe',"$('naiPromptText').value.includes('1.2::maid, full body::')&&$('naiPromptText').value.includes('负向提示词：')&&$('naiPromptText').value.includes('角色 1 负向：')&&$('naiPromptText').value.includes('extra fingers')");
        await check(label+' NAI detail modal fits',modalFits('naiPromptModal'));
        await screenshot(label+'-nai-prompt-detail');
        await evaluate("window.savedCopyText=copyTextToClipboard;window.copiedNaiText='';copyTextToClipboard=async text=>{window.copiedNaiText=text;};");
        await click('#naiPromptCopy');
        await check(label+' NAI copy is complete',"copiedNaiText===$('naiPromptText').value");
        await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
        await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
        await check(label+' NAI Escape restores focus',"!$('naiPromptModal').classList.contains('show')&&document.activeElement===$('presetNaiPromptList').querySelector('[data-nai-prompt-detail=\"0\"]')");
        await evaluate("copyTextToClipboard=savedCopyText;PRESET_MANAGER_QUERIES.naiPrompts='error';loadManagedNaiPrompts();");
        await until("$('presetManagerStatus').textContent.includes('NAI fixture read failed')");
        await check(label+' NAI error allows retry',"!!$('presetNaiPromptList').querySelector('[data-nai-prompt-retry]')");
        await evaluate("PRESET_MANAGER_QUERIES.naiPrompts='';");
        await click('[data-nai-prompt-retry]');
        await until("PRESET_MANAGER_TOTALS.naiPrompts===15");
        await evaluate("PRESET_MANAGER_QUERIES.naiPrompts='slow';loadManagedNaiPrompts();");
        await new Promise(resolve=>setTimeout(resolve,60));
        await click('#presetKindImage');
        await new Promise(resolve=>setTimeout(resolve,350));
        await check(label+' late NAI pages cannot switch current view',"PRESET_KIND==='image'&&!$('presetPromptManager').hidden&&$('presetNaiPromptManager').hidden");
        await evaluate("$('presetKindNaiPrompts').focus();");
        await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'End',code:'End'});
        await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'End',code:'End'});
        await until("PRESET_KIND==='nai'");
        await check(label+' preset keyboard tabs work',"document.activeElement===$('presetKindNai')");
        continue;
      }
      if(markdownFocus) {
        await evaluate("navigateToTab('base');loadConfig(true);");
        await until('!CONFIG_LOAD_REQUEST');
        await check(label+' QQ Markdown defaults on',"$('qqOfficialMarkdownEnabled').checked&&CONFIG.image.qq_official_markdown===true");
        await evaluate("collectForms();rememberConfigServerSnapshot(CONFIG);setupAutoSave();checkHealth();");
        await until("$('health').textContent.includes('QQ 官方 (qq-main) · 已连接')");
        await check(label+' adapter names states IDs and separate rows render',"$('health').textContent.includes('QQ / OneBot (onebot-main) · 已停止')&&$('health').textContent.includes('Telegram (<instance>) · 连接异常')&&!$('health').querySelector('instance')&&$('health').querySelectorAll('.health-adapter-row').length===3&&[...$('health').querySelectorAll('.health-adapter-row')].every(row=>getComputedStyle(row).display==='block')");
        await check(label+' switch and health text fit',`(()=>{
          const header=document.querySelector('.health-header'),toggle=$('qqOfficialMarkdownEnabled').closest('label'),pill=$('healthPill');
          const a=toggle.getBoundingClientRect(),b=pill.getBoundingClientRect();
          return header.scrollWidth<=header.clientWidth+1&&toggle.scrollWidth<=toggle.clientWidth+1
            &&(a.right<=b.left||a.bottom<=b.top||b.bottom<=a.top)
            &&document.documentElement.scrollWidth<=innerWidth+1;
        })()`);
        const writesBefore=configWrites.length;
        await click('#qqOfficialMarkdownEnabled');
        await until("CONFIG_SERVER_SNAPSHOT?.image?.qq_official_markdown===false");
        assert.equal(configWrites.length,writesBefore+1);
        assert.deepEqual(Object.keys(configWrites.at(-1)),['image']);
        assert.equal(persistedConfig.image.qq_official_markdown,false);
        failConfigWrite=true;
        await click('#qqOfficialMarkdownEnabled');
        await until("!$('qqOfficialMarkdownEnabled').checked&&CONFIG.image.qq_official_markdown===false");
        failConfigWrite=false;
        await check(label+' failed save restores disabled switch',"!$('qqOfficialMarkdownEnabled').checked");
        healthPlatforms=[];
        await evaluate('checkHealth()');
        await check(label+' missing adapters render empty state',"$('health').textContent.includes('暂无适配器')");
        healthPlatforms=platformFixtures;
        contextId=undefined;
        await cdp.send('Page.navigate',{url:`http://127.0.0.1:${server.address().port}/${embedded?'host':'fixture'}`});
        await new Promise(resolve=>setTimeout(resolve,350));
        await until("typeof loadConfig==='function'");
        if(embedded)await evaluate("document.documentElement.classList.add('embedded-dashboard-ready');");
        await evaluate("(async()=>{await loadConfig(true);navigateToTab('base');await checkHealth();})()");
        await check(label+' disabled switch survives a page reload',"!$('qqOfficialMarkdownEnabled').checked&&CONFIG.image.qq_official_markdown===false");
        await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();document.querySelector('.health-header').scrollIntoView({block:'center'});");
        await screenshot(label+'-qq-markdown');
        console.log(`[content-smoke] ${label}: QQ Markdown defaults, autosave, rollback, reload and adapter status passed`);
        continue;
      }
      await check(label+' sidebar includes independent model channels',`JSON.stringify([...document.querySelectorAll('#pageNav [data-tab]')].map(button=>button.dataset.tab))===JSON.stringify(['base','test','monitor','assets','studio','presets','channels','configuration'])&&!document.querySelector('#configurationNav [data-config-tab="channels"]')`);
      await evaluate("navigateToTab('configuration');");
      await check(label+' configuration opens groups first',"$('groups').classList.contains('active')&&!$('configurationHeader').hidden");
      await check(label+' configuration uses glass background',"getComputedStyle($('configurationHeader')).backdropFilter.includes('blur')");
      await evaluate("setConfigurationNavigation(true);window.configurationContentBounds=$('groups').getBoundingClientRect().toJSON();");
      await click('#configurationToggle > span');
      await check(label+' clicking configuration text toggles the entire heading',"!$('configurationNav').hidden&&$('configurationToggle').getBoundingClientRect().width>=$('configurationHeader').clientWidth-1");
      await check(label+' configuration overlays content without moving or resizing it',"(()=>{const r=$('groups').getBoundingClientRect(),nav=$('configurationNav').getBoundingClientRect(),button=$('configurationGroups'),b=button.getBoundingClientRect();return r.top===configurationContentBounds.top&&r.width===configurationContentBounds.width&&nav.bottom>r.top&&button.contains(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2));})()");
      await check(label+' configuration has an opaque frosted surface',"['configurationHeader','configurationNav'].every(id=>{const style=getComputedStyle($(id));return style.backdropFilter.includes('blur')&&style.backgroundColor==='rgb(232, 238, 242)';})");
      if(width<=390) await check(label+' configuration wraps into multiple rows',"$('configurationBackup').getBoundingClientRect().top>$('configurationGroups').getBoundingClientRect().top");
      await click('#configurationToggle');
      await check(label+' configuration collapses without switching page',"$('configurationNav').hidden&&$('configurationToggle').getAttribute('aria-expanded')==='false'&&$('groups').classList.contains('active')");
      await click('#configurationToggle');
      for(const target of ['groups','proxies','image','selfie','audit','raw','backup']) {
        await click(`#configurationNav [data-config-tab="${target}"]`);
        await check(label+' configuration selects '+target,`$('${target}').classList.contains('active')&&document.querySelectorAll('main.app-shell > section.active').length===1&&document.querySelector('#pageNav .active').dataset.tab==='configuration'&&!$('configurationHeader').hidden`);
        await check(label+' configuration closes and restores focus after selection '+target,"$('configurationNav').hidden&&document.activeElement===$('configurationToggle')");
        await click('#configurationToggle');
        await check(label+' configuration tabs show one blue selection '+target,tabsMatch('#configurationNav'));
        await check(label+' configuration stays within viewport '+target,"document.documentElement.scrollWidth<=innerWidth+1&&$('configurationNav').getBoundingClientRect().right<=innerWidth+1");
      }
      await evaluate("$('configurationBackup').dispatchEvent(new KeyboardEvent('keydown',{key:'Home',bubbles:true}));");
      await check(label+' configuration Home focuses first tab without closing menu',"!$('configurationNav').hidden&&document.activeElement===$('configurationGroups')");
      await evaluate("$('configurationGroups').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));");
      await check(label+' configuration arrow focuses next tab',"!$('configurationNav').hidden&&document.activeElement===$('configurationProxies')");
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13,nativeVirtualKeyCode:13,text:'\r'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter'});
      await check(label+' configuration keyboard selection closes menu',"$('proxies').classList.contains('active')&&$('configurationNav').hidden&&document.activeElement===$('configurationToggle')");
      await click('#configurationToggle');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await check(label+' Escape closes configuration overlay',"$('configurationNav').hidden&&document.activeElement===$('configurationToggle')");
      await evaluate("navigateToTab('base');");
      await check(label+' workspace hides configuration navigation',"$('configurationHeader').hidden");
      await evaluate("navigateToTab('configuration');");
      await check(label+' configuration restores last selected page',"$('proxies').classList.contains('active')");
      await evaluate("navigateToTab('image');window.previousCooldown=$('rateLimitSeconds').value;$('rateLimitSeconds').value='37';navigateToTab('audit');navigateToTab('base');navigateToTab('configuration');");
      await check(label+' navigation preserves configuration form edits',"$('audit').classList.contains('active')&&$('rateLimitSeconds').value==='37'");
      await evaluate("$('rateLimitSeconds').value=previousCooldown;");
      await evaluate("navigateToTab('base');");
      await click('[data-nav-target="channels"]');
      await check(label+' workspace shortcut opens independent channels page',"$('channels').classList.contains('active')&&$('configurationHeader').hidden&&$('navChannels').classList.contains('active')&&$('navChannels').getAttribute('aria-current')==='page'");
      await evaluate("navigateToTab('configuration');");
      await check(label+' channels navigation preserves last configuration page',"$('audit').classList.contains('active')&&!$('configurationHeader').hidden");
      await check(label+' entering configuration keeps header and menu visible',"window.scrollY===0&&$('configurationHeader').getBoundingClientRect().top>=0");
      await check(label+' scrolling configuration tabs preserves page position',"(()=>{const y=window.scrollY;scrollTabIntoView($('configurationBackup'));scrollTabIntoView($('configurationGroups'));return window.scrollY===y;})()");
      await click('#configurationToggle');
      await screenshot(label+'-configuration');
      await cdp.send('Input.dispatchMouseEvent',{type:'mousePressed',x:width-2,y:2,button:'left',clickCount:1});
      await cdp.send('Input.dispatchMouseEvent',{type:'mouseReleased',x:width-2,y:2,button:'left',clickCount:1});
      await check(label+' clicking outside closes configuration overlay',"$('configurationNav').hidden");
      await evaluate("navigateToTab('channels');");
      await check(label+' auxiliary channels are restored',"!!($('channelTabAudit')&&$('auditChannelList')&&document.querySelector('[data-channel-add=\"audit\"]'))");
      await click('#channelTabAudit');
      await check(label+' auxiliary channel tab hides image priority',"$('channelPaneAudit').classList.contains('active')&&!$('channelPaneImage').classList.contains('active')&&$('imagePriorityBlock').hidden");
      await click('#channelTabImage');
      await check(label+' auxiliary priority is removed',"!$('auditPriorityList')&&!document.querySelector('[data-priority-kind=\"audit\"]')");
      await evaluate("navigateToTab('selfie');");
      for(const view of ['Appearance','Schedule','Wardrobe']) {
        await click('#selfieViewTab'+view);
        await check(label+' identity tabs show one blue selection '+view,tabsMatch('#selfieViewTabs'));
      }
      await evaluate("switchSelfieView('schedule');");
      await until("SELFIE_DAILY_DATA?.schedule?.schedule?.events?.length===4");
      await check(label+' schedule injection defaults on',"$('scheduleInjectIntoChat').checked&&!$('scheduleInjectIntoChat').disabled&&$('scheduleInjectionStatus').textContent==='已接入'");
      const scheduleWrites=configWrites.length;
      await evaluate("collectForms();rememberConfigServerSnapshot(CONFIG);setupAutoSave($('selfieViewSchedule'));$('scheduleInjectIntoChat').checked=false;$('scheduleInjectIntoChat').dispatchEvent(new Event('change'));");
      await check(label+' schedule toggle queues autosave',"$('scheduleInjectionStatus').textContent==='待保存…'&&!!AUTO_SAVE_TIMER");
      await until("CONFIG.schedule?.inject_into_chat===false&&$('scheduleInjectionStatus').textContent==='未接入'");
      assert.equal(configWrites.length,scheduleWrites+1);
      assert.deepEqual(configWrites.at(-1),{schedule:{inject_into_chat:false}});
      await check(label+' schedule switch saves disabled value',"CONFIG.schedule.inject_into_chat===false&&$('scheduleInjectionStatus').textContent==='未接入'");
      failConfigWrite=true;
      await evaluate("(async()=>{$('scheduleInjectIntoChat').checked=true;$('scheduleInjectIntoChat').dispatchEvent(new Event('change'));clearTimeout(AUTO_SAVE_TIMER);await persistConfig(false,'',{quiet:true,patchDomains:['schedule']});})()");
      failConfigWrite=false;
      await check(label+' schedule switch rolls back failed save',"!$('scheduleInjectIntoChat').checked&&CONFIG.schedule.inject_into_chat===false&&$('scheduleInjectionStatus').textContent==='未接入'");
      await evaluate("$('selfieDailySchedule').querySelector('details').open=true;SELFIE_DAILY_CLOCK_AT-=61000;tickSelfieDailyClock();");
      await check(label+' schedule moves to gap and keeps details expanded',"!$('selfieDailySchedule').querySelector('.daily-event.current')&&$('selfieDailySchedule').querySelector('.daily-current-event').textContent.includes('自由时间 / 转场')&&$('selfieDailySchedule').querySelector('.daily-current-event').textContent.includes('上一段安排')&&$('selfieDailySchedule').querySelector('details').open");
      await evaluate("SELFIE_DAILY_CLOCK_AT-=10*60000;tickSelfieDailyClock();");
      await check(label+' schedule advances to next activity locally',"$('selfieDailySchedule').querySelector('.daily-event.current .daily-event-title')?.textContent==='出门散步'");
      await evaluate("applySelfieDailyData({...SELFIE_DAILY_DATA.schedule,now:'2026-11-30T00:00:00+08:00',minute:1440},null);");
      await check(label+' schedule handles next-day midnight and sleepwear',"$('selfieDailySchedule').querySelector('.daily-event.current .daily-event-title')?.textContent==='夜间休息'&&$('selfieDailySchedule').querySelector('.daily-current-event').textContent.includes('睡衣')&&$('selfieDailySchedule').querySelector('.daily-current-event').textContent.includes('次日 00:00')");
      await check(label+' schedule text fits narrow screens',"document.documentElement.scrollWidth<=innerWidth+1&&[...$('selfieDailySchedule').querySelectorAll('.daily-event-field-value,.daily-current-event-title')].every(el=>el.scrollWidth<=el.clientWidth+1)");
      await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();");
      await screenshot(label+'-schedule');
      const beforeRollover=scheduleCalls;
      await evaluate("applySelfieDailyData({...SELFIE_DAILY_DATA.schedule,now:'2026-11-30T05:00:00+08:00',minute:1740},null);tickSelfieDailyClock();");
      await until("!SELFIE_DAILY_ENSURE_REQUEST");
      assert.equal(scheduleCalls,beforeRollover+1,'business-day boundary refreshes once');
      await evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));");
      await check(label+' schedule timer pauses when document hides',"SELFIE_DAILY_TIMER===null");
      const beforeVisible=scheduleCalls;
      await evaluate("delete document.hidden;document.dispatchEvent(new Event('visibilitychange'));");
      await until("!SELFIE_DAILY_ENSURE_REQUEST");
      assert.equal(scheduleCalls,beforeVisible+1,'visible schedule recalibrates server time');
      await evaluate("switchSelfieView('wardrobe');");
      await check(label+' schedule timer stops outside schedule view',"SELFIE_DAILY_TIMER===null");
      await evaluate("switchSelfieView('appearance');");
      persistedConfig.audit_channels=structuredClone(config.audit_channels);
      await evaluate(`CONFIG.audit_channels=${JSON.stringify(config.audit_channels)};refreshModelSelectors();`);
      await evaluate("navigateToTab('audit');");
      await until("FRAMEWORK_MODELS_LOADED&&$('ocrModel').options.length===4");
      await check(label+' auxiliary pickers offer both model sources and current model',"['promptAuditModel','outputAuditModel','ocrModel','reversePromptModel','promptEnModel'].every(id=>$(id).options.length===4&&$(id).options[0].value===''&&$(id).options[1].value==='chat/deepseek-v4.1-flash-1017'&&$(id).options[3].value.startsWith('auxiliary:'))");
      await evaluate("$('ocrModel').value='WorkBuddy/hy4flash-free';refreshFrameworkModels();");
      await until("!FRAMEWORK_MODELS_REQUEST");
      await check(label+' refreshing framework models keeps unsaved selection',"$('ocrModel').value==='WorkBuddy/hy4flash-free'");
      await evaluate("$('ocrModel').add(new Option('legacy/provider','legacy/provider',true,true));refreshFrameworkModelSelectors();");
      await check(label+' unavailable saved model is preserved and labeled',"$('ocrModel').value==='legacy/provider'&&$('ocrModel').selectedOptions[0].textContent.includes('不可用')");
      await evaluate("$('ocrModel').value='';refreshFrameworkModelSelectors();");
      for(const view of ['Review','Recognition','Translation']) {
        await click('#auditViewTab'+view);
        await check(label+' auxiliary tabs show one blue selection '+view,tabsMatch('#auditViewTabs'));
      }
      await evaluate("switchAuditView('review');");
      await screenshot(label+'-framework-audit');
      await evaluate("switchAuditView('recognition');");
      await screenshot(label+'-framework-recognition');
      await click('#reversePromptModel');
      await check(label+' each concrete model has two picker tests',"$('selectPickerOptions').querySelectorAll('[data-model-test]').length===6&&$('selectPickerOptions').querySelectorAll('.select-picker-group').length===2");
      const probeBefore=auxiliaryProbes.length;
      await evaluate("window.probeSelectionBefore=$('reversePromptModel').value;window.probeButton=$('selectPickerOptions').querySelector('[data-model-test=chat]');window.probeRow=probeButton.parentElement;");
      await click('#selectPickerOptions [data-model-test="chat"]');
      await check(label+' model probe stays in picker and has stable pending row',"$('selectPickerModal').classList.contains('show')&&$('reversePromptModel').value===probeSelectionBefore&&probeButton.isConnected&&probeRow===probeButton.parentElement&&probeButton.disabled&&probeRow.querySelector('[data-model-test=vision]').disabled");
      await evaluate("void testAuxiliaryModel(probeButton.dataset.modelId,'chat');refreshFrameworkModelSelectors();");
      await check(label+' unchanged model refresh does not rebuild pending controls',"probeButton.isConnected&&probeButton.disabled");
      await until("!AUXILIARY_MODEL_TEST_PENDING.size");
      assert.equal(auxiliaryProbes.length,probeBefore+1);
      assert.deepEqual(auxiliaryProbes.at(-1),{model_id:'chat/deepseek-v4.1-flash-1017',mode:'chat'});
      await check(label+' probe toast includes elapsed and safely rendered result',"$('toastWrap').textContent.includes('0.90 s')&&$('toastWrap').textContent.includes('hi <img')&&!$('toastWrap').querySelector('img')&&!probeButton.disabled");
      await click('#selectPickerOptions [data-model-test="vision"]');
      await until("!AUXILIARY_MODEL_TEST_PENDING.size");
      assert.deepEqual(auxiliaryProbes.at(-1),{model_id:'chat/deepseek-v4.1-flash-1017',mode:'vision'});
      await check(label+' framework vision result appears without selection change',"$('toastWrap').textContent.includes('Logo: visible')&&$('reversePromptModel').value===probeSelectionBefore");
      await evaluate("window.auxProbe=$('selectPickerOptions').querySelector('[data-model-test=chat][data-model-id^=\"auxiliary:\"]');");
      await click('#selectPickerOptions [data-model-test="chat"][data-model-id^="auxiliary:"]');
      await until("!AUXILIARY_MODEL_TEST_PENDING.size");
      assert.equal(auxiliaryProbes.at(-1).model_id,'auxiliary:aux-one/'+encodeURIComponent('auxiliary-vision-'.repeat(8)));
      failAuxiliaryProbe=true;
      await click('#selectPickerOptions [data-model-test="vision"][data-model-id^="auxiliary:"]');
      await until("!AUXILIARY_MODEL_TEST_PENDING.size");
      failAuxiliaryProbe=false;
      await check(label+' failed auxiliary probe reports error and restores controls',"$('toastWrap').textContent.includes('fixture upstream failed')&&!auxProbe.disabled&&$('selectPickerModal').classList.contains('show')");
      await evaluate("$('toastWrap').replaceChildren();");
      await check(label+' model picker text and icons fit',"[...$('selectPickerOptions').querySelectorAll('.select-picker-model-row')].every(row=>row.scrollWidth<=row.clientWidth+1&&[...row.querySelectorAll('button')].every(button=>button.getBoundingClientRect().right<=row.getBoundingClientRect().right+1))");
      await screenshot(label+'-auxiliary-model-picker');
      await click('#selectPickerClose');
      await evaluate("navigateToTab('channels');");
      await click('[data-channel-add="audit"]');
      await check(label+' auxiliary editor has only chat protocols and no image controls',"EDITING_CHANNEL_KIND==='audit'&&$('modalProvider').options.length===2&&$('modalProvider').value==='openai_chat'&&$('modalConcurrencyLimit').closest('div').hidden&&!$('enabledModels').querySelector('.model-edit')");
      await evaluate("$('modalChannelName').value='Probe auxiliary';$('modalApiKey').value='fixture-key';$('modalBaseUrl').value='https://auxiliary.test/v1';$('manualModel').value='chat-helper';");
      await click('#manualAdd');
      await click('#modalSave');
      await until("!CHANNEL_MODAL_SAVING&&CONFIG.audit_channels.length===2");
      assert.deepEqual(Object.keys(configWrites.at(-1)),['audit_channels']);
      await check(label+' auxiliary channel saves enabled chat model',"CONFIG.audit_channels[1].enabled_models[0]==='chat-helper'&&CONFIG.audit_channels[1].enabled!==false&&$('channelModalTitle').textContent==='编辑辅助渠道'");
      await click('#channelModalCloseButton');
      await evaluate("(async()=>{window.auxOriginalId=CONFIG.audit_channels[1].id;await duplicateChannel(1,'audit');})()");
      await check(label+' auxiliary copies have a new stable id',"CONFIG.audit_channels.length===3&&CONFIG.audit_channels[2].id!==auxOriginalId");
      await evaluate("removeChannel(2,'audit');removeChannel(2,'audit');");
      await until("CONFIG.audit_channels.length===2");
      await evaluate("removeChannel(1,'audit');removeChannel(1,'audit');");
      await until("CONFIG.audit_channels.length===1");
      await evaluate("PERSIST_TAIL");
      await evaluate("switchChannelView('image');navigateToTab('audit');");
      await evaluate("switchAuditView('review');");
      await evaluate("navigateToTab('presets');");
      await evaluate("clearPickerCache('nai');");
      for(const kind of ['Image','Cos','Nai']) {
        await click('#presetKind'+kind);
        await check(label+' preset tabs show one blue selection '+kind,tabsMatch('#presetManagerTabs'));
      }
      await until("PRESET_KIND==='nai'&&$('presetManagerList').querySelectorAll('[data-nai-artist-toggle]').length===30");
      await check(label+' NAI artists start disabled',"[...$('presetManagerList').querySelectorAll('[data-nai-artist-toggle]')].every(button=>button.textContent==='启用'&&button.getAttribute('aria-pressed')==='false')");
      await evaluate("window.naiRowsBefore=[...$('presetManagerList').children];window.naiPromptBefore=$('presetManagerList').querySelector('.preset-manager-prompt');naiPromptBefore.scrollTop=40;window.naiPromptScrollBefore=naiPromptBefore.scrollTop;");
      for(const index of [0,1]) {
        await click(`[data-nai-artist-toggle="${index}"]`);
        await until(`!NAI_ARTIST_TOGGLE_PENDING&&$('presetManagerList').querySelector('[data-nai-artist-toggle="${index}"]').getAttribute('aria-pressed')==='true'`);
      }
      await check(label+' multiple NAI artists can be enabled',"PRESET_MANAGE_ROWS.filter(row=>row.enabled).length===2&&[...$('presetManagerList').querySelectorAll('[aria-pressed=\"true\"]')].every(button=>button.textContent==='取消启用')");
      await check(label+' NAI toggles preserve list nodes and prompt scroll',"naiPromptScrollBefore>0&&naiRowsBefore.every((row,index)=>row===$('presetManagerList').children[index])&&naiPromptBefore===$('presetManagerList').querySelector('.preset-manager-prompt')&&naiPromptBefore.scrollTop===naiPromptScrollBefore");
      await check(label+' NAI action buttons share stable dimensions',"[...$('presetManagerList').querySelectorAll('.preset-manager-actions')].every(actions=>{const sizes=[...actions.querySelectorAll('button')].map(button=>button.getBoundingClientRect());return sizes.every(size=>Math.abs(size.width-sizes[0].width)<1&&Math.abs(size.height-sizes[0].height)<1);})");
      await check(label+' NAI buttons and text fit',"document.documentElement.scrollWidth<=innerWidth+1&&[...$('presetManagerList').querySelectorAll('.preset-manager-actions button')].every(button=>button.scrollWidth<=button.clientWidth+1&&button.getBoundingClientRect().right<=innerWidth+1)");
      await screenshot(label+'-nai-artist-toggles');
      await evaluate("switchPresetKind('cos');");
      await evaluate("switchPresetKind('nai');");
      await until("PRESET_KIND==='nai'&&PRESET_MANAGE_ROWS.filter(row=>row.enabled).length===2");
      failNaiWrite=true;
      await evaluate("window.naiFailedRowsBefore=[...$('presetManagerList').children];");
      await click('[data-nai-artist-toggle="2"]');
      await until("!NAI_ARTIST_TOGGLE_PENDING&&$('presetManagerList').querySelector('[data-nai-artist-toggle=\"2\"]')&&!$('presetManagerList').querySelector('[data-nai-artist-toggle=\"2\"]').disabled");
      await check(label+' failed NAI toggle retains saved state',"PRESET_MANAGE_ROWS.filter(row=>row.enabled).length===2&&$('presetManagerList').querySelector('[data-nai-artist-toggle=\"2\"]').getAttribute('aria-pressed')==='false'");
      await check(label+' failed NAI toggle preserves existing rows',"naiFailedRowsBefore.every((row,index)=>row===$('presetManagerList').children[index])");
      for(const index of [0,1]) {
        await click(`[data-nai-artist-toggle="${index}"]`);
        await until(`!NAI_ARTIST_TOGGLE_PENDING&&$('presetManagerList').querySelector('[data-nai-artist-toggle="${index}"]').getAttribute('aria-pressed')==='false'`);
      }
      await check(label+' all NAI artists may be disabled',"PRESET_MANAGE_ROWS.every(row=>!row.enabled)");
      await evaluate("switchPresetKind('image');");
      await evaluate("navigateToTab('image');");
      await evaluate('window.scrollTo(0,0);');
      await until("$('sidebarLogoMenu').hidden");
      if(width<=1180) {
        await check(label+' original menu is visible at the top',"$('bentoMobileMenu').getBoundingClientRect().top>=0&&getComputedStyle($('bentoMobileMenu')).display!=='none'");
        await evaluate("window.scrollTo(0,$('bentoMobileMenu').getBoundingClientRect().bottom-1);");
        await check(label+' partial original menu keeps logo hidden',"$('bentoMobileMenu').getBoundingClientRect().bottom>0&&$('sidebarLogoMenu').hidden");
        await evaluate('window.scrollTo(0,400);');
        await until("!$('sidebarLogoMenu').hidden");
        await check(label+' floating menu uses three bars',"!$('sidebarLogoMenu').querySelector('img')&&$('sidebarLogoMenu').querySelector('svg path').getAttribute('d')==='M4 6h16M4 12h16M4 18h16'");
        await check(label+' floating menu stays at the top',`(()=>{const r=$('sidebarLogoMenu').getBoundingClientRect();return r.width===48&&r.height===48&&r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.top<=24&&r.bottom<=innerHeight&&getComputedStyle($('sidebarLogoMenu')).position==='fixed';})()`);
        const logoTop=await evaluate("$('sidebarLogoMenu').getBoundingClientRect().top");
        await evaluate('window.scrollTo(0,650);');
        assert.equal(await evaluate("$('sidebarLogoMenu').getBoundingClientRect().top"),logoTop,'logo should stay fixed while scrolling');
        await screenshot(label+'-floating-sidebar-logo');
        const menuScroll=await evaluate('window.scrollY');
        await click('#sidebarLogoMenu');
        await until("$('dashboardSidebar').getBoundingClientRect().left>=0");
        await check(label+' logo opens drawer and updates both controls',"document.body.classList.contains('sidebar-open')&&$('sidebarBackdrop').getAttribute('aria-hidden')==='false'&&$('sidebarLogoMenu').hidden&&[$('bentoMobileMenu'),$('sidebarLogoMenu')].every(button=>button.getAttribute('aria-expanded')==='true')");
        await screenshot(label+'-sidebar-from-logo');
        await cdp.send('Input.dispatchMouseEvent',{type:'mousePressed',x:width-8,y:height/2,button:'left',clickCount:1});
        await cdp.send('Input.dispatchMouseEvent',{type:'mouseReleased',x:width-8,y:height/2,button:'left',clickCount:1});
        await until("!document.body.classList.contains('sidebar-open')&&!$('sidebarLogoMenu').hidden&&$('dashboardSidebar').getBoundingClientRect().right<=0");
        await check(label+' backdrop restores floating entry and scroll position',`document.activeElement===$('sidebarLogoMenu')&&window.scrollY===${menuScroll}&&$('sidebarBackdrop').getAttribute('aria-hidden')==='true'`);
        await click('#sidebarLogoMenu');
        await until("$('dashboardSidebar').getBoundingClientRect().left>=0");
        await click('#pageNav [data-tab="base"]');
        await check(label+' navigation closes drawer',"!document.body.classList.contains('sidebar-open')&&$('bentoMobileMenu').getAttribute('aria-expanded')==='false'");
        await evaluate("navigateToTab('image');window.scrollTo(0,400);");
        await until("!$('sidebarLogoMenu').hidden");
        await evaluate("document.body.classList.remove('authed');");
        await until("$('sidebarLogoMenu').hidden");
        await check(label+' logo hidden on login page',"getComputedStyle($('sidebarLogoMenu')).display==='none'");
        await evaluate("document.body.classList.add('authed');window.scrollTo(0,400);");
        await until("!$('sidebarLogoMenu').hidden");
        await evaluate('window.scrollTo(0,0);');
        await until("$('sidebarLogoMenu').hidden");
        await click('#bentoMobileMenu');
        await until("$('dashboardSidebar').getBoundingClientRect().left>=0");
        await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
        await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
        await until("$('dashboardSidebar').getBoundingClientRect().right<=0");
        await check(label+' original entry still opens and Escape closes drawer',"!document.body.classList.contains('sidebar-open')&&document.activeElement===$('bentoMobileMenu')&&$('sidebarLogoMenu').hidden");
      } else {
        await evaluate('window.scrollTo(0,400);');
        await check(label+' desktop never shows floating entry',"$('sidebarLogoMenu').hidden&&getComputedStyle($('sidebarLogoMenu')).display==='none'");
        await cdp.send('Emulation.setDeviceMetricsOverride',{width:1000,height:480,deviceScaleFactor:1,mobile:false});
        await evaluate('window.scrollTo(0,400);');
        await until("!$('sidebarLogoMenu').hidden");
        await click('#sidebarLogoMenu');
        await check(label+' narrow desktop opens drawer',"document.body.classList.contains('sidebar-open')");
        await cdp.send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
        await until("!document.body.classList.contains('sidebar-open')&&$('sidebarLogoMenu').hidden");
        await evaluate('window.scrollTo(0,0);');
      }
      if(width<=1180) {
        await click('#bentoMobileMenu');
        await until("$('dashboardSidebar').getBoundingClientRect().left>=0");
      }
      await until("!document.querySelector('#pageNav .nav-switching')");
      await check(label+' selected navigation is smaller and labels stay black',`(()=>{
        const current=document.querySelector('#pageNav .active'),other=document.querySelector('#pageNav [data-tab="presets"]');
        return current.getAttribute('aria-current')==='page'&&current.getBoundingClientRect().width<other.getBoundingClientRect().width
          &&[...document.querySelectorAll('#pageNav button')].every(button=>getComputedStyle(button).color==='rgb(26, 27, 39)'&&getComputedStyle(button,'::before').color==='rgb(89, 100, 242)');
      })()`);
      await evaluate("(async()=>{document.querySelector('#pageNav [data-tab=\"presets\"]').scrollIntoView({block:'center'});await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));})()");
      const navPoint=await evaluate("(()=>{const r=document.querySelector('#pageNav [data-tab=\"presets\"]').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};})()");
      await cdp.send('Input.dispatchMouseEvent',{type:'mousePressed',...navPoint,button:'left',clickCount:1});
      await until("document.querySelector('#pageNav [data-tab=\"presets\"]').classList.contains('nav-expanded')");
      await until("(()=>{const button=document.querySelector('#pageNav [data-tab=\"presets\"]');return button.getBoundingClientRect().width>button.offsetWidth*1.035&&parseFloat(getComputedStyle(button,'::after').top)<-3.9;})()");
      await check(label+' long press enlarges the frame until it meets its neighbor',`(()=>{
        const button=document.querySelector('#pageNav [data-tab="presets"]'),r=button.getBoundingClientRect(),above=button.previousElementSibling.getBoundingClientRect();
        return r.top+parseFloat(getComputedStyle(button,'::after').top)*1.04<=above.bottom+1;
      })()`);
      await screenshot(label+'-sidebar-pressed');
      await cdp.send('Input.dispatchMouseEvent',{type:'mouseReleased',...navPoint,button:'left',clickCount:1});
      await until("document.querySelector('#pageNav [data-tab=\"presets\"]').classList.contains('active')&&!document.querySelector('#pageNav .nav-expanded, #pageNav .nav-switching')");
      await check(label+' release selects and shrinks the navigation item',"document.querySelector('#pageNav .active').getBoundingClientRect().width<document.querySelector('#pageNav [data-tab=\"configuration\"]').getBoundingClientRect().width");
      await check(label+' scrolling gesture cancels a pending long press',`(async()=>{
        const button=document.querySelector('#pageNav [data-tab="configuration"]');
        button.dispatchEvent(new PointerEvent('pointerdown',{isPrimary:true,button:0,clientX:50,clientY:50}));
        button.dispatchEvent(new PointerEvent('pointermove',{isPrimary:true,clientX:50,clientY:75}));
        await new Promise(resolve=>setTimeout(resolve,220));
        return !button.classList.contains('nav-expanded');
      })()`);
      await check(label+' pointer cancellation restores a held navigation item',`(async()=>{
        const button=document.querySelector('#pageNav [data-tab="configuration"]');
        button.dispatchEvent(new PointerEvent('pointerdown',{isPrimary:true,button:0,clientX:50,clientY:50}));
        await new Promise(resolve=>setTimeout(resolve,220));
        const expanded=button.classList.contains('nav-expanded');
        window.dispatchEvent(new PointerEvent('pointercancel'));
        return expanded&&!button.classList.contains('nav-expanded');
      })()`);
      groupPermission={usable_users:[],usable_groups:[],usable_users_enabled:false,blocked_users:['11111'],blocked_user_reasons:{'11111':'command black'},whitelist_users:[],whitelist_user_reasons:{}};groupConfig={};groupRevision=30;
      await evaluate("navigateToTab('groups');");
      await until("$('groupBlockedUsers').value==='11111'");
      await check(label+' group refresh reads shared access lists',"CONFIG.permission.blocked_users[0]==='11111'&&CONFIG_REVISION===30&&$('groupAccessSummary').textContent.includes('command black')");
      await check(label+' group icon actions float at right center',`(()=>{
        const actions=$('refreshGroupsBtn').closest('.floating-actions'),box=actions.getBoundingClientRect();
        return getComputedStyle(actions).position==='fixed'&&Math.abs(box.top+box.height/2-innerHeight/2)<1&&box.right<=innerWidth&&box.left>innerWidth/2
          &&['refreshGroupsBtn','saveGroupsBtn'].every(id=>$(id).querySelector('svg')&&!$(id).textContent.trim()&&$(id).getAttribute('aria-label'));
      })()`);
      groupPermission={...groupPermission,blocked_users:['22222'],blocked_user_reasons:{'22222':'new command'}};groupRevision++;
      await click('#refreshGroupsBtn');await until("$('groupBlockedUsers').value==='22222'");
      await check(label+' refresh updates reasons and config revision',"CONFIG_REVISION===31&&$('groupAccessSummary').textContent.includes('new command')&&!$('groupAccessSummary').textContent.includes('11111')");
      await evaluate("navigateToTab('base');");
      groupPermission={...groupPermission,whitelist_users:['55555'],whitelist_user_reasons:{'55555':'command white'}};groupRevision++;
      await evaluate("navigateToTab('groups');");await until("$('groupWhitelistUsers').value==='55555'");
      await check(label+' revisiting groups updates command whitelist',"$('groupAccessSummary').textContent.includes('command white')");
      await evaluate("$('groupBlockedUsers').value+='\\n33333';$('groupBlockedUsers').dispatchEvent(new Event('input'));");
      groupPermission={...groupPermission,blocked_users:['22222','44444']};groupRevision++;
      await evaluate('loadQQGroups(true);');
      await check(label+' refresh preserves local and command additions',"textList('groupBlockedUsers').join(',')==='22222,44444,33333'&&CONFIG.permission.blocked_users.join(',')==='22222,44444'");
      await evaluate("CONFIG.image.enable_prompt_audit=true;CONFIG.image.enable_output_audit=false;renderQQGroups();");
      await check(label+' group list keeps audit controls inside type settings',"!$('groupConfigRows').querySelector('.group-config-audit,[data-group-audit]')");
      await click('[data-config-field="chat_type"]');
      await check(label+' group type dialog fits',modalFits('groupConfigModal'));
      await check(label+' unset group audits follow global defaults without pinning them',"document.querySelector('[data-group-audit=enable_prompt_audit]').checked&&!document.querySelector('[data-group-audit=enable_output_audit]').checked&&!('enable_prompt_audit' in QQ_GROUP_ROWS[0].config)");
      await click('#groupConfigModalBody .group-config-option:nth-child(2)');
      await check(label+' changing group type leaves audit settings accessible',"$('groupConfigModal').classList.contains('show')&&QQ_GROUP_ROWS[0].config.chat_type==='black'&&document.querySelector('[data-group-audit=enable_prompt_audit]').checked&&!('enable_prompt_audit' in QQ_GROUP_ROWS[0].config)");
      await click('[data-group-audit="enable_prompt_audit"]');
      await click('[data-group-audit="enable_output_audit"]');
      await click('#groupConfigModalBody .group-config-option:first-child');
      await check(label+' group audit controls sit below type choices inside the dialog',`(()=>{
        const body=$('groupConfigModalBody'),choices=body.querySelector('.group-config-options').getBoundingClientRect(),audit=body.querySelector('.group-config-audit').getBoundingClientRect(),bounds=body.getBoundingClientRect();
        return audit.top>=choices.bottom&&Math.abs(audit.left-choices.left)<1&&audit.right<=bounds.right+1&&body.scrollWidth<=body.clientWidth+1
          &&QQ_GROUP_ROWS[0].config.chat_type==='none'&&!body.querySelector('[data-group-audit=enable_prompt_audit]').checked&&body.querySelector('[data-group-audit=enable_output_audit]').checked
          &&QQ_GROUP_ROWS[0].config.enable_prompt_audit===false&&QQ_GROUP_ROWS[0].config.enable_output_audit===true;
      })()`);
      await click('#groupConfigModal [aria-label="关闭窗口"]');
      await evaluate("$('groupUsableGroups').value='12345';$('groupUsableEnabled').checked=true;updateGlobalUsableGateUi();");
      await check(label+' usable group activates the global gate and locks user access lists',"globalUsableGateActive()&&$('groupBlockedUsers').disabled&&$('groupWhitelistUsers').disabled");
      await click('[data-config-field="chat_type"]');
      await check(label+' global access override locks only type choices',"$('groupConfigModal').classList.contains('show')&&$('groupConfigModalBody').querySelectorAll('.group-config-option:disabled').length===3&&!$('groupConfigModalBody').querySelector('[data-group-audit]:disabled')");
      await click('[data-group-audit="enable_prompt_audit"]');
      await evaluate("selectGroupConfigValue('white');");
      await check(label+' audit remains editable while overridden type stays unchanged',"QQ_GROUP_ROWS[0].config.chat_type==='none'&&QQ_GROUP_ROWS[0].config.enable_prompt_audit===true");
      await click('[data-group-audit="enable_prompt_audit"]');
      await evaluate("$('groupUsableUsers').value='';$('groupUsableGroups').value='';$('groupUsableEnabled').checked=false;updateGlobalUsableGateUi();");
      await check(label+' changing global access keeps the type dialog and audit draft',"$('groupConfigModal').classList.contains('show')&&!$('groupConfigModalBody').querySelector('.group-config-option:disabled')&&!document.querySelector('[data-group-audit=enable_prompt_audit]').checked");
      await click('#groupConfigModal [aria-label="关闭窗口"]');
      await evaluate("$('groupUsableGroups').value='67890';$('groupUsableGroups').dispatchEvent(new Event('input'));");
      const groupWritesBefore=groupWrites.length;
      await click('#saveGroupsBtn');await until('CONFIG_REVISION===34');
      assert.equal(groupWrites.length,groupWritesBefore+1,'group save submits once');
      assert.deepEqual(groupWrites.at(-1).permission.blocked_users,['22222','44444','33333']);
      assert.deepEqual(groupWrites.at(-1).permission.usable_groups,['67890']);
      assert.equal(groupWrites.at(-1).groups[0].config.enable_prompt_audit,false);
      assert.equal(groupWrites.at(-1).groups[0].config.enable_output_audit,true);
      await evaluate('loadQQGroups(true);');
      await click('[data-config-field="chat_type"]');
      await check(label+' group audits survive save and refresh independently of global defaults',"!document.querySelector('[data-group-audit=enable_prompt_audit]').checked&&document.querySelector('[data-group-audit=enable_output_audit]').checked");
      await evaluate("document.activeElement?.blur();");await screenshot(label+'-group-audit');
      await click('#groupConfigModal [aria-label="关闭窗口"]');
      await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();document.activeElement?.blur();window.scrollTo(0,0);");await screenshot(label+'-group-access');
      await evaluate("navigateToTab('image');window.scrollTo(0,0);");
      await check(label+' preview hiding defaults off', "!$('enablePreviewHidden').checked");
      await check(label+' preview hiding above daily limit', `(()=>{
        const preview=$('enablePreviewHidden').closest('label').getBoundingClientRect();
        const daily=$('enableDailyLimit').closest('label').getBoundingClientRect();
        return preview.bottom<=daily.top&&Math.abs(preview.left-daily.left)<1
          &&preview.right<=innerWidth+1&&daily.right<=innerWidth+1;
      })()`);
      await click('#enablePreviewHidden');
      await evaluate('collectForms();fillForms();');
      await check(label+' preview hiding round trip on', "CONFIG.image.enable_preview_hidden===true&&$('enablePreviewHidden').checked&&!CONFIG.image.enable_daily_limit");
      await click('#enablePreviewHidden');
      await evaluate('collectForms();fillForms();');
      await check(label+' preview hiding round trip off', "CONFIG.image.enable_preview_hidden===false&&!$('enablePreviewHidden').checked");
      await check(label+' output selects paired and inputs full width',filtersFit('defaultAspect'));
      await evaluate('window.scrollTo(0,0);');
      await screenshot(label+'-image-settings');
      await check(label+' alert thresholds have defaults after config load',`$('alertRecordSuccessRate').value==='80'&&$('alertGenerationP95').value==='60'&&$('alertCacheOrphanGrowth').value==='10'`);
      await evaluate("navigateToTab('monitor');");
      await check(label+' monitor filters fit side by side',filtersFit('monitorMedia'));
      await until("$('taskQueueCount').textContent==='3'");
      await check(label+' task queue starts collapsed',"!$('taskQueueModal').classList.contains('show')&&!$('taskQueueScope').getBoundingClientRect().height");
      await evaluate("$('monitorMedia').scrollIntoView({block:'start'});");
      await screenshot(label+'-monitor-filters');
      await click('#openTaskQueueBtn');
      await check(label+' task queue dialog fits',modalFits('taskQueueModal'));
      await check(label+' task filters fit side by side',filtersFit('taskQueueScope'));
      await evaluate("$('taskQueueScope').scrollIntoView({block:'center'});");
      await screenshot(label+'-task-filters');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await check(label+' task queue closes and restores focus',"!$('taskQueueModal').classList.contains('show')&&document.activeElement===$('openTaskQueueBtn')");
      await evaluate("navigateToTab('assets');");
      await check(label+' asset filters fit side by side',filtersFit('assetModel'));
      await check(label+' asset actions are simplified',"!$('assetStudioPreset')&&!$('assetImportFile')&&!$('assetMedia')&&!document.querySelector('#assets [onclick*=\"exportAssets\"]')");
      await evaluate('window.scrollTo(0,0);');
      await screenshot(label+'-asset-filters');
      await until("$('assetGrid').querySelectorAll('.asset-card').length===6");
      await evaluate("$('assetGrid').scrollIntoView({block:'start'});");
      const assetColumns=width>980?5:width>760?3:2;
      await until(`[...$('assetGrid').querySelectorAll('img')].slice(0,${assetColumns}).every(img=>img.naturalWidth>0)`);
      await check(label+' asset cards only offer download and detail',"[...$('assetGrid').querySelectorAll('.asset-card')].every(card=>[...card.querySelectorAll('.asset-card-actions button')].map(button=>button.dataset.assetAction).join(',')==='download,detail')");
      await check(label+' assets have '+assetColumns+' image columns and fitted actions underneath',`(()=>{
        const cards=[...$('assetGrid').querySelectorAll('.asset-card')],rects=cards.map(card=>card.getBoundingClientRect()),a=rects[0];
        return rects.filter(rect=>Math.abs(a.top-rect.top)<1).length===${assetColumns}
          &&rects.slice(0,${assetColumns}).every((rect,i)=>!i||rects[i-1].right<=rect.left)
          &&rects[${assetColumns}].top>=a.bottom-1&&!$('assetGrid').querySelector('.asset-card-body,.asset-card-prompt,.asset-card-context')
          &&cards.every(card=>card.scrollWidth<=card.clientWidth+1&&card.querySelector('.asset-card-actions').getBoundingClientRect().top>=card.querySelector('.asset-thumb').getBoundingClientRect().bottom-1
            &&[...card.querySelectorAll('button')].every(button=>button.scrollWidth<=button.clientWidth+1&&button.getBoundingClientRect().right<=card.getBoundingClientRect().right));
      })()`);
      await evaluate("$('assetGrid').lastElementChild.scrollIntoView({block:'end'});");
      await until("[...$('assetGrid').querySelectorAll('img')].every(img=>img.naturalWidth>0)");
      await evaluate("$('assetGrid').scrollIntoView({block:'start'});window.assetNodes=[...$('assetGrid').querySelectorAll('.asset-card,img')];window.assetMutations=0;window.assetObserver=new MutationObserver(records=>{window.assetMutations+=records.length;});window.assetObserver.observe($('assetGrid'),{childList:true,subtree:true});");
      const assetCallsBefore=assetCalls.length;
      await evaluate("$('assetGrid').querySelector('input[data-asset-select]').scrollIntoView({block:'end'});");
      const selectedScroll=await evaluate('scrollY');
      await click('#assetGrid input[data-asset-select]','end');
      await check(label+' selecting assets preserves cards thumbnails and scroll',`ASSET_SELECTION.has('asset-one')&&$('assetSelectionStatus').textContent.includes('1')&&assetNodes.every(node=>node.isConnected)&&assetMutations===0&&scrollY===${selectedScroll}`);
      await evaluate('selectAllAssets();');
      await check(label+' select all checks every asset without rerender',"ASSET_SELECTION.size===6&&[...$('assetGrid').querySelectorAll('input')].every(input=>input.checked)&&assetNodes.every(node=>node.isConnected)&&assetMutations===0");
      await evaluate('clearAssetSelection();');
      await check(label+' clearing selection preserves media',"ASSET_SELECTION.size===0&&[...$('assetGrid').querySelectorAll('input')].every(input=>!input.checked)&&assetNodes.every(node=>node.isConnected)&&assetMutations===0");
      assert.equal(assetCalls.length,assetCallsBefore,'selection must not reload assets or thumbnails');
      await evaluate('assetObserver.disconnect();');
      await evaluate("$('assetGrid').scrollIntoView({block:'start'});");
      await screenshot(label+'-asset-cards');
      const recordsBeforeImage=recordCalls.length;
      await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();");
      await click('#assetGrid .asset-thumb img');
      await until("$('mediaLightboxModal').classList.contains('show')&&!$('mediaLightboxImage').hidden");
      assert.equal(recordCalls.length,recordsBeforeImage,'image click must not load record details');
      await check(label+' asset thumbnail opens original without zoom overlay',"!$('recordModal').classList.contains('show')&&!$('assetGrid').querySelector('.media-zoom-button')&&MEDIA_LIGHTBOX_PATH==='asset-one.png'");
      assert(mediaCalls.some(call=>call.endpoint==='/api/cache-image-preview'&&call.path==='asset-one.png'),'lightbox must fetch the original');
      await screenshot(label+'-asset-lightbox');
      await evaluate('closeMediaLightbox();');
      await click('#assetGrid [data-asset-action="detail"]');
      await until("$('recordModal').classList.contains('show')&&!$('recordDetailBody').textContent.includes('正在加载记录详情')");
      await evaluate('closeRecordDetail();');
      fixtureCanvas={root_node_id:'node-one',nodes:[{id:'node-one',title:'缩略图节点',template_id:'i2i',status:'succeeded',position:{x:0,y:0},params:{prompt:'Preserve node prompt',aspect_ratio:'9:16',resolution:'1K'},result:{media_path:`node-original-${label}.png`,thumbnail_path:`node-original-${label}.png`}}],edges:[],viewport:{x:120,y:80,zoom:1}};
      const canvasMediaStart=mediaCalls.length;
      await evaluate(`document.querySelectorAll('main.app-shell>section').forEach(section=>section.classList.toggle('active',section.id==='studio'));document.querySelectorAll('nav.page-nav button').forEach(button=>button.classList.toggle('active',button.dataset.tab==='studio'));STUDIO.current={id:'canvas-fixture',title:'节点图片验证',slots:[],graph:{}};STUDIO.sessions=[STUDIO.current];STUDIO.templates=[{id:'i2i',title:'图生图'}];STUDIO.canvas=${JSON.stringify(fixtureCanvas)};STUDIO.selectedNodeId='';STUDIO.viewportFittedForSession=false;renderStudio();`);
      await evaluate("$('studioCanvasViewport').scrollIntoView({block:'center'});");
      await until("$('studioCanvasNodes').querySelector('img')?.naturalWidth>0");
      await click('#studioCanvasNodes .node-media img');
      await check(label+' node image selects without magnifying',"STUDIO.selectedNodeId==='node-one'&&$('studioCanvasNodes').querySelector('.selected')&&!$('mediaLightboxModal').classList.contains('show')&&!$('studioCanvasNodes').querySelector('.media-zoom-shell')");
      await check(label+' node detail has upload and gallery',"!!$('studioNodePanelBody').querySelector('[data-panel-action=\"upload\"]')&&!!$('studioNodePanelBody').querySelector('[data-panel-action=\"gallery\"]')");
      await check(label+' image preview has no action button background',"getComputedStyle($('studioNodePanelBody').querySelector('.media-zoom-shell')).backgroundColor==='rgba(0, 0, 0, 0)'");
      await click('#studioNodePanelBody [data-panel-action="gallery"]');
      await until("$('referenceGalleryBody').querySelector('.studio-gallery-item')!==null");
      await until("[...$('referenceGalleryBody').querySelectorAll('img')].every(image=>image.naturalWidth>0)");
      await check(label+' main image gallery opens in a dialog',modalFits('referenceGalleryModal'));
      await check(label+' main image gallery uses three cropped portrait frames',galleryFits('referenceGalleryBody'));
      await screenshot(label+'-node-gallery');
      await click('#referenceGalleryBody .studio-gallery-item img');
      await check(label+' gallery image selects without magnifying',"$('referenceGalleryBody').querySelector('.studio-gallery-item.selected')!==null&&!$('mediaLightboxModal').classList.contains('show')");
      const beforeGalleryWrite=nodeWrites.length;
      await click('#referenceGalleryBody [data-ref-confirm]');
      await until("studioNode('node-one').result.media_path==='gallery-original.png'&&!STUDIO.nodeImageRequest&&!$('referenceGalleryModal').classList.contains('show')");
      assert.equal(nodeWrites.length,beforeGalleryWrite+1);
      assert.equal(nodeWrites.at(-1).nodes[0].image_path,'gallery-original.png');
      assert.equal(nodeWrites.at(-1).nodes[0].params.prompt,'Preserve node prompt');
      await evaluate(`(()=>{const input=$('studioNodeFilePick'),transfer=new DataTransfer();transfer.items.add(new File([Uint8Array.from(atob(${JSON.stringify(previewData)}),char=>char.charCodeAt(0))],'node.png',{type:'image/png'}));input.files=transfer.files;input.dispatchEvent(new Event('change'));})()`);
      await until("studioNode('node-one').result.media_path==='node-upload.png'&&!STUDIO.nodeImageRequest");
      await evaluate("$('studioNodePanel').scrollIntoView({block:'start'});");
      await until("$('studioNodePanelBody').querySelector('.studio-node-result')?.naturalWidth>0");
      assert(nodeWrites.at(-1).nodes[0].image.startsWith('data:image/png;base64,'));
      assert.equal(nodeWrites.at(-1).nodes[0].params.prompt,'Preserve node prompt');
      const writesBeforeStale=nodeWrites.length;
      await evaluate("studioSetNodeImage(studioNode('node-one'),{image_path:'wrong.png'},'previous-session')");
      assert.equal(nodeWrites.length,writesBeforeStale,'stale upload must not alter another session');
      await evaluate("document.querySelector('.toast-wrap')?.replaceChildren();$('studioNodePanel').scrollIntoView({block:'start'});");
      await screenshot(label+'-node-detail');
      await check(label+' canvas template controls and retired page removed',"!$('creativeCanvas')&&!$('studioNodeTemplate')&&!$('studioTemplateSelect')");
      await click('#studioExtraReferences [data-ref-add]');
      await until("studioNode('node-one').extra_refs?.length===1&&!STUDIO.nodeImageRequest");
      await click('#studioExtraReferences [data-ref-gallery]');
      await until("$('referenceGalleryBody').querySelector('.studio-gallery-grid img')?.naturalWidth>0");
      await check(label+' extra reference gallery modal fits',modalFits('referenceGalleryModal'));
      await check(label+' reference modal uses three cropped portrait frames',galleryFits('referenceGalleryBody'));
      await click('#referenceGalleryBody .studio-gallery-item');
      await click('#referenceGalleryBody [data-ref-confirm]');
      await until("!$('referenceGalleryModal').classList.contains('show')&&studioNode('node-one').extra_refs?.[0].image_path==='gallery-original.png'&&!STUDIO.nodeImageRequest");
      await click('#studioExtraReferences [data-ref-add]');
      await until("studioNode('node-one').extra_refs?.length===2&&!STUDIO.nodeImageRequest");
      await evaluate(`(()=>{const input=$('studioExtraReferences').querySelectorAll('[data-ref-file]')[1],transfer=new DataTransfer();transfer.items.add(new File([Uint8Array.from(atob(${JSON.stringify(previewData)}),char=>char.charCodeAt(0))],'extra.png',{type:'image/png'}));input.files=transfer.files;input.dispatchEvent(new Event('change'));})()`);
      await until("studioNode('node-one').extra_refs?.[1].image_path==='extra-upload.png'&&!STUDIO.nodeImageRequest");
      await evaluate("$('studioExtraReferences').scrollIntoView({block:'center'});");
      await screenshot(label+'-node-extra-references');
      assert(mediaCalls.slice(canvasMediaStart).every(call=>call.endpoint==='/api/cache-image-thumbnail'),'node, reference and gallery previews must only request thumbnails');
      assert(mediaCalls.slice(canvasMediaStart).some(call=>call.path===`node-original-${label}.png`));
      assert(mediaCalls.some(call=>call.path==='extra-upload.png'));
      await click('#studioExtraReferences [data-ref-remove]');
      await until("studioNode('node-one').extra_refs?.length===1&&!STUDIO.nodeImageRequest");
      fixtureCanvas.nodes.push(
        {id:'node-child',parent_id:'node-one',title:'已失效图片的后续节点',status:'failed',position:{x:280,y:0},params:{prompt:'Keep child prompt'},result:{media_path:`missing-node-${label}.png`},extra_refs:[{id:'replace-me',image_path:`missing-reference-${label}.png`}]},
        {id:'node-active',parent_id:'node-one',title:'生成中的后续节点',status:'running',position:{x:280,y:200},params:{}}
      );
      await evaluate(`STUDIO.canvas=${JSON.stringify(fixtureCanvas)};STUDIO.running=true;STUDIO.taskNodeId='node-active';studioRenderPanel();`);
      await check(label+' another running node does not lock root image controls',"[...$('studioNodePanelBody').querySelectorAll('[data-panel-action=\"upload\"],[data-panel-action=\"gallery\"],#studioExtraReferences button')].every(button=>!button.disabled)");
      await click('#studioExtraReferences [data-ref-add]');
      await until("studioNode('node-one').extra_refs?.length===2&&!STUDIO.nodeImageRequest");
      await evaluate("STUDIO.selectedNodeId='node-active';studioRenderPanel();");
      await check(label+' the generating node keeps reference edits locked',"!$('studioNodePanelBody').querySelector('[data-panel-action=\"upload\"],[data-panel-action=\"gallery\"]')&&$('studioExtraReferences').querySelector('[data-ref-add]').disabled");
      await evaluate("STUDIO.selectedNodeId='node-child';studioRenderPanel();");
      await check(label+' later nodes hide main image pickers and can repair cleared references',"!$('studioNodeFilePick')&&!$('studioNodeGallery')&&!$('studioNodePanelBody').querySelector('[data-panel-action=\"upload\"],[data-panel-action=\"gallery\"]')&&[...$('studioExtraReferences').querySelectorAll('button')].every(button=>!button.disabled)");
      await evaluate(`(()=>{const input=$('studioExtraReferences').querySelector('[data-ref-file]'),transfer=new DataTransfer();transfer.items.add(new File([Uint8Array.from(atob(${JSON.stringify(previewData)}),char=>char.charCodeAt(0))],'replacement.png',{type:'image/png'}));input.files=transfer.files;input.dispatchEvent(new Event('change'));})()`);
      await until("studioNode('node-child').extra_refs?.[0].image_path==='extra-upload.png'&&!STUDIO.nodeImageRequest");
      await click('#studioExtraReferences [data-ref-gallery]');
      await until("$('referenceGalleryBody').querySelector('.studio-gallery-item')!==null");
      await click('#referenceGalleryBody .studio-gallery-item:nth-child(2)');
      await click('#referenceGalleryBody [data-ref-confirm]');
      await until("studioNode('node-child').extra_refs?.[0].image_path==='gallery-portrait.png'&&!STUDIO.nodeImageRequest&&!$('referenceGalleryModal').classList.contains('show')");
      await click('#studioExtraReferences [data-ref-add]');
      await until("studioNode('node-child').extra_refs?.length===2&&!STUDIO.nodeImageRequest");
      await evaluate("$('studioExtraReferences').scrollIntoView({block:'center'});");
      await screenshot(label+'-child-extra-reference-repair');
      await evaluate("STUDIO.running=false;STUDIO.taskNodeId='';STUDIO.selectedNodeId='node-one';studioRenderPanel();");
      for(const [kind,selector,panelId] of [['image','#studioNodePresetBtn','catalogPresetPanel'],['cos','#studioNodeCosBtn','catalogCosPanel']]) {
        await click(selector);
        await until(`$('${panelId}').querySelector('[data-${kind==='cos'?'cos':'preset'}-idx]')!==null`);
        await check(label+' node '+kind+' picker dialog fits',modalFits('catalogPickerModal'));
        await check(label+' node '+kind+' separates controls list and pager',catalogLayoutFits(panelId));
        await evaluate("window.catalogDialogBounds=$('catalogPickerModal').querySelector('.modal').getBoundingClientRect().toJSON();");
        await click(`#${panelId} [data-picker-filter]`);
        await check(label+' node '+kind+' opens styled filter above catalog',modalFits('selectPickerModal'));
        await check(label+' catalog remains open under select',"$('catalogPickerModal').classList.contains('show')&&$('selectPickerModal').classList.contains('show')");
        await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
        await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
        await check(label+' Escape only closes topmost select',`!$('selectPickerModal').classList.contains('show')&&$('catalogPickerModal').classList.contains('show')&&document.activeElement===document.querySelector('#${panelId} [data-picker-filter]')`);
        await click(`#${panelId} [data-picker-filter]`);
        await check(label+' short category lists omit search and avoid keyboard focus',"$('selectPickerSearch').hidden&&document.activeElement===$('selectPickerClose')");
        const filterIndex=await evaluate(`Array.from(document.querySelector('#${panelId} [data-picker-filter]').options).findIndex(option=>option.value==='${kind==='cos'?'Series A':'action'}')`);
        await click(`#selectPickerOptions [data-select-index="${filterIndex}"]`);
        await until(`catalogPickerState('${panelId}').filter==='${kind==='cos'?'Series A':'action'}'&&!PICKER_LOADING.has('${panelId}')`);
        await check(label+' node '+kind+' dialog size stays fixed after filtering',"(()=>{const r=$('catalogPickerModal').querySelector('.modal').getBoundingClientRect();return r.width===catalogDialogBounds.width&&r.height===catalogDialogBounds.height&&r.top===catalogDialogBounds.top;})()");
        await check(label+' node '+kind+' filter changes server page',`catalogPickerState('${panelId}').total===${kind==='cos'?37:25}&&catalogPickerState('${panelId}').items.every(item=>item.${kind==='cos'?'cos_type': 'preset_group'}==='${kind==='cos'?'Series A':'action'}')`);
        await screenshot(label+'-node-'+kind+'-picker');
        await click(`#${panelId} [data-picker-filter]`);
        await click('#selectPickerOptions [data-select-index="0"]');
        await until(`!PICKER_LOADING.has('${panelId}')&&catalogPickerState('${panelId}').total===74`);
        await evaluate(`$('${panelId}').querySelector('.catalog-picker-items').scrollTop=99999;`);
        await check(label+' node '+kind+' keeps controls and pagination visible while scrolling',catalogLayoutFits(panelId));
        await click(`#${panelId} [data-picker-page="1"]`);
        await until(`!PICKER_LOADING.has('${panelId}')&&catalogPickerState('${panelId}').page===2`);
        await check(label+' node '+kind+' page two keeps controls and pager separate',catalogLayoutFits(panelId));
        await check(label+' node '+kind+' resets list scroll on page changes',`$('${panelId}').querySelector('.catalog-picker-items').scrollTop===0&&$('catalogPickerModal').querySelector('.modal-body').scrollTop===0`);
        await screenshot(label+'-node-'+kind+'-page-two');
        await click(`#${panelId} [data-picker-page="-1"]`);
        await until(`!PICKER_LOADING.has('${panelId}')&&catalogPickerState('${panelId}').page===1`);
        const expectedPrompt=await evaluate(`catalogPickerState('${panelId}').items[0].prompt`);
        await click(`#${panelId} [data-${kind==='cos'?'cos':'preset'}-idx]`);
        await check(label+' node '+kind+' choice updates prompt and closes dialog',`!$('catalogPickerModal').classList.contains('show')&&$('studioNodePrompt').value===${JSON.stringify(expectedPrompt)}&&studioNode('node-one').params.prompt===$('studioNodePrompt').value`);
      }
      await evaluate('clearTimeout(STUDIO.canvasSaveTimer);');
      await evaluate("navigateToTab('monitor');");
      await click('#openMetricAlertSettings');await until("$('metricAlertSettingsModal').classList.contains('show')");
      await check(label+' alert settings modal fits',modalFits('metricAlertSettingsModal'));
      await check(label+' threshold save button stays visible',`(()=>{const r=$('saveMetricAlertSettings').getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight;})()`);
      if(width<=390) {
        await check(label+' thresholds can scroll on mobile',`(()=>{const body=$('metricAlertSettingsModal').querySelector('.modal-body');body.scrollTop=body.scrollHeight;return body.scrollTop>0;})()`);
        await evaluate("$('metricAlertSettingsModal').querySelector('.modal-body').scrollTop=0;");
      }
      await screenshot(label+'-alert-settings');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await until("!$('metricAlertSettingsModal').classList.contains('show')");
      await check(label+' dialog close restores launcher focus',"document.activeElement===$('openMetricAlertSettings')");
      await click('#openMetricAlertSettings');
      await evaluate("$('alertRecordSuccessRate').value='75';$('alertRecordSuccessRate').dispatchEvent(new Event('input'));");
      const writesBeforeSave=configWrites.length;
      await click('#saveMetricAlertSettings');
      await until("!$('metricAlertSettingsModal').classList.contains('show')");
      assert.equal(configWrites.length,writesBeforeSave+1);
      assert.deepEqual(Object.keys(configWrites.at(-1)),['monitoring']);
      assert.equal(configWrites.at(-1).monitoring.generation_alerts.record_success_rate_below,0.75);
      persistedConfig=structuredClone(config);
      await evaluate(`CONFIG=${JSON.stringify(config)};renderAllChannelLists();navigateToTab('channels');`);
      await check(label+' channel switches sit to the right outside status pills',"[...$('channelList').querySelectorAll('.card')].every(card=>{const input=card.querySelector('.channel-state-toggle input[role=\"switch\"]'),label=card.querySelector('[data-channel-state]');return input&&label&&!input.closest('.pill')&&input.getBoundingClientRect().left>=label.getBoundingClientRect().right;})&&!$('channelList').textContent.includes('协议随模型')&&!$('channelList').querySelector('.checkline')");
      await evaluate("window.channelSwitch=$('channelList').querySelector('.channel-state-toggle input');window.channelSwitch.checked=false;window.channelSwitch.onchange({target:window.channelSwitch});");
      await until("$('channelList').querySelector('[data-channel-state]').textContent==='已停用'&&CONFIG.image_channels[0].enabled===false");
      await evaluate("window.channelSwitch.checked=true;window.channelSwitch.onchange({target:window.channelSwitch});");
      await until("$('channelList').querySelector('[data-channel-state]').textContent==='使用中'&&CONFIG.image_channels[0].enabled===true");
      await check(label+' channel toggling preserves switch node',"channelSwitch.isConnected");
      failConfigWrite=true;
      await evaluate("window.channelSwitch.checked=false;window.channelSwitch.onchange({target:window.channelSwitch});");
      failConfigWrite=false;
      await check(label+' failed channel toggle restores checked status',"CONFIG.image_channels[0].enabled===true&&$('channelList').querySelector('.channel-state-toggle input').checked&&$('channelList').querySelector('[data-channel-state]').textContent==='使用中'");
      persistedConfig=structuredClone(config);
      await evaluate(`CONFIG=${JSON.stringify(config)};renderAllChannelLists();refreshModelSelectors();`);
      await evaluate('window.scrollTo(0,0);');
      await screenshot(label+'-channels');
      await evaluate("navigateToTab('test');setSelectOptions('testAspect',ASPECTS,'9:16');");
      for(const [kind,selector,panelId] of [['image','#testPresetBtn','catalogPresetPanel'],['cos','#testCosBtn','catalogCosPanel']]) {
        const beforeCatalog=catalogCalls.length;
        await click(selector);
        await until(`$('${panelId}').querySelector('[data-${kind==='cos'?'cos':'preset'}-idx]')!==null`);
        await evaluate(`for(let i=0;i<8;i++)${kind==='cos'?'toggleTestCos':'toggleTestPresets'}();`);
        await check(label+' test '+kind+' picker fits',modalFits('catalogPickerModal'));
        await check(label+' quick test '+kind+' exposes filters',`!!$('${panelId}').querySelector('[data-picker-filter]')`);
        const expectedPrompt=await evaluate(`catalogPickerState('${panelId}').items[0].prompt`);
        await click(`#${panelId} [data-${kind==='cos'?'cos':'preset'}-idx]`);
        assert.equal(catalogCalls.length,beforeCatalog,'node and quick-test pickers must reuse paginated cache');
        await check(label+' test '+kind+' updates prompt',`$('testPrompt').value===${JSON.stringify(expectedPrompt)}&&!$('catalogPickerModal').classList.contains('show')`);
      }
      await check(label+' quick test pairs select fields',filtersFit('testChannel'));
      await check(label+' non-NAI quick test hides NAI dimensions',"$('testNaiSize').getClientRects().length===0&&$('testAspect').getClientRects().length>0&&$('testResolution').getClientRects().length>0");
      await evaluate("window.smokeTestChannel=CONFIG.image_channels.find(ch=>ch.name===$('testChannel').value);window.smokeProviderTypes=smokeTestChannel.model_provider_types;smokeTestChannel.model_provider_types={...smokeProviderTypes,[$('testModel').value]:'novelai'};syncTestImageSettings();");
      await check(label+' NAI quick test shows only independent dimensions',"$('testNaiSize').getClientRects().length>0&&$('testAspect').getClientRects().length===0&&$('testResolution').getClientRects().length===0");
      await check(label+' NAI quick test visible fields fit',filtersFit('testChannel'));
      await screenshot(label+'-quick-test-nai');
      await evaluate("smokeTestChannel.model_provider_types=smokeProviderTypes;syncTestImageSettings();");
      await check(label+' non-NAI quick test visible fields fit after switch',filtersFit('testChannel'));
      await evaluate("window.smokeCountStyle=$('testCount').style.cssText;$('testCount').style.cssText+=';width:0;padding:0;border-width:0;min-width:0';");
      await check(label+' collapsed quick test field stays rendered',"$('testCount').getClientRects().length>0&&$('testCount').getBoundingClientRect().width===0");
      await check(label+' quick test layout rejects collapsed visible fields',`!${filtersFit('testChannel')}`);
      await evaluate("$('testCount').style.cssText=smokeCountStyle;");
      await check(label+' quick test template fields removed',"!document.querySelector('#test [id^=\"testTemplate\"]')&&!$('testVariationEnabled')");
      await evaluate(`(()=>{const field=document.createElement('div');field.id='smokeSelectField';field.innerHTML='<label for="smokeSelect">选择测试</label><select id="smokeSelect"><option value="a">默认选项</option><optgroup label="其他选项"><option value="b">${modelName}</option><option disabled value="c">不可用选项</option></optgroup><optgroup disabled label="停用分组"><option value="d">停用分组选项</option></optgroup></select>';$('test').append(field);window.selectChanges=0;$('smokeSelect').onchange=()=>selectChanges++;})()`);
      await click('#smokeSelect','center',width<500);
      await until("$('selectPickerModal').classList.contains('show')");
      await check(label+' shared select handles disabled options and groups',"$('selectPickerOptions').querySelectorAll('button:disabled').length===2");
      await check(label+' shared select fits long model names',modalFits('selectPickerModal'));
      await check(label+' few built-in choices need no search or input focus',"$('selectPickerSearch').hidden&&document.activeElement===$('selectPickerClose')");
      await screenshot(label+'-select-picker');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'ArrowUp',code:'ArrowUp'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'ArrowUp',code:'ArrowUp'});
      await check(label+' ArrowUp selects last available option',"document.activeElement.dataset.selectIndex==='1'");
      await click('#selectPickerOptions [data-select-index="1"]');
      await check(label+' shared select updates original field exactly once',"$('smokeSelect').value==='b'&&selectChanges===1&&document.activeElement===$('smokeSelect')");
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter'});
      await until("$('selectPickerModal').classList.contains('show')");
      await click('#selectPickerOptions [data-select-index="1"]');
      await check(label+' reselecting current value avoids duplicate saves',"selectChanges===1");
      await click('#smokeSelect');
      await evaluate("window.selectDialogBounds=$('selectPickerModal').querySelector('.modal').getBoundingClientRect().toJSON();for(let i=0;i<12;i++)$('smokeSelect').add(new Option('Model option '+i,'extra-'+i));");
      await until("!$('selectPickerSearch').hidden");
      await check(label+' long option lists expose search without focusing it',"document.activeElement===$('selectPickerClose')");
      await click('#selectPickerSearch');
      await evaluate("$('selectPickerSearch').value='Model option 11';$('selectPickerSearch').dispatchEvent(new Event('input'));");
      await check(label+' search narrows options without resizing the dialog',"(()=>{const r=$('selectPickerModal').querySelector('.modal').getBoundingClientRect();return $('selectPickerOptions').querySelectorAll('button').length===1&&r.width===selectDialogBounds.width&&r.height===selectDialogBounds.height&&r.top===selectDialogBounds.top;})()");
      await evaluate("$('selectPickerSearch').value='no matching choice';$('selectPickerSearch').dispatchEvent(new Event('input'));");
      await check(label+' empty selection results keep dialog size',"$('selectPickerOptions').querySelectorAll('button').length===0&&$('selectPickerModal').querySelector('.modal').getBoundingClientRect().height===selectDialogBounds.height");
      await click('#selectPickerClose');
      await click('#smokeSelect');
      await check(label+' reopening searchable choices does not open keyboard',"!$('selectPickerSearch').hidden&&$('selectPickerSearch').value===''&&document.activeElement===$('selectPickerClose')");
      await screenshot(label+'-searchable-select-picker');
      await evaluate("$('smokeSelect').disabled=true;");
      await until("!$('selectPickerModal').classList.contains('show')");
      await check(label+' disabled fields cannot open selector',"(()=>{openSelectPicker($('smokeSelect'));return !SELECT_PICKER;})()");
      await evaluate("$('smokeSelectField').remove();");
      await evaluate('window.scrollTo(0,0);');
      await screenshot(label+'-quick-test');
      await click('#testExtraReferences [data-ref-add]');
      await click('#testExtraReferences [data-ref-gallery]');
      await until("$('referenceGalleryBody').querySelector('.studio-gallery-item')!==null");
      await click('#referenceGalleryBody .studio-gallery-item');
      await click('#referenceGalleryBody [data-ref-confirm]');
      await until("TEST_EXTRA_REFS[0]?.image_path==='gallery-original.png'&&!$('referenceGalleryModal').classList.contains('show')");
      const previewWritesBefore=previewWrites.length;
      await evaluate("$('testPrompt').value='Fixture prompt {场景}';previewTestRequest();");
      for (let waited = 0; previewWrites.length === previewWritesBefore && waited < 100; waited += 1) {
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      assert.equal(previewWrites.length,previewWritesBefore+1,'preview should send one compose request');
      assert.equal(previewWrites.at(-1).prompt,'Fixture prompt {场景}');
      assert.equal(previewWrites.at(-1).images.length,0,'preview must not upload reference bytes');
      await check(label+' prompt preview renders composed result',"$('testStatus').textContent.includes('不会调用生图渠道')&&$('testResponseData').textContent.includes('composed preview prompt')");
      const testWritesBefore=testWrites.length;
      await evaluate("$('testPrompt').value='Fixture prompt {场景}';runImageTest();");
      await check(label+' quick test submission succeeds',"!$('testStatus').textContent.includes('失败')");
      if(testWrites.length!==testWritesBefore+1)throw new Error('Quick test did not submit: '+await evaluate("$('testStatus').textContent"));
      await until("$('testResponseData').textContent.includes('succeeded')&&!TEST_TASK_ID");
      assert.equal(testWrites.length,testWritesBefore+1,'quick test should submit one generation request');
      assert.equal(testWrites.at(-1).prompt,'Fixture prompt {场景}');
      assert.equal(testWrites.at(-1).images.length,1);
      assert(testWrites.at(-1).images[0].startsWith('data:image/png;base64,'));
      assert.equal(testWrites.at(-1).prompt_enhance,false);
      await check(label+' quick test stays inline until a data button is clicked',"!$('testDataModal').classList.contains('show')&&!$('promptEnhance')");
      for(const kind of ['request','response','result']) {
        await evaluate(`showTestPanel('${kind}');`);
        await check(label+' quick test '+kind+' dialog fits',modalFits('testDataModal'));
        await check(label+' quick test only requested panel is visible',`$('test${kind[0].toUpperCase()+kind.slice(1)}Panel').classList.contains('active')`);
        await evaluate('closeTestPanel();');
      }
      for(const key of ['template_values','template_randomize','variation_enabled','variation_fields'])assert(!(key in testWrites.at(-1)),'quick test must not add '+key);
      await evaluate("navigateToTab('channels');");
      await check(label+' image and auxiliary channel add actions are visible',"['image','audit'].every(kind=>{const button=document.querySelector('[data-channel-add=\"'+kind+'\"]');return button&&button.getBoundingClientRect().width>0&&button.getBoundingClientRect().height>0;})");
      await check(label+' channel titles',`[...document.querySelectorAll('.channel-row b')].every(el=>{const range=document.createRange();range.selectNodeContents(el);const box=el.parentElement.getBoundingClientRect();return [...range.getClientRects()].every(r=>r.left>=box.left-1&&r.right<=box.right+1);})`);
      await check(label+' add actions',`[...document.querySelectorAll('[data-channel-add]')].every(button=>{const b=button.getBoundingClientRect();return [...document.querySelectorAll('.channel-row b')].every(el=>{const range=document.createRange();range.selectNodeContents(el);return [...range.getClientRects()].every(r=>r.right<=b.left||r.left>=b.right||r.bottom<=b.top||r.top>=b.bottom);});})`);
      for(const kind of ['image']) {
        await evaluate(`document.querySelector('[data-channel-add="${kind}"]').click();`);
        await until("$('channelModal').classList.contains('show')");
        assert.equal(await evaluate(`JSON.stringify({isNew:EDITING_CHANNEL_IS_NEW,kind:EDITING_CHANNEL_KIND,modal:$('channelModal').classList.contains('show')})`),
          JSON.stringify({isNew:true,kind,modal:true}), `channel editor did not open as new ${kind} channel`);
        await check(label+' new channel concurrency defaults to ten',"$('modalConcurrencyLimit').value==='10'");
        await evaluate("document.querySelector('#channelModalCloseButton').click();");
        assert.equal(await evaluate('CONFIG.image_channels.length'),2);
        assert.equal(await evaluate('CONFIG.audit_channels.length'),1);
      }
      await evaluate("document.querySelector('#channelList [data-act=\"edit\"]').click();");
      await until("$('channelModal').classList.contains('show')");
      await evaluate("$('enabledModels').scrollIntoView({block:'center'});");
      await screenshot(label+'-models');
      await check(label+' channel modal',modalFits('channelModal'));
      await check(label+' model names',`[...document.querySelectorAll('#enabledModels .name, #cacheModels .name')].every(el=>el.scrollWidth<=el.clientWidth+1)`);
      assert.equal(await evaluate("$('modalChannelName').value"),channelName);
      await check(label+' legacy channel concurrency defaults to ten',"$('modalConcurrencyLimit').value==='10'");
      assert.equal(await evaluate("$('enabledModels').querySelector('.name').textContent"),modelName);
      await check(label+' enable toggle follows channel name',"$('modalEnabled').closest('label').previousElementSibling===$('modalChannelName')");
      await check(label+' cached models are lazy',"!$('cacheModelsModal').classList.contains('show')&&!$('cacheModels').children.length&&!$('channelModal').querySelector('#cacheModels')");
      await check(label+' model options are absent from main editor',"!$('enabledModels').querySelector('select,input')");
      await click('#openCacheModels');
      await check(label+' cached model dialog fits',modalFits('cacheModelsModal'));
      await check(label+' cache lists models',"$('cacheModels').querySelectorAll('.model-row').length===2");
      await check(label+' short cache lists omit search and avoid input focus',"$('cacheModelsSearch').hidden&&document.activeElement===$('cacheModelsClose')&&!$('cacheModelsPager').children.length");
      await click('#cacheModels [data-model="cached-model"] button');
      await check(label+' cache enables model in channel',"collectModalChannel().enabled_models.includes('cached-model')");
      await evaluate("window.originalModelCache=currentModalChannel().models_cache;window.cacheDialogBounds=$('cacheModelsModal').querySelector('.modal').getBoundingClientRect().toJSON();(()=>{const ch=currentModalChannel();ch.models_cache=Array.from({length:8},(_,i)=>'model-'+i);storeModalChannel(ch);renderModalModels(ch);})()");
      await check(label+' eight cached models still need no search',"$('cacheModelsSearch').hidden");
      await evaluate("(()=>{const ch=currentModalChannel();ch.models_cache.push('model-8');storeModalChannel(ch);renderModalModels(ch);})()");
      await check(label+' nine cached models expose search without focusing it',"!$('cacheModelsSearch').hidden&&document.activeElement!==$('cacheSearch')");
      await evaluate("(()=>{const ch=currentModalChannel();ch.models_cache=Array.from({length:65},(_,i)=>'model-'+String(i).padStart(2,'0'));storeModalChannel(ch);renderModalModels(ch);})()");
      await check(label+' cache limits page to thirty models',"$('cacheModels').querySelectorAll('.model-row').length===30&&$('cacheModelsSummary').textContent.includes('1/3')");
      await evaluate("$('cacheModels').scrollTop=99999;");
      await click('#cacheModelsPager [data-cache-page="1"]');
      await check(label+' cache second page starts from model thirty and resets scroll',"CACHE_MODELS_PAGE===2&&$('cacheModels').querySelector('.model-row').dataset.model==='model-30'&&$('cacheModels').scrollTop===0");
      await click('#cacheModelsPager [data-cache-page="1"]');
      await check(label+' cache last page has five models and disables next',"$('cacheModels').querySelectorAll('.model-row').length===5&&$('cacheModelsPager').querySelector('[data-cache-page=\"1\"]').disabled");
      await evaluate("$('cacheSearch').value='model-64';$('cacheSearch').dispatchEvent(new Event('input'));");
      await check(label+' cache search resets page and filters all cached models',"CACHE_MODELS_PAGE===1&&$('cacheModels').querySelectorAll('.model-row').length===1&&$('cacheModels').querySelector('.model-row').dataset.model==='model-64'&&!$('cacheModelsPager').children.length");
      await check(label+' cache search and page changes preserve dialog size',"(()=>{const r=$('cacheModelsModal').querySelector('.modal').getBoundingClientRect();return r.width===cacheDialogBounds.width&&r.height===cacheDialogBounds.height&&r.top===cacheDialogBounds.top;})()");
      await evaluate("window.originalEnabledModels=[...currentModalChannel().enabled_models];$('cacheSearch').value='';(()=>{const ch=currentModalChannel();ch.enabled_models=[...ch.enabled_models,'model-64','model-61'];storeModalChannel(ch);renderModalModels(ch);})()");
      await check(label+' enabled cached models lead before pagination without changing group order',"JSON.stringify([...$('cacheModels').querySelectorAll('.model-row')].slice(0,3).map(row=>row.dataset.model))===JSON.stringify(['model-61','model-64','model-00'])");
      await check(label+' cache sort preserves stored cache and enabled priority',"currentModalChannel().models_cache[0]==='model-00'&&currentModalChannel().models_cache[64]==='model-64'&&JSON.stringify(currentModalChannel().enabled_models)===JSON.stringify([...originalEnabledModels,'model-64','model-61'])");
      await evaluate("$('cacheSearch').value='model-6';$('cacheSearch').dispatchEvent(new Event('input'));");
      await check(label+' enabled models lead within search results',"JSON.stringify([...$('cacheModels').querySelectorAll('.model-row')].map(row=>row.dataset.model))===JSON.stringify(['model-61','model-64','model-60','model-62','model-63'])");
      await click('#cacheModels [data-model="model-61"] button');
      await check(label+' disabling model moves it back into the unused group',"JSON.stringify([...$('cacheModels').querySelectorAll('.model-row')].map(row=>row.dataset.model))===JSON.stringify(['model-64','model-60','model-61','model-62','model-63'])");
      await evaluate("(()=>{const ch=currentModalChannel();ch.enabled_models=originalEnabledModels;storeModalChannel(ch);renderModalModels(ch);})()");
      await evaluate("$('cacheSearch').value='';(()=>{const ch=currentModalChannel();ch.models_cache=originalModelCache;storeModalChannel(ch);renderModalModels(ch);})()");
      await screenshot(label+'-cache-models');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await check(label+' Escape closes cache only',"!$('cacheModelsModal').classList.contains('show')&&$('channelModal').classList.contains('show')&&!$('channelModal').inert&&document.activeElement===$('openCacheModels')");
      await click('#enabledModels .model-edit');
      await check(label+' model settings fit',modalFits('modelSettingsModal'));
      await check(label+' model settings have no concurrency control',"!$('modelSettingsBody').querySelector('.model-concurrency-limit,input[type=number]')&&!$('modelSettingsBody').textContent.includes('并发')");
      await click('#modelSettingsBody .model-image-to-text');
      await click('#modelSettingsBody .model-prompt-en');
      await evaluate("(()=>{const type=$('modelSettingsBody').querySelector('.model-provider');type.value='openai_chat';type.dispatchEvent(new Event('change'));const proxy=$('modelSettingsBody').querySelector('.model-download-proxy');proxy.value='download-proxy';proxy.dispatchEvent(new Event('change'));})()");
      await screenshot(label+'-model-settings');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await check(label+' Escape closes settings only',"!$('modelSettingsModal').classList.contains('show')&&$('channelModal').classList.contains('show')&&!$('channelModal').inert&&document.activeElement===$('enabledModels').querySelector('.model-edit')");
      await evaluate('moveEnabledModel(0,1);');
      const channelWrites=configWrites.length;
      await click('#modalSave');
      await until("!CHANNEL_MODAL_SAVING");
      assert.equal(configWrites.length,channelWrites+1);
      await check(label+' saving preserves channel dialog',"$('channelModal').classList.contains('show')&&!EDITING_CHANNEL_IS_NEW&&!CHANNEL_MODAL_DIRTY");
      const savedChannel=configWrites.at(-1).image_channels[0];
      assert.deepEqual(savedChannel.enabled_models,['cached-model',modelName]);
      assert.deepEqual(savedChannel.image_to_text_models,[modelName]);
      assert.deepEqual(savedChannel.prompt_en_models,[modelName]);
      assert.equal(savedChannel.model_provider_types[modelName],'openai_chat');
      assert.equal(savedChannel.model_download_proxy_ids[modelName],'download-proxy');
      await evaluate('openModelSettings(1)');
      await check(label+' model settings survive reordering and saving',"$('modelSettingsBody').querySelector('.model-image-to-text').checked&&$('modelSettingsBody').querySelector('.model-prompt-en').checked&&$('modelSettingsBody').querySelector('.model-provider').value==='openai_chat'&&$('modelSettingsBody').querySelector('.model-download-proxy').value==='download-proxy'");
      await click('#modelSettingsBody .model-image-to-text');
      await click('#modelSettingsBody .model-prompt-en');
      await evaluate("(()=>{const type=$('modelSettingsBody').querySelector('.model-provider');type.value='';type.dispatchEvent(new Event('change'));const proxy=$('modelSettingsBody').querySelector('.model-download-proxy');proxy.value='';proxy.dispatchEvent(new Event('change'));closeModelSettings();})()");
      await click('#modalSave');await until("!CHANNEL_MODAL_SAVING");
      assert.deepEqual(configWrites.at(-1).image_channels[0].image_to_text_models,[]);
      assert.deepEqual(configWrites.at(-1).image_channels[0].prompt_en_models,[]);
      assert.deepEqual(configWrites.at(-1).image_channels[0].model_provider_types,{});
      assert.deepEqual(configWrites.at(-1).image_channels[0].model_download_proxy_ids,{});
      const validWrites=configWrites.length;
      for(const invalid of ['0','1.5','101']) {
        await evaluate(`$('modalConcurrencyLimit').value=${JSON.stringify(invalid)};saveChannelModal();`);
        assert.equal(configWrites.length,validWrites,'invalid channel concurrency must not save');
      }
      for(const limit of ['1','2','3','']) {
        await evaluate(`$('modalConcurrencyLimit').value=${JSON.stringify(limit)};$('modalConcurrencyLimit').dispatchEvent(new Event('change'));`);
        await check(label+' channel concurrency edits stay local',"CHANNEL_MODAL_DIRTY");
        await click('#modalSave');await until("!CHANNEL_MODAL_SAVING");
        assert.equal(configWrites.at(-1).image_channels[0].concurrency_limit,Number(limit)||10);
        await evaluate('closeChannelModal();openChannelModal(0);');
        assert.equal(await evaluate("$('modalConcurrencyLimit').value"),limit||'10');
      }
      await evaluate("$('modalConcurrencyLimit').scrollIntoView({block:'center'});");
      await check(label+' channel concurrency label fits',"(()=>{const el=document.querySelector('label[for=modalConcurrencyLimit]');return el.scrollWidth<=el.clientWidth+1;})()");
      await screenshot(label+'-channel-concurrency');
      await evaluate(`setStatus('modalStatus',${JSON.stringify(longError)});`);
      await check(label+' channel status',modalFits('channelModal'));
      await check(label+' channel controls',`[...document.querySelectorAll('#channelModal .modal-footer button, #channelModal .between > button')].every(el=>{const r=el.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight&&r.width>=28&&r.height>=28;})`);
      await evaluate("document.querySelector('#channelModalCloseButton').click();");await until("!$('channelModal').classList.contains('show')");
      await evaluate("document.querySelector('[data-channel-add=\"image\"]').click();");await until("$('channelModal').classList.contains('show')");
      await evaluate("$('modalProvider').value='novelai';$('modalProvider').dispatchEvent(new Event('change'));");
      assert.equal(await evaluate("$('manualFillNai').style.display !== 'none'"),true,'NovelAI fill button should be visible');
      await click('#manualFillNai');await click('#manualFillNai');
      assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('#enabledModels .name')).map(el=>el.textContent)"),
        ['nai-diffusion-4-5-full','nai-diffusion-5-full'],'filling twice should add each NovelAI model once');
      await evaluate("$('modalProvider').value='openai';$('modalProvider').dispatchEvent(new Event('change'));");
      assert.equal(await evaluate("$('manualFillNai').style.display === 'none'"),true,'non-NovelAI fill button should be hidden');
      await evaluate("document.querySelector('#channelModalCloseButton').click();");await until("!$('channelModal').classList.contains('show')");
      for(const kind of ['image']) {
        await evaluate(`openChannelModal(-1,${JSON.stringify(kind)},{isNew:true});$('modalChannelName').value='new-${kind}';addEnabledModel('new-model');openModelSettings(0);`);
        await check(label+' '+kind+' new model settings fit',modalFits('modelSettingsModal'));
        await check(label+' '+kind+' model toggles match channel kind',`!!$('modelSettingsBody').querySelector('.model-image-to-text')===${kind==='image'}`);
        await evaluate('closeModelSettings();');
        const newWrites=configWrites.length;
        await click('#modalSave');await until("!CHANNEL_MODAL_SAVING");
        const channelId=await evaluate(`CONFIG.${kind}_channels.at(-1).id`);
        await check(label+' '+kind+' new channel remains editable',"$('channelModal').classList.contains('show')&&!EDITING_CHANNEL_IS_NEW");
        await evaluate("$('modalChannelName').value+='-edited';$('modalChannelName').dispatchEvent(new Event('input'));");
        failConfigWrite=true;
        await click('#modalSave');await until("!CHANNEL_MODAL_SAVING");
        failConfigWrite=false;
        await check(label+' '+kind+' failed save remains editable',"$('channelModal').classList.contains('show')&&!$('modalSave').disabled&&$('modalStatus').textContent.includes('保存失败')");
        await click('#modalSave');await until("!CHANNEL_MODAL_SAVING");
        assert.equal(configWrites.length,newWrites+2);
        const saved=configWrites.at(-1)[kind+'_channels'];
        assert.equal(saved.filter(channel=>channel.id===channelId).length,1,'repeated saves should update the newly added channel');
        assert.equal(saved.find(channel=>channel.id===channelId).name,`new-${kind}-edited`);
        await evaluate('closeChannelModal();');
      }
      await evaluate("window.priorityBefore=$('priorityList').value;$('priorityList').value='Channel A/model-a';refreshPriorityPickerWithLabels('image',['Channel A/model-a','Channel A/model-b','Channel B/model-c']);");
      await check(label+' priority model filters selected models',"$('priorityChannel').value==='Channel A'&&$('priorityPicker').options.length===1&&$('priorityPicker').value==='Channel A/model-b'&&$('priorityPicker').options[0].textContent==='model-b'");
      await evaluate("$('priorityList').value+=String.fromCharCode(10)+'Channel A/model-b';refreshPriorityPickerWithLabels('image',['Channel A/model-a','Channel A/model-b','Channel B/model-c']);");
      await check(label+' priority filters exhausted channels',"$('priorityChannel').options.length===1&&$('priorityChannel').value==='Channel B'&&$('priorityPicker').value==='Channel B/model-c'");
      await evaluate("$('priorityList').value+=String.fromCharCode(10)+'Channel B/model-c';refreshPriorityPickerWithLabels('image',['Channel A/model-a','Channel A/model-b','Channel B/model-c']);");
      await check(label+' exhausted priority lists have no selectable value',"!$('priorityChannel').value&&!$('priorityPicker').value");
      await evaluate("$('priorityList').value=priorityBefore;refreshPriorityPicker('image');window.beforeProxyConfig=JSON.parse(JSON.stringify(CONFIG));CONFIG.image_channels=[{name:'Channel use',proxy_id:'download-proxy',enabled_models:['a','b'],model_download_proxy_ids:{a:'download-proxy'}},{name:'Model use',enabled_models:['c'],model_download_proxy_ids:{c:'download-proxy',disabled:'download-proxy'}}];CONFIG.audit_channels=[];document.querySelectorAll('main.app-shell>section').forEach(section=>section.classList.toggle('active',section.id==='proxies'));renderProxyList();");
      await evaluate(`CONFIG.proxies=${JSON.stringify(config.proxies)};renderProxyList();`);
      await check(label+' proxy usage counts channels once and enabled model overrides once',"proxyUsage('download-proxy').length===2&&$('proxyList').querySelector('[data-act=\"usage\"] span').textContent==='2'");
      await click('#proxyList [data-act="usage"]');
      await check(label+' proxy usage dialog fits',modalFits('proxyInfoModal'));
      await check(label+' proxy usage lists channels and models',"$('proxyInfoBody').textContent.includes('Channel use')&&$('proxyInfoBody').textContent.includes('Model use')&&$('proxyInfoBody').querySelectorAll('.proxy-usage-row').length===2");
      await screenshot(label+'-proxy-usage');
      await evaluate('closeProxyInfo();');
      for(const [action,text] of [['test','连通'],['quality','评分']]) {
        await click(`#proxyList [data-act="${action}"]`);
        await until(`$('proxyInfoBody').textContent.includes('${text}')`);
        await check(label+' proxy '+action+' dialog fits',modalFits('proxyInfoModal'));
        await check(label+' proxy results stay out of the list',"!$('proxyList').querySelector('.proxy-result')&&$('proxyInfoModal').classList.contains('show')");
        await evaluate('closeProxyInfo();');
      }
      await evaluate("CONFIG=beforeProxyConfig;renderProxyList();document.querySelectorAll('main.app-shell>section').forEach(section=>section.classList.toggle('active',section.id==='selfie'));renderSelfieIdentity({identity_mode:'image',image_pool:[],persona_pool:[],pool_limit:3});");
      await click('[data-identity-mode="persona"]');
      await until("$('selfiePersonaEnabled').checked&&!$('selfiePersonaEnabled').disabled");
      await check(label+' persona switch selects persona pool',"document.querySelector('[data-identity-mode=\"persona\"]').getAttribute('aria-pressed')==='true'&&!$('selfiePersonaPoolPanel').hidden&&$('selfieImagePoolPanel').hidden");
      await click('[data-identity-mode="image"]');
      await until("!$('selfiePersonaEnabled').checked&&!$('selfiePersonaEnabled').disabled");
      await check(label+' image switch selects image pool',"document.querySelector('[data-identity-mode=\"image\"]').getAttribute('aria-pressed')==='true'&&$('selfiePersonaPoolPanel').hidden&&!$('selfieImagePoolPanel').hidden");
      await screenshot(label+'-identity-switch');
      const beforeIdentity=identityCalls.length;
      await evaluate("renderSelfieIdentity({identity_mode:'image',has_image:true,active_image_slot:1,image_pool:[{slot:1,available:true,mime_type:'image/png'}],persona_pool:[],pool_limit:3});");
      await until("$('selfiePreview').naturalWidth>0&&$('selfieImagePoolList').querySelector('img')?.naturalWidth>0");
      assert(!identityCalls.slice(beforeIdentity).some(call=>call.includes('view=original')),'identity page must only fetch thumbnails');
      await click('#selfiePreview');
      await until("$('mediaLightboxModal').classList.contains('show')&&!$('mediaLightboxImage').hidden");
      const originalCalls=identityCalls.filter(call=>call.includes('view=original')).length;
      await evaluate('closeMediaLightbox();');
      await click('#selfieImagePoolList img');
      await until("$('mediaLightboxModal').classList.contains('show')&&!$('mediaLightboxImage').hidden");
      assert.equal(identityCalls.filter(call=>call.includes('view=original')).length,originalCalls,'current image and pool image must share original cache');
      await screenshot(label+'-identity-original');
      await evaluate('closeMediaLightbox();');
      await evaluate("(()=>{$('recordTable').replaceChildren();window.initialRecordLoad=loadRecords(false);window.recordLoadingVisible=!!$('recordTable').querySelector('[data-initial-loading]');})()");
      await check(label+' initial record load shows progress',"recordLoadingVisible");
      await evaluate('initialRecordLoad');
      await evaluate("(()=>{$('assetGrid').replaceChildren();window.initialAssetLoad=loadAssets(false);window.assetLoadingVisible=!!$('assetGrid').querySelector('[data-initial-loading]');})()");
      await check(label+' initial asset load shows progress',"assetLoadingVisible");
      await evaluate('initialAssetLoad');
      await evaluate(`openTaskDetail(${JSON.stringify(task.task_id)})`);
      await until("$('taskDetailBody').textContent.includes('UPSTREAM_TIMEOUT')");
      await screenshot(label+'-task');
      await check(label+' task modal',modalFits('taskModal'));
      await evaluate("$('taskDetailBody').querySelector('.task-record-open').scrollIntoView({block:'center'});");
      await screenshot(label+'-task-records');
      await check(label+' linked records',`[...document.querySelectorAll('.task-record-open')].every(el=>{const r=el.getBoundingClientRect(),body=$('taskModal').querySelector('.modal-body').getBoundingClientRect();return r.left>=body.left&&r.right<=body.right+1&&el.scrollWidth<=el.clientWidth+1;})`);
      await check(label+' attempt cells',`[...document.querySelectorAll('#taskDetailBody table td')].every(el=>el.scrollWidth<=el.clientWidth+1)&&document.querySelector('#taskDetailBody table td:nth-child(2)').getBoundingClientRect().width>=100`);
      await evaluate("document.querySelector('#taskModal button[onclick=\"closeTaskDetail()\"]').click();");await until("!$('taskModal').classList.contains('show')");
      recordRows=[recordFixture('record-old',{source:'command',group_id:'10000',user_id:'12345'}),recordFixture('record-same-day',{time:'2026-11-26 11:45:30'})];
      await evaluate("(async()=>{clearTimeout(TASK_LOAD_TIMER);clearRecordPageCache();await loadRecords(false);})()");
      recordRows.unshift(recordFixture('record-new',{time:'2026-11-27 08:09:10',source:'command',user_id:'54321'}));
      await evaluate("navigateToTab('image');navigateToTab('monitor');");
      await until("TASK_LOAD_TIMER!==null");
      await evaluate("navigateToTab('assets');");
      await check(label+' leaving monitor stops task polling',"TASK_LOAD_TIMER===null");
      await evaluate("navigateToTab('monitor');");
      await until("RECORDS[0]?.id==='record-new'");
      await check(label+' records group dates and stack elapsed and clock under code',`(()=>{
        const headings=[...$('recordTable').querySelectorAll('thead th')].map(th=>th.textContent),row=$('recordTable').querySelector('[data-record-id="record-new"]'),code=row.cells[1].querySelector('.mono'),elapsed=row.cells[1].querySelector('.record-elapsed'),clock=row.cells[1].querySelector('.record-clock');
        const dates=[...$('recordTable').querySelectorAll('.record-date-row')];
        return headings.join('|')==='|编号|来源|模型'&&elapsed.textContent==='12.50秒'&&elapsed.getBoundingClientRect().top>=code.getBoundingClientRect().bottom
          &&clock.textContent==='08时09分10秒'&&clock.getBoundingClientRect().top>=elapsed.getBoundingClientRect().bottom
          &&dates.map(row=>row.textContent).join('|')==='2026年11月27日|2026年11月26日'
          &&dates.every(row=>!row.classList.contains('record-detail-row')&&!row.querySelector('input')&&row.cells[0].colSpan===4);
      })()`);
      await check(label+' record origins use stacked numbers and distinct colors',`(()=>{
        const group=$('recordTable').querySelector('[data-record-id="record-old"] .record-source-group'),personal=$('recordTable').querySelector('[data-record-id="record-new"] .record-source-private'),other=$('recordTable').querySelector('[data-record-id="record-same-day"] .record-source-other');
        return group?.children[0].textContent==='10000'&&group.children[1].textContent==='12345'
          &&group.children[1].getBoundingClientRect().top>=group.children[0].getBoundingClientRect().bottom&&personal?.textContent==='54321'
          &&other?.textContent==='Web/快速试画'&&new Set([group,personal,other].map(item=>getComputedStyle(item).backgroundColor)).size===3
          &&recordSourceBadge({source_label:'群 10000 / QQ 12345'}).includes('record-source-group')&&recordSourceBadge({source_label:'QQ 54321'}).includes('record-source-private');
      })()`);
      await evaluate("$('recordTable').scrollIntoView({block:'start'});");
      await screenshot(label+'-records-grouped');
      await click('#recordTable .record-date-row');
      await check(label+' date group does not open record details',"!$('recordModal').classList.contains('show')");
      assert(recordCalls.some(item=>item.known),'re-entering monitor should check the cached page incrementally');
      recordRows.unshift(recordFixture('record-task-result'));
      await evaluate("loadTasks(false)");
      await until("RECORDS[0]?.id==='record-task-result'");
      await check(label+' unchanged background refresh keeps the table',"(async()=>{const head=$('recordTable').firstElementChild;await loadRecords(false,{background:true});return head===$('recordTable').firstElementChild;})()");
      const callsBeforeDetail=recordCalls.length;
      await evaluate("openRecordDetail('record-new')");
      await check(label+' lazy detail has buttons',"$('recordDetailBody').querySelectorAll('.record-field-actions button').length===6&&!$('recordDetailBody').querySelector('pre')");
      assert(recordCalls.slice(callsBeforeDetail).some(item=>item.view==='summary'));
      assert(!recordCalls.slice(callsBeforeDetail).some(item=>item.field||item.path.endsWith('/media-sources')));
      await screenshot(label+'-record-details');
      await check(label+' record detail fits',modalFits('recordModal'));
      const requestOriginals=mediaCalls.filter(call=>call.endpoint==='/api/cache-image-preview'&&call.path==='record-input.png').length;
      for(const index of [0,1]) {
        await evaluate(`$('recordDetailBody').querySelectorAll('.images img')[${index}].scrollIntoView({block:'center'});`);
        await until(`$('recordDetailBody').querySelectorAll('.images img')[${index}].naturalWidth>0`);
      }
      assert(mediaCalls.some(call=>call.endpoint==='/api/cache-image-thumbnail'&&call.path==='record-output.png'));
      assert(mediaCalls.some(call=>call.endpoint==='/api/cache-image-thumbnail'&&call.path==='record-input.png'));
      assert.equal(mediaCalls.filter(call=>call.endpoint==='/api/cache-image-preview'&&call.path==='record-input.png').length,requestOriginals);
      await click('#recordDetailBody .images img');
      await until("$('mediaLightboxModal').classList.contains('show')&&!$('mediaLightboxImage').hidden");
      assert(mediaCalls.some(call=>call.endpoint==='/api/cache-image-preview'&&call.path==='record-input.png'));
      await evaluate('closeMediaLightbox();');
      await evaluate("openRecordField('original_prompt')");
      await check(label+' lazy prompt loaded',"$('recordFieldModal').classList.contains('show')&&$('recordFieldBody').textContent.startsWith('Original fixture')");
      await screenshot(label+'-record-field');
      await check(label+' record field fits',modalFits('recordFieldModal'));
      const fieldCalls=recordCalls.filter(item=>item.field==='original_prompt').length;
      await evaluate("(async()=>{closeRecordField();await openRecordField('original_prompt');})()");
      assert.equal(recordCalls.filter(item=>item.field==='original_prompt').length,fieldCalls,'opening the same field should use cache');
      await cdp.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});
      await cdp.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});
      await check(label+' Escape closes the field only',"!$('recordFieldModal').classList.contains('show')&&$('recordModal').classList.contains('show')");
      await evaluate("openRecordField('response_data')");
      await check(label+' response loads on demand',"$('recordFieldBody').textContent.includes('ok')");
      await evaluate("closeRecordDetail();clearTimeout(TASK_LOAD_TIMER);");
      if(embedded) {
        await evaluate("document.documentElement.classList.remove('embedded-dashboard-ready');void initializeEmbeddedDashboard();");
        await until("$('embeddedBootRetry') && !$('embeddedBootRetry').hidden");
        assert.equal(await evaluate("getComputedStyle($('loginPage')).display === 'none'"),true,'embedded errors must not show token login');
        assert.equal(await evaluate("getComputedStyle($('embeddedBootPage')).display !== 'none'"),true,'embedded errors should show connection retry');
      }
      await check(label+' page width','document.documentElement.scrollWidth<=innerWidth+1');
      console.log(`[content-smoke] ${label} ${width}x${height}: checked sidebar scrolling, filters, channels, tasks, incremental records and lazy detail dialogs`);
    }
    assert.deepEqual(exceptions,[]);
    assert.deepEqual(failures,[]);
  } finally {
    console.log(`[content-smoke] screenshots: ${output}`);
    if(cdp)cdp.close();await stopProcess(browser);
    await new Promise(resolve=>server.close(resolve));
    fs.rmSync(profile,{recursive:true,force:true,maxRetries:3,retryDelay:100});
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
