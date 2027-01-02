/* P3-C 模型渠道管理增强：状态分层、搜索筛选、批量操作、安全复制、单模型检测、能力与近期统计。 */
    (function channelManagerExtension() {
      const CM_PRI_DEFAULT_SIZE = '832x1216';
      const CM_NAI_SIZES = ['832x1216', '1216x832', '1024x1024', '512x512'];
      const CM_NON_RES_SIZE = new Set(['自动', '原比例']);
      const CM_ERROR_LABELS = {
        auth: '鉴权失败', not_found: '模型/接口不存在', safety: '审核拦截', quota: '额度不足',
        param: '参数不兼容', timeout: '超时', network: '网络错误', server: '上游服务错误',
        rate_limit: '请求限流', unknown: '未知错误', fatal: '不可重试错误',
      };
      const CM_MODE_LABELS = { sequence: '顺序', random: '随机', fixed: '固定', composite: '综合', speed: '速度优先', stability: '稳定优先' };

      const cmState = {
        bound: false,
        kind: 'image',
        view: 'cards', // cards = 保留现有卡片编辑；focus = 专注模型调度视图
        search: '',
        filterState: 'all', // all | enabled | disabled | not_priority | in_priority
        selectedChannels: new Set(), // channel id or index key
        selectedModels: new Set(), // `${channelName}\u241f${model}`
        lastRenderedSignature: '',
        conflictReloadedAt: 0,
        metrics: { channels: {}, modelAttempts: {}, modelRecords: {} },
        recordsByKey: {},
        recordsByChannel: {},
        metricsAt: 0,
        metricsRequest: null,
        recordsRequest: null,
        metricsTimer: null,
        testTasks: new Map(), // key -> {taskId, model, timer, seq}
        testSeq: 0,
        draftKeysBySource: new Map(), // source channel key -> {api_key, api_keys} 仅内存
        copySource: null,
        copyDraftKeyInput: '',
        priorityExtraSignature: '',
      };

      function cmEsc(value) {
        if (typeof escapeHtml === 'function') return escapeHtml(String(value ?? ''));
        return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
      }
      function cmNotify(text, type = 'info') {
        if (typeof showToast === 'function') showToast(text, type);
      }
      function cmDeepCopy(value) {
        try { return JSON.parse(JSON.stringify(value)); } catch (_) { return value; }
      }
      function cmIsMaskedSecret(value) {
        const text = String(value || '').trim();
        if (!text) return true;
        if (['******', '[REDACTED]', '<REDACTED>', '«redacted»', 'redacted', 'masked', 'hidden', '已隐藏'].includes(text.toLowerCase())) return true;
        const compact = text.replace(/\s/g, '');
        return compact.length >= 3 && /^[*•●·]+$/.test(compact);
      }
      function cmRealKeysFrom(value) {
        const parts = [];
        const push = item => {
          if (Array.isArray(item)) { item.forEach(push); return; }
          String(item || '').split(/[\n\r,;]+/).map(s => s.trim()).filter(Boolean).forEach(s => parts.push(s));
        };
        push(value);
        return uniq(parts.filter(item => !cmIsMaskedSecret(item)));
      }
      function cmHasStoredSecret(ch) {
        return cmRealKeysFrom(ch?.api_keys).length > 0
          || cmRealKeysFrom(ch?.api_key).length > 0
          || ch?.api_key === '******' || ch?.api_key === '[REDACTED]'
          || (Array.isArray(ch?.api_keys) && ch.api_keys.some(v => cmIsMaskedSecret(v) && String(v || '').trim()));
      }
      function cmChannelKey(ch, index, kind) {
        return String(ch?.id || '').trim() || `${kind}:${index}`;
      }
      function cmModelKey(channelName, model) {
        return `${channelName}\u241f${model}`;
      }
      function cmIsNaiModel(ch, model) {
        const manual = ch?.model_provider_types?.[model] || '';
        const resolved = resolveModelProviderType(model, ch?.provider_type || 'openai', manual);
        if (resolved === 'novelai') return true;
        return String(model || '').toLowerCase().includes('nai-diffusion');
      }
      function cmModelProvider(ch, model) {
        return resolveModelProviderType(model, ch?.provider_type || 'openai', ch?.model_provider_types?.[model] || '');
      }
      const CM_PROVIDER_NAMES = {
        openai: 'OpenAI Images', openai_chat: 'OpenAI Chat 生图', gemini: 'Gemini 原生',
        gemini_openai: 'Gemini OpenAI 兼容', z_image_gitee: 'Gitee Z-Image', jimeng2api: '即梦 / Seedream',
        grok: 'Grok / xAI', agnes: 'Agnes', novelai: 'NovelAI 原生', hunyuan: '混元生图',
      };
      function cmProviderLabel(provider) {
        return CM_PROVIDER_NAMES[provider] || provider || '未知协议';
      }
      function cmChannelModels(ch) {
        return (ch?.enabled_models?.length ? ch.enabled_models : (ch?.model ? [ch.model] : [])).filter(Boolean);
      }
      function cmPriorityItems() {
        if (typeof textList === 'function' && $('priorityList')) return textList('priorityList');
        return uniq((CONFIG.enabled_image_model_priority || []).map(item => String(item || '').trim()).filter(Boolean));
      }
      function cmWritePriorityItems(items) {
        const next = uniq(items.map(item => String(item || '').trim()).filter(Boolean));
        CONFIG.enabled_image_model_priority = next.slice();
        if ($('priorityList')) $('priorityList').value = next.join('\n');
        if (typeof renderPriorityRows === 'function') renderPriorityRows('image');
        if (typeof refreshPriorityPicker === 'function') refreshPriorityPicker('image');
      }
      function cmIsInPriority(ch, model, items = null) {
        const list = items || cmPriorityItems();
        const label = `${ch?.name}/${model}`;
        const colon = `${ch?.name}:${model}`;
        // 与后端一致：裸模型名匹配所有拥有该模型名的已启用渠道
        return list.some(entry => {
          const item = String(entry || '').trim();
          return item === label || item === colon || item === model;
        });
      }
      function cmIsModelRoutingEnabled(ch, model, items = null) {
        if (!ch || ch.enabled === false) return false;
        if (!cmChannelModels(ch).includes(model)) return false;
        const list = items || cmPriorityItems();
        if (list.length) return cmIsInPriority(ch, model, list);
        return true;
      }
      function cmCallMode() {
        const raw = ($('imageModelCallMode') && $('imageModelCallMode').value) || CONFIG.image_model_call_mode || 'sequence';
        return CM_MODE_LABELS[raw] ? raw : 'sequence';
      }
      function cmFormatTime(value) {
        if (value == null || value === '') return '';
        let date;
        if (typeof value === 'number' || /^\d+(\.\d+)?$/.test(String(value))) {
          const num = Number(value);
          if (!Number.isFinite(num) || num <= 0) return '';
          date = new Date(num < 1e12 ? num * 1000 : num);
        } else {
          date = new Date(String(value).replace(' ', 'T'));
        }
        if (!Number.isFinite(date.getTime())) return String(value).slice(0, 19);
        const pad = n => String(n).padStart(2, '0');
        return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
      }
      function cmIsSectionVisible() {
        const section = $('channels');
        if (!section) return false;
        if (!section.classList.contains('active')) return false;
        return typeof document.hidden === 'boolean' ? !document.hidden : true;
      }

      // ---------- 统计与最近成功/失败读取 ----------
      function cmLookupMetric(bucket, ch, model) {
        if (!bucket) return null;
        return bucket[`${ch.name}/${model}`] || bucket[`${ch.name}:${model}`] || bucket[model] || null;
      }
      function cmHealthText(ch, model) {
        const stat = cmLookupMetric(cmState.metrics.modelAttempts, ch, model);
        const rec = cmState.recordsByKey[cmModelKey(ch.name, model)];
        const parts = [];
        if (stat && Number(stat.attempts) > 0) {
          const rate = (Number(stat.success_rate || 0) * 100).toFixed(1);
          parts.push(`尝试 ${stat.success ?? 0}/${stat.attempts} 成功（${rate}%）`);
          if (Number(stat.average_elapsed_seconds) > 0) parts.push(`均耗 ${Number(stat.average_elapsed_seconds).toFixed(1)}s`);
        }
        if (rec) {
          const ok = rec.success !== false && rec.status !== 'failed';
          const when = cmFormatTime(rec.time || rec.created_ts);
          if (ok) {
            parts.push(`最近成功 ${when || ''}${rec.elapsed_seconds ? ` · ${Number(rec.elapsed_seconds).toFixed(1)}s` : ''}`.trim());
          } else {
            const reason = String(rec.error || rec.failure_reason || rec.failure_reasons?.[0]?.error || '').slice(0, 80);
            parts.push(`最近失败 ${when || ''}${reason ? `：${reason}` : ''}`.trim());
          }
        } else if (!parts.length) {
          return '近期统计：暂无样本';
        }
        return parts.join(' · ');
      }
      function cmChannelHealthLine(ch) {
        const row = cmState.metrics.channels?.[ch.name];
        const attempts = Number(row?.attempts || 0);
        const base = attempts > 0
          ? `渠道 ${row.success ?? 0}/${attempts} 次成功（${(Number(row.success_rate || 0) * 100).toFixed(1)}%）`
          : '';
        return base || '';
      }

      async function cmRefreshMetrics(force = false) {
        if (!cmIsSectionVisible()) return false;
        if (cmState.metricsRequest) return cmState.metricsRequest;
        if (!force && Date.now() - cmState.metricsAt < 60000) return true;
        const seq = ++cmState.testSeq;
        cmState.metricsRequest = api('/api/metrics?window=24h')
          .then(res => {
            if (!cmIsSectionVisible()) return false;
            const d = res.data || {};
            cmState.metrics = {
              channels: d.channels || {},
              modelAttempts: d.model_attempts || {},
              modelRecords: d.models || {},
            };
            cmState.metricsAt = Date.now();
            cmRefreshCardHealthInPlace();
            return true;
          })
          .catch(() => false)
          .finally(() => { cmState.metricsRequest = null; });
        return cmState.metricsRequest;
      }

      async function cmRefreshRecords(force = false) {
        if (!cmIsSectionVisible()) return false;
        if (cmState.recordsRequest) return cmState.recordsRequest;
        if (!force && cmState.recordsAt && Date.now() - cmState.recordsAt < 60000) return true;
        cmState.recordsRequest = api('/api/records?limit=200&offset=0')
          .then(res => {
            const list = Array.isArray(res.data) ? res.data : [];
            const byKey = {}, byChannel = {};
            for (const row of list) {
              if (!row || typeof row !== 'object') continue;
              const model = String(row.model || '').trim();
              const used = String(row.used_model || '').trim();
              let channel = String(row.channel || '').trim();
              let modelName = model;
              if (!channel && used.includes('/')) {
                const idx = used.indexOf('/');
                channel = used.slice(0, idx);
                if (!modelName) modelName = used.slice(idx + 1);
              }
              if (!modelName) continue;
              if (channel) {
                const key = cmModelKey(channel, modelName);
                if (!byKey[key]) byKey[key] = row;
                if (!byChannel[channel]) byChannel[channel] = row;
              }
            }
            cmState.recordsByKey = byKey;
            cmState.recordsByChannel = byChannel;
            cmState.recordsAt = Date.now();
            cmRefreshCardHealthInPlace();
            return true;
          })
          .catch(() => false)
          .finally(() => { cmState.recordsRequest = null; });
        return cmState.recordsRequest;
      }

      function cmEnsureMetricsTimer() {
        clearInterval(cmState.metricsTimer);
        cmState.metricsTimer = null;
        if (!cmIsSectionVisible()) return;
        // 低频刷新（90s），且仅当「模型渠道」页可见时启动；切走或隐藏立即停止
        cmState.metricsTimer = setInterval(() => {
          if (!cmIsSectionVisible()) { cmEnsureMetricsTimer(); return; }
          void cmRefreshMetrics(false);
          void cmRefreshRecords(false);
        }, 90000);
      }

      function cmRefreshCardHealthInPlace() {
        for (const node of document.querySelectorAll('[data-cm-health]')) {
          const chIdx = Number(node.dataset.cmCh);
          const model = node.dataset.cmModel;
          const ch = (CONFIG.image_channels || [])[chIdx];
          if (!ch || model === '__channel__') continue;
          const text = cmHealthText(ch, model);
          if (node.textContent !== text) node.textContent = text;
          node.title = text;
        }
        for (const node of document.querySelectorAll('[data-cm-ch-health]')) {
          const ch = (CONFIG.image_channels || [])[Number(node.dataset.cmChHealth)];
          const text = ch ? cmChannelHealthLine(ch) : '';
          if (node.textContent !== text) { node.textContent = text; node.hidden = !text; }
        }
      }

      // ---------- 支持尺寸与能力 ----------
      function cmModelCapabilities(ch, model) {
        const provider = cmModelProvider(ch, model);
        const nai = provider === 'novelai' || cmIsNaiModel(ch, model);
        const tags = [];
        if (nai) {
          tags.push({ text: `NAI尺寸 ${CM_NAI_SIZES.join('/')}`, cls: 'warn' });
          tags.push({ text: '不拼 -model', cls: 'muted' });
        } else {
          tags.push({ text: '比例 自动/原比例/1:1/2:3/3:2/3:4/4:3/9:16/16:9等', cls: '' });
          tags.push({ text: '分辨率 1K/2K/4K/8K（上游支持为准）', cls: '' });
        }
        if ((ch.image_to_text_models || []).includes(model)) tags.push({ text: '图转文 image_to_text', cls: 'good' });
        if ((ch.prompt_en_models || []).includes(model)) tags.push({ text: '词转英 prompt_en', cls: 'good' });
        const limit = Number(ch.model_concurrency_limits?.[model] || 0);
        if (limit > 0) tags.push({ text: `并发≤${limit}`, cls: 'muted' });
        const pid = ch.model_download_proxy_ids?.[model];
        if (pid) tags.push({ text: '下载走独立代理', cls: 'muted' });
        if (cmIsNaiModel(ch, model) && nai) {
          tags.push({ text: 'NAI 白名单权限沿用', cls: 'warn' });
        }
        return tags;
      }

      // ---------- 过滤与签名 ----------
      function cmMatchesFilter(ch, index, kind) {
        const query = cmState.search.trim().toLowerCase();
        const enabled = ch.enabled !== false;
        const models = cmChannelModels(ch);
        const items = kind === 'image' ? cmPriorityItems() : [];
        const channelMatchesQuery = !query
          || String(ch.name || '').toLowerCase().includes(query)
          || String(ch.id || '').toLowerCase().includes(query)
          || cmProviderLabel(ch.provider_type).toLowerCase().includes(query)
          || models.some(m => m.toLowerCase().includes(query));

        const modelMatchesFilter = model => {
          const inPri = kind === 'image' && cmIsInPriority(ch, model, items);
          if (cmState.filterState === 'not_priority') return kind === 'image' && !inPri;
          if (cmState.filterState === 'in_priority') return kind === 'image' && inPri;
          return true;
        };
        const matchingModels = models.filter(modelMatchesFilter).filter(model =>
          !query || model.toLowerCase().includes(query) || String(ch.name || '').toLowerCase().includes(query)
        );
        // 模型级筛选时只显示有命中模型的渠道（除非无关键词且渠道名本身匹配且为纯搜索渠道名）
        if (cmState.filterState === 'not_priority' || cmState.filterState === 'in_priority') {
          if (!channelMatchesQuery || !matchingModels.length) return false;
        } else if (!channelMatchesQuery) {
          return false;
        }
        if (cmState.filterState === 'enabled' && !enabled) return false;
        if (cmState.filterState === 'disabled' && enabled) return false;
        return { visible: true, models: matchingModels };
      }

      function cmPriorityModeSummary() {
        const items = cmPriorityItems();
        const mode = cmCallMode();
        if (['composite','speed','stability'].includes(mode)) {
          return `按${CM_MODE_LABELS[mode]}调度${items.length ? '优先级列表中的启用模型' : '全部启用模型'}，保留手动排列顺序。`;
        }
        if (!items.length) return `当前未设置优先级：自动调度回退到全部已启用模型（${CM_MODE_LABELS[mode]}模式${mode === 'random' ? '随机 1 个' : mode === 'fixed' ? '取第 1 个' : '按顺序尝试'}）。`;
        if (mode === 'fixed') return `优先级列表非空：固定模式只调度列表中的首个可用模型（其余仅可显式指定）。`;
        if (mode === 'random') return `优先级列表非空：随机模式仅从优先级列表已启用模型中抽取 1 个。`;
        return `优先级列表非空（${items.length} 项）：顺序模式仅使用优先级内已启用模型依次尝试；未入优先级模型不会被自动调度。`;
      }

      function cmStatusBadges(ch, model, kind) {
        const chOn = ch.enabled !== false;
        const mOn = cmChannelModels(ch).includes(model);
        const items = kind === 'image' ? cmPriorityItems() : [];
        const inPri = kind === 'image' && cmIsInPriority(ch, model, items);
        const mode = kind === 'image' ? cmCallMode() : 'sequence';
        const autoActive = cmIsModelRoutingEnabled(ch, model, items);
        const badges = [];
        badges.push(`<span class="cm-tag ${chOn ? 'good' : 'muted'}" title="状态①：channel.enabled">${chOn ? '渠道启用' : '渠道停用'}</span>`);
        badges.push(`<span class="cm-tag ${mOn ? 'good' : 'muted'}" title="状态②：模型在 enabled_models 中">${mOn ? '模型已启用' : '模型未启用'}</span>`);
        if (kind === 'image') {
          badges.push(inPri
            ? `<span class="cm-tag ${chOn && mOn ? 'good' : 'muted'}" title="在 enabled_image_model_priority 列表中">在优先级</span>`
            : `<span class="cm-tag warn" title="不在 enabled_image_model_priority 列表中">${items.length ? '未入优先级' : '未入优先级(列表空)'}</span>`);
          const dispatchText = autoActive
            ? (mode === 'fixed' && (inPri ? true : !items.length) && model === cmFirstFixedModel(items) ? '自动调度·当前固定目标' : `参与自动调度·${CM_MODE_LABELS[mode]}`)
            : '不参与自动调度';
          badges.push(`<span class="cm-tag ${autoActive ? 'good' : 'muted'}" title="状态③：结合渠道启用、模型启用、优先级列表与调用模式">${dispatchText}</span>`);
        } else {
          badges.push(`<span class="cm-tag ${chOn && mOn ? 'good' : 'muted'}">${chOn && mOn ? '辅助模型可用' : '辅助模型不可用'}</span>`);
        }
        return badges.join('');
      }

      function cmFirstFixedModel(items) {
        for (const item of items) {
          for (const ch of CONFIG.image_channels || []) {
            if (ch.enabled === false) continue;
            for (const model of cmChannelModels(ch)) {
              if (cmIsInPriority(ch, model, [item])) return `${ch.name}\u241f${model}`;
            }
          }
        }
        for (const ch of CONFIG.image_channels || []) {
          if (ch.enabled === false) continue;
          for (const model of cmChannelModels(ch)) return `${ch.name}\u241f${model}`;
        }
        return '';
      }

      // ---------- 卡片渲染（接管 channel_editor.js 钩子） ----------
      globalThis.renderChannelManagerCards = function renderChannelManagerCards(boxId, list, kind, emptyText) {
        if (!cmState.bound) cmBind();
        const box = $(boxId);
        if (!box) return false;
        ensureConfig();
        // 辅助渠道保留原有渲染，仅生图渠道使用增强卡片（也支持 audit 的基础筛选隐藏）
        if (kind === 'audit' && !cmState.search && cmState.filterState === 'all') {
          return cmRenderAuditPlain(box, list, kind, emptyText);
        }
        box.innerHTML = '';
        const source = Array.isArray(list) ? list : [];
        if (!source.length) {
          box.innerHTML = `<div class="card soft muted">${cmEsc(emptyText)}</div>`;
          cmRefreshToolbarCounts();
          return true;
        }
        source.forEach((ch, i) => {
          const filter = cmMatchesFilter(ch, i, kind);
          const visible = !!filter && filter.visible !== false;
          const card = document.createElement('div');
          card.className = 'card cm-card' + (visible ? '' : ' cm-unmatched');
          card.dataset.cmIndex = String(i);
          card.dataset.cmKind = kind;
          const chKey = cmChannelKey(ch, i, kind);
          const enabledCount = Number((ch.enabled_models || []).length);
          const cacheCount = Number((ch.models_cache || []).length);
          const items = kind === 'image' ? cmPriorityItems() : [];
          const inPriCount = kind === 'image'
            ? cmChannelModels(ch).filter(m => cmIsInPriority(ch, m, items)).length
            : 0;
          const pLabel = cmProviderLabel(ch.provider_type);
          const chHealth = kind === 'image' ? cmChannelHealthLine(ch) : '';
          const visibleModels = filter && filter.models ? filter.models : cmChannelModels(ch);
          const modelsHtml = kind === 'image' ? cmRenderModelLines(ch, i, visibleModels, cmState.view === 'focus') : '';
          const modelFilterActive = cmState.filterState === 'not_priority' || cmState.filterState === 'in_priority';
          const queryMatchesSubset = !!cmState.search.trim() && visibleModels.length < cmChannelModels(ch).length;
          const modelDisclosureOpen = modelFilterActive || queryMatchesSubset;
          card.innerHTML = `
            <div class="channel-row">
              <div>
                <div class="cm-channel-heading">
                  <label class="cm-select-check" title="勾选此渠道用于批量操作"><input type="checkbox" data-cm-select-channel="${cmEsc(chKey)}" ${cmState.selectedChannels.has(chKey) ? 'checked' : ''} aria-label="勾选渠道 ${cmEsc(ch.name || '')}"></label>
                  <b>${cmEsc(ch.name || '未命名')}</b>
                </div>
                <div class="actions" style="margin-top:6px">
                  <span class="pill gray">缓存 ${cacheCount}</span>
                  <span class="pill green">启用模型 ${enabledCount}</span>
                  <label class="channel-state-toggle"><span class="pill ${ch.enabled === false ? 'gray' : ''}" data-channel-state>${ch.enabled === false ? '已停用' : '使用中'}</span><input type="checkbox" role="switch" aria-label="渠道开关：${cmEsc(ch.name || '未命名')}" ${ch.enabled !== false ? 'checked' : ''}></label>
                </div>
              </div>
              <div class="actions" style="margin-top:0">
                <button class="secondary" type="button" data-act="edit">编辑</button>
                <button class="secondary" type="button" data-act="dup">${kind === 'image' ? '复制…' : '复制'}</button>
                <button class="danger" type="button" data-act="del">${PENDING_DELETE.key === `${kind}:${i}` ? '确认删除' : '删除'}</button>
              </div>
            </div>
            ${kind === 'image' ? `<details class="cm-model-disclosure" ${modelDisclosureOpen ? 'open' : ''}>
              <summary><span class="cm-model-disclosure-title">管理模型</span><span class="cm-model-disclosure-count">${enabledCount}</span></summary>
              <div class="cm-card-models">
                <div class="cm-provider-line">${cmEsc(pLabel)} · 调用模式 ${cmEsc(CM_MODE_LABELS[cmCallMode()])} · 密钥 ${cmHasStoredSecret(ch) ? '<span class="cm-masked-key">******</span>（已配置）' : '未配置'} · <span data-cm-inpri-count>在优先级 ${inPriCount}</span> ${chHealth ? `· <span data-cm-ch-health="${i}">${cmEsc(chHealth)}</span>` : `<span data-cm-ch-health="${i}" hidden></span>`}</div>
                ${modelsHtml || '<div class="muted cm-provider-line">没有符合筛选条件的已启用模型。</div>'}
              </div>
            </details>` : ''}
          `;

          const enableInput = card.querySelector('input[role="switch"]');
          enableInput.onchange = async event => {
            const currentList = channelListFor(kind) || [];
            const target = currentList[i];
            if (!target) return;
            const previous = target.enabled !== false;
            const want = !!event.target.checked;
            target.enabled = want;
            if (want && softDisableChannelIfNoModels(target)) {
              event.target.checked = false;
              target.enabled = false;
              setStatus('channelStatus', `${target.name || '渠道'} 还没有启用模型，已保持关闭`);
              return;
            }
            card.querySelector('[data-channel-state]').textContent = target.enabled === false ? '已停用' : '使用中';
            card.querySelector('[data-channel-state]').classList.toggle('gray', target.enabled === false);
            refreshModelSelectors();
            cmRefreshToolbarCounts();
            const saved = await scheduleChannelListAutoSave(kind);
            if (!saved) {
              const rollbackList = channelListFor(kind) || [];
              if (rollbackList[i]) rollbackList[i].enabled = previous;
              renderAllChannelLists();
              showToast(cmSaveFailMessage('渠道开关'), 'bad');
            } else {
              cmClearSelection();
            }
          };
          const selectBox = card.querySelector('[data-cm-select-channel]');
          selectBox.onchange = () => {
            if (selectBox.checked) cmState.selectedChannels.add(chKey);
            else cmState.selectedChannels.delete(chKey);
            cmRefreshToolbarCounts();
          };
          card.querySelector('[data-act="edit"]').onclick = () => openChannelModal(i, kind);
          card.querySelector('[data-act="dup"]').onclick = () => duplicateChannel(i, kind);
          card.querySelector('[data-act="del"]').onclick = () => removeChannel(i, kind);

          if (kind === 'image') cmBindModelLineEvents(card, i, ch.name);
          box.appendChild(card);
        });
        cmApplySearchAndFilterClasses();
        cmRefreshToolbarCounts();
        return true;
      };

      function cmRenderAuditPlain(box, list, kind, emptyText) {
        box.innerHTML = '';
        if (!list.length) {
          box.innerHTML = `<div class="card soft muted">${cmEsc(emptyText)}</div>`;
          return true;
        }
        list.forEach((ch, i) => {
          const card = document.createElement('div');
          card.className = 'card';
          const enabledCount = Number((ch.enabled_models || []).length);
          const cacheCount = Number((ch.models_cache || []).length);
          card.innerHTML = `
            <div class="channel-row">
              <div>
                <b>${cmEsc(ch.name || '未命名')}</b>
                <div class="actions" style="margin-top:6px">
                  <span class="pill gray">缓存 ${cacheCount}</span>
                  <span class="pill green">启用模型 ${enabledCount}</span>
                  <label class="channel-state-toggle"><span class="pill ${ch.enabled === false ? 'gray' : ''}" data-channel-state>${ch.enabled === false ? '已停用' : '使用中'}</span><input type="checkbox" role="switch" aria-label="渠道开关：${cmEsc(ch.name || '未命名')}" ${ch.enabled !== false ? 'checked' : ''}></label>
                </div>
              </div>
              <div class="actions" style="margin-top:0">
                <button class="secondary" type="button" data-act="edit">编辑</button>
                <button class="secondary" type="button" data-act="dup">复制</button>
                <button class="danger" type="button" data-act="del">${PENDING_DELETE.key === `${kind}:${i}` ? '确认删除' : '删除'}</button>
              </div>
            </div>`;
          const enableInput = card.querySelector('input[type="checkbox"]');
          enableInput.onchange = async event => {
            const target = (channelListFor(kind) || [])[i];
            if (!target) return;
            const previous = target.enabled !== false;
            target.enabled = !!event.target.checked;
            if (target.enabled && softDisableChannelIfNoModels(target)) {
              event.target.checked = false; target.enabled = false;
              setStatus('channelStatus', `${target.name || '渠道'} 还没有启用模型，已保持关闭`);
              return;
            }
            card.querySelector('[data-channel-state]').textContent = target.enabled === false ? '已停用' : '使用中';
            card.querySelector('[data-channel-state]').classList.toggle('gray', target.enabled === false);
            refreshModelSelectors();
            const saved = await scheduleChannelListAutoSave(kind);
            if (!saved) {
              const cur = (channelListFor(kind) || [])[i];
              if (cur) cur.enabled = previous;
              renderAllChannelLists();
              showToast('渠道开关保存失败，已恢复原状态', 'bad');
            }
          };
          card.querySelector('[data-act="edit"]').onclick = () => openChannelModal(i, kind);
          card.querySelector('[data-act="dup"]').onclick = () => duplicateChannel(i, kind);
          card.querySelector('[data-act="del"]').onclick = () => removeChannel(i, kind);
          box.appendChild(card);
        });
        return true;
      }

      function cmRenderModelLines(ch, chIndex, models, compact = false) {
        return models.map(model => {
          const enabledModels = ch.enabled_models || [];
          const mEnabled = enabledModels.includes(model);
          const inPri = cmIsInPriority(ch, model);
          const mKey = cmModelKey(ch.name, model);
          const caps = compact ? [] : cmModelCapabilities(ch, model);
          const nai = cmIsNaiModel(ch, model);
          const selected = cmState.selectedModels.has(mKey);
          const testTask = cmState.testTasks.get(mKey);
          const badges = cmStatusBadges(ch, model, 'image');
          const capsHtml = caps.map(tag => `<span class="cm-tag ${tag.cls}">${cmEsc(tag.text)}</span>`).join('');
          const safeTitle = cmEsc(`${ch.name}/${model}`);
          return `
            <div class="cm-model-line ${mEnabled ? '' : 'is-off'}" data-cm-model-row="${cmEsc(mKey)}">
              <div class="cm-model-main">
                <div style="display:flex;align-items:flex-start;gap:8px;min-width:0">
                  <label class="cm-select-check" title="勾选模型用于批量加入/移出优先级"><input type="checkbox" data-cm-select-model="${cmEsc(mKey)}" ${selected ? 'checked' : ''} aria-label="勾选模型 ${safeTitle}"></label>
                  <span class="cm-model-name" title="${safeTextTitle(safeTitle)}">${cmEsc(model)}</span>
                </div>
                <div class="cm-model-tags">${badges}</div>
                ${compact ? '' : `<div class="cm-model-tags">${capsHtml}</div>`}
                <div class="cm-model-health" data-cm-health data-cm-ch="${chIndex}" data-cm-model="${cmEsc(model)}" title="${safeTitle}">${cmEsc(cmHealthText(ch, model))}</div>
              </div>
              <div class="cm-model-actions">
                <button class="secondary mini" type="button" data-cm-model-act="toggle-model">${mEnabled ? '停用模型' : '启用模型'}</button>
                <button class="secondary mini" type="button" data-cm-model-act="toggle-priority">${inPri ? '移出优先级' : '加入优先级'}</button>
                <button class="secondary mini" type="button" data-cm-model-act="test" ${testTask ? 'disabled' : ''}>${testTask ? '检测中…' : '单模型检测'}</button>
              </div>
            </div>`;
        }).join('');
      }
      function safeTextTitle(text) { return text; }

      function cmBindModelLineEvents(card, chIndex, channelName) {
        card.querySelectorAll('[data-cm-select-model]').forEach(box => {
          box.onchange = () => {
            const key = box.getAttribute('data-cm-select-model');
            if (box.checked) cmState.selectedModels.add(key);
            else cmState.selectedModels.delete(key);
            cmRefreshToolbarCounts();
          };
        });
        card.querySelectorAll('[data-cm-model-row]').forEach(row => {
          const key = row.getAttribute('data-cm-model-row');
          const model = key.split('\u241f')[1] || '';
          const act = name => row.querySelector(`[data-cm-model-act="${name}"]`);
          act('toggle-model').onclick = () => cmToggleSingleModel(chIndex, channelName, model);
          act('toggle-priority').onclick = () => cmToggleSingleModelPriority(chIndex, channelName, model);
          act('test').onclick = () => cmRunSingleModelTest(channelName, model);
        });
      }

      async function cmToggleSingleModel(chIndex, channelName, model) {
        if (isChannelModalOpen()) { cmNotify('请先关闭渠道编辑弹窗', 'info'); return; }
        const list = channelListFor('image') || [];
        const ch = list.find(item => item.id === chIdFor(chIndex, channelName)) || list[chIndex] || list.find(item => item.name === channelName);
        if (!ch) return;
        const prevModels = (ch.enabled_models || []).slice();
        const prevEnabled = ch.enabled !== false;
        const cur = cmChannelModels(ch);
        if (cur.includes(model)) {
          setChannelEnabledModels(ch, cur.filter(m => m !== model));
        } else {
          setChannelEnabledModels(ch, cur.concat([model]));
          // 启用新模型时若渠道因无模型被自动关闭，同步打开渠道
          if (ch.enabled === false) ch.enabled = true;
        }
        renderAllChannelLists();
        refreshModelSelectors();
        const ok = await scheduleChannelListAutoSave('image');
        if (!ok) {
          ch.enabled_models = prevModels.slice();
          ch.model = prevModels[0] || '';
          ch.enabled = prevEnabled;
          renderAllChannelLists();
          refreshModelSelectors();
          cmNotify(cmSaveFailMessage('模型启用状态保存'), 'bad');
        }
      }
      function chIdFor(index, name) {
        return (CONFIG.image_channels || [])[index]?.id || '';
      }

      function cmToggleSingleModelPriority(chIndex, channelName, model) {
        if (isChannelModalOpen()) { cmNotify('请先关闭渠道编辑弹窗', 'info'); return; }
        const ch = (CONFIG.image_channels || [])[chIndex] || (CONFIG.image_channels || []).find(c => c.name === channelName);
        if (!ch) return;
        const items = cmPriorityItems().slice();
        const label = `${ch.name}/${model}`;
        const exists = cmIsInPriority(ch, model, items);
        let next;
        if (exists) {
          next = items.filter(item => !priorityEntryMatchesLabel(item, label));
        } else {
          // 统一写入规范的 ch/model 标签；裸模型名若已被他人手写也不重复追加
          next = items.includes(label) ? items : items.concat([label]);
        }
        const prevItems = items;
        cmWritePriorityItems(next);
        renderAllChannelLists();
        refreshModelSelectors();
        renderPriorityManagerBlock();
        scheduleChannelListAutoSave('image').then(ok => {
          if (!ok) {
            cmWritePriorityItems(prevItems);
            renderAllChannelLists();
            refreshModelSelectors();
            renderPriorityManagerBlock();
            cmNotify(cmSaveFailMessage('优先级保存'), 'bad');
          }
        });
      }

      function cmApplySearchAndFilterClasses() {
        for (const boxId of ['channelList', 'auditChannelList']) {
          const box = $(boxId);
          if (!box) continue;
          const kind = boxId === 'auditChannelList' ? 'audit' : 'image';
          const list = kind === 'audit' ? (CONFIG.audit_channels || []) : (CONFIG.image_channels || []);
          box.querySelectorAll('.card').forEach(card => {
            const i = Number(card.dataset.cmIndex ?? -1);
            if (i < 0 || i >= list.length) return;
            const filter = cmMatchesFilter(list[i], i, kind);
            card.classList.toggle('cm-unmatched', !(filter && filter.visible !== false));
          });
        }
      }

      // ---------- 工具栏挂载与状态 ----------
      function cmEnsureToolbar() {
        const pane = $('channelPaneImage');
        if (!pane) return null;
        let bar = $('cmExtToolbar');
        if (!bar) {
          bar = document.createElement('div');
          bar.id = 'cmExtToolbar';
          bar.innerHTML = `
            <details class="cm-tools">
              <summary><span>渠道与模型管理</span><span class="cm-tools-summary" data-cm-summary></span></summary>
              <div class="cm-tools-body">
                <div class="cm-toolbar-head">
                  <span class="cm-toolbar-title">筛选与批量操作</span>
                  <div style="display:flex;gap:6px;flex-wrap:wrap">
                    <button class="secondary" type="button" data-cm-top-act="refresh-metrics">刷新统计</button>
                    <button class="secondary" type="button" data-cm-top-act="reset">重置</button>
                  </div>
                </div>
                <div class="cm-filter-row">
                  <input id="cmSearchInput" type="search" placeholder="搜索渠道名、模型名或协议…" aria-label="搜索渠道或模型" autocomplete="off">
                  <select id="cmFilterState" aria-label="筛选状态">
                    <option value="all">全部渠道/模型</option>
                    <option value="enabled">仅渠道启用</option>
                    <option value="disabled">仅渠道停用</option>
                    <option value="not_priority">未入优先级的模型</option>
                    <option value="in_priority">已入优先级的模型</option>
                  </select>
                  <select id="cmViewMode" aria-label="渠道显示方式">
                    <option value="cards">标准卡片</option>
                    <option value="focus">精简模型状态</option>
                  </select>
                </div>
                <div class="muted" style="font-size:12px" data-cm-priority-hint></div>
                <div class="cm-batch-bar">
                  <span class="cm-batch-label" data-cm-ch-count>已选 0 个渠道</span>
                  <button class="secondary mini" type="button" data-cm-batch="select-all-visible-ch">全选筛选渠道</button>
                  <button class="secondary mini" type="button" data-cm-batch="enable-ch">批量启用渠道</button>
                  <button class="secondary mini" type="button" data-cm-batch="disable-ch">批量停用渠道</button>
                  <button class="secondary mini" type="button" data-cm-batch="add-visible-to-priority">筛选模型加入优先级</button>
                </div>
                <div class="cm-batch-models">
                  <span class="cm-batch-label" data-cm-m-count>已选 0 个模型</span>
                  <button class="secondary mini" type="button" data-cm-batch="select-visible-models">勾选筛选模型</button>
                  <button class="secondary mini" type="button" data-cm-batch="add-priority">加入优先级</button>
                  <button class="secondary mini" type="button" data-cm-batch="remove-priority">移出优先级</button>
                  <button class="secondary mini" type="button" data-cm-batch="clear-selection">清除勾选</button>
                </div>
              </div>
            </details>
          `;
          pane.insertBefore(bar, pane.firstChild);
          bar.querySelector('#cmSearchInput').addEventListener('input', event => {
            cmState.search = String(event.target.value || '');
            cmApplySearchAndFilterClasses();
            cmRefreshToolbarCounts();
          });
          bar.querySelector('#cmFilterState').addEventListener('change', event => {
            cmState.filterState = String(event.target.value || 'all');
            cmApplySearchAndFilterClasses();
            if (typeof renderChannels === 'function') renderChannels();
          });
          bar.querySelector('#cmViewMode').addEventListener('change', event => {
            cmState.view = String(event.target.value || 'cards');
            if (typeof renderChannels === 'function') renderChannels();
          });
          bar.querySelectorAll('[data-cm-top-act]').forEach(btn => {
            btn.onclick = () => {
              if (btn.dataset.cmTopAct === 'refresh-metrics') {
                cmState.metricsAt = 0; cmState.recordsAt = 0;
                void cmRefreshMetrics(true); void cmRefreshRecords(true);
                cmNotify('正在刷新近 24h 渠道/模型统计…', 'info');
              } else {
                cmState.search = ''; cmState.filterState = 'all';
                $('cmSearchInput').value = ''; $('cmFilterState').value = 'all';
                if (typeof renderChannels === 'function') renderChannels();
                cmRefreshToolbarCounts();
              }
            };
          });
          bar.querySelectorAll('[data-cm-batch]').forEach(btn => {
            btn.onclick = () => cmHandleBatchAction(btn.dataset.cmBatch);
          });
        }
        const paneAudit = $('channelPaneAudit');
        if (paneAudit) bar.hidden = paneAudit.classList.contains('active') || !$('channelPaneImage').classList.contains('active');
        return bar;
      }

      function cmRefreshToolbarCounts() {
        const bar = cmEnsureToolbar();
        if (!bar) return;
        bar.hidden = !$('channelPaneImage')?.classList.contains('active');
        const chCount = cmState.selectedChannels.size;
        const mCount = cmState.selectedModels.size;
        const chLabel = bar.querySelector('[data-cm-ch-count]');
        const mLabel = bar.querySelector('[data-cm-m-count]');
        if (chLabel) chLabel.textContent = `已选 ${chCount} 个渠道`;
        if (mLabel) mLabel.textContent = `已选 ${mCount} 个模型`;
        const summary = bar.querySelector('[data-cm-summary]');
        if (summary) {
          const channels = CONFIG.image_channels || [];
          const chOn = channels.filter(c => c.enabled !== false).length;
          let mOn = 0, mPri = 0;
          const priItems = cmPriorityItems();
          for (const ch of channels) {
            for (const m of cmChannelModels(ch)) {
              if (mOn !== undefined && cmIsModelRoutingEnabled(ch, m, priItems)) mOn += 1;
              if (cmIsInPriority(ch, m, priItems)) mPri += 1;
            }
          }
          summary.textContent = `共 ${channels.length} 渠道（启用 ${chOn}）· 自动调度可用模型 ${mOn} · 优先级内模型 ${mPri}`;
        }
        const hint = bar.querySelector('[data-cm-priority-hint]');
        if (hint) hint.textContent = cmPriorityModeSummary();
        for (const btn of bar.querySelectorAll('[data-cm-batch]')) {
          const key = btn.dataset.cmBatch;
          btn.disabled = ['enable-ch', 'disable-ch'].includes(key) ? chCount === 0
            : ['add-priority', 'remove-priority'].includes(key) ? mCount === 0 : false;
        }
      }

      function cmSaveFailMessage(action) {
        if (Date.now() - cmState.conflictReloadedAt < 10000) {
          return `${action}未保存：配置已被其他页面更新（409 冲突），已重新读取最新配置，未覆盖他人修改。请确认后重试。`;
        }
        return `${action}失败，已恢复原状态；请检查网络或上方状态提示。`;
      }

      function cmClearSelection() {
        cmState.selectedChannels.clear();
        cmState.selectedModels.clear();
        for (const input of document.querySelectorAll('[data-cm-select-channel], [data-cm-select-model]')) {
          input.checked = false;
        }
        cmRefreshToolbarCounts();
      }

      function cmVisibleImageChannelEntries() {
        const out = [];
        const box = $('channelList');
        for (const [i, ch] of (CONFIG.image_channels || []).entries()) {
          const filter = cmMatchesFilter(ch, i, 'image');
          if (filter && filter.visible !== false) out.push({ ch, i, models: filter.models || cmChannelModels(ch) });
        }
        return out;
      }

      async function cmHandleBatchAction(action) {
        if (isChannelModalOpen()) { cmNotify('请先关闭渠道编辑弹窗再批量修改', 'info'); return; }
        const list = CONFIG.image_channels || [];
        const selected = [];
        list.forEach((ch, i) => {
          const key = cmChannelKey(ch, i, 'image');
          if (cmState.selectedChannels.has(key)) selected.push({ ch, i });
        });
        if (action === 'select-all-visible-ch') {
          for (const { ch, i } of cmVisibleImageChannelEntries()) cmState.selectedChannels.add(cmChannelKey(ch, i, 'image'));
          renderAllChannelLists();
          return;
        }
        if (action === 'select-visible-models') {
          for (const { ch, models } of cmVisibleImageChannelEntries()) {
            for (const m of models) cmState.selectedModels.add(cmModelKey(ch.name, m));
          }
          renderAllChannelLists();
          return;
        }
        if (action === 'clear-selection') {
          cmClearSelection();
          renderAllChannelLists();
          return;
        }
        if (action === 'add-visible-to-priority') {
          const labels = [];
          for (const { ch, models } of cmVisibleImageChannelEntries()) {
            if (ch.enabled === false) continue;
            for (const m of models) if (!cmIsInPriority(ch, m)) labels.push(`${ch.name}/${m}`);
          }
          if (!labels.length) { cmNotify('当前筛选结果中没有需要新增的「启用渠道未入优先级模型」（或渠道均已停用）', 'info'); return; }
          const okConfirm = await confirmAction(`将当前筛选出的 ${labels.length} 个未入优先级模型加入 ${$('imageModelCallMode')?.value ? CM_MODE_LABELS[cmCallMode()] : ''} 优先级列表末尾？`, { title: '一键加入优先级', confirmText: '加入优先级', danger: false });
          if (!okConfirm) return;
          await cmSavePriorityItems(cmPriorityItems().concat(labels), `已将 ${labels.length} 个模型加入优先级`);
          return;
        }
        if (action === 'enable-ch' || action === 'disable-ch') {
          if (!selected.length) return;
          const enable = action === 'enable-ch';
          const prev = selected.map(({ ch }) => ({ ch, enabled: ch.enabled !== false, models: (ch.enabled_models || []).slice() }));
          let skipped = 0;
          for (const { ch } of selected) {
            ch.enabled = enable;
            if (enable) {
              if (!cmChannelModels(ch).length) { ch.enabled = false; skipped += 1; }
            }
          }
          renderAllChannelLists();
          refreshModelSelectors();
          const ok = await scheduleChannelListAutoSave('image');
          if (!ok) {
            for (const item of prev) { item.ch.enabled = item.enabled; item.ch.enabled_models = item.models.slice(); item.ch.model = item.models[0] || item.ch.model; }
            renderAllChannelLists();
            refreshModelSelectors();
            cmNotify(cmSaveFailMessage('批量启停'), 'bad');
            return;
          }
          cmClearSelection();
          cmNotify(`已${enable ? '启用' : '停用'} ${selected.length - skipped} 个渠道${skipped ? `，${skipped} 个无启用模型的渠道保持关闭` : ''}`, 'ok');
          return;
        }
        if (action === 'add-priority' || action === 'remove-priority') {
          if (!cmState.selectedModels.size) return;
          // 按所选渠道名+模型精确生成 ch/model 标签，避免给 NAI 模型附带 -model 参数或裸名歧义
          const labels = [];
          for (const key of cmState.selectedModels) {
            const [chName, model] = key.split('\u241f');
            const ch = list.find(item => item.name === chName);
            if (!ch) continue;
            if (!cmChannelModels(ch).includes(model)) continue; // 不在 enabled_models 的不加入调度
            labels.push(`${ch.name}/${model}`);
          }
          const prevItems = cmPriorityItems();
          if (action === 'add-priority') {
            const next = prevItems.slice();
            for (const label of labels) {
              const chName = label.slice(0, label.indexOf('/'));
              const model = label.slice(label.indexOf('/') + 1);
              const ch = list.find(c => c.name === chName);
              if (!cmIsInPriority(ch, model, next) && !next.includes(label)) next.push(label);
            }
            await cmSavePriorityItems(next, `已将 ${next.length - prevItems.length} 个模型加入优先级`);
          } else {
            const removeSet = new Set(labels);
            const next = prevItems.filter(item => !removeSet.has(item) && !labels.some(label => priorityEntryMatchesLabel(item, label)));
            await cmSavePriorityItems(next, `已移出 ${prevItems.length - next.length} 个优先级条目`);
          }
          cmClearSelection();
          renderAllChannelLists();
        }
      }

      async function cmSavePriorityItems(nextItems, okText) {
        const prev = cmPriorityItems();
        cmWritePriorityItems(nextItems);
        renderPriorityManagerBlock();
        renderAllChannelLists();
        const ok = await scheduleChannelListAutoSave('image');
        if (!ok) {
          // persistChannelListSnapshot 内部对 409 已 reloadConfigAfterConflict，普通失败也 restoreConfigFromServerSnapshot
          cmWritePriorityItems(textList('priorityList')?.length ? textList('priorityList') : (CONFIG.enabled_image_model_priority || []));
          renderAllPriorityRows();
          renderAllChannelLists();
          cmNotify(cmSaveFailMessage(okText || '优先级保存'), 'bad');
          return false;
        }
        cmNotify(okText || '优先级已保存', 'ok');
        return true;
      }

      // ---------- 复制渠道配置（密钥脱敏） ----------
      globalThis.openChannelManagerCopyDialog = function openChannelManagerCopyDialog(index, kind = 'image') {
        const list = channelListFor(kind) || [];
        const ch = list[index];
        if (!ch) return;
        cmEnsureCopyModal();
        cmState.copySource = { index, kind, id: ch.id, name: ch.name, key: cmChannelKey(ch, index, kind) };
        cmState.copyDraftKeyInput = '';
        $('cmCopyName').value = `${ch.name || 'channel'} 副本`;
        $('cmCopyIncludeKey').checked = false;
        $('cmCopyDraftKeyWrap').hidden = true;
        $('cmCopyDraftKeyInput').value = '';
        const hasKey = cmHasStoredSecret(ch);
        $('cmCopyKeyState').textContent = hasKey
          ? '已配置密钥（当前界面与保存载荷均显示 ******，不展示明文）。默认同源密钥复制到新渠道。'
          : '源渠道未配置密钥，副本保存前请补充 API Key。';
        $('cmCopyStatus').textContent = '复制后的渠道默认停用（enabled=false），不会立即抢占自动调度流量。';
        $('channelManagerCopyModal').classList.add('show');
        $('cmCopyName').focus({ preventScroll: true });
      };

      function cmEnsureCopyModal() {
        if ($('channelManagerCopyModal')) return;
        const modal = document.createElement('div');
        modal.id = 'channelManagerCopyModal';
        modal.className = 'modal-mask';
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        modal.setAttribute('aria-labelledby', 'cmCopyTitle');
        modal.innerHTML = `
          <div class="modal cm-modal">
            <div class="between">
              <h2 id="cmCopyTitle">复制渠道配置</h2>
              <button class="secondary mini modal-close" type="button" data-cm-copy-close data-modal-close>关闭</button>
            </div>
            <div class="cm-modal-body">
              <div><label for="cmCopyName">新渠道名称</label><input id="cmCopyName" type="text" maxlength="120" style="width:100%;min-height:44px;box-sizing:border-box"></div>
              <div class="cm-kv">
                <div>密钥显示</div><div><span class="cm-masked-key">******</span>（永不回显明文）</div>
                <div>源密钥状态</div><div id="cmCopyKeyState"></div>
                <div>新渠道状态</div><div>默认关闭 enabled=false；不会自动加入优先级列表</div>
              </div>
              <label class="cm-checkline">
                <input type="checkbox" id="cmCopyIncludeKey">
                <span><b>沿用源渠道已保存的密钥复制为新渠道</b><br><span class="muted" style="font-size:12px">推荐。服务端自动把同源凭据还原到新 id，全程不经明文离开服务器/浏览器。</span></span>
              </label>
              <div id="cmCopyDraftKeyWrap" hidden>
                <label for="cmCopyDraftKeyInput">包含密钥复制到本地草稿（仅在内存表单预填，可稍后在编辑弹窗保存）</label>
                <textarea id="cmCopyDraftKeyInput" rows="3" style="width:100%;box-sizing:border-box" placeholder="留空则沿用服务器已保存密钥；粘贴明文密钥也只存内存草稿"></textarea>
                <div class="muted" style="font-size:12px">安全说明：输入的密钥只保存在当前页面内存草稿对象中，不会写入剪贴板、toast、DOM data-* 属性或 console。</div>
              </div>
              <div class="actions" style="margin-top:0">
                <button class="secondary" type="button" id="cmCopyOpenDraftBtn" style="min-height:44px">仅生成草稿并在编辑弹窗预览（不落盘）</button>
                <button class="secondary" type="button" id="cmCopyExportMaskedBtn" style="min-height:44px">复制脱敏 JSON 到剪贴板</button>
              </div>
              <div id="cmCopyStatus" class="status cm-status-text"></div>
            </div>
            <div class="modal-footer cm-modal-footer">
              <button class="secondary" type="button" data-cm-copy-close data-modal-close>取消</button>
              <button class="ok" type="button" id="cmCopyConfirmBtn" style="min-height:44px">创建副本（默认停用）</button>
            </div>
          </div>`;
        document.body.appendChild(modal);
        modal.querySelectorAll('[data-cm-copy-close]').forEach(btn => btn.onclick = cmCloseCopyModal);
        modal.onclick = event => { if (event.target === modal) cmCloseCopyModal(); };
        $('cmCopyIncludeKey').onchange = () => {
          $('cmCopyDraftKeyWrap').hidden = !$('cmCopyIncludeKey').checked;
        };
        $('cmCopyName').addEventListener('keydown', event => {
          if (event.key === 'Enter') event.preventDefault();
        });
        $('cmCopyConfirmBtn').onclick = () => cmCommitCopyChannel(false);
        $('cmCopyOpenDraftBtn').onclick = () => cmCommitCopyChannel(true);
        $('cmCopyExportMaskedBtn').onclick = cmExportCopyMaskedJson;
        modal.addEventListener('keydown', event => {
          if (event.key === 'Tab') cmTrapModalFocus(event, modal);
        });
      }

      function cmCloseCopyModal() {
        const modal = $('channelManagerCopyModal');
        if (modal) modal.classList.remove('show');
        // 清空内存中临时粘贴的密钥输入
        cmState.copyDraftKeyInput = '';
        cmState.copySource = null;
        if ($('cmCopyDraftKeyInput')) $('cmCopyDraftKeyInput').value = '';
      }

      function cmTrapModalFocus(event, modal) {
        const controls = [...modal.querySelectorAll('button:not(:disabled), input:not(:disabled):not([type="hidden"]), select:not(:disabled), textarea:not(:disabled)')]
          .filter(el => el.offsetParent !== null || el.getClientRects().length > 0);
        if (!controls.length) return;
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {
          event.preventDefault(); last.focus();
        } else if (!event.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {
          event.preventDefault(); first.focus();
        }
      }

      function cmBuildSanitizedCopy(ch, name, includeRealKey = false) {
        const copy = cmDeepCopy(ch);
        copy.id = newChannelId();
        copy.name = name || `${ch.name || 'channel'} 副本`;
        copy.enabled = false;
        if (!includeRealKey) {
          delete copy.api_key;
          delete copy.api_keys;
          copy.api_key = cmHasStoredSecret(ch) ? '******' : '';
        }
        // 代理密码、extra 中可能的敏感键保持脱敏字符串，不导出原文
        if (copy.proxy) copy.proxy = String(copy.proxy).replace(/\/\/([^:/@\s]+):([^@\s/]+)@/g, '//$1:***@');
        return copy;
      }

      async function cmExportCopyMaskedJson() {
        const src = cmState.copySource;
        if (!src) return;
        const ch = (channelListFor(src.kind) || [])[src.index];
        if (!ch) return;
        const safe = cmBuildSanitizedCopy(ch, $('cmCopyName').value.trim(), false);
        safe.api_key = cmHasStoredSecret(ch) ? '******' : '';
        const publicFields = new Set(['name','enabled','provider_type','model','enabled_models',
          'image_to_text_models','prompt_en_models','concurrency_limit','protocol_lock','api_key','base_url']);
        for (const key of Object.keys(safe)) if (!publicFields.has(key)) delete safe[key];
        try {
          const url = new URL(safe.base_url);
          safe.base_url = ['http:', 'https:'].includes(url.protocol) ? url.origin : '';
        } catch (_) { delete safe.base_url; }
        const text = JSON.stringify(safe, null, 2);
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(text);
          else {
            const ta = document.createElement('textarea');
            ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
          }
          $('cmCopyStatus').textContent = '已将脱敏配置 JSON 复制到剪贴板（密钥为 ******）。';
        } catch (_) {
          $('cmCopyStatus').textContent = '剪贴板写入被浏览器拒绝，请使用导出或手动复制。';
        }
      }

      async function cmCommitCopyChannel(asDraftOnly) {
        const src = cmState.copySource;
        if (!src) return;
        const list = channelListFor(src.kind) || [];
        const sourceCh = list[src.index];
        if (!sourceCh || sourceCh.id !== src.id) { cmNotify('源渠道已变化，请刷新后重试', 'bad'); return; }
        const name = $('cmCopyName').value.trim() || `${sourceCh.name} 副本`;
        const typedKey = String($('cmCopyDraftKeyInput')?.value || '').trim();
        const includeDraftKey = $('cmCopyIncludeKey').checked && typedKey;

        if (asDraftOnly || includeDraftKey) {
          // 内存草稿路径：预填到新建编辑弹窗，由用户点「保存渠道」再持久化
          const draft = cmDeepCopy(sourceCh);
          draft.name = name;
          draft.enabled = false;
          if (includeDraftKey) {
            draft.api_key = typedKey;
            delete draft.api_keys;
          } else {
            draft.api_key = cmHasStoredSecret(sourceCh) ? '******' : '';
          }
          cmCloseCopyModal();
          switchChannelView(src.kind);
          addChannel(src.kind, { prefill: draft, keepDisabled: true });
          // 若内存中传入了明文 key，将弹窗 textarea 显示为掩码占位，避免在编辑弹窗中暴露；用户聚焦输入新值时替换
          if (includeDraftKey && $('modalApiKey')) {
            cmInstallMaskedModalKeyField(draft.api_key);
            $('modalStatus').textContent = '副本草稿已预填（密钥仅内存暂存，框内显示 ****** 掩码；点「保存渠道」落盘，点关闭放弃）。';
          } else {
            $('modalStatus').textContent = '副本草稿已预填（未落盘）；保存后才会加入渠道列表，默认保持关闭。';
          }
          return;
        }

        // 直接落盘路径：
        // 后端 _restore_web_channel_credentials 仅按相同 id 还原 '******' 掩码密钥，并为重复 id 自动分配全新 id。
        // 因此当源渠道已有服务端密钥时，在提交快照中临时使用源 id（放在源行之后），服务端还原密钥并自动改派新 id。
        const useServerRestore = cmHasStoredSecret(sourceCh);
        const confirmOk = await confirmAction(
          `确认创建副本「${name}」？\n新副本默认 enabled=false，不会自动加入优先级。\n${useServerRestore ? '密钥将由服务端从源渠道安全复制（界面不显示明文）。' : '源渠道无密钥，副本需后续编辑补充 API Key。'}`,
          { title: '创建停用副本', confirmText: '创建副本', danger: false }
        );
        if (!confirmOk) return;

        const prevSnapshotList = cmDeepCopy(list);
        const prevPriority = cmPriorityItems();
        // confirmAction 等待期间，更早排队的自动保存可能已用服务端响应整体替换 CONFIG（含 image_channels 数组）。
        // 因此在确认返回后重新获取当前最新数组，紧挨着 scheduleChannelListAutoSave（同步取快照）插入，避免写入过期引用。
        const freshList = channelListFor(src.kind) || [];
        const freshSource = freshList.find(item => item.id === src.id);
        if (!freshSource || freshSource.name !== src.name || freshList.some(item => item.name === name)) {
          cmNotify('源渠道已变化或副本名称重复，请重新选择并确认', 'bad');
          return;
        }
        const freshIndex = Math.max(0, freshList.indexOf(freshSource));
        const prevCopyNames = new Set(freshList.map(item => item.name));
        const copy = cmBuildSanitizedCopy(freshSource, name, false);
        if (useServerRestore) copy.id = freshSource.id; // 仅本次保存载荷临时同 id，服务端 _ensure_channel_ids 改派唯一新 id
        freshList.splice(freshIndex + 1, 0, normalizeChannel(copy));
        const button = $('cmCopyConfirmBtn');
        if (button) button.disabled = true;
        try {
          const ok = await scheduleChannelListAutoSave(src.kind);
          const serverHasCopy = (channelListFor(src.kind) || []).some(item => item.name === name);
          if (ok && (serverHasCopy || prevCopyNames.has(name))) {
            cmCloseCopyModal();
            renderAllChannelLists();
            refreshModelSelectors();
            cmNotify(`已创建停用副本「${name}」（默认 enabled=false，未入优先级）`, 'ok');
          } else if (ok) {
            // 本地 mutationSeq 已被更新操作取代但服务端未包含副本，明确提示而不误报成功
            renderAllChannelLists();
            refreshModelSelectors();
            cmNotify('副本未写入：期间有其他配置更新覆盖了本次提交，请重试创建副本。', 'bad');
          } else {
            // persistChannelListSnapshot 失败时内部已 restoreConfigFromServerSnapshot 或 reloadConfigAfterConflict
            renderAllChannelLists();
            refreshModelSelectors();
            cmNotify(cmSaveFailMessage('副本保存'), 'bad');
          }
        } finally {
          if (button) button.disabled = false;
        }
      }

      function cmInstallMaskedModalKeyField(realKey) {
        const field = $('modalApiKey');
        if (!field || !realKey || cmIsMaskedSecret(realKey)) return;
        // 用弱映射在闭包内保存真实值，DOM value 只放掩码标记；collectModalChannel 读取时由 getter 映射？
        // 不改原生 getter（避免破坏其他逻辑），改为拦截 modalApiKey 的 input 并在保存时由 storeModalChannel 保护。
        // 更简单且零泄露方案：不把真实值放进 DOM，保存时通过闭包变量替换 api_key。
        field.value = '******';
        cmDraftKeyStore.set(field, realKey);
        field.addEventListener('input', () => {
          if (cmDraftKeyStore.has(field)) cmDraftKeyStore.delete(field);
        }, { once: true });
      }
      const cmDraftKeyStore = new WeakMap();

      // ---------- 单模型检测 ----------
      function cmBuildSingleModelPayload(ch, model, options = {}) {
        const nai = cmIsNaiModel(ch, model) || cmModelProvider(ch, model) === 'novelai';
        const prompt = String(options.prompt || '').trim() || 'a simple blue circle on white background, minimal test pattern';
        const payload = {
          media_type: 'image',
          channel: ch.name,
          model: model,
          prompt,
          prompt_enhance: false,
          use_selfie_reference: false,
          count: 1,
          images: [],
        };
        if (nai) {
          payload.nai_size = normalizeNaiSizeSafe(options.naiSize || CONFIG.image?.nai_size || CM_PRI_DEFAULT_SIZE);
        } else {
          payload.aspect_ratio = options.aspectRatio || '1:1';
          payload.resolution = options.resolution || '1K';
        }
        // 绝不向 prompt 拼接 -model 参数：后端已用 targets=[self.target] 精确指定 model
        return payload;
      }
      function normalizeNaiSizeSafe(value) {
        const v = String(value || '').trim().toLowerCase().replace('×', 'x');
        return CM_NAI_SIZES.includes(v) ? v : CM_PRI_DEFAULT_SIZE;
      }

      async function cmRunSingleModelTest(channelName, model) {
        const ch = (CONFIG.image_channels || []).find(item => item.name === channelName);
        if (!ch) { cmNotify('渠道不存在', 'bad'); return; }
        if (ch.enabled === false) { cmNotify(`渠道「${ch.name}」已停用：后端测试接口不会调用禁用渠道，请先启用渠道`, 'info'); return; }
        if (!cmChannelModels(ch).includes(model)) { cmNotify(`模型「${model}」未在 enabled_models 中启用，请先启用该模型并保存`, 'info'); return; }

        const nai = cmIsNaiModel(ch, model) || cmModelProvider(ch, model) === 'novelai';
        cmEnsureTestModal();
        cmState.testSource = { channelName, model };
        $('cmTestModelName').textContent = `${ch.name} / ${model}`;
        $('cmTestPrompt').value = '';
        $('cmTestNaiWrap').hidden = !nai;
        if (nai) $('cmTestNaiSize').value = CONFIG.image?.nai_size || CM_PRI_DEFAULT_SIZE;
        $('cmTestStatus').textContent = nai
          ? 'NAI 模型：测试将使用 nai_size 参数，不会附加普通 -model 参数，且权限校验沿用现有策略。'
          : '将调用现有 POST /api/test-image-channel/tasks 测试指定渠道与模型（每次生成 1 张测试图，可能消耗额度）。';
        $('cmTestOutput').textContent = '';
        $('channelManagerTestModal').classList.add('show');
      }

      function cmEnsureTestModal() {
        if ($('channelManagerTestModal')) return;
        const modal = document.createElement('div');
        modal.id = 'channelManagerTestModal';
        modal.className = 'modal-mask';
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        modal.setAttribute('aria-labelledby', 'cmTestTitle');
        modal.innerHTML = `
          <div class="modal cm-modal">
            <div class="between">
              <h2 id="cmTestTitle">单模型检测</h2>
              <button class="secondary mini modal-close" type="button" data-cm-test-close data-modal-close>关闭</button>
            </div>
            <div class="cm-modal-body">
              <div style="font-weight:650;overflow-wrap:anywhere" id="cmTestModelName"></div>
              <div class="status cm-status-text" id="cmTestStatus"></div>
              <div><label for="cmTestPrompt">测试提示词（可选，留空使用简短测试图案；不会拼接 -model）</label><input id="cmTestPrompt" type="text" placeholder="留空使用默认测试提示词" style="width:100%;min-height:44px;box-sizing:border-box"></div>
              <div id="cmTestNaiWrap" hidden>
                <label for="cmTestNaiSize">NAI 尺寸</label>
                <select id="cmTestNaiSize" style="width:100%;min-height:44px">${CM_NAI_SIZES.map(s => `<option value="${s}">${s}</option>`).join('')}</select>
              </div>
              <div id="cmTestResultBox" hidden>
                <div class="muted" style="font-size:12px;margin-bottom:4px">检测结果摘要（已脱敏）</div>
                <pre class="cm-test-result card soft" id="cmTestOutput"></pre>
              </div>
            </div>
            <div class="modal-footer cm-modal-footer">
              <button class="secondary" type="button" data-cm-test-close data-modal-close>关闭</button>
              <button class="danger" type="button" id="cmTestCancelTaskBtn" style="min-height:44px;display:none">取消后台任务</button>
              <button class="ok" type="button" id="cmTestRunBtn" style="min-height:44px">开始检测（生成 1 张）</button>
            </div>
          </div>`;
        document.body.appendChild(modal);
        modal.querySelectorAll('[data-cm-test-close]').forEach(btn => btn.onclick = cmCloseTestModal);
        modal.onclick = event => { if (event.target === modal) cmCloseTestModal(); };
        $('cmTestRunBtn').onclick = cmStartTestFromModal;
        $('cmTestCancelTaskBtn').onclick = cmCancelCurrentTestTask;
        modal.addEventListener('keydown', event => {
          if (event.key === 'Tab') cmTrapModalFocus(event, modal);
        });
      }

      let cmModalActiveTaskKey = '';
      function cmCloseTestModal() {
        if ($('channelManagerTestModal')) $('channelManagerTestModal').classList.remove('show');
        cmModalActiveTaskKey = '';
      }

      async function cmStartTestFromModal() {
        const src = cmState.testSource;
        if (!src) return;
        const ch = (CONFIG.image_channels || []).find(item => item.name === src.channelName);
        if (!ch) return;
        const model = src.model;
        const mKey = cmModelKey(ch.name, model);
        if (cmState.testTasks.has(mKey)) { cmNotify('该模型已有检测任务在运行', 'info'); return; }
        const confirmed = await confirmAction(`确定用渠道「${ch.name}」的模型「${model}」实际生成 1 张测试图吗？（可能产生上游调用费用）`, { title: '确认单模型检测', confirmText: '开始检测', danger: false });
        if (!confirmed) return;

        const payload = cmBuildSingleModelPayload(ch, model, {
          prompt: $('cmTestPrompt').value,
          naiSize: $('cmTestNaiSize').value,
        });
        const runBtn = $('cmTestRunBtn');
        runBtn.disabled = true;
        runBtn.textContent = '提交中…';
        $('cmTestStatus').textContent = '正在提交后台检测任务…';
        try {
          // 使用既有 api()（内嵌走 bridge-sdk、独立 Web 走 token 鉴权）与既有任务端点
          const res = await api('/api/test-image-channel/tasks', { method: 'POST', body: JSON.stringify(payload) });
          const task = res.data || {};
          const taskId = task.task_id || '';
          if (!taskId) throw new Error('后台未返回 task_id');
          cmModalActiveTaskKey = mKey;
          const entry = { taskId, model, channel: ch.name, timer: null, seq: 0 };
          cmState.testTasks.set(mKey, entry);
          $('cmTestCancelTaskBtn').style.display = '';
          cmPollSingleModelTask(mKey, entry);
          renderAllChannelLists();
        } catch (error) {
          $('cmTestStatus').textContent = `提交失败：${String(error.message || error).slice(0, 300)}`;
          $('cmTestResultBox').hidden = false;
          $('cmTestOutput').textContent = String(error.message || error).slice(0, 1000);
          runBtn.disabled = false;
          runBtn.textContent = '重试检测';
        }
      }

      function cmSchedulePoll(mKey, entry, delay, cb) {
        clearTimeout(entry.timer);
        entry.timer = setTimeout(cb, delay);
      }

      function cmPollSingleModelTask(mKey, entry, failStreak = 0) {
        cmSchedulePoll(mKey, entry, 0, async () => {
          try {
            const res = await api(`/api/test-image-channel/tasks/${encodeURIComponent(entry.taskId)}`);
            const task = res.data || {};
            const status = String(task.status || '').toLowerCase();
            const visibleModal = cmModalActiveTaskKey === mKey && $('channelManagerTestModal')?.classList.contains('show');
            if (status === 'queued' || status === 'running') {
              if (visibleModal) {
                $('cmTestStatus').textContent = `检测任务 ${entry.taskId} ${status === 'queued' ? '排队中' : '生成中'}，已用 ${task.running_seconds || 0}s（可点「取消后台任务」中止）。`;
              }
              cmSchedulePoll(mKey, entry, 2000, () => cmPollSingleModelTask(mKey, entry, 0));
              return;
            }
            cmFinishSingleModelTask(mKey, task);
            if (visibleModal) {
              const result = (typeof testTaskResult === 'function') ? testTaskResult(task) : task;
              const ok = result && result.success === true;
              const err = result?.error || result?.response_data?.error || task.error || '';
              const elapsed = result?.elapsed_seconds || result?.task_elapsed_seconds || task.finished_ts - task.started_ts || '';
              $('cmTestStatus').textContent = ok
                ? `检测成功 ✓ 用时 ${Number(elapsed || 0).toFixed(1)}s`
                : `检测失败 ✗ ${String(err || '未返回成功结果').slice(0, 200)}`;
              $('cmTestResultBox').hidden = false;
              // 仅输出脱敏摘要字段，避免响应里携带的图片路径/调试大字段刷屏，更不输出任何凭据
              const summary = {
                success: !!ok, status: result?.status || status, used_model: result?.used_model || `${entry.channel}/${entry.model}`,
                elapsed_seconds: elapsed || undefined, error: err ? String(err).slice(0, 300) : undefined,
                reference_images: result?.reference_images, count: result?.generated_image_paths?.length || 0,
              };
              $('cmTestOutput').textContent = JSON.stringify(summary, null, 2);
            }
            void cmRefreshMetrics(true);
            void cmRefreshRecords(true);
          } catch (error) {
            const next = failStreak + 1;
            if (next < 8) {
              cmSchedulePoll(mKey, entry, 2000, () => cmPollSingleModelTask(mKey, entry, next));
            } else {
              cmFinishSingleModelTask(mKey, { success: false, error: error.message || String(error) });
              if (cmModalActiveTaskKey === mKey) {
                $('cmTestStatus').textContent = `查询任务状态失败：${String(error.message || error).slice(0, 200)}`;
              }
            }
          }
        });
      }

      function cmFinishSingleModelTask(mKey, result) {
        const entry = cmState.testTasks.get(mKey);
        if (entry) clearTimeout(entry.timer);
        cmState.testTasks.delete(mKey);
        if (cmModalActiveTaskKey === mKey) {
          cmModalActiveTaskKey = '';
          if ($('cmTestCancelTaskBtn')) $('cmTestCancelTaskBtn').style.display = 'none';
          if ($('cmTestRunBtn')) { $('cmTestRunBtn').disabled = false; $('cmTestRunBtn').textContent = '再次检测'; }
        }
        renderAllChannelLists();
      }

      async function cmCancelCurrentTestTask() {
        const mKey = cmModalActiveTaskKey;
        const entry = cmState.testTasks.get(mKey);
        if (!entry) return;
        try {
          await api(`/api/test-image-channel/tasks/${encodeURIComponent(entry.taskId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
          $('cmTestStatus').textContent = '已请求取消检测任务…';
        } catch (error) {
          try {
            await api(`/api/tasks/${encodeURIComponent(entry.taskId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
            $('cmTestStatus').textContent = '已请求取消检测任务…';
          } catch (err2) {
            $('cmTestStatus').textContent = `取消失败：${String(err2.message || err2).slice(0, 150)}`;
          }
        }
      }

      // ---------- 渠道编辑弹窗增强 ----------
      globalThis.decorateChannelModalHeader = function decorateChannelModalHeader(ch) {
        if (!ch || EDITING_CHANNEL_KIND !== 'image') return;
        let note = $('cmModalDispatchNote');
        const anchor = $('modalEnabled')?.closest('label')?.parentElement;
        if (!note && anchor) {
          note = document.createElement('div');
          note.id = 'cmModalDispatchNote';
          note.className = 'status cm-status-text';
          anchor.insertAdjacentElement('afterend', note);
        }
        if (!note) return;
        const pri = cmPriorityItems();
        const inCount = cmChannelModels(ch).filter(m => cmIsInPriority(ch, m, pri)).length;
        note.textContent = `三态说明：①渠道开关=${ch.enabled !== false ? '启用' : '关闭'}；②下方已启用模型数=${cmChannelModels(ch).length}；③当前有 ${inCount} 个模型在优先级列表中（${cmPriorityModeSummary()}）`;
      };
      globalThis.decorateChannelModalModels = function decorateChannelModalModels(ch) {
        if (!ch || EDITING_CHANNEL_KIND !== 'image') return;
        const rows = document.querySelectorAll('#enabledModels .model-row');
        const models = ch.enabled_models || [];
        rows.forEach((row, i) => {
          const model = models[i];
          if (!model) return;
          const inPri = cmIsInPriority(ch, model);
          let pill = row.querySelector('[data-cm-modal-pri]');
          if (!pill) {
            pill = document.createElement('span');
            pill.setAttribute('data-cm-modal-pri', '1');
            pill.style.cssText = 'font-size:11px;white-space:nowrap';
            row.querySelector('.actions')?.prepend(pill);
          }
          pill.className = `cm-tag ${inPri ? 'good' : 'warn'}`;
          pill.textContent = inPri ? '在优先级' : '未入优先级';
          pill.title = '优先级保存在渠道列表外层，需在列表点「加入优先级」或批量操作后生效';
        });
        cmSyncDraftKeyIntoModalSave(ch);
      };
      function cmSyncDraftKeyIntoModalSave() {
        const field = $('modalApiKey');
        if (!field || !cmDraftKeyStore.has(field) || !isChannelModalOpen()) return;
        // 内存草稿真实密钥仅通过草稿对象回填，绝不写 DOM data-* 或 toast
        const real = cmDraftKeyStore.get(field);
        if (EDITING_CHANNEL_IS_NEW && CHANNEL_DRAFT && !cmIsMaskedSecret(real)) {
          // 用户聚焦并输入新值时 WeakMap 条目已被 input 监听清除；未修改则回填内存草稿密钥
          const base = EDITING_CHANNEL_INDEX >= 0 ? channelListFor('image')[EDITING_CHANNEL_INDEX] : CHANNEL_DRAFT;
          if (base) base.api_key = real;
          if (field.value === '******') {
            // collectModalChannel 先读 textarea（'******'），随后 if (!ch.api_key && source.api_key) 分支不会触发，
            // 因此在 collectModalChannel 末尾用包装恢复真实值（见下方 hook）。
          }
        }
      }
      globalThis.onChannelModalClosedByManager = function onChannelModalClosedByManager() {
        // WeakMap 随 field 元素持续存在，清理当前弹窗的临时密钥映射
        const field = $('modalApiKey');
        if (field) cmDraftKeyStore.delete(field);
        const note = $('cmModalDispatchNote');
        if (note) note.remove();
      };

      // 拦截 collectModalChannel 返回的内存草稿密钥（仅当值仍为掩码且 WeakMap 存在草稿明文时）
      if (typeof collectModalChannel === 'function') {
        const origCollectModalChannel = collectModalChannel;
        collectModalChannel = function collectModalChannelWithDraftKey() {
          const ch = origCollectModalChannel.apply(this, arguments);
          const field = $('modalApiKey');
          if (field && cmDraftKeyStore.has(field)) {
            const real = cmDraftKeyStore.get(field);
            if (real && !cmIsMaskedSecret(real) && cmIsMaskedSecret(ch.api_key)) ch.api_key = real;
          }
          return ch;
        };
      }

      // ---------- 优先级块附加信息 ----------
      globalThis.renderChannelManagerPriorityExtra = function renderChannelManagerPriorityExtra() {
        const block = $('imagePriorityBlock');
        if (!block) return;
        let note = $('cmPriorityModeHint');
        if (!note) {
          note = document.createElement('div');
          note.id = 'cmPriorityModeHint';
          note.className = 'status cm-status-text';
          note.style.marginTop = '8px';
          const head = block.querySelector('p.muted') || block.querySelector('h3');
          if (head) head.insertAdjacentElement('afterend', note);
          else block.prepend(note);
        }
        note.textContent = cmPriorityModeSummary();
      };

      // ---------- 工具区同步与生命周期 ----------
      function cmSyncToolbarOnViewChange() {
        const bar = cmEnsureToolbar();
        if (!bar) return;
        const activeKind = $('channelPaneAudit')?.classList.contains('active') ? 'audit' : 'image';
        cmState.kind = activeKind;
        bar.hidden = activeKind !== 'image';
        cmRefreshToolbarCounts();
        cmEnsureMetricsTimer();
        if (activeKind === 'image' && cmIsSectionVisible()) {
          void cmRefreshMetrics(false);
          void cmRefreshRecords(false);
        }
      }

      function cmBind() {
        if (cmState.bound) return;
        cmState.bound = true;
        cmEnsureToolbar();

        // 包装现有切换/渲染函数：不改原函数文件，保持卡片编辑行为与既有 smoke 断言兼容
        if (typeof switchChannelView === 'function') {
          const origSwitch = switchChannelView;
          switchChannelView = function switchChannelViewWithExt(kind = 'image') {
            const result = origSwitch.apply(this, arguments);
            cmSyncToolbarOnViewChange();
            return result;
          };
        }
        if (typeof renderPriorityRows === 'function') {
          const origRenderPriorityRows = renderPriorityRows;
          renderPriorityRows = function renderPriorityRowsWithExt(kind = 'image') {
            const result = origRenderPriorityRows.apply(this, arguments);
            if (kind === 'image' && typeof renderPriorityManagerBlock === 'function') renderPriorityManagerBlock();
            if (cmState.bound) {
              // 优先级外部变更（如上下移/清空/手工加入）同步卡片徽标，防抖到微任务避免重入
              clearTimeout(cmState._prioritySyncTimer);
              cmState._prioritySyncTimer = setTimeout(() => {
                const sig = cmPriorityItems().join('\n');
                if (sig !== cmState.lastPriSig) {
                  cmState.lastPriSig = sig;
                  if (typeof renderChannels === 'function') renderChannels();
                }
              }, 0);
            }
            return result;
          };
        }
        if (typeof navigateToTab === 'function') {
          const origNavigate = navigateToTab;
          navigateToTab = function navigateToTabWithExt(tab, options) {
            const prevVisible = cmIsSectionVisible();
            const result = origNavigate.apply(this, arguments);
            setTimeout(() => {
              const nowVisible = cmIsSectionVisible();
              if (prevVisible !== nowVisible) cmSyncToolbarOnViewChange();
            }, 0);
            return result;
          };
        }
        if (typeof reloadConfigAfterConflict === 'function') {
          const origReloadConflict = reloadConfigAfterConflict;
          reloadConfigAfterConflict = async function reloadConfigAfterConflictWithExt() {
            cmState.conflictReloadedAt = Date.now();
            return origReloadConflict.apply(this, arguments);
          };
        }
        if (typeof loadConfig === 'function') {
          const origLoadConfig = loadConfig;
          loadConfig = async function loadConfigWithExt(force) {
            const result = await origLoadConfig.apply(this, arguments);
            cmState.selectedChannels.clear();
            cmState.selectedModels.clear();
            cmState.lastPriSig = cmPriorityItems().join('\n');
            renderAllChannelLists();
            cmSyncToolbarOnViewChange();
            return result;
          };
        }

        document.addEventListener('visibilitychange', () => {
          cmEnsureMetricsTimer();
          if (!document.hidden && cmIsSectionVisible()) void cmRefreshMetrics(false);
        });
        document.addEventListener('keydown', event => {
          if (event.key !== 'Escape') return;
          for (const id of ['channelManagerCopyModal', 'channelManagerTestModal']) {
            const m = $(id);
            if (m?.classList.contains('show')) {
              if (id === 'channelManagerCopyModal') cmCloseCopyModal(); else cmCloseTestModal();
            }
          }
        });

        // 首次进入渠道页时拉一次统计与近期记录
        if (cmIsSectionVisible()) {
          void cmRefreshMetrics(false);
          void cmRefreshRecords(false);
        }
      }

      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => cmBind(), { once: true });
      } else {
        cmBind();
      }
    })();
