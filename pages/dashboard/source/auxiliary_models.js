    const AUXILIARY_MODEL_SELECT_IDS = new Set(['promptAuditModel', 'outputAuditModel', 'ocrModel', 'reversePromptModel', 'promptEnModel']);
    const AUXILIARY_MODEL_TEST_PENDING = new Set();
    const AUX_RESULTS = new Map();
    const AUX_LABELS = {chat:'文本', vision:'识图', json:'JSON', tools:'工具'};
    const AUX_STATES = {unknown:'未检测', temporary:'暂时失败', unsupported:'不支持', supported:'通过'};
    function auxiliaryResultText(modelId, mode) {
      const item = AUX_RESULTS.get(modelId)?.[mode];
      if (!item?.checked_at) return '未检测';
      return `${AUX_STATES[item.status]} ${Number(item.elapsed_seconds).toFixed(2)}s`;
    }
    /* Lucide static 0.468.0 MessageSquare and Image, ISC License.
     * Copyright (c) for portions of Lucide are held by Cole Bemis 2013-2022
     * as part of Feather (MIT). All other copyright (c) for Lucide are held
     * by Lucide Contributors 2022.
     * Permission to use, copy, modify, and/or distribute this software for any
     * purpose with or without fee is hereby granted, provided that the above
     * copyright notice and this permission notice appear in all copies.
     * THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
     * WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
     * MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
     * ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
     * WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
     * ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
     * OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
     */
    const AUXILIARY_TEST_ICONS = {
      chat: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
      vision: '<rect width="18" height="18" x="3" y="3" rx="2" ry="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"/>',
    };
    if (!window.__selfieCapabilityProbeBound) {
      window.__selfieCapabilityProbeBound = true;
      document.addEventListener('click', event => {
        const btn = event.target.closest('[data-model-capability]');
        if (!btn || btn.disabled) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        void testAuxiliaryModel(btn.dataset.modelId, btn.dataset.modelCapability);
      }, true);
    }
    function auxiliaryModelId(channel, model) {
      const encode = value => encodeURIComponent(value).replace(/[!'()*]/g, char => '%' + char.charCodeAt(0).toString(16).toUpperCase());
      return `auxiliary:${encode(channel.id || channel.name)}/${encode(model)}`;
    }
    function auxiliaryModelChoices() {
      const rows = FRAMEWORK_MODELS.map(row => ({id:row.id, label:row.id, source:'框架模型'}));
      for (const channel of CONFIG.audit_channels || []) {
        if (channel.enabled === false || !['openai', 'openai_chat', 'gemini_openai', 'gemini'].includes(channel.provider_type)) continue;
        for (const model of channel.enabled_models?.length ? channel.enabled_models : [channel.model]) {
          if (model) rows.push({id:auxiliaryModelId(channel, model), label:`${channel.name}/${model}`, source:'辅助渠道'});
        }
      }
      return rows;
    }
    function fillAuxiliaryModelSelect(select, selected) {
      const rows = [{id:'', label:'留空（跟随当前聊天模型）', source:''}, ...auxiliaryModelChoices()];
      if (selected && !rows.some(row => row.id === selected)) rows.push({id:selected,
        label:selected + (FRAMEWORK_MODELS_LOADED ? '（不可用，请重新选择）' : '（已保存）'),
        source:'已保存', unavailable:true});
      const signature = JSON.stringify(rows);
      if (select.dataset.modelOptionsSignature !== signature) {
        select.replaceChildren();
        let group;
        for (const row of rows) {
          if (row.source && group?.label !== row.source) {
            group = document.createElement('optgroup');
            group.label = row.source;
            select.appendChild(group);
          }
          const option = document.createElement('option');
          option.value = row.id;
          option.textContent = row.label;
          option.disabled = !!row.unavailable;
          option.dataset.modelTestable = String(!!row.id && !row.unavailable);
          (row.source ? group : select).appendChild(option);
        }
        select.dataset.modelOptionsSignature = signature;
      }
      select.value = selected;
    }
    function auxiliaryModelTestButtons(option) {
      if (!option.value || option.dataset.modelTestable !== 'true') return '';
      const pending = AUXILIARY_MODEL_TEST_PENDING.has(option.value);
      return Object.entries(AUX_LABELS).map(([mode, label]) => {
        const result = auxiliaryResultText(option.value, mode);
        const attr = (mode === 'chat' || mode === 'vision')
          ? `data-model-test="${mode}"` : `data-model-capability="${mode}"`;
        const icon = AUXILIARY_TEST_ICONS[mode]
          ? `<svg viewBox="0 0 24 24" aria-hidden="true" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="${AUXILIARY_TEST_ICONS[mode]}"/></svg>` : '';
        return `<button type="button" class="select-picker-model-test" ${attr} data-model-id="${escapeHtml(option.value)}" title="检测${label}：${escapeHtml(option.text)}（${escapeHtml(result)}）" aria-label="检测${label}：${escapeHtml(option.text)}" aria-busy="${pending}" ${pending ? 'disabled' : ''}>${icon}${label}<small>${escapeHtml(result)}</small></button>`;
      }).join('');
    }
    function syncAuxiliaryTestButtons(modelId) {
      for (const button of document.querySelectorAll('[data-model-test],[data-model-capability]')) {
        if (button.dataset.modelId !== modelId) continue;
        button.disabled = AUXILIARY_MODEL_TEST_PENDING.has(modelId);
        button.setAttribute('aria-busy', String(button.disabled));
        const mode = button.dataset.modelTest || button.dataset.modelCapability;
        const small = button.querySelector('small');
        if (small) small.textContent = auxiliaryResultText(modelId, mode);
      }
    }
    async function testAuxiliaryModel(modelId, mode) {
      if (AUXILIARY_MODEL_TEST_PENDING.has(modelId)) return;
      const row = auxiliaryModelChoices().find(row => row.id === modelId);
      if (!row) return;
      AUXILIARY_MODEL_TEST_PENDING.add(modelId);
      syncAuxiliaryTestButtons(modelId);
      const started = performance.now();
      const controller = new AbortController();
      let timer;
      try {
        const res = await Promise.race([
          api('/api/test-auxiliary-model', {method:'POST', body:JSON.stringify({model_id:modelId, mode}), signal:controller.signal}),
          new Promise((_, reject) => { timer = setTimeout(() => {
            controller.abort();
            reject(new Error('模型测试请求超时'));
          }, 75000); }),
        ]);
        const data = res.data || {};
        const elapsed = Number.isFinite(Number(data.elapsed_seconds)) ? Math.max(0, Number(data.elapsed_seconds)) : (performance.now() - started) / 1000;
        if (data.capabilities) AUX_RESULTS.set(modelId, data.capabilities);
        const last = data.capabilities?.[mode]?.last_success;
        const state = data.status || (data.success ? 'supported' : 'temporary');
        const toast = showToast(`${row.label}\n${elapsed.toFixed(2)} s · ${AUX_LABELS[mode]} ${AUX_STATES[state]}\n上次成功：${last ? new Date(last * 1000).toLocaleString() : '暂无'}\n${String(data.text || '模型没有返回内容')}`, state === 'supported' ? 'ok' : 'bad', {duration:12000});
        toast?.element.classList.add('model-test-toast');
      } catch (error) {
        const elapsed = (performance.now() - started) / 1000;
        const toast = showToast(`${row.label}\n${elapsed.toFixed(2)} s\n${error.message || '模型测试失败'}`, 'bad', {duration:12000});
        toast?.element.classList.add('model-test-toast');
      } finally {
        clearTimeout(timer);
        AUXILIARY_MODEL_TEST_PENDING.delete(modelId);
        syncAuxiliaryTestButtons(modelId);
      }
    }
