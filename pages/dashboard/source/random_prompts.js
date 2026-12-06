    const RANDOM_PROMPT_CACHE_TTL_MS = 10 * 60 * 1000;
    const RANDOM_PROMPT_CACHE_MAX_ENTRIES = 32;
    const RANDOM_PROMPT_CACHE_MAX_BYTES = 1024 * 1024;
    const RANDOM_PROMPT_CACHE = new Map();
    let RANDOM_PROMPT_CACHE_VERSION = 0;
    let RANDOM_PROMPT_INDEX = null;
    let RANDOM_PROMPT_ROWS = [];
    let RANDOM_PROMPT_DETAIL = null;
    let RANDOM_PROMPT_DETAIL_SEQ = 0;
    let RANDOM_PROMPT_DETAIL_ID = '';
    let RANDOM_PROMPT_RETURN_FOCUS = null;

    function cancelRandomPromptRequests(prefix = '', keepKey = '') {
      for (const [key, entry] of RANDOM_PROMPT_CACHE) {
        if (key !== keepKey && key.startsWith(prefix) && entry.request) {
          RANDOM_PROMPT_CACHE.delete(key);
          entry.controller.abort();
        }
      }
    }
    function clearRandomPromptCache(clearPersistent = true) {
      RANDOM_PROMPT_CACHE_VERSION += 1;
      PRESET_LOAD_SEQ += 1;
      cancelRandomPromptRequests();
      RANDOM_PROMPT_CACHE.clear();
      RANDOM_PROMPT_INDEX = null;
      RANDOM_PROMPT_ROWS = [];
      PRESET_MANAGER_TOTALS.random = 0;
      closeRandomPromptDetail();
      if ($('presetRandomManagerList')) $('presetRandomManagerList').innerHTML = '';
      if (clearPersistent) clearDashboardPersistNamespace('random-prompt-page');
    }
    function pruneRandomPromptCache() {
      let bytes = [...RANDOM_PROMPT_CACHE.values()].reduce((sum, entry) => sum + (entry.size || 0), 0);
      while (RANDOM_PROMPT_CACHE.size > RANDOM_PROMPT_CACHE_MAX_ENTRIES || bytes > RANDOM_PROMPT_CACHE_MAX_BYTES) {
        const key = RANDOM_PROMPT_CACHE.keys().next().value;
        const entry = RANDOM_PROMPT_CACHE.get(key);
        bytes -= entry.size || 0;
        RANDOM_PROMPT_CACHE.delete(key);
        entry.controller?.abort();
      }
    }
    async function fetchRandomPromptCached(key, path, persist = false) {
      await ensureDashboardPersistentCachesHydrated();
      const now = Date.now();
      let cached = RANDOM_PROMPT_CACHE.get(key);
      if (cached?.data && now - cached.loadedAt < RANDOM_PROMPT_CACHE_TTL_MS) {
        RANDOM_PROMPT_CACHE.delete(key);
        RANDOM_PROMPT_CACHE.set(key, cached);
        return cached.data;
      }
      if (cached?.request) return cached.request;
      RANDOM_PROMPT_CACHE.delete(key);
      if (persist) {
        const saved = readDashboardPersistCacheEntry('random-prompt-page', key);
        if (saved?.data && now - saved.storedAt < RANDOM_PROMPT_CACHE_TTL_MS) {
          cached = {data:saved.data, loadedAt:saved.storedAt, size:JSON.stringify(saved.data).length * 2};
          RANDOM_PROMPT_CACHE.set(key, cached);
          pruneRandomPromptCache();
          return saved.data;
        }
        if (saved) removeDashboardPersistCache('random-prompt-page', key);
      }
      const version = RANDOM_PROMPT_CACHE_VERSION;
      const entry = {data:null, loadedAt:0, size:0, controller:new AbortController(), request:null};
      entry.request = (async () => {
        try {
          const response = await catalogApi(path, entry.controller.signal);
          const data = response.data;
          if (!data || typeof data !== 'object') throw new Error('随机提示词读取失败');
          if (version === RANDOM_PROMPT_CACHE_VERSION && RANDOM_PROMPT_CACHE.get(key) === entry) {
            entry.data = data;
            entry.loadedAt = Date.now();
            entry.size = JSON.stringify(data).length * 2;
            entry.request = null;
            if (entry.size <= RANDOM_PROMPT_CACHE_MAX_BYTES) {
              RANDOM_PROMPT_CACHE.delete(key);
              RANDOM_PROMPT_CACHE.set(key, entry);
              if (persist) writeDashboardPersistCache('random-prompt-page', key, data);
              pruneRandomPromptCache();
            } else RANDOM_PROMPT_CACHE.delete(key);
          }
          return data;
        } catch (error) {
          if (RANDOM_PROMPT_CACHE.get(key) === entry) RANDOM_PROMPT_CACHE.delete(key);
          throw error;
        }
      })();
      RANDOM_PROMPT_CACHE.set(key, entry);
      pruneRandomPromptCache();
      return entry.request;
    }
    async function fetchRandomPromptIndex() {
      await ensureDashboardPersistentCachesHydrated();
      const version = RANDOM_PROMPT_CACHE_VERSION;
      const data = await fetchRandomPromptCached('index', '/api/random-prompts/index');
      if (version !== RANDOM_PROMPT_CACHE_VERSION) return null;
      if (!data.revision || !Array.isArray(data.series_options)) throw new Error('随机提示词目录格式错误');
      if (!RANDOM_PROMPT_INDEX || RANDOM_PROMPT_INDEX.revision !== data.revision) {
        clearDashboardPersistNamespace('random-prompt-page', key => {
          try { return JSON.parse(key.slice(5))[0] !== data.revision; }
          catch (_) { return true; }
        });
      }
      if (RANDOM_PROMPT_INDEX && RANDOM_PROMPT_INDEX.revision !== data.revision) {
        cancelRandomPromptRequests('page:');
        cancelRandomPromptRequests('detail:');
        for (const key of [...RANDOM_PROMPT_CACHE.keys()]) if (key !== 'index') RANDOM_PROMPT_CACHE.delete(key);
        closeRandomPromptDetail();
      }
      RANDOM_PROMPT_INDEX = data;
      return data;
    }
    function randomPromptCategoryTitle(category) {
      return RANDOM_PROMPT_INDEX?.series_options.find(option => option.id === category)?.title || category;
    }
    function renderRandomPromptSeriesFilter() {
      const select = $('presetRandomManagerSeries');
      select.innerHTML = '<option value="">全部系列</option>' + (RANDOM_PROMPT_INDEX?.series_options || [])
        .map(option => `<option value="${escapeHtml(option.id)}">${escapeHtml(option.title)}（${Number(option.count)}）</option>`).join('');
      select.value = PRESET_MANAGER_FILTERS.random || '';
    }
    function renderManagedRandomPrompts() {
      const wrap = $('presetRandomManagerList');
      wrap.innerHTML = RANDOM_PROMPT_ROWS.map((item, index) => `<article class="preset-manager-row">
        <div><div class="preset-manager-name">${escapeHtml(item.title)}</div>
          <div class="preset-manager-meta"><span class="pill">${escapeHtml(randomPromptCategoryTitle(item.category))}</span>${item.author ? `<span class="pill">${escapeHtml(item.author)}</span>` : ''}</div></div>
        <div class="preset-manager-prompt">${escapeHtml(item.preview || '')}${item.truncated ? '…' : ''}</div>
        <div class="preset-manager-actions">
          <button class="secondary mini" type="button" data-random-prompt-detail="${index}">查看正文</button>
          <button class="icon-button" type="button" data-random-prompt-copy="${index}" title="复制提示词" aria-label="复制提示词">${copyIconSvg()}</button>
        </div></article>`).join('') || '<div class="status">没有匹配的随机提示词。</div>';
      wrap.querySelectorAll('[data-random-prompt-detail]').forEach(button => button.onclick = () => {
        void openRandomPromptDetail(RANDOM_PROMPT_ROWS[Number(button.dataset.randomPromptDetail)], button);
      });
      wrap.querySelectorAll('[data-random-prompt-copy]').forEach(button => button.onclick = async () => {
        const item = RANDOM_PROMPT_ROWS[Number(button.dataset.randomPromptCopy)];
        const version = RANDOM_PROMPT_CACHE_VERSION;
        button.disabled = true;
        try {
          const data = await fetchRandomPromptDetail(item.id);
          if (version !== RANDOM_PROMPT_CACHE_VERSION || PRESET_KIND !== 'random') return;
          await copyTextToClipboard(data.prompt);
          showToast('提示词已复制', 'ok');
        } catch (error) {
          if (error.name !== 'AbortError') showToast(error.message || '复制失败', 'bad');
        } finally { button.disabled = false; }
      });
      renderPresetManagerPager('random');
    }
    async function loadManagedRandomPrompts() {
      PRESET_KIND = 'random';
      const seq = ++PRESET_LOAD_SEQ;
      const page = PRESET_MANAGER_PAGES.random;
      const query = String(PRESET_MANAGER_QUERIES.random || '').trim();
      const wrap = $('presetRandomManagerList');
      wrap.setAttribute('aria-busy', 'true');
      wrap.innerHTML = '<div class="status">正在读取随机提示词…</div>';
      $('presetRandomManagerPager').innerHTML = '';
      presetManagerStatus('正在读取随机提示词…');
      try {
        const index = await fetchRandomPromptIndex();
        if (!index || seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'random') return;
        let series = PRESET_MANAGER_FILTERS.random || '';
        if (series && !index.series_options.some(option => option.id === series)) {
          PRESET_MANAGER_FILTERS.random = '';
          PRESET_MANAGER_PAGES.random = 1;
          return loadManagedRandomPrompts();
        }
        renderRandomPromptSeriesFilter();
        $('presetRandomManagerSearch').value = PRESET_MANAGER_QUERIES.random || '';
        const params = new URLSearchParams({series, search:query, limit:String(PICKER_PAGE_SIZE),
          offset:String((page - 1) * PICKER_PAGE_SIZE), revision:index.revision});
        const key = 'page:' + JSON.stringify([index.revision, series, query, page]);
        cancelRandomPromptRequests('page:', key);
        const data = await fetchRandomPromptCached(key, '/api/random-prompts?' + params, true);
        if (seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'random') return;
        if (!Array.isArray(data.items) || data.revision !== index.revision) throw new Error('随机提示词库已更新，请刷新列表');
        RANDOM_PROMPT_ROWS = data.items;
        PRESET_MANAGER_TOTALS.random = Number(data.total || 0);
        const pages = Math.max(1, Math.ceil(PRESET_MANAGER_TOTALS.random / PICKER_PAGE_SIZE));
        if (page > pages) { PRESET_MANAGER_PAGES.random = pages; return loadManagedRandomPrompts(); }
        renderManagedRandomPrompts();
        presetManagerStatus(`随机提示词 · 共 ${PRESET_MANAGER_TOTALS.random} 条 · 第 ${page}/${pages} 页`);
      } catch (error) {
        if (seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'random' || error.name === 'AbortError') return;
        RANDOM_PROMPT_ROWS = [];
        PRESET_MANAGER_TOTALS.random = 0;
        presetManagerStatus(error.message || '随机提示词读取失败', true);
        wrap.innerHTML = '<div class="status"><button class="secondary mini" type="button" data-random-retry>重试</button></div>';
        wrap.querySelector('[data-random-retry]').onclick = () => {
          clearRandomPromptCache();
          void loadManagedRandomPrompts();
        };
      } finally {
        if (seq === PRESET_LOAD_SEQ) wrap.setAttribute('aria-busy', 'false');
      }
    }
    async function fetchRandomPromptDetail(id) {
      const index = await fetchRandomPromptIndex();
      if (!index) throw new Error('随机提示词目录已失效');
      const key = 'detail:' + JSON.stringify([index.revision, id]);
      const params = new URLSearchParams({id, revision:index.revision});
      return fetchRandomPromptCached(key, '/api/random-prompts/detail?' + params);
    }
    function closeRandomPromptDetail() {
      RANDOM_PROMPT_DETAIL_SEQ += 1;
      RANDOM_PROMPT_DETAIL = null;
      RANDOM_PROMPT_DETAIL_ID = '';
      $('randomPromptModal')?.classList.remove('show');
      if ($('randomPromptText')) $('randomPromptText').value = '';
      RANDOM_PROMPT_RETURN_FOCUS?.focus({preventScroll:true});
      RANDOM_PROMPT_RETURN_FOCUS = null;
      cancelRandomPromptRequests('detail:');
    }
    function retryRandomPromptDetail() {
      const item = {id:RANDOM_PROMPT_DETAIL_ID, title:$('randomPromptTitle').textContent};
      clearRandomPromptCache();
      void loadManagedRandomPrompts();
      void openRandomPromptDetail(item);
    }
    async function openRandomPromptDetail(item, button = null) {
      if (!item?.id) return;
      closeRandomPromptDetail();
      RANDOM_PROMPT_RETURN_FOCUS = button;
      RANDOM_PROMPT_DETAIL_ID = item.id;
      const seq = ++RANDOM_PROMPT_DETAIL_SEQ;
      $('randomPromptTitle').textContent = item.title;
      $('randomPromptMeta').textContent = '';
      $('randomPromptEnglishTitle').textContent = '';
      $('randomPromptStatus').textContent = '正在读取正文…';
      $('randomPromptRetry').hidden = true;
      $('randomPromptCopy').disabled = true;
      $('randomPromptSavePreset').disabled = true;
      $('randomPromptModal').classList.add('show');
      $('randomPromptClose').focus();
      try {
        const data = await fetchRandomPromptDetail(item.id);
        if (seq !== RANDOM_PROMPT_DETAIL_SEQ || RANDOM_PROMPT_DETAIL_ID !== item.id) return;
        RANDOM_PROMPT_DETAIL = data;
        $('randomPromptTitle').textContent = data.title;
        $('randomPromptMeta').textContent = [randomPromptCategoryTitle(data.category), data.author].filter(Boolean).join(' · ');
        $('randomPromptEnglishTitle').textContent = data.title_en && data.title_en !== data.title ? data.title_en : '';
        $('randomPromptText').value = data.prompt;
        $('randomPromptStatus').textContent = '';
        $('randomPromptCopy').disabled = false;
        $('randomPromptSavePreset').disabled = false;
      } catch (error) {
        if (seq !== RANDOM_PROMPT_DETAIL_SEQ || error.name === 'AbortError') return;
        $('randomPromptStatus').textContent = error.message || '正文读取失败';
        $('randomPromptRetry').hidden = false;
      }
    }
    async function copyRandomPromptDetail() {
      if (!RANDOM_PROMPT_DETAIL) return;
      try {
        await copyTextToClipboard(RANDOM_PROMPT_DETAIL.prompt);
        showToast('提示词已复制', 'ok');
      } catch (error) { $('randomPromptStatus').textContent = error.message || '复制失败'; }
    }
    function saveRandomPromptAsPreset() {
      const item = RANDOM_PROMPT_DETAIL;
      if (!item) return;
      closeRandomPromptDetail();
      openPresetEditor(null, 'image');
      $('presetName').value = item.title.slice(0, 100);
      $('presetPrompt').value = item.prompt;
      $('presetDescription').value = [randomPromptCategoryTitle(item.category), item.author].filter(Boolean).join(' · ');
    }
