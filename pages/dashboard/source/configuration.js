    function groupConfigValue(index, field) {
      return String(QQ_GROUP_ROWS[index]?.config?.[field] || (field === 'chat_type' ? 'none' : field === 'fixed_model' ? '' : 'default'));
    }
    function globalUsableGateActive() {
      return !!$('groupUsableEnabled')?.checked
        && (textList('groupUsableUsers').length > 0 || textList('groupUsableGroups').length > 0);
    }
    function updateGlobalUsableGateUi() {
      const active = globalUsableGateActive();
      const panel = $('groupUserAccessPanel');
      panel?.classList.toggle('group-policy-overridden', active);
      for (const id of ['groupBlockedUsers', 'groupWhitelistUsers']) {
        const input = $(id);
        if (input) input.disabled = active;
      }
      const note = $('groupUsableNote');
      if (note) note.hidden = !active;
      const save = $('saveGroupsBtn');
      if (save) save.disabled = false;
      if (QQ_GROUP_MODAL?.field === 'chat_type') renderGroupConfigModalOptions();
      renderGroupAccessSummary();
      renderQQGroups();
    }
    function renderGroupAccessSummary() {
      const target = $('groupAccessSummary');
      if (!target) return;
      const permission = CONFIG.permission || {};
      const format = (ids, kind, reasons = {}) => ids.map(id => {
        const reason = String(reasons?.[id] || '').trim();
        return `${id}(${kind}${reason ? `：${reason}` : ''})`;
      });
      const groups = [
        QQ_BOT_IDS.map(id => `${id}(机器人)`),
        format(textList('groupUsableUsers'), '可用'),
        format(textList('groupUsableGroups'), '可用群聊'),
        format(textList('groupBlockedUsers'), '黑名单', permission.blocked_user_reasons),
        format(textList('groupWhitelistUsers'), '白名单', permission.whitelist_user_reasons),
      ].filter(items => items.length).map(items => items.join(','));
      target.textContent = groups.length ? groups.join(' | ') : '暂无名单条目';
    }
    function groupConfigLabel(field, value) {
      const choices = field === 'chat_type' ? QQ_GROUP_CHAT_TYPES : field === 'preview_hidden_mode' ? QQ_GROUP_PREVIEW_MODES : QQ_GROUP_MODEL_MODES;
      return choices.find(item => item[0] === value)?.[1] || '未设置';
    }
    function closeGroupConfigModal() {
      $('groupConfigModal')?.classList.remove('show');
      QQ_GROUP_MODAL = null;
    }
    function openGroupConfigModal(index, field) {
      const row = QQ_GROUP_ROWS[index];
      if (!row) return;
      QQ_GROUP_MODAL = {index, field};
      const modal = $('groupConfigModal');
      const title = field === 'chat_type' ? '群聊类型' : field === 'model_priority_mode' ? '模型模式' : field === 'preview_hidden_mode' ? '预览隐藏' : '固定模型';
      $('groupConfigModalTitle').textContent = title;
      $('groupConfigModalHint').textContent = `${row.group_id}${row.group_name ? ` · ${row.group_name}` : ''}`;
      $('groupConfigSearchWrap').style.display = field === 'fixed_model' ? '' : 'none';
      $('groupConfigSearch').value = '';
      renderGroupConfigModalOptions();
      modal?.classList.add('show');
      modal?.querySelector('.group-config-option:not(:disabled), .group-config-audit input')?.focus();
    }
    function renderGroupConfigModalOptions() {
      const state = QQ_GROUP_MODAL;
      const body = $('groupConfigModalBody');
      if (!state || !body) return;
      const current = groupConfigValue(state.index, state.field);
      if (state.field === 'fixed_model') {
        const query = String($('groupConfigSearch')?.value || '').trim().toLowerCase();
        const models = QQ_GROUP_MODELS.filter(model => !query || model.toLowerCase().includes(query));
        body.innerHTML = models.length ? `<div class="group-config-model-list">${models.map(model => `<button class="group-config-option" type="button" aria-pressed="${model === current}" onclick="selectGroupConfigValue('${escapeJs(model)}')"><strong>${escapeHtml(model)}</strong><span>${model === current ? '当前使用' : '点击设为固定模型'}</span></button>`).join('')}</div>` : '<div class="group-config-empty">暂无匹配的已启用模型。</div>';
        return;
      }
      const choices = state.field === 'chat_type' ? QQ_GROUP_CHAT_TYPES : state.field === 'preview_hidden_mode' ? QQ_GROUP_PREVIEW_MODES : QQ_GROUP_MODEL_MODES;
      const overridden = state.field === 'chat_type' && globalUsableGateActive();
      body.innerHTML = `<div class="group-config-options">${choices.map(([value, label, hint]) => `<button class="group-config-option" type="button" aria-pressed="${value === current}" ${overridden ? 'disabled title="由全局可用名单覆盖"' : `onclick="selectGroupConfigValue('${value}')"`}><strong>${label}</strong><span>${hint}</span></button>`).join('')}</div>`;
      if (state.field === 'chat_type') {
        const row = QQ_GROUP_ROWS[state.index];
        const auditOptions = [['enable_prompt_audit', '提示词'], ['enable_output_audit', '成品图']].map(([field, label]) => {
          const enabled = row.config[field] ?? CONFIG.image?.[field] ?? false;
          return `<label><input type="checkbox" data-group-audit="${field}" aria-label="${escapeHtml(row.group_id)} ${label}审核" ${enabled ? 'checked' : ''} onchange="setGroupAuditEnabled(${state.index}, '${field}', this.checked)">${label}</label>`;
        }).join('');
        body.innerHTML += `<div class="group-config-audit"><span>审核：</span>${auditOptions}</div>`;
        body.innerHTML += `<div class="group-config-audit"><label><input type="checkbox" data-group-simple-mode aria-label="${escapeHtml(row.group_id)} 简洁模式" ${row.config.simple_mode ? 'checked' : ''} onchange="setGroupSimpleModeEnabled(${state.index}, this.checked)">简洁模式</label></div>`;
      }
    }
    function selectGroupConfigValue(value) {
      const state = QQ_GROUP_MODAL;
      const config = state && QQ_GROUP_ROWS[state.index]?.config;
      if (!state || !config) return;
      if (state.field === 'chat_type' && globalUsableGateActive()) return;
      config[state.field] = value;
      if (state.field === 'model_priority_mode' && value !== 'fixed') config.fixed_model = '';
      renderQQGroups();
      if (state.field === 'chat_type') {
        renderGroupConfigModalOptions();
        $('groupConfigModalBody').querySelector('.group-config-option[aria-pressed="true"]')?.focus();
      } else {
        closeGroupConfigModal();
      }
    }
    function setGroupAuditEnabled(index, field, enabled) {
      const config = QQ_GROUP_ROWS[index]?.config;
      if (!config || !['enable_prompt_audit', 'enable_output_audit'].includes(field)) return;
      config[field] = !!enabled;
    }
    function setGroupSimpleModeEnabled(index, enabled) {
      const config = QQ_GROUP_ROWS[index]?.config;
      if (config) config.simple_mode = !!enabled;
    }
    function renderQQGroups() {
      const body = $('groupConfigRows');
      if (!body) return;
      if (!QQ_GROUP_ROWS.length) {
        body.innerHTML = '<div class="group-config-empty">没有读取到 QQ 群，或当前没有可用 QQ 平台。</div>';
        return;
      }
      body.innerHTML = QQ_GROUP_ROWS.map((row, index) => {
        const config = row.config || {};
        const mode = config.model_priority_mode || 'default';
        const previewMode = config.preview_hidden_mode || 'default';
        const fixedPanel = mode === 'fixed' ? `<div class="group-config-fixed-panel"><strong>固定模型</strong><button class="group-config-trigger" type="button" onclick="openGroupConfigModal(${index}, 'fixed_model')"><span>${escapeHtml(config.fixed_model || '请选择模型')}</span></button></div>` : '';
        return `<div class="group-config-row" data-group-index="${index}" role="row">
          <div class="group-config-identity"><strong>${escapeHtml(row.group_id)}</strong><span title="${escapeHtml(row.group_name || '')}">${escapeHtml(row.group_name || '未命名群')}</span></div>
          <button class="group-config-trigger" data-config-field="chat_type" type="button" onclick="openGroupConfigModal(${index}, 'chat_type')" ${globalUsableGateActive() ? 'title="由全局可用名单覆盖"' : ''}><span>${escapeHtml(groupConfigLabel('chat_type', config.chat_type || 'none'))}</span></button>
          <button class="group-config-trigger" type="button" onclick="openGroupConfigModal(${index}, 'model_priority_mode')"><span>${escapeHtml(groupConfigLabel('model_priority_mode', mode))}</span></button>
          <button class="group-config-trigger" type="button" onclick="openGroupConfigModal(${index}, 'preview_hidden_mode')"><span>${escapeHtml(groupConfigLabel('preview_hidden_mode', previewMode))}</span></button>
        </div>${fixedPanel}`;
      }).join('');
    }
    async function loadQQGroups(force = false) {
      const loadSeq = ++QQ_GROUP_LOAD_SEQ;
      const mutationSeq = CONFIG_MUTATION_SEQ;
      try {
        setStatus('groupsStatus', '正在读取 QQ 群列表…');
        const res = await api('/api/qq-groups' + (force ? '?refresh=1' : ''));
        // Ignore a late refresh or a response superseded by a local save.
        if (loadSeq !== QQ_GROUP_LOAD_SEQ || mutationSeq !== CONFIG_MUTATION_SEQ) return;
        const data = res.data || {};
        if (data.permission && typeof data.permission === 'object') {
          const previous = CONFIG.permission || {};
          const list = value => (Array.isArray(value) ? value : String(value || '').split(/[\n,|]+/)).map(String).map(value => value.trim()).filter(Boolean);
          // Apply local additions/removals to the latest shared command lists.
          for (const [id, key] of [['groupUsableUsers', 'usable_users'], ['groupUsableGroups', 'usable_groups'], ['groupBlockedUsers', 'blocked_users'], ['groupWhitelistUsers', 'whitelist_users']]) {
            const before = list(previous[key]), draft = textList(id);
            const removed = new Set(before.filter(value => !draft.includes(value)));
            const merged = uniq([...list(data.permission[key]).filter(value => !removed.has(value)), ...draft.filter(value => !before.includes(value))]);
            if (JSON.stringify(draft) !== JSON.stringify(merged)) setTextList(id, merged);
          }
          if ($('groupUsableEnabled').checked === !!previous.usable_users_enabled) $('groupUsableEnabled').checked = !!data.permission.usable_users_enabled;
          CONFIG.permission = {...previous, ...data.permission};
          rememberConfigServerSnapshot({...CONFIG_SERVER_SNAPSHOT, permission: CONFIG.permission});
          if (Number(data.revision) > 0) CONFIG_REVISION = Number(data.revision);
        }
        QQ_GROUP_MODELS = Array.isArray(data.models) ? uniq(data.models) : [];
        QQ_BOT_IDS = Array.isArray(data.bot_ids) ? uniq(data.bot_ids.map(String)) : [];
        QQ_GROUP_ROWS = (Array.isArray(data.groups) ? data.groups : []).map(row => ({...row, config: {
          ...row.config,
          chat_type: row.config?.chat_type || 'none',
          model_priority_mode: row.config?.model_priority_mode || 'default',
          fixed_model: row.config?.fixed_model || '',
          preview_hidden_mode: row.config?.preview_hidden_mode || 'default',
        }}));
        $('saveGroupsBtn').disabled = false;
        const resultText = data.available ? `已读取 ${QQ_GROUP_ROWS.length} 个群` : (data.message || 'QQ 平台不可用');
        setStatus('groupsStatus', force ? '' : resultText);
        if (force) showToast(resultText, data.available ? 'ok' : 'info');
        updateGlobalUsableGateUi();
      } catch (error) {
        if (loadSeq !== QQ_GROUP_LOAD_SEQ || mutationSeq !== CONFIG_MUTATION_SEQ) return;
        const message = error.message || '读取群列表失败';
        setStatus('groupsStatus', force ? '' : message);
        if (force) showToast(message, 'bad');
      }
    }
    async function saveQQGroups() {
      const mutationSeq = ++CONFIG_MUTATION_SEQ;
      try {
        const rows = QQ_GROUP_ROWS.map(row => ({group_id: row.group_id, config: {...(row.config || {})}}));
        const blockedUsers = textList('groupBlockedUsers');
        const whitelistUsers = textList('groupWhitelistUsers');
        const blockedReasons = CONFIG.permission?.blocked_user_reasons || {};
        const whitelistReasons = CONFIG.permission?.whitelist_user_reasons || {};
        const permission = {
          usable_users: textList('groupUsableUsers'),
          usable_groups: textList('groupUsableGroups'),
          usable_users_enabled: $('groupUsableEnabled').checked,
          blocked_users: blockedUsers,
          blocked_user_reasons: Object.fromEntries(Object.entries(blockedReasons).filter(([id]) => blockedUsers.includes(id))),
          whitelist_users: whitelistUsers,
          whitelist_user_reasons: Object.fromEntries(Object.entries(whitelistReasons).filter(([id]) => whitelistUsers.includes(id))),
        };
        const previousGroups = CONFIG.group_chat_configs;
        const previousPermission = CONFIG.permission;
        // Keep later full-config writes from carrying an older group snapshot.
        // The endpoint below is queued, so this optimistic local state is
        // also the source for any config write submitted immediately after it.
        if (rows.length) CONFIG.group_chat_configs = Object.fromEntries(rows.map(row => [String(row.group_id), row.config]));
        CONFIG.permission = {...(CONFIG.permission || {}), ...permission};
        const payload = {groups: rows, permission};
        return enqueueConfigWrite(async () => {
          try {
            const requestPayload = {...payload};
            if (CONFIG_REVISION > 0) requestPayload.revision = CONFIG_REVISION;
            const result = await api('/api/qq-groups/config', {method:'POST', body: JSON.stringify(requestPayload)});
            if (Number(result.data?.revision) > 0) CONFIG_REVISION = Number(result.data.revision);
            if (mutationSeq !== CONFIG_MUTATION_SEQ) {
              rememberConfigServerSnapshot({
                ...(CONFIG_SERVER_SNAPSHOT || {}),
                ...(result.data?.group_chat_configs ? {group_chat_configs: result.data.group_chat_configs} : {}),
                ...(result.data?.permission ? {permission: result.data.permission} : {}),
              });
              return true;
            }
            if (rows.length) CONFIG.group_chat_configs = Object.fromEntries(rows.map(row => [String(row.group_id), row.config]));
            CONFIG.permission = {...(CONFIG.permission || {}), ...permission};
            if (result.data?.permission) CONFIG.permission = {...CONFIG.permission, ...result.data.permission};
            rememberConfigServerSnapshot({
              ...(CONFIG_SERVER_SNAPSHOT || {}),
              group_chat_configs: CONFIG.group_chat_configs,
              permission: CONFIG.permission,
            });
            updateGlobalUsableGateUi();
            showToast('群聊配置和访问名单已保存', 'ok');
            return true;
          } catch (error) {
            if (mutationSeq === CONFIG_MUTATION_SEQ) {
              if (rows.length) CONFIG.group_chat_configs = previousGroups;
              CONFIG.permission = previousPermission;
              updateGlobalUsableGateUi();
              if (error.status === 409) {
                CONFIG_MUTATION_SEQ += 1;
                await loadConfig();
                await loadQQGroups();
                showToast('配置已被其他页面更新，已重新读取，请确认后再保存', 'info');
                return false;
              }
              showToast(error.message || '保存群聊配置失败', 'bad');
            }
            return false;
          }
        });
      } catch (error) {
        showToast(error.message || '保存群聊配置失败', 'bad');
        return false;
      }
    }

    async function loadConfig(force = false) {
      if (!force && CONFIG_LOAD_REQUEST) return CONFIG_LOAD_REQUEST;
      if (!force && CONFIG_SERVER_SNAPSHOT
        && CONFIG_LOADED_MUTATION_SEQ === CONFIG_MUTATION_SEQ
        && Date.now() - CONFIG_LOADED_AT < CONFIG_READ_CACHE_TTL_MS) {
        renderProxyList();
        return CONFIG;
      }
      const loadSeq = ++CONFIG_LOAD_SEQ;
      const mutationSeq = CONFIG_MUTATION_SEQ;
      const request = (async () => {
        try {
          const res = await api('/api/config');
          if (loadSeq !== CONFIG_LOAD_SEQ || mutationSeq !== CONFIG_MUTATION_SEQ) return;
          CONFIG = res.data || {};
          if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
          if (!NAI_POOL_USER_SET && CONFIG.image && CONFIG.image.random_nai_pool) {
            NAI_PROMPT_POOL = CONFIG.image.random_nai_pool === 'nsfw' ? 'nsfw' : 'sfw';
            if ($('presetNaiPromptPool')) $('presetNaiPromptPool').value = NAI_PROMPT_POOL;
          }
          rememberConfigServerSnapshot(CONFIG);
          markConfigLoaded();
          if (typeof renderNaiPoolStatus === 'function' && typeof NAI_NSFW_STATUS !== 'undefined' && NAI_NSFW_STATUS) renderNaiPoolStatus();
          fillForms();
          renderProxyList();
          return CONFIG;
        } catch (e) {
          if (loadSeq === CONFIG_LOAD_SEQ) showToast(e.message || '配置读取失败', 'bad');
        }
      })().finally(() => {
        if (CONFIG_LOAD_REQUEST === request) CONFIG_LOAD_REQUEST = null;
      });
      CONFIG_LOAD_REQUEST = request;
      return request;
    }
    function configWriteBody(patch) {
      const body = {config: patch && typeof patch === 'object' ? patch : {}};
      if (CONFIG_REVISION > 0) body.revision = CONFIG_REVISION;
      return body;
    }
    function cloneConfigValue(value) {
      try { return JSON.parse(JSON.stringify(value)); }
      catch (_) { return value; }
    }
    function configPatchFromServerSnapshot(snapshot, domains = null) {
      const current = snapshot && typeof snapshot === 'object' ? snapshot : {};
      const baseline = CONFIG_SERVER_SNAPSHOT && typeof CONFIG_SERVER_SNAPSHOT === 'object'
        ? CONFIG_SERVER_SNAPSHOT : {};
      const keys = domains
        ? [...new Set(domains.filter(Boolean))]
        : [...new Set([...Object.keys(baseline), ...Object.keys(current)])];
      const patch = {};
      for (const key of keys) {
        const before = JSON.stringify(baseline[key]);
        const after = JSON.stringify(current[key]);
        if (before !== after) patch[key] = cloneConfigValue(current[key]);
        // Only the explicit pool action writes this field. An older autosave
        // snapshot may still be queued when the pool change is acknowledged.
        if (key === 'image' && patch.image) delete patch.image.random_nai_pool;
      }
      return patch;
    }
    function restoreConfigFromServerSnapshot() {
      if (!CONFIG_SERVER_SNAPSHOT || typeof CONFIG_SERVER_SNAPSHOT !== 'object') return false;
      try {
        CONFIG = JSON.parse(JSON.stringify(CONFIG_SERVER_SNAPSHOT));
      } catch (_) {
        return false;
      }
      ensureConfig();
      fillForms();
      return true;
    }
    async function reloadConfigAfterConflict() {
      CONFIG_MUTATION_SEQ += 1;
      await loadConfig(true);
      showToast('配置已被其他页面更新，已重新读取，请确认后再保存', 'info');
    }
    async function exportJsonConfig() {
      const modal = $('configExportModal');
      if (!modal) return;
      modal.classList.add('show');
      const mode = await new Promise(resolve => {
        const close = value => {
          modal.classList.remove('show');
          resolve(value);
        };
        $('configExportMaskedBtn').onclick = () => close('masked');
        $('configExportRawBtn').onclick = () => close('raw');
        $('configExportCancelBtn').onclick = () => close('');
        $('configExportCloseBtn').onclick = () => close('');
        modal.onclick = event => { if (event.target === modal) close(''); };
      });
      if (!mode) return;
      try {
        const res = await api(`/api/config/export?mode=${encodeURIComponent(mode)}`);
        const parsed = res.data || {};
        const blob = new Blob([JSON.stringify(parsed, null, 2) + '\n'], {type: 'application/json;charset=utf-8'});
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = 'selfie_image_config.json';
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2000);
        showToast(mode === 'raw' ? '原文配置 JSON 已导出，请妥善保管' : '脱敏配置 JSON 已导出', 'ok');
      } catch (e) {
        showToast(`配置 JSON 导出失败：${e.message}`, 'bad');
      }
    }
    async function importJsonConfigFile(file) {
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          throw new Error('配置必须是 JSON 对象');
        }
        $('configText').value = JSON.stringify(parsed, null, 2);
        showToast('配置 JSON 已导入编辑区，请点击保存 JSON', 'ok');
      } catch (e) {
        showToast(`配置 JSON 导入失败：${e.message}`, 'bad');
      }
    }
    document.getElementById('configImportFile')?.addEventListener('change', (event) => {
      const file = event.target.files && event.target.files[0];
      if (file) importJsonConfigFile(file);
      event.target.value = '';
    });
    let PERSIST_TAIL = Promise.resolve(true);
    function enqueueConfigWrite(run) {
      const next = PERSIST_TAIL.then(run, run);
      PERSIST_TAIL = next.then(() => true, () => true);
      return next;
    }
    async function persistConfig(renderAfterSave = false, okText = '配置已保存', options = {}) {
      const mutationSeq = ++CONFIG_MUTATION_SEQ;
      collectForms();
      const snapshot = JSON.parse(JSON.stringify(CONFIG || {}));
      const run = () => persistConfigNow(renderAfterSave, okText, {...options, mutationSeq, snapshot});
      return enqueueConfigWrite(run);
    }
    async function persistConfigNow(renderAfterSave = false, okText = '配置已保存', options = {}) {
      const mutationSeq = options.mutationSeq ?? CONFIG_MUTATION_SEQ;
      const toastOnOk = options.toast === true;
      const toastOnError = options.toastError !== false;
      const quiet = options.quiet === true;
      try {
        const snapshot = options.snapshot || (collectForms(), JSON.parse(JSON.stringify(CONFIG || {})));
        const patch = options.patch || configPatchFromServerSnapshot(snapshot, options.patchDomains || null);
        if (!Object.keys(patch).length) return true;
        const res = await api('/api/config', {method:'POST', body: JSON.stringify(configWriteBody(patch))});
        if (mutationSeq !== CONFIG_MUTATION_SEQ) {
          if (res.data) rememberConfigServerSnapshot(res.data);
          if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
          return true;
        }
        CONFIG = res.data || CONFIG;
        if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
        rememberConfigServerSnapshot(CONFIG);
        markConfigLoaded();
        ensureConfig();
        $('configText').value = JSON.stringify(CONFIG, null, 2);
        updateScheduleInjectionStatus();
        if (renderAfterSave) fillForms();
        else if (!quiet) {
          // Manual save may refresh lists.
          renderAllChannelLists();
          refreshModelSelectors();
        } else {
          // Keep selectors in sync without rebuilding cards.
          refreshModelSelectors();
        }
        if (toastOnOk && okText) setMultiStatus(okText, 'ok');
        return true;
      } catch (e) {
        if (mutationSeq !== CONFIG_MUTATION_SEQ) return true;
        if (e.status === 409) {
          await reloadConfigAfterConflict();
          return false;
        }
        restoreConfigFromServerSnapshot();
        if (toastOnError) setMultiStatus(e.message, 'bad');
        return false;
      }
    }
    async function saveAll() {
      await persistConfig(true, '配置已保存', { toast: true });
    }
    function scheduleAutoSave(okText = '', options = {}) {
      if (IS_FILLING || SUPPRESS_AUTOSAVE || !document.body.classList.contains('authed')) return;
      // 渠道弹窗未保存前不自动写入
      if (isChannelModalOpen() && options.allowWhileModal !== true) return;
      clearTimeout(AUTO_SAVE_TIMER);
      const reason = options.reason || 'form';
      // 输入框自动保存不刷「正在保存…」，避免每敲一字全页状态抖动
      AUTO_SAVE_TIMER = setTimeout(() => {
        persistConfig(false, okText || '', {
          toast: false,
          toastError: true,
          // Quiet autosave for form and channel-list changes
          quiet: reason === 'form' || reason === 'channel-list',
          patchDomains: reason === 'form'
            ? ['permission', 'image', 'schedule', 'enabled_image_model_priority', 'image_model_call_mode', 'allow_cross_model_fallback']
            : null,
        });
      }, options.delay != null ? options.delay : (reason === 'form' ? 900 : 650));
    }
    /** 主表单字段变更：仅配置页，不负责渠道弹窗/试画/记录。 */
    function scheduleFormAutoSave() {
      scheduleAutoSave('', { reason: 'form', silentStatus: true, toast: false });
    }
    /** 渠道列表结构化变更（删/复制/启停、优先级）：静默落盘。 */

    function enabledProxyOptions() {
      ensureConfig();
      const rows = Array.isArray(CONFIG.proxies) ? CONFIG.proxies : [];
      return rows.filter(p => p && p.enabled !== false && p.id);
    }
    function fillChannelProxyOptions(selectedId = '') {
      const sel = $('modalProxyId');
      if (!sel) return;
      const cur = selectedId || sel.value || '';
      const opts = ['<option value="">直连（不使用代理）</option>'];
      for (const p of enabledProxyOptions()) {
        const label = `${p.name || p.id} · ${(p.protocol || 'http').toUpperCase()} ${p.host}:${p.port}`;
        opts.push(`<option value="${escapeHtml(p.id)}">${escapeHtml(label)}</option>`);
      }
      // If selected is disabled/missing, still show it once
      if (cur && !opts.some(x => x.includes(`value="${escapeHtml(cur)}"`))) {
        const all = Array.isArray(CONFIG.proxies) ? CONFIG.proxies : [];
        const hit = all.find(p => p && p.id === cur);
        if (hit) {
          opts.push(`<option value="${escapeHtml(cur)}">${escapeHtml((hit.name || cur) + '（已停用）')}</option>`);
        }
      }
      sel.innerHTML = opts.join('');
      sel.value = cur;
    }
    function newProxyDraft() {
      return {id:'', name:'', protocol:'http', host:'', port:7890, username:'', password:'', enabled:true};
    }
    let EDITING_PROXY_INDEX = -1;
    let PROXY_DRAFT = null;
    function openProxyModal(index = -1) {
      ensureConfig();
      CONFIG.proxies = Array.isArray(CONFIG.proxies) ? CONFIG.proxies : [];
      EDITING_PROXY_INDEX = index;
      const isNew = index < 0;
      const row = isNew ? newProxyDraft() : Object.assign(newProxyDraft(), CONFIG.proxies[index] || {});
      PROXY_DRAFT = row;
      $('proxyModalTitle').textContent = isNew ? '添加代理' : '编辑代理';
      $('proxyName').value = row.name || '';
      $('proxyProtocol').value = row.protocol || 'http';
      $('proxyHost').value = row.host || '';
      $('proxyPort').value = row.port || 7890;
      $('proxyUser').value = row.username || '';
      $('proxyPass').value = '';
      $('proxyPass').placeholder = isNew ? '可空' : (row.has_auth || row.password ? '留空表示不修改密码' : '可空');
      $('proxyEnabled').checked = row.enabled !== false;
      $('proxyModalStatus').textContent = '';
      $('proxyModal').classList.add('show');
    }
    function closeProxyModal() {
      $('proxyModal').classList.remove('show');
      EDITING_PROXY_INDEX = -1;
      PROXY_DRAFT = null;
    }
    function collectProxyModal() {
      const isNew = EDITING_PROXY_INDEX < 0;
      const prev = (!isNew && CONFIG.proxies[EDITING_PROXY_INDEX]) ? CONFIG.proxies[EDITING_PROXY_INDEX] : newProxyDraft();
      const protocol = $('proxyProtocol').value || 'http';
      const host = $('proxyHost').value.trim();
      const port = Number($('proxyPort').value || 0);
      const username = $('proxyUser').value.trim();
      let password = $('proxyPass').value;
      if (!isNew && !password && (prev.password || prev.has_auth)) {
        // keep previous password if masked/blank on edit
        password = prev.password && prev.password !== '******' ? prev.password : (PROXY_DRAFT && PROXY_DRAFT._plain_password) || '';
        if (!password && prev.has_auth && prev.password === '******') {
          // need server-side keep: stash flag
          password = '';
        }
      }
      const name = $('proxyName').value.trim();
      const enabled = $('proxyEnabled').checked;
      if (!host) throw new Error('请填写 IP / 主机');
      if (!port || port < 1 || port > 65535) throw new Error('端口无效');
      const keepPassword = !isNew && Boolean(username) && Boolean(prev.username) && Boolean(prev.has_auth || prev.password) && !$('proxyPass').value;
      if (username && !password && !keepPassword) throw new Error('填写了账号时需要密码');
      if (!username && $('proxyPass').value) throw new Error('填写了密码时需要账号');
      if (!username) password = '';
      const id = prev.id || ('px_' + Math.random().toString(16).slice(2, 10));
      const row = {
        id,
        name: name || `${protocol}://${host}:${port}`,
        protocol,
        host,
        port,
        username,
        password,
        enabled,
        has_auth: Boolean(username),
      };
      // On edit with masked password and empty input: keep has_auth and omit password change by reusing sentinel
      if (keepPassword) {
        row.password = prev.password || '******';
        row.has_auth = true;
        row._keep_password = true;
      }
      return row;
    }
    async function saveProxyModal() {
      let previous = null;
      try {
        ensureConfig();
        CONFIG.proxies = Array.isArray(CONFIG.proxies) ? CONFIG.proxies : [];
        const row = collectProxyModal();
        previous = CONFIG.proxies.slice();
        if (row._keep_password) {
          // The server restores the password by the existing proxy ID.
          delete row._keep_password;
        }
        if (EDITING_PROXY_INDEX < 0) CONFIG.proxies.push(row);
        else CONFIG.proxies[EDITING_PROXY_INDEX] = row;
        $('proxyModalStatus').textContent = '保存中…';
        const ok = await persistConfig(false, '代理已保存', {
          toast: true,
          quiet: true,
          patchDomains: ['proxies'],
        });
        if (!ok) {
          $('proxyModalStatus').textContent = '保存失败';
          return;
        }
        closeProxyModal();
        renderProxyList();
        fillChannelProxyOptions($('modalProxyId') && $('modalProxyId').value);
      } catch (e) {
        if (previous) CONFIG.proxies = previous;
        $('proxyModalStatus').textContent = e.message || String(e);
      }
    }
    function proxyStatusCodeClass(code) {
      const n = Number(code);
      if (!Number.isFinite(n) || n <= 0) return 'mute';
      if (n >= 200 && n < 400) return 'ok';
      if (n === 401 || n === 403 || n === 404 || n === 429) return 'warn';
      if (n >= 500) return 'bad';
      return 'mute';
    }
    function formatProxyLocation(d) {
      if (!d || typeof d !== 'object') return '';
      if (d.location) return String(d.location);
      const parts = [d.city, d.region, d.country].map(x => String(x || '').trim()).filter(Boolean);
      let text = parts.join(' · ');
      const code = String(d.country_code || '').trim().toUpperCase();
      if (code && !text.includes(code)) text = text ? `${text} (${code})` : code;
      return text;
    }
    let PROXY_INFO_SEQ = 0;
    function closeProxyInfo() { PROXY_INFO_SEQ += 1; $('proxyInfoModal').classList.remove('show'); }
    function openProxyInfo(title, html) {
      const seq = ++PROXY_INFO_SEQ;
      $('proxyInfoTitle').textContent = title;
      $('proxyInfoBody').innerHTML = html;
      $('proxyInfoModal').classList.add('show');
      return seq;
    }
    function proxyUsage(proxyId) {
      const rows = [];
      for (const [kind, channels] of [['生图', CONFIG.image_channels], ['辅助', CONFIG.audit_channels]]) {
        for (const channel of channels || []) {
          if (!channel) continue;
          const usesChannel = channel.proxy_id === proxyId;
          if (usesChannel) rows.push({kind:kind + '渠道', channel:channel.name || channel.id || '未命名', model:''});
          for (const model of uniq(channel.enabled_models || [])) {
            if (!usesChannel && channel.model_download_proxy_ids?.[model] === proxyId) rows.push({kind:kind + '模型', channel:channel.name || channel.id || '未命名', model});
          }
        }
      }
      return rows;
    }
    function showProxyUsage(proxyId) {
      const rows = proxyUsage(proxyId);
      openProxyInfo('代理使用情况', rows.length ? rows.map(row => `<div class="proxy-usage-row"><span class="pill gray">${escapeHtml(row.kind)}</span><strong>${escapeHtml(row.channel)}</strong>${row.model ? `<span>${escapeHtml(row.model)}</span>` : ''}</div>`).join('') : '<div class="status">暂无渠道或已启用模型使用此代理</div>');
    }
    function renderProxyConnectSummary(index, d) {
      const box = $('proxyInfoBody');
      if (!box) return;
      const ok = !!d.success;
      const code = d.http_status != null ? d.http_status : '';
      const ms = d.latency_ms != null ? `${d.latency_ms} ms` : '—';
      const ip = d.ip_address || '—';
      const loc = formatProxyLocation(d) || '—';
      const org = d.org || '';
      box.classList.remove('empty');
      box.innerHTML = `
        <div class="proxy-kpi">
          <div class="cell"><div class="k">状态</div><div class="v">${ok ? '连通' : '失败'}${code !== '' ? ` · <span class="badge-code ${proxyStatusCodeClass(code)}">${escapeHtml(String(code))}</span>` : ''}</div></div>
          <div class="cell"><div class="k">延迟</div><div class="v">${escapeHtml(ms)}</div></div>
          <div class="cell"><div class="k">出口 IP</div><div class="v">${escapeHtml(String(ip))}</div></div>
        </div>
        <div class="proxy-kpi">
          <div class="cell" style="grid-column:1/-1"><div class="k">地理位置</div><div class="v">${escapeHtml(loc)}${org ? `<div class="meta" style="margin-top:4px;font-weight:500">${escapeHtml(org)}</div>` : ''}</div></div>
        </div>
        ${d.message ? `<div class="meta">${escapeHtml(d.message)}</div>` : ''}
      `;
    }
    function renderProxyQualitySummary(index, d) {
      const box = $('proxyInfoBody');
      if (!box) return;
      const rows = Array.isArray(d.results) ? d.results : [];
      const ip = d.ip_address || '';
      const loc = formatProxyLocation(d);
      const items = rows.map(r => {
        const code = r.http_status != null ? r.http_status : null;
        const codeHtml = code != null
          ? `<span class="badge-code ${proxyStatusCodeClass(code)}">${escapeHtml(String(code))}</span>`
          : `<span class="badge-code mute">无响应</span>`;
        const ms = r.latency_ms != null ? `${r.latency_ms}ms` : '';
        const ok = r.reachable || r.success;
        return `<div class="proxy-qitem">
          <div class="name">${escapeHtml(r.label || r.id || '')}</div>
          <div class="line">${codeHtml}<span>${ok ? '可达' : '不可达'}</span>${ms ? `<span>${escapeHtml(ms)}</span>` : ''}</div>
        </div>`;
      }).join('');
      box.classList.remove('empty');
      box.innerHTML = `
        <div class="proxy-kpi">
          <div class="cell"><div class="k">评分</div><div class="v">${escapeHtml(String(d.quality_grade || '-'))} · ${escapeHtml(String(d.quality_score ?? '-'))}</div></div>
          <div class="cell"><div class="k">可达</div><div class="v">${escapeHtml(String(d.ok_count ?? 0))}/${escapeHtml(String(d.total ?? rows.length))}</div></div>
          <div class="cell"><div class="k">出口 IP</div><div class="v">${escapeHtml(ip || '—')}</div></div>
        </div>
        ${loc ? `<div class="meta">位置 ${escapeHtml(loc)}${d.org ? ' · ' + escapeHtml(d.org) : ''}</div>` : ''}
        <div class="proxy-qgrid">${items || '<div class="meta">无结果</div>'}</div>
      `;
    }
    function renderProxyList() {
      ensureConfig();
      const box = $('proxyList');
      if (!box) return;
      const rows = Array.isArray(CONFIG.proxies) ? CONFIG.proxies : [];
      if (!rows.length) {
        box.innerHTML = '<div class="card soft muted">还没有代理。点右上角「添加代理」。</div>';
        return;
      }
      box.innerHTML = rows.map((p, i) => {
        const proto = String(p.protocol || 'http').toUpperCase();
        const auth = p.has_auth || p.username;
        const en = p.enabled !== false;
        const addr = `${p.host || ''}:${p.port || ''}`;
        return `<div class="proxy-card" data-proxy-index="${i}">
          <div class="proxy-card-head">
            <div class="proxy-title">
              <b>${escapeHtml(p.name || p.id || '未命名')}</b>
              <div class="proxy-chips">
                <span class="proxy-chip proto">${escapeHtml(proto)}</span>
                <span class="proxy-chip ${en ? 'on' : 'off'}">${en ? '已启用' : '已停用'}</span>
                ${auth ? '<span class="proxy-chip auth">认证</span>' : '<span class="proxy-chip">无认证</span>'}
                <button class="proxy-usage-button" type="button" data-act="usage" title="查看使用此代理的渠道和模型" aria-label="查看使用此代理的渠道和模型"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="3" width="6" height="6" rx="1"></rect><path d="M12 9v5M5 18v-4h14v4"></path><path d="M2 18h6v4H2zM16 18h6v4h-6z"></path></svg><span>${proxyUsage(p.id).length}</span></button>
              </div>
            </div>
          </div>
          <div class="proxy-addr">${escapeHtml(addr)}</div>
          <div class="proxy-actions">
            <label class="checkline"><input type="checkbox" data-act="en" ${en ? 'checked' : ''}>启用</label>
            <button class="secondary mini" type="button" data-act="edit">编辑</button>
            <button class="secondary mini" type="button" data-act="test">连通</button>
            <button class="secondary mini" type="button" data-act="quality">质量</button>
            <button class="danger mini" type="button" data-act="del" style="grid-column:1/-1">${PENDING_DELETE.key === `proxy:${i}` ? '确认删除' : '删除'}</button>
          </div>
        </div>`;
      }).join('');
      box.querySelectorAll('.proxy-card').forEach(card => {
        const idx = Number(card.getAttribute('data-proxy-index'));
        card.querySelector('[data-act="en"]').onchange = async (ev) => {
          CONFIG.proxies[idx].enabled = !!ev.target.checked;
          const chip = card.querySelector('.proxy-chip.on, .proxy-chip.off');
          if (chip) {
            chip.className = `proxy-chip ${ev.target.checked ? 'on' : 'off'}`;
            chip.textContent = ev.target.checked ? '已启用' : '已停用';
          }
          fillChannelProxyOptions($('modalProxyId') && $('modalProxyId').value);
          await persistConfig(false, '', {
            quiet: true,
            toast: false,
            toastError: true,
            patchDomains: ['proxies'],
          });
        };
        card.querySelector('[data-act="edit"]').onclick = () => openProxyModal(idx);
        card.querySelector('[data-act="usage"]').onclick = () => showProxyUsage(CONFIG.proxies[idx].id);
        card.querySelector('[data-act="del"]').onclick = async () => {
          const key = `proxy:${idx}`;
          if (PENDING_DELETE.key !== key) {
            clearTimeout(PENDING_DELETE.timer);
            PENDING_DELETE = {
              key,
              timer: setTimeout(() => {
                PENDING_DELETE = { key: '', timer: null };
                renderProxyList();
              }, 4000),
            };
            renderProxyList();
            showToast('再点一次「确认删除」才会删除代理', 'info');
            return;
          }
          clearTimeout(PENDING_DELETE.timer);
          PENDING_DELETE = { key: '', timer: null };
          const removed = CONFIG.proxies.splice(idx, 1)[0];
          const rid = removed && removed.id;
          if (rid) {
            for (const list of [CONFIG.image_channels, CONFIG.audit_channels]) {
              for (const ch of list || []) {
                if (ch && ch.proxy_id === rid) ch.proxy_id = '';
                if (ch?.model_download_proxy_ids) for (const [model, id] of Object.entries(ch.model_download_proxy_ids)) {
                  if (id === rid) delete ch.model_download_proxy_ids[model];
                }
              }
            }
          }
          renderProxyList();
          fillChannelProxyOptions();
          await persistConfig(false, '代理已删除', {
            quiet: true,
            toast: true,
            patchDomains: ['proxies', 'image_channels', 'audit_channels'],
          });
        };
        card.querySelector('[data-act="test"]').onclick = () => testProxyRow(idx, 'connect');
        card.querySelector('[data-act="quality"]').onclick = () => testProxyRow(idx, 'quality');
      });
    }
    async function testProxyRow(index, kind = 'connect') {
      const row = (CONFIG.proxies || [])[index];
      if (!row) return;
      const seq = openProxyInfo(`${row.name || row.id} · ${kind === 'connect' ? '连通检测' : '质量检测'}`, '<div class="status" role="status">正在检测…</div>');
      const box = $('proxyInfoBody');
      const body = row.id ? { id: row.id } : {
        protocol: row.protocol, host: row.host, port: row.port,
        username: row.username, password: row.password === '******' ? '' : row.password,
        name: row.name, enabled: row.enabled !== false,
      };
      if (kind === 'connect') {
        if (box) {
          box.classList.remove('empty');
          box.innerHTML = '<div class="meta">正在检测连通与出口信息…</div>';
        }
        try {
          const res = await api('/api/proxies/test', { method: 'POST', body: JSON.stringify(body) });
          if (seq !== PROXY_INFO_SEQ) return;
          const d = res.data || {};
          renderProxyConnectSummary(index, d);
          showToast(d.success ? '连通正常' : (d.message || '连通失败'), d.success ? 'ok' : 'bad');
        } catch (e) {
          if (seq !== PROXY_INFO_SEQ) return;
          if (box) {
            box.classList.remove('empty');
            box.innerHTML = `<div class="meta">${escapeHtml(e.message || '测试失败')}</div>`;
          }
          showToast(e.message || '测试失败', 'bad');
        }
        return;
      }
      if (box) {
        box.classList.remove('empty');
        box.innerHTML = '<div class="meta">正在质量测试（各站点真实状态码）…</div>';
      }
      try {
        const res = await api('/api/proxies/quality-check', { method: 'POST', body: JSON.stringify(body) });
        if (seq !== PROXY_INFO_SEQ) return;
        const d = res.data || {};
        renderProxyQualitySummary(index, d);
        showToast(d.message || '质量测试完成', d.success ? 'ok' : 'bad');
      } catch (e) {
        if (seq !== PROXY_INFO_SEQ) return;
        if (box) {
          box.classList.remove('empty');
          box.innerHTML = `<div class="meta">${escapeHtml(e.message || '质量测试失败')}</div>`;
        }
        showToast(e.message || '质量测试失败', 'bad');
      }
    }

    function channelListSaveSnapshot(kind = 'image') {
      ensureConfig();
      normalizeChannels();
      for (const ch of channelListFor(kind) || []) {
        softDisableChannelIfNoModels(ch);
      }
      const copy = value => JSON.parse(JSON.stringify(value || []));
      if (kind === 'audit') return {audit_channels: copy(CONFIG.audit_channels)};
      return {
        image_channels: copy(CONFIG.image_channels),
        enabled_image_model_priority: $('priorityList') ? textList('priorityList') : copy(CONFIG.enabled_image_model_priority),
        image_model_call_mode: ($('imageModelCallMode') && $('imageModelCallMode').value) || CONFIG.image_model_call_mode || 'sequence',
      };
    }
    async function persistChannelListSnapshot(snapshot, mutationSeq = ++CONFIG_MUTATION_SEQ) {
      try {
        const res = await api('/api/config', {method:'POST', body: JSON.stringify(configWriteBody(snapshot))});
        if (mutationSeq !== CONFIG_MUTATION_SEQ) {
          if (res.data) rememberConfigServerSnapshot(res.data);
          if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
          return true;
        }
        CONFIG = res.data || CONFIG;
        if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
        rememberConfigServerSnapshot(CONFIG);
        markConfigLoaded();
        ensureConfig();
        // Channel-list mutations already update their local card. Rebuilding
        // every card after a priority-only autosave makes mobile WebViews hitch.
        refreshModelSelectors();
        return true;
      } catch (e) {
        // A newer mutation owns the visible state; do not let this old
        // failure trigger the caller's rollback path.
        if (mutationSeq !== CONFIG_MUTATION_SEQ) return true;
        if (e.status === 409) {
          await reloadConfigAfterConflict();
          return false;
        }
        // A failed autosave must leave the visible priority order aligned with
        // the last known server config, so a retry cannot submit a partial or
        // reordered snapshot by accident.
        restoreConfigFromServerSnapshot();
        setMultiStatus(e.message, 'bad');
        return false;
      }
    }
    async function scheduleChannelListAutoSave(kind = 'image') {
      if (isChannelModalOpen()) return false;
      const snapshot = channelListSaveSnapshot(kind);
      const mutationSeq = ++CONFIG_MUTATION_SEQ;
      return await enqueueConfigWrite(() => persistChannelListSnapshot(snapshot, mutationSeq));
    }
    async function saveJsonConfig() {
      const mutationSeq = ++CONFIG_MUTATION_SEQ;
      let parsed;
      try {
        parsed = JSON.parse($('configText').value || '{}');
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('配置必须是 JSON 对象');
      } catch (e) {
        showToast(e.message || 'JSON 配置保存失败', 'bad');
        return false;
      }
      const run = async () => {
      try {
        CONFIG = parsed;
        ensureConfig();
        const res = await api('/api/config', {method:'POST', body: JSON.stringify(configWriteBody(CONFIG))});
        if (mutationSeq !== CONFIG_MUTATION_SEQ) {
          if (res.data) rememberConfigServerSnapshot(res.data);
          if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
          return true;
        }
        CONFIG = res.data || CONFIG;
        if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
        rememberConfigServerSnapshot(CONFIG);
        markConfigLoaded();
        fillForms();
        showToast('JSON 配置已保存', 'ok');
        return true;
      } catch (e) {
        if (mutationSeq === CONFIG_MUTATION_SEQ) {
          if (e.status === 409) await reloadConfigAfterConflict();
          else {
            restoreConfigFromServerSnapshot();
            showToast(e.message || 'JSON 配置保存失败', 'bad');
          }
        }
        return false;
      }
      };
      return enqueueConfigWrite(run);
    }

    async function checkHealth() {
      try {
        const res = await api('/api/health');
        const d = res.data || {};
        const cachePreview = d.cache_cleanup_preview || {};
        const taskSnapshot = d.task_snapshot_health || {};
        const recordStorage = d.record_storage_health || {};
        const recordCommit = d.record_commit_health || {};
        const cacheMetrics = d.cache_metrics || {};
        const startup = d.startup || {};
        const referenceCache = cacheMetrics.reference_cache || {};
        const cleanupMetrics = cacheMetrics.cleanup || {};
        const cleanupScan = cleanupMetrics.last_scan || {};
        const cacheScanned = Boolean(cleanupScan.scanned_at);
        const statusText = d.status === 'ok' ? '运行正常' : d.status === 'starting' ? '正在加载数据' : d.status === 'degraded' ? '运行需要检查' : String(d.status || '状态未知');
        const healthItems = [
          ['插件状态', statusText],
          ['缓存占用', cacheScanned
            ? `${String(d.cache_file_count)} / ${String(d.cache_limit_count ?? 1000)} 张 · ${String(d.cache_size_mb)} / ${String(d.cache_limit_mb ?? 2048)} MB`
            : `暂无扫描数据 · 上限 ${String(d.cache_limit_count ?? 1000)} 张 / ${String(d.cache_limit_mb ?? 2048)} MB`],
          ['可回收预览', cacheScanned
            ? `${String(cachePreview.would_delete_count ?? 0)} 张 · ${String(Math.round(Number(cachePreview.would_delete_bytes || 0) / 1024 / 1024))} MB`
            : '暂无扫描数据'],
          ['缓存目录', d.cache_dir || '-'],
          ['记录文件', d.records_path || '-'],
          ['配置文件', d.config_path || '-'],
        ];
        const platforms = Array.isArray(d.platforms) ? d.platforms : [];
        const platformStatus = {running:'已连接', pending:'待启动', stopped:'已停止', error:'连接异常'};
        const platformLabels = {qq_official:'QQ 官方', aiocqhttp:'QQ / OneBot'};
        healthItems.push(['当前适配器', platforms.length
          ? platforms.map(platform => `${String(platform.display_name || platformLabels[String(platform.name || '').toLowerCase()] || platform.name || '未知适配器')}${platform.id ? ` (${String(platform.id)})` : ''} · ${platformStatus[String(platform.status || '').toLowerCase()] || '状态未知'}`)
          : ['暂无适配器']]);
        if (startup.status) {
          const phase = startup.phase || startup.status;
          const startupText = startup.status === 'ready'
            ? `已完成 · ${String(startup.duration_ms ?? 0)} ms`
            : startup.status === 'error'
              ? `失败 · ${String(startup.error || '请查看启动日志')}`
              : `进行中 · ${String(phase)}`;
          healthItems.push(['启动数据加载', startupText]);
        }
        if (referenceCache.lookups !== undefined) {
          const hitRate = referenceCache.hit_rate === null ? '暂无样本' : `${(Number(referenceCache.hit_rate || 0) * 100).toFixed(1)}%`;
          healthItems.push(['参考图缓存命中', `${String(referenceCache.hits ?? 0)} / ${String(referenceCache.lookups ?? 0)} 次 · ${hitRate}`]);
        }
        if (cleanupScan.scanned_at) {
          healthItems.push(
            ['缓存扫描', `${String(cleanupScan.scanned_at)} · 孤儿 ${String(cleanupScan.orphan_count ?? 0)} 张 · 候选 ${String(cleanupScan.candidate_count ?? 0)} 张`],
            ['缓存引用保护', `记录引用 ${String(cleanupScan.referenced_count ?? 0)} 张 · 运行保护 ${String(cleanupScan.protected_count ?? 0)} 张`],
          );
        }
        if (cleanupMetrics.runs !== undefined) {
          healthItems.push(['缓存清理累计', `${String(cleanupMetrics.deleted_files ?? 0)} 张 · ${String(Math.round(Number(cleanupMetrics.deleted_bytes || 0) / 1024 / 1024))} MB · 失败 ${String(cleanupMetrics.failed_delete_count ?? 0)} 次`]);
        }
        if (taskSnapshot.snapshot_version !== undefined) {
          healthItems.push(
            ['任务快照', `版本 ${String(taskSnapshot.snapshot_version)} · 写入 ${String(taskSnapshot.write_count ?? 0)} 次 · 失败 ${String(taskSnapshot.failure_count ?? 0)} 次`],
            ['最近快照写入', `${String(taskSnapshot.last_write_at || '-')} · ${String(taskSnapshot.last_write_duration_ms ?? 0)} ms`],
          );
        }
        const terminalWait = taskSnapshot.terminal_persist_wait_ms || {};
        if (Number(terminalWait.samples) > 0) {
          healthItems.push([
            '终态快照等待',
            `${String(terminalWait.samples)} 个样本 · P50 ${String(terminalWait.p50 ?? 0)} ms · P95 ${String(terminalWait.p95 ?? 0)} ms · 最大 ${String(terminalWait.max ?? 0)} ms`,
          ]);
        }
        const terminalConcurrency = taskSnapshot.terminal_update_concurrency || {};
        if (Number(terminalConcurrency.max_concurrency) > 0 || Number(terminalConcurrency.inflight) > 0) {
          healthItems.push([
            '终态更新并发',
            `当前 ${String(terminalConcurrency.inflight ?? 0)} · 最近样本峰值 ${String(terminalConcurrency.max_concurrency ?? 0)}`,
          ]);
        }
        if (taskSnapshot.max_bytes !== undefined) {
          healthItems.push(['快照占用', `${(Number(taskSnapshot.size_bytes || 0) / 1024 / 1024).toFixed(2)} / ${(Number(taskSnapshot.max_bytes || 0) / 1024 / 1024).toFixed(2)} MiB`]);
        }
        if (recordStorage.status) {
          const migrationState = recordStorage.status === 'error' ? '只读降级' : recordStorage.status === 'not_initialized' ? '未初始化' : recordStorage.migration_applied ? '迁移完成' : '正常';
          healthItems.push(['记录数据库', `${migrationState} · ${String(recordStorage.duration_ms ?? 0)} ms`]);
          if (recordStorage.read_only_source) healthItems.push(['记录读取来源', String(recordStorage.read_only_source)]);
        }
        if (recordCommit.completed_count !== undefined) {
          healthItems.push(['记录提交（本进程）', `成功 ${String(recordCommit.success_count ?? 0)} 次 · 失败 ${String(recordCommit.failure_count ?? 0)} 次`]);
          for (const [group, title] of [['success_latency_ms', '成功提交'], ['failure_latency_ms', '失败提交']]) {
            const durations = recordCommit[group] || {};
            const total = durations.total || {};
            if (Number(total.samples) > 0) {
              healthItems.push([`${title}延迟`, `${String(total.samples)} 个样本 · P50 ${String(total.p50 ?? 0)} ms · P95 ${String(total.p95 ?? 0)} ms`]);
              healthItems.push([`${title}阶段 P95`, `线程等待 ${String(durations.queue_wait?.p95 ?? 0)} ms · 提交处理 ${String(durations.write?.p95 ?? 0)} ms`]);
            }
          }
        }
        const healthWarnings = [
          d.cache_limit_warning,
          taskSnapshot.warning,
          taskSnapshot.last_failure_reason ? `最近快照写入失败：${String(taskSnapshot.last_failure_reason)}` : '',
          recordStorage.last_failure_reason ? `记录数据库迁移失败：${String(recordStorage.last_failure_reason)}` : '',
          recordCommit.last_failure_reason ? `最近记录提交失败：${String(recordCommit.last_failure_reason)}` : '',
          ...(Array.isArray(d.config_preflight?.errors) ? d.config_preflight.errors.map(item => item?.message) : []),
        ].map(value => String(value || '').trim()).filter(Boolean);
        $('health').innerHTML = `
          ${healthItems.map(([label, value]) => `<div class="health-item"><span class="health-item-label">${escapeHtml(label)}</span>${Array.isArray(value)
            ? `<div class="health-item-value health-adapters">${value.map(row => `<span class="health-adapter-row">${escapeHtml(String(row))}</span>`).join('')}</div>`
            : `<span class="health-item-value">${escapeHtml(String(value))}</span>`}</div>`).join('')}
          ${healthWarnings.map(message => `<div class="health-alert">${escapeHtml(message)}</div>`).join('')}
        `;
        $('healthPill').textContent = d.status === 'ok' ? '已连接' : '已连接 · 需检查';
        $('healthPill').className = `pill ${d.status === 'ok' ? 'green' : 'warning'}`;
        return d;
      } catch (e) {
        $('health').innerHTML = `<div class="health-message">${escapeHtml(e.message || '连接失败')}</div>`;
        $('healthPill').textContent = '未连接';
        $('healthPill').className = 'pill gray';
        return null;
      }
    }
    async function cleanupCache() {
      const button = $('cleanupCacheBtn');
      if (button) button.disabled = true;
      try {
        const previewResponse = await api('/api/cache/cleanup', {method:'POST', body:'{}'});
        const previewData = previewResponse.data || {};
        const preview = previewData.preview || {};
        const count = Number(preview.would_delete_count || 0);
        const bytes = Number(preview.would_delete_bytes || 0);
        if (!count) {
          showToast('当前没有超限且可回收的缓存', 'info');
          return;
        }
        const mb = (bytes / 1024 / 1024).toFixed(1);
        const accepted = await confirmAction(
          `将清理 ${count} 个超出缓存上限的旧缓存文件（约 ${mb} MB）。\n仍被生成记录、收藏、置顶或存活画布会话引用的媒体不会被清理。`,
          {title:'清理可回收缓存', confirmText:'确认清理'}
        );
        if (!accepted) return;
        const resultResponse = await api('/api/cache/cleanup', {
          method:'POST',
          body: JSON.stringify({confirm:true, plan_token: preview.plan_token || ''})
        });
        const result = resultResponse.data?.result || {};
        const deleted = Array.isArray(result.deleted) ? result.deleted.length : Number(result.deleted_count || 0);
        showToast(`已清理 ${deleted} 个缓存文件`, 'ok');
        await checkHealth();
      } catch (e) {
        showToast(e.message || '缓存清理失败', 'bad');
        await checkHealth();
      } finally {
        if (button) button.disabled = false;
      }
    }
