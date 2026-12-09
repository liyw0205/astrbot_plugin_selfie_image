    const NAI_PROMPT_CACHE = new Map();
    const NAI_PROMPT_CACHE_TTL_MS = 10 * 60 * 1000;
    const NAI_PROMPT_CACHE_MAX_BYTES = 1024 * 1024;
    let NAI_PROMPT_CACHE_VERSION = 0;
    let NAI_PROMPT_INDEX = null;
    let NAI_PROMPT_ROWS = [];
    let NAI_PROMPT_DETAIL = null;
    let NAI_PROMPT_DETAIL_SEQ = 0;
    let NAI_PROMPT_DETAIL_ITEM = null;
    let NAI_PROMPT_RETURN_FOCUS = null;

    function cancelNaiPromptRequests(prefix = '', keepKey = '') {
      for (const [key, entry] of NAI_PROMPT_CACHE) {
        if (key.startsWith(prefix) && key !== keepKey && entry.request) {
          NAI_PROMPT_CACHE.delete(key);
          entry.controller.abort();
        }
      }
    }
    function clearNaiPromptCache() {
      NAI_PROMPT_CACHE_VERSION += 1;
      PRESET_LOAD_SEQ += 1;
      cancelNaiPromptRequests();
      NAI_PROMPT_CACHE.clear();
      NAI_PROMPT_INDEX = null;
      NAI_PROMPT_ROWS = [];
      PRESET_MANAGER_TOTALS.naiPrompts = 0;
      closeNaiPromptDetail();
      if ($('presetNaiPromptList')) $('presetNaiPromptList').innerHTML = '';
    }
    function pruneNaiPromptCache() {
      let bytes = [...NAI_PROMPT_CACHE.values()].reduce((sum, entry) => sum + entry.size, 0);
      while (NAI_PROMPT_CACHE.size > 32 || bytes > NAI_PROMPT_CACHE_MAX_BYTES) {
        const key = NAI_PROMPT_CACHE.keys().next().value;
        const entry = NAI_PROMPT_CACHE.get(key);
        bytes -= entry.size;
        NAI_PROMPT_CACHE.delete(key);
        entry.controller.abort();
      }
    }
    async function fetchNaiPromptCached(key, path) {
      await ensureDashboardPersistentCachesHydrated();
      const cached = NAI_PROMPT_CACHE.get(key);
      if (cached?.data && Date.now() - cached.loadedAt < NAI_PROMPT_CACHE_TTL_MS) {
        NAI_PROMPT_CACHE.delete(key);
        NAI_PROMPT_CACHE.set(key, cached);
        return cached.data;
      }
      if (cached?.request) return cached.request;
      const version = NAI_PROMPT_CACHE_VERSION;
      const entry = {data:null, size:0, loadedAt:0, controller:new AbortController(), request:null};
      entry.request = (async () => {
        try {
          const response = await catalogApi(path, entry.controller.signal);
          const data = response.data;
          if (!data || typeof data !== 'object') throw new Error('NAI 提示词读取失败');
          if (version === NAI_PROMPT_CACHE_VERSION && NAI_PROMPT_CACHE.get(key) === entry) {
            entry.data = data;
            entry.loadedAt = Date.now();
            entry.size = JSON.stringify(data).length * 2;
            entry.request = null;
            NAI_PROMPT_CACHE.delete(key);
            if (entry.size <= NAI_PROMPT_CACHE_MAX_BYTES) NAI_PROMPT_CACHE.set(key, entry);
            pruneNaiPromptCache();
          }
          return data;
        } catch (error) {
          if (NAI_PROMPT_CACHE.get(key) === entry) NAI_PROMPT_CACHE.delete(key);
          throw error;
        }
      })();
      NAI_PROMPT_CACHE.set(key, entry);
      pruneNaiPromptCache();
      return entry.request;
    }
    async function fetchNaiPromptIndex() {
      await ensureDashboardPersistentCachesHydrated();
      const version = NAI_PROMPT_CACHE_VERSION;
      const index = await fetchNaiPromptCached('index', '/api/nai-prompts/index');
      if (version !== NAI_PROMPT_CACHE_VERSION) return null;
      if (!index.revision || !Array.isArray(index.model_options) || !Array.isArray(index.category_options)) {
        throw new Error('NAI 提示词目录格式错误');
      }
      if (NAI_PROMPT_INDEX && NAI_PROMPT_INDEX.revision !== index.revision) {
        cancelNaiPromptRequests('page:');
        cancelNaiPromptRequests('detail:');
        for (const key of [...NAI_PROMPT_CACHE.keys()]) if (key !== 'index') NAI_PROMPT_CACHE.delete(key);
        closeNaiPromptDetail();
      }
      NAI_PROMPT_INDEX = index;
      return index;
    }
    function naiPromptModelTitle(model) {
      return NAI_PROMPT_INDEX?.model_options.find(option => option.id === model)?.title || model;
    }
    function naiPromptCategoryTitles(categories) {
      return (categories || []).map(id => NAI_PROMPT_INDEX?.category_options.find(option => option.id === id)?.title || id);
    }
    function renderNaiPromptFilters() {
      $('presetNaiPromptModel').innerHTML = '<option value="">全部版本</option>' + NAI_PROMPT_INDEX.model_options
        .map(option => `<option value="${escapeHtml(option.id)}">${escapeHtml(option.title)}（${Number(option.count)}）</option>`).join('');
      $('presetNaiPromptModel').value = NAI_PROMPT_MODEL_FILTER;
      $('presetNaiPromptCategory').innerHTML = '<option value="">全部分类</option>' + NAI_PROMPT_INDEX.category_options
        .map(option => {
          const count = NAI_PROMPT_MODEL_FILTER ? option.model_counts?.[NAI_PROMPT_MODEL_FILTER] || 0 : option.count;
          return `<option value="${escapeHtml(option.id)}">${escapeHtml(option.title)}（${Number(count)}）</option>`;
        }).join('');
      $('presetNaiPromptCategory').value = PRESET_MANAGER_FILTERS.naiPrompts || '';
    }
    function renderManagedNaiPrompts() {
      const wrap = $('presetNaiPromptList');
      wrap.innerHTML = NAI_PROMPT_ROWS.map((item, index) => `<article class="preset-manager-row">
        <div><div class="preset-manager-name">${escapeHtml(item.title)}</div>
          <div class="preset-manager-meta"><span class="pill">${escapeHtml(naiPromptModelTitle(item.model))}</span>${naiPromptCategoryTitles(item.categories).map(title => `<span class="pill">${escapeHtml(title)}</span>`).join('')}${item.author ? `<span class="pill">${escapeHtml(item.author)}</span>` : ''}${item.character_count ? `<span class="pill">角色分区 ${Number(item.character_count)}</span>` : ''}</div></div>
        <div class="preset-manager-prompt">${escapeHtml(item.preview || '')}${item.truncated ? '…' : ''}</div>
        <div class="preset-manager-actions">
          <button class="secondary mini" type="button" data-nai-prompt-detail="${index}">查看正文</button>
          <button class="icon-button" type="button" data-nai-prompt-copy="${index}" title="复制完整提示词" aria-label="复制完整提示词">${copyIconSvg()}</button>
        </div></article>`).join('') || '<div class="status">没有匹配的 NAI 提示词。</div>';
      wrap.querySelectorAll('[data-nai-prompt-detail]').forEach(button => button.onclick = () => {
        void openNaiPromptDetail(NAI_PROMPT_ROWS[Number(button.dataset.naiPromptDetail)], button);
      });
      wrap.querySelectorAll('[data-nai-prompt-copy]').forEach(button => button.onclick = async () => {
        const item = NAI_PROMPT_ROWS[Number(button.dataset.naiPromptCopy)];
        const version = NAI_PROMPT_CACHE_VERSION;
        const seq = PRESET_LOAD_SEQ;
        button.disabled = true;
        try {
          const data = await fetchNaiPromptDetail(item.id);
          if (version !== NAI_PROMPT_CACHE_VERSION || seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'naiPrompts') return;
          await copyTextToClipboard(data.prompt);
          showToast('完整提示词已复制', 'ok');
        } catch (error) {
          if (error.name !== 'AbortError') showToast(error.message || '复制失败', 'bad');
        } finally { button.disabled = false; }
      });
      renderPresetManagerPager('naiPrompts');
    }
    async function loadManagedNaiPrompts() {
      PRESET_KIND = 'naiPrompts';
      const seq = ++PRESET_LOAD_SEQ;
      const page = PRESET_MANAGER_PAGES.naiPrompts;
      const query = String(PRESET_MANAGER_QUERIES.naiPrompts || '').trim();
      const wrap = $('presetNaiPromptList');
      wrap.setAttribute('aria-busy', 'true');
      presetManagerStatus('正在读取 NAI 提示词…');
      try {
        const index = await fetchNaiPromptIndex();
        if (!index || seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'naiPrompts') return;
        if (NAI_PROMPT_MODEL_FILTER && !index.model_options.some(option => option.id === NAI_PROMPT_MODEL_FILTER)) NAI_PROMPT_MODEL_FILTER = '';
        let category = PRESET_MANAGER_FILTERS.naiPrompts || '';
        if (category && !index.category_options.some(option => option.id === category)) {
          PRESET_MANAGER_FILTERS.naiPrompts = '';
          PRESET_MANAGER_PAGES.naiPrompts = 1;
          return loadManagedNaiPrompts();
        }
        renderNaiPromptFilters();
        $('presetNaiPromptSearch').value = PRESET_MANAGER_QUERIES.naiPrompts || '';
        const params = new URLSearchParams({model:NAI_PROMPT_MODEL_FILTER, category, search:query,
          limit:String(PICKER_PAGE_SIZE), offset:String((page - 1) * PICKER_PAGE_SIZE), revision:index.revision});
        const key = 'page:' + JSON.stringify([index.revision, NAI_PROMPT_MODEL_FILTER, category, query, page]);
        cancelNaiPromptRequests('page:', key);
        const data = await fetchNaiPromptCached(key, '/api/nai-prompts?' + params);
        if (seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'naiPrompts') return;
        if (!Array.isArray(data.items) || data.revision !== index.revision) throw new Error('NAI 提示词库已更新，请刷新列表');
        NAI_PROMPT_ROWS = data.items;
        PRESET_MANAGER_TOTALS.naiPrompts = Number(data.total || 0);
        const pages = Math.max(1, Math.ceil(PRESET_MANAGER_TOTALS.naiPrompts / PICKER_PAGE_SIZE));
        if (page > pages) { PRESET_MANAGER_PAGES.naiPrompts = pages; return loadManagedNaiPrompts(); }
        renderManagedNaiPrompts();
        presetManagerStatus(`NAI 提示词 · 共 ${PRESET_MANAGER_TOTALS.naiPrompts} 条 · 第 ${page}/${pages} 页`);
      } catch (error) {
        if (seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'naiPrompts' || error.name === 'AbortError') return;
        NAI_PROMPT_ROWS = [];
        PRESET_MANAGER_TOTALS.naiPrompts = 0;
        $('presetNaiPromptPager').innerHTML = '';
        presetManagerStatus(error.message || 'NAI 提示词读取失败', true);
        wrap.innerHTML = '<div class="status"><button class="secondary mini" type="button" data-nai-prompt-retry>重试</button></div>';
        wrap.querySelector('[data-nai-prompt-retry]').onclick = () => { clearNaiPromptCache(); void loadManagedNaiPrompts(); };
      } finally {
        if (seq === PRESET_LOAD_SEQ) wrap.setAttribute('aria-busy', 'false');
      }
    }
    async function fetchNaiPromptDetail(id) {
      const index = await fetchNaiPromptIndex();
      if (!index) throw new Error('NAI 提示词目录已失效');
      const params = new URLSearchParams({id, revision:index.revision});
      const data = await fetchNaiPromptCached('detail:' + JSON.stringify([index.revision, id]), '/api/nai-prompts/detail?' + params);
      if (data.id !== id || data.revision !== index.revision || typeof data.prompt !== 'string') throw new Error('NAI 提示词正文格式错误');
      return data;
    }
    function closeNaiPromptDetail() {
      NAI_PROMPT_DETAIL_SEQ += 1;
      NAI_PROMPT_DETAIL = null;
      NAI_PROMPT_DETAIL_ITEM = null;
      $('naiPromptModal')?.classList.remove('show');
      if ($('naiPromptText')) $('naiPromptText').value = '';
      NAI_PROMPT_RETURN_FOCUS?.focus({preventScroll:true});
      NAI_PROMPT_RETURN_FOCUS = null;
      cancelNaiPromptRequests('detail:');
    }
    async function openNaiPromptDetail(item, button = null) {
      if (!item?.id) return;
      closeNaiPromptDetail();
      NAI_PROMPT_RETURN_FOCUS = button;
      NAI_PROMPT_DETAIL_ITEM = item;
      const seq = ++NAI_PROMPT_DETAIL_SEQ;
      $('naiPromptTitle').textContent = item.title;
      $('naiPromptMeta').textContent = '';
      $('naiPromptStatus').textContent = '正在读取正文…';
      $('naiPromptRetry').hidden = true;
      $('naiPromptCopy').disabled = true;
      $('naiPromptModal').classList.add('show');
      $('naiPromptClose').focus();
      try {
        const data = await fetchNaiPromptDetail(item.id);
        if (seq !== NAI_PROMPT_DETAIL_SEQ) return;
        NAI_PROMPT_DETAIL = data;
        $('naiPromptTitle').textContent = data.title;
        $('naiPromptMeta').textContent = [naiPromptModelTitle(data.model), ...naiPromptCategoryTitles(data.categories), data.author, data.collection].filter(Boolean).join(' · ');
        $('naiPromptText').value = data.prompt;
        $('naiPromptStatus').textContent = '';
        $('naiPromptCopy').disabled = false;
      } catch (error) {
        if (seq !== NAI_PROMPT_DETAIL_SEQ || error.name === 'AbortError') return;
        $('naiPromptStatus').textContent = error.message || '正文读取失败';
        $('naiPromptRetry').hidden = false;
      }
    }
    function retryNaiPromptDetail() {
      const item = NAI_PROMPT_DETAIL_ITEM;
      const button = NAI_PROMPT_RETURN_FOCUS;
      clearNaiPromptCache();
      void loadManagedNaiPrompts();
      void openNaiPromptDetail(item, button);
    }
    async function copyNaiPromptDetail() {
      if (!NAI_PROMPT_DETAIL) return;
      try {
        await copyTextToClipboard(NAI_PROMPT_DETAIL.prompt);
        showToast('完整提示词已复制', 'ok');
      } catch (error) { $('naiPromptStatus').textContent = error.message || '复制失败'; }
    }
