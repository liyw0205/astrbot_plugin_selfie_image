    const SPECIAL_PRESET_GROUP_LABELS = {action:'动作预设', upper:'上身预设', lower:'下身预设'};
    const SPECIAL_PRESET_GROUP_ORDER = {action:0, upper:1, lower:2};
    let CATALOG_PICKER = null;
    let NAI_ARTIST_TOGGLE_PENDING = false;
    const CATALOG_REQUEST_TIMEOUT_MS = 15000;
    async function catalogApi(path, signal = null) {
      const controller = new AbortController();
      let timer;
      let cancel;
      try {
        if (signal?.aborted) {
          const error = new Error('列表读取已取消');
          error.name = 'AbortError';
          throw error;
        }
        const requests = [
          api(path, {signal: controller.signal}),
          new Promise((_, reject) => { timer = setTimeout(() => {
            reject(new Error('列表读取超时，请重试'));
            controller.abort();
          }, CATALOG_REQUEST_TIMEOUT_MS); }),
        ];
        if (signal) requests.push(new Promise((_, reject) => {
          cancel = () => {
            controller.abort();
            const error = new Error('列表读取已取消');
            error.name = 'AbortError';
            reject(error);
          };
          if (signal.aborted) cancel();
          else signal.addEventListener('abort', cancel, {once:true});
        }));
        return await Promise.race(requests);
      } finally {
        clearTimeout(timer);
        if (cancel) signal.removeEventListener('abort', cancel);
      }
    }
    function closeCatalogPicker() {
      const picker = CATALOG_PICKER;
      CATALOG_PICKER = null;
      $('catalogPickerModal')?.classList.remove('show');
      if (picker) {
        clearTimeout(PICKER_SEARCH_TIMERS.get(picker.panelId));
        const button = $(picker.buttonId);
        button?.setAttribute('aria-expanded', 'false');
        button?.focus({preventScroll:true});
      }
    }
    function openCatalogPicker(kind, targetInputId, buttonId) {
      const panelId = kind === 'cos' ? 'catalogCosPanel' : 'catalogPresetPanel';
      if (CATALOG_PICKER?.panelId === panelId && CATALOG_PICKER.targetInputId === targetInputId) return;
      closeCatalogPicker();
      CATALOG_PICKER = {kind, panelId, targetInputId, buttonId,
        nodeId: targetInputId === 'studioNodePrompt' ? STUDIO.selectedNodeId : '',
        sessionId: targetInputId === 'studioNodePrompt' ? STUDIO.current?.id : ''};
      $('catalogPickerTitle').textContent = kind === 'cos' ? '选择 COS' : '选择提示词预设';
      $('catalogPickerModal').classList.add('show');
      $(buttonId)?.setAttribute('aria-expanded', 'true');
      $('catalogPickerClose')?.focus();
      renderPresetPanel('catalogPresetPanel', targetInputId, kind !== 'cos');
      renderCosPanel('catalogCosPanel', targetInputId, kind === 'cos');
      const state = catalogPickerState(panelId);
      void loadCatalogPickerPage(panelId, kind, state.page);
    }
    function applyCatalogPickerItem(panelId, targetInputId, item) {
      if (CATALOG_PICKER?.panelId === panelId && CATALOG_PICKER.nodeId
          && (CATALOG_PICKER.nodeId !== STUDIO.selectedNodeId || CATALOG_PICKER.sessionId !== STUDIO.current?.id)) {
        closeCatalogPicker();
        showToast('当前画面已变化，请重新选择预设', 'info');
        return;
      }
      const input = $(targetInputId);
      if (!input || !item) return;
      input.value = item.mode === 'special'
        ? `${item.prompt || ''} 【cos:${item.id || ''}】【cos_mode:special】` : (item.prompt || '');
      input.dispatchEvent(new Event('input', {bubbles:true}));
      if (CATALOG_PICKER?.panelId === panelId) closeCatalogPicker();
    }
    function promptPresetGroup(item) {
      return String(item?.preset_group || item?.special_group || '').trim();
    }
    function promptPresetGroupLabel(item) {
      return SPECIAL_PRESET_GROUP_LABELS[promptPresetGroup(item)] || '';
    }
    function promptPresetSortKey(item) {
      const name = String(item?.name || item?.title || '').trim();
      const group = promptPresetGroup(item);
      return [group ? 1 : 0, SPECIAL_PRESET_GROUP_ORDER[group] ?? 99, name];
    }
    function promptPresetCompare(a, b) {
      const ka = promptPresetSortKey(a);
      const kb = promptPresetSortKey(b);
      return ka[0] - kb[0] || ka[1] - kb[1] || ka[2].localeCompare(kb[2], 'zh');
    }
    function mergePromptPresets(rows) {
      const map = new Map();
      for (const item of rows || []) {
        const name = String(item.name || item.title || '').trim();
        const prompt = String(item.prompt || '').trim();
        if (!name || !prompt) continue;
        map.set(name, Object.assign({}, item, { name, title: name, prompt }));
      }
      return [...map.values()].sort(promptPresetCompare);
    }
    function pickerCacheFresh(entry) {
      return entry.loadedAt > 0 && (Date.now() - entry.loadedAt) < PICKER_CATALOG_CACHE_TTL_MS;
    }
    async function loadAssetTagsCached(force = false) {
      await ensureDashboardPersistentCachesHydrated();
      const entry = PICKER_CACHE.tags;
      if (force) {
        // A forced refresh must not reuse a request started before the
        // mutation. Its response may still resolve, but the version check
        // below prevents it from repopulating the current cache.
        entry.version += 1;
        entry.request = null;
        entry.data = [];
        entry.loadedAt = 0;
        removeDashboardPersistCache('asset-tags', 'all');
      }
      if (!force && pickerCacheFresh(entry)) return entry.data;
      if (entry.request) return entry.request;
      if (!force) {
        const persisted = readDashboardPersistCacheEntry('asset-tags', 'all');
        if (Array.isArray(persisted?.data)) {
          entry.data = persisted.data;
          entry.loadedAt = Date.now();
          return entry.data;
        }
      }
      const version = entry.version;
      let request;
      request = (async () => {
        const res = await api('/api/assets/tags');
        const rows = Array.isArray(res.data) ? res.data : [];
        if (entry.version === version) {
          entry.data = rows;
          entry.loadedAt = Date.now();
          writeDashboardPersistCache('asset-tags', 'all', rows);
        }
        return rows;
      })().finally(() => {
        if (entry.request === request) entry.request = null;
      });
      entry.request = request;
      return request;
    }
    function clearPickerCache(kind = '') {
      PICKER_CATALOG_CACHE_VERSION += 1;
      const normalized = String(kind || '').trim().toLowerCase();
      if (!normalized || normalized === 'random') clearRandomPromptCache();
      if (!normalized || normalized === 'naiprompts') clearNaiPromptCache();
      const clearEntry = entry => {
        entry.data = [];
        entry.loadedAt = 0;
        entry.request = null;
        entry.version += 1;
      };
      if (!normalized || normalized === 'tags') {
        ASSET_TAG_LOAD_SEQ += 1;
        clearEntry(PICKER_CACHE.tags);
        clearDashboardPersistNamespace('asset-tags');
      }
      for (const key of [...MANAGED_PAGE_CACHE.keys()]) {
        if (!normalized || key.startsWith(`${normalized}:`)) {
          MANAGED_PAGE_CACHE.delete(key);
          removeDashboardPersistCache('managed-page', key);
        }
      }
      if (!normalized || normalized === 'image' || normalized === 'cos' || normalized === 'nai') {
        clearDashboardPersistNamespace('picker-page', key => !normalized || key.startsWith(`${normalized}:`));
        clearDashboardPersistNamespace('managed-page', key => !normalized || key.startsWith(`${normalized}:`));
      }
      for (const state of PICKER_PANEL_STATES.values()) {
        if (!normalized || state.kind === normalized) {
          state.items = [];
          state.total = 0;
          state.loaded = false;
          state.error = '';
        }
      }
    }
    function currentCosPoolRevision() {
      const revision = Number(COS_POOL_REVISION || PRESET_MANAGER_REVISIONS.cos || 0);
      return revision > 0 ? revision : undefined;
    }
    function updateCosPoolRevision(payload) {
      const revision = Number(payload?.revision || 0);
      if (revision > 0) {
        COS_POOL_REVISION = revision;
        PRESET_MANAGER_REVISIONS.cos = revision;
      }
    }
    function catalogPickerState(panelId) {
      if (!PICKER_PANEL_STATES.has(panelId)) {
        PICKER_PANEL_STATES.set(panelId, {
          kind: '', items: [], total: 0, page: 1, query: '', filter: '', seriesOptions: [], seriesCounts: {}, loaded: false, autoLoadScheduled: false, error: '', seq: 0,
        });
      }
      return PICKER_PANEL_STATES.get(panelId);
    }
    async function fetchManagedCatalogPage(kind, searchQuery, page, force = false, filters = PRESET_MANAGER_FILTERS) {
      await ensureDashboardPersistentCachesHydrated();
      const normalizedQuery = String(searchQuery || '').trim();
      const normalizedKind = ['cos', 'nai'].includes(kind) ? kind : 'image';
      const normalizedSeries = normalizedKind === 'cos' ? String(filters.cos || '').trim() : '';
      const normalizedPresetFilter = normalizedKind === 'image' ? String(filters.image || '').trim() : '';
      const query = normalizedQuery;
      const key = normalizedKind === 'image'
        ? `${normalizedKind}:v2:${normalizedQuery.toLocaleLowerCase()}:${normalizedSeries.toLocaleLowerCase()}:${normalizedPresetFilter}:${page}`
        : normalizedKind === 'cos'
        ? `${normalizedKind}:v2:${normalizedQuery.toLocaleLowerCase()}:${normalizedSeries.toLocaleLowerCase()}:${page}`
        : `${normalizedKind}:${normalizedQuery.toLocaleLowerCase()}:${normalizedSeries.toLocaleLowerCase()}:${page}`;
      const requestGenerations = MANAGED_PAGE_REQUEST_GENERATIONS;
      let cached = MANAGED_PAGE_CACHE.get(key);
      if (force) {
        requestGenerations.set(key, (requestGenerations.get(key) || 0) + 1);
        MANAGED_PAGE_CACHE.delete(key);
        removeDashboardPersistCache('managed-page', key);
        cached = null;
      }
      if (!force && (!cached?.data || Date.now() - cached.loadedAt >= PICKER_CATALOG_CACHE_TTL_MS)) {
        const persisted = readDashboardPersistCacheEntry('managed-page', key);
        if (persisted?.data) {
          cached = {data: persisted.data, loadedAt: Date.now(), request: null};
          MANAGED_PAGE_CACHE.set(key, cached);
        }
      }
      if (cached?.data && Date.now() - cached.loadedAt < PICKER_CATALOG_CACHE_TTL_MS) return cached.data;
      if (cached?.request) return cached.request;
      const cacheVersion = PICKER_CATALOG_CACHE_VERSION;
      const requestGeneration = requestGenerations.get(key) || 0;
      const params = new URLSearchParams({
        limit: String(PICKER_PAGE_SIZE),
        offset: String(Math.max(0, (page - 1) * PICKER_PAGE_SIZE)),
        search:query,
      });
      if (normalizedSeries) params.set('series', normalizedSeries);
      if (normalizedPresetFilter) params.set('preset_filter', normalizedPresetFilter);
      if (normalizedKind !== 'cos') params.set('kind', normalizedKind);
      const endpoint = normalizedKind === 'cos' ? '/api/cos-pools?' : '/api/prompt-presets/manage?';
      const request = (async () => {
        const res = await catalogApi(endpoint + params.toString());
        const raw = res.data;
        const rawIsArray = Array.isArray(raw);
        const data = rawIsArray ? {items: raw, total: raw.length} : (raw || {});
        const loadStatus = data.load_status || res.load_status;
        if (loadStatus && loadStatus.ok === false) throw new Error(loadStatus.error || '预设加载失败');
        let items = Array.isArray(data.items) ? data.items : [];
        let total = Number(data.total ?? items.length);
        if (rawIsArray) {
          const rows = normalizedKind === 'cos' ? flattenCosPickerPayload(data) : normalizedKind === 'nai' ? items : mergePromptPresets(items);
          const filtered = rows.filter(item => !normalizedQuery || `${item.name || item.title || item.id || ''}\n${item.prompt || ''}`.toLowerCase().includes(normalizedQuery.toLowerCase()));
          total = filtered.length;
          items = filtered.slice((page - 1) * PICKER_PAGE_SIZE, page * PICKER_PAGE_SIZE);
        } else if (!Array.isArray(data.items)) {
          if (normalizedKind !== 'cos') {
            const sourceRows = Array.isArray(data.presets) ? data.presets : (Array.isArray(raw) ? raw : []);
            const rows = normalizedKind === 'nai' ? sourceRows : mergePromptPresets(sourceRows);
            const filtered = rows.filter(item => !normalizedQuery || `${item.name || item.title || ''}\n${item.prompt || ''}`.toLowerCase().includes(normalizedQuery.toLowerCase()));
            total = filtered.length;
            items = filtered.slice((page - 1) * PICKER_PAGE_SIZE, page * PICKER_PAGE_SIZE);
          } else {
            const rows = flattenCosPickerPayload(data);
            const filtered = rows.filter(item => {
              const itemSeries = String(item.cos_type || item.series || '').trim();
              return (!normalizedSeries || itemSeries.toLocaleLowerCase() === normalizedSeries.toLocaleLowerCase())
                && (!normalizedQuery || `${item.title || item.id || ''}\n${item.prompt || ''}`.toLowerCase().includes(normalizedQuery.toLowerCase()));
            });
            total = filtered.length;
            items = filtered.slice((page - 1) * PICKER_PAGE_SIZE, page * PICKER_PAGE_SIZE);
          }
        }
        if (normalizedKind === 'image') items = mergePromptPresets(items);
        const value = {items, total, offset: (page - 1) * PICKER_PAGE_SIZE, limit: PICKER_PAGE_SIZE, revision: Number(data.revision || 0)};
        if (normalizedKind === 'cos') {
          value.series_options = Array.isArray(data.series_options) ? data.series_options : [];
          value.series_counts = data.series_counts || {};
          updateCosPoolRevision(value);
        }
        if (cacheVersion === PICKER_CATALOG_CACHE_VERSION && (requestGenerations.get(key) || 0) === requestGeneration) {
          MANAGED_PAGE_CACHE.set(key, {data: value, loadedAt: Date.now(), request: null});
          writeDashboardPersistCache('managed-page', key, value);
          while (MANAGED_PAGE_CACHE.size > 80) MANAGED_PAGE_CACHE.delete(MANAGED_PAGE_CACHE.keys().next().value);
        }
        return value;
      })().catch(error => {
        if (cacheVersion === PICKER_CATALOG_CACHE_VERSION && (requestGenerations.get(key) || 0) === requestGeneration) {
          MANAGED_PAGE_CACHE.delete(key);
          removeDashboardPersistCache('managed-page', key);
        }
        throw error;
      });
      MANAGED_PAGE_CACHE.set(key, {data: null, loadedAt: 0, request});
      return request;
    }
    function prefetchManagedCatalogPages(kind, query, page, total, filters = PRESET_MANAGER_FILTERS) {
      const totalPages = Math.max(1, Math.ceil(Number(total || 0) / PICKER_PAGE_SIZE));
      Array.from({length: PAGE_PREFETCH_AHEAD}, (_, index) => page + index + 1)
        .filter(target => target <= totalPages)
        .forEach(target => { void fetchManagedCatalogPage(kind, query, target, false, filters).catch(() => {}); });
    }
    function flattenCosPickerPayload(payload) {
      const pools = payload && typeof payload === 'object' ? payload : {};
      const builtins = Array.isArray(pools.builtin) ? pools.builtin : [];
      const custom = Array.isArray(pools.custom) ? pools.custom : [];
      const builtinIds = new Set(builtins.map(item => String(item?.id || '').trim()).filter(Boolean));
      return [...builtins, ...custom.filter(item => !builtinIds.has(String(item?.id || '').trim()))]
        .filter(item => item && item.id && item.prompt).sort(cosPoolSort);
    }
    function pickerPagerMarkup(state) {
      const pages = Math.max(1, Math.ceil(state.total / PICKER_PAGE_SIZE));
      if (pages <= 1) return '';
      const start = (state.page - 1) * PICKER_PAGE_SIZE + 1;
      const end = Math.min(state.total, start + state.items.length - 1);
      return `<div class="catalog-pager"><span class="muted">${start}-${end} / ${state.total}</span><button class="secondary mini" type="button" data-picker-page="-1" ${state.page <= 1 ? 'disabled' : ''}>上一页</button><button class="secondary mini" type="button" data-picker-page="1" ${state.page >= pages ? 'disabled' : ''}>下一页</button></div>`;
    }
    async function loadCatalogPickerPage(panelId, kind, page = 1, force = false) {
      const state = catalogPickerState(panelId);
      const requestKey = JSON.stringify([kind, state.query, state.filter, Math.max(1, Number(page) || 1)]);
      if (!force && state.requestKey === requestKey && state.request) return state.request;
      state.kind = kind;
      state.page = Math.max(1, Number(page) || 1);
      state.error = '';
      const seq = ++state.seq;
      PICKER_LOADING.add(panelId);
      state.requestKey = requestKey;
      const request = (async () => { try {
        if (!state.loaded) renderCatalogPicker(panelId);
        const filters = {[kind]:state.filter};
        const data = await fetchManagedCatalogPage(kind, state.query, state.page, force, filters);
        if (seq !== state.seq) return;
        state.items = data.items;
        state.total = data.total;
        if (kind === 'cos') {
          state.seriesOptions = data.series_options || [];
          state.seriesCounts = data.series_counts || {};
          if (state.filter && !state.seriesOptions.includes(state.filter)) {
            state.filter = '';
            return loadCatalogPickerPage(panelId, kind, 1, force);
          }
        }
        state.loaded = true;
        const pageCount = Math.max(1, Math.ceil(state.total / PICKER_PAGE_SIZE));
        if (state.page > pageCount) return loadCatalogPickerPage(panelId, kind, pageCount, force);
        prefetchManagedCatalogPages(kind, state.query, state.page, state.total, filters);
      } catch (error) {
        if (seq === state.seq) state.error = error.message || '列表读取失败';
      } finally {
        if (seq === state.seq) {
          PICKER_LOADING.delete(panelId);
          state.request = null;
          renderCatalogPicker(panelId);
        }
      } })();
      state.request = request;
      return request;
    }
    function renderCatalogPicker(panelId) {
      const open = CATALOG_PICKER?.panelId === panelId;
      const target = open ? CATALOG_PICKER.targetInputId : '';
      if (panelId === 'catalogCosPanel') renderCosPanel(panelId, target, open);
      else renderPresetPanel(panelId, target, open);
    }
    function bindCatalogPickerControls(panel, panelId, kind) {
      const state = catalogPickerState(panelId);
      panel.querySelector('[data-picker-filter]')?.addEventListener('change', event => {
        state.filter = event.target.value;
        state.page = 1;
        state.seq += 1;
        clearTimeout(PICKER_SEARCH_TIMERS.get(panelId));
        void loadCatalogPickerPage(panelId, kind, 1);
      });
      panel.querySelectorAll('[data-picker-page]').forEach(button => button.onclick = () => {
        void loadCatalogPickerPage(panelId, kind, state.page + Number(button.dataset.pickerPage));
      });
      const search = panel.querySelector(kind === 'cos' ? '[data-cos-search]' : '[data-prompt-search]');
      if (search) search.addEventListener('input', event => {
        const value = String(event.target.value || '');
        state.query = value;
        state.page = 1;
        state.seq += 1;
        clearTimeout(PICKER_SEARCH_TIMERS.get(panelId));
        PICKER_SEARCH_TIMERS.set(panelId, setTimeout(() => void loadCatalogPickerPage(panelId, kind, 1), 250));
      });
    }
    function renderPresetPanel(panelId, targetInputId, open) {
      const panel = $(panelId);
      if (!panel) return;
      if (!open) { panel.classList.remove('open'); panel.innerHTML = ''; return; }
      panel.classList.add('open');
      const state = catalogPickerState(panelId);
      if (PICKER_LOADING.has(panelId)) { panel.innerHTML = '<div class="status">正在加载预设…</div>'; return; }
      if (state.error) {
        panel.innerHTML = `<div class="status">${escapeHtml(state.error)} <button type="button" class="secondary mini" data-picker-retry>重试</button></div>`;
        panel.querySelector('[data-picker-retry]')?.addEventListener('click', () => void loadCatalogPickerPage(panelId, 'image', state.page, true));
        return;
      }
      if (!state.loaded) {
        panel.innerHTML = '<div class="status">正在加载预设…</div>';
        if (!state.autoLoadScheduled) {
          state.autoLoadScheduled = true;
          queueMicrotask(() => { state.autoLoadScheduled = false; void loadCatalogPickerPage(panelId, 'image', state.page); });
        }
        return;
      }
      const rows = state.items;
      const query = state.query;
      let lastGroup = '';
      const presetButtons = rows.map((item, idx) => {
        const name = escapeHtml(item.name || item.title || '');
        const group = promptPresetGroup(item);
        const heading = group && group !== lastGroup ? `<div class="preset-group-heading">${escapeHtml(promptPresetGroupLabel(item))}</div>` : '';
        lastGroup = group;
        return `${heading}<button type="button" class="preset-chip" data-preset-idx="${idx}" title="${name}">${name}</button>`;
      }).join('');
      const pages = Math.max(1, Math.ceil(state.total / PICKER_PAGE_SIZE));
      panel.innerHTML = `<div class="catalog-picker-controls"><div class="cos-panel-toolbar"><span class="muted">第 ${state.page}/${pages} 页 · 共 ${state.total} 项</span></div><input class="studio-node-search" data-prompt-search type="search" placeholder="搜索预设" aria-label="搜索预设" value="${escapeHtml(query)}">${catalogPickerFilterMarkup(state, 'image')}</div><div class="catalog-picker-items">` + (presetButtons || `<div class="status">${query || state.filter ? '没有匹配的预设' : '暂无预设'}</div>` ) + '</div>' + pickerPagerMarkup(state);
      panel.querySelectorAll('[data-preset-idx]').forEach(btn => btn.onclick = () => {
        const item = rows[Number(btn.getAttribute('data-preset-idx'))];
        if (!item) return;
        applyCatalogPickerItem(panelId, targetInputId, item);
        panel.querySelectorAll('.preset-chip').forEach(el => el.classList.remove('active'));
        btn.classList.add('active');
      });
      bindCatalogPickerControls(panel, panelId, 'image');
    }
    function cosSeriesOptionLabel(series, counts) {
      const count = counts?.[series];
      return Number.isInteger(count) && count >= 0 ? `${series}（${count}）` : series;
    }
    function catalogPickerFilterMarkup(state, kind) {
      const options = kind === 'cos'
        ? [['', '全部系列'], ...state.seriesOptions.map(series => [series, cosSeriesOptionLabel(series, state.seriesCounts)])]
        : Array.from($('presetManagerFilter').options).map(option => [option.value, option.text]);
      return `<label>${kind === 'cos' ? '系列筛选' : '预设分类'}<select data-picker-filter aria-label="${kind === 'cos' ? '系列筛选' : '预设分类'}">${options.map(([value, label]) => `<option value="${escapeHtml(value)}" ${value === state.filter ? 'selected' : ''}>${escapeHtml(label)}</option>`).join('')}</select></label>`;
    }
    function presetManagerStatus(text, bad = false) {
      const el = $('presetManagerStatus');
      if (!el) return;
      el.textContent = text || '';
      el.className = 'status' + (bad ? ' bad' : '');
    }
    function presetCosManagerStatus(text, bad = false) {
      const el = $('presetCosManagerStatus');
      if (!el) return;
      el.textContent = text || '';
      el.className = 'status' + (bad ? ' bad' : '');
    }
    function renderCosManagerSeriesFilter() {
      const select = $('presetCosManagerSeries');
      if (!select) return;
      const selected = PRESET_MANAGER_FILTERS.cos || '';
      select.innerHTML = '<option value="">全部系列</option>' + COS_MANAGER_SERIES_OPTIONS
        .map(series => `<option value="${escapeHtml(series)}">${escapeHtml(cosSeriesOptionLabel(series, COS_MANAGER_SERIES_COUNTS))}</option>`).join('');
      select.value = selected;
    }
    function renderManagedCosPool() {
      const wrap = $('presetCosManagerList');
      renderCosManagerSeriesFilter();
      if (!wrap) return;
      const rows = COS_MANAGE_ROWS;
      const query = String(PRESET_MANAGER_QUERIES.cos || '').trim();
      const seriesFilter = String(PRESET_MANAGER_FILTERS.cos || '').trim();
      if (!rows.length) {
        wrap.innerHTML = `<div class="status">${query || seriesFilter ? '没有匹配的 COS 池项目。' : '暂无 COS 池项目，点击“维护 COS 池”添加自定义项目。'}</div>`;
        renderPresetManagerPager('cos');
        return;
      }
      wrap.innerHTML = rows.map((item, idx) => {
        const title = escapeHtml(item.title || item.id || '未命名套装');
        const prompt = escapeHtml(item.prompt || '');
        const source = item.source === 'custom' ? '自定义' : '内置';
        const series = escapeHtml(item.cos_type || item.series || '');
        const tags = Array.isArray(item.tags) ? item.tags.filter(Boolean).join('、') : '';
        return `<article class="preset-manager-row">
          <div><div class="preset-manager-name">${title}</div><div class="preset-manager-meta"><span class="pill">${source}</span>${series ? `<span class="pill">${series}</span>` : ''}${item.favorite ? '<span class="pill green">已收藏</span>' : ''}${tags ? `<span class="pill">${escapeHtml(tags)}</span>` : ''}</div></div>
          <div class="preset-manager-prompt">${prompt}</div>
          <div class="preset-manager-actions"><button class="secondary mini" type="button" data-cos-manager-favorite="${idx}">${item.favorite ? '取消收藏' : '收藏'}</button>${item.source === 'custom' ? `<button class="danger mini" type="button" data-cos-manager-delete="${idx}">删除</button>` : ''}</div>
        </article>`;
      }).join('');
      wrap.querySelectorAll('[data-cos-manager-favorite]').forEach(button => button.onclick = async () => {
        const item = rows[Number(button.dataset.cosManagerFavorite)];
        if (!item?.id) return;
        button.disabled = true;
        try {
          const res = await api('/api/cos-pools/favorite', {method:'POST', body:JSON.stringify({id:item.id, enabled:!item.favorite, revision:currentCosPoolRevision()})});
          updateCosPoolRevision(res.data);
          await refreshCosCatalogViews(true);
        } catch (e) {
          presetCosManagerStatus(e.message || '收藏失败', true);
          button.disabled = false;
        }
      });
      wrap.querySelectorAll('[data-cos-manager-delete]').forEach(button => button.onclick = async () => {
        const item = rows[Number(button.dataset.cosManagerDelete)];
        if (!item?.id || !await confirmAction(`确定删除自定义 COS「${item.title || item.id}」吗？`, {title:'删除自定义 COS', confirmText:'删除'})) return;
        try {
          const res = await api('/api/cos-pools/custom/delete', {method:'POST', body:JSON.stringify({id:item.id, revision:currentCosPoolRevision()})});
          updateCosPoolRevision(res.data);
          await refreshCosCatalogViews(true);
          showToast('自定义 COS 已删除', 'ok');
        } catch (e) { presetCosManagerStatus(e.message || '删除失败', true); }
      });
      renderPresetManagerPager('cos');
    }
    async function loadManagedCosPool(force = false) {
      PRESET_KIND = 'cos';
      presetCosManagerStatus('正在读取 COS 池…');
      const loadSeq = ++PRESET_LOAD_SEQ;
      const page = PRESET_MANAGER_PAGES.cos;
      const query = String(PRESET_MANAGER_QUERIES.cos || '').trim();
      const seriesFilter = String(PRESET_MANAGER_FILTERS.cos || '').trim();
      try {
        const data = await fetchManagedCatalogPage('cos', query, page, force);
        if (loadSeq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'cos') return;
        COS_MANAGER_SERIES_OPTIONS = Array.isArray(data.series_options) ? data.series_options : [];
        COS_MANAGER_SERIES_COUNTS = data.series_counts || {};
        if (seriesFilter && Array.isArray(data.series_options) && !COS_MANAGER_SERIES_OPTIONS.includes(seriesFilter)) {
          PRESET_MANAGER_FILTERS.cos = '';
          PRESET_MANAGER_PAGES.cos = 1;
          return loadManagedCosPool(force);
        }
        COS_MANAGE_ROWS = data.items;
        PRESET_MANAGER_REVISIONS.cos = Number(data.revision || 0);
        PRESET_MANAGER_TOTALS.cos = Number(data.total || 0);
        const pageCount = Math.max(1, Math.ceil(PRESET_MANAGER_TOTALS.cos / PICKER_PAGE_SIZE));
        if (page > pageCount) { PRESET_MANAGER_PAGES.cos = pageCount; return loadManagedCosPool(force); }
        prefetchManagedCatalogPages('cos', query, page, PRESET_MANAGER_TOTALS.cos);
        renderManagedCosPool();
        presetCosManagerStatus(`COS 池 · 共 ${PRESET_MANAGER_TOTALS.cos} 个 · 第 ${page}/${pageCount} 页`);
      } catch (e) {
        if (loadSeq !== PRESET_LOAD_SEQ) return;
        COS_MANAGE_ROWS = [];
        PRESET_MANAGER_TOTALS.cos = 0;
        renderManagedCosPool();
        presetCosManagerStatus(e.message || 'COS 池读取失败', true);
      }
    }
    async function loadManagedPromptPresets(kind = PRESET_KIND, {quiet = false} = {}) {
      if (typeof bindPromptPackControls === 'function') {
        bindPromptPackControls();
        void loadPromptPackStatus().catch(() => {});
      }
      if (kind === 'cos') return loadManagedCosPool();
      if (kind === 'random') return loadManagedRandomPrompts();
      if (kind === 'naiPrompts') return loadManagedNaiPrompts();
      const requestedKind = kind === 'nai' ? 'nai' : 'image';
      PRESET_KIND = requestedKind;
      if (!quiet) presetManagerStatus('正在读取预设…');
      const loadSeq = ++PRESET_LOAD_SEQ;
      const page = PRESET_MANAGER_PAGES[requestedKind];
      const query = String(PRESET_MANAGER_QUERIES[requestedKind] || '').trim();
      try {
        const data = await fetchManagedCatalogPage(requestedKind, query, page);
        // A slower request from the previous tab must not overwrite the current list.
        if (loadSeq !== PRESET_LOAD_SEQ || requestedKind !== PRESET_KIND) return;
        PRESET_MANAGE_ROWS = data.items;
        PRESET_MANAGER_REVISIONS[requestedKind] = Number(data.revision || 0);
        PRESET_MANAGER_TOTALS[requestedKind] = Number(data.total || 0);
        const pageCount = Math.max(1, Math.ceil(PRESET_MANAGER_TOTALS[requestedKind] / PICKER_PAGE_SIZE));
        if (page > pageCount) { PRESET_MANAGER_PAGES[requestedKind] = pageCount; return loadManagedPromptPresets(requestedKind, {quiet}); }
        prefetchManagedCatalogPages(requestedKind, query, page, PRESET_MANAGER_TOTALS[requestedKind]);
        renderManagedPromptPresets();
        presetManagerStatus(`${requestedKind === 'nai' ? 'NAI 画师串' : '生图预设'} · 共 ${PRESET_MANAGER_TOTALS[requestedKind]} 个 · 第 ${page}/${pageCount} 页`);
      } catch (e) {
        if (loadSeq !== PRESET_LOAD_SEQ || requestedKind !== PRESET_KIND) return;
        if (!quiet) {
          PRESET_MANAGE_ROWS = [];
          PRESET_MANAGER_TOTALS[requestedKind] = 0;
          renderManagedPromptPresets();
        }
        presetManagerStatus(e.message || '预设读取失败', true);
      }
    }
    function renderManagedPromptPresets() {
      const wrap = $('presetManagerList');
      if (!wrap) return;
      const kind = PRESET_KIND === 'nai' ? 'nai' : 'image';
      const query = String(PRESET_MANAGER_QUERIES[kind] || '').trim();
      const renderKey = JSON.stringify([kind, query, PRESET_MANAGE_ROWS.map(item => {
        if (kind !== 'nai') return item;
        const {enabled, ...fields} = item;
        return fields;
      })]);
      // Artist switches must not replace prompt panes or lose their scroll/focus.
      if (wrap.__managedPresetRenderKey === renderKey && wrap.innerHTML) {
        updateNaiArtistControls();
        renderPresetManagerPager(kind);
        return;
      }
      wrap.__managedPresetRenderKey = renderKey;
      if (!PRESET_MANAGE_ROWS.length) {
        wrap.innerHTML = `<div class="status">${query ? '没有匹配的预设。' : '暂无预设，先新增一个。'}</div>`;
        renderPresetManagerPager(kind);
        return;
      }
      let lastGroup = '';
      wrap.innerHTML = PRESET_MANAGE_ROWS.map((item, idx) => {
        const name = escapeHtml(item.name || item.title || '未命名');
        const prompt = escapeHtml(item.prompt || '');
        const desc = escapeHtml(item.description || '');
        const source = item.source === 'builtin' ? '内置' : '自定义';
        const meta = [item.aspect_ratio ? '比例 ' + escapeHtml(item.aspect_ratio) : '', item.resolution ? '清晰度 ' + escapeHtml(item.resolution) : '', source]
          .filter(Boolean).map(v => `<span class="pill">${v}</span>`).join('');
        const group = promptPresetGroup(item);
        const heading = group && group !== lastGroup ? `<div class="preset-group-heading">${escapeHtml(promptPresetGroupLabel(item))}</div>` : '';
        lastGroup = group;
        const toggle = kind === 'nai' ? `<button class="${item.enabled === true ? '' : 'secondary '}mini" type="button" data-nai-artist-toggle="${idx}" aria-pressed="${item.enabled === true}" aria-label="${item.enabled === true ? '取消启用' : '启用'} ${name}" ${NAI_ARTIST_TOGGLE_PENDING ? 'disabled' : ''}>${item.enabled === true ? '取消启用' : '启用'}</button>` : '';
        return `${heading}<article class="preset-manager-row">
          <div><div class="preset-manager-name">${name}</div><div class="preset-manager-meta">${meta}</div>${desc ? `<div class="muted" style="margin-top:6px">${desc}</div>` : ''}</div>
          <div class="preset-manager-prompt">${prompt}</div>
          <div class="preset-manager-actions${kind === 'nai' ? ' nai-artist-actions' : ''}">${toggle}<button class="secondary mini" type="button" data-preset-edit="${idx}">编辑</button><button class="danger mini" type="button" data-preset-delete="${idx}">删除</button></div>
        </article>`;
      }).join('');
      wrap.querySelectorAll('[data-preset-edit]').forEach(btn => btn.onclick = () => openPresetEditor(PRESET_MANAGE_ROWS[Number(btn.dataset.presetEdit)]));
      wrap.querySelectorAll('[data-preset-delete]').forEach(btn => btn.onclick = () => deleteManagedPromptPreset(PRESET_MANAGE_ROWS[Number(btn.dataset.presetDelete)]));
      wrap.querySelectorAll('[data-nai-artist-toggle]').forEach(btn => btn.onclick = () => toggleNaiArtistPreset(PRESET_MANAGE_ROWS[Number(btn.dataset.naiArtistToggle)]));
      renderPresetManagerPager(kind);
    }
    function updateNaiArtistControls() {
      if (PRESET_KIND !== 'nai') return;
      $('presetManagerList')?.querySelectorAll('[data-nai-artist-toggle]').forEach(button => {
        const row = PRESET_MANAGE_ROWS[Number(button.dataset.naiArtistToggle)];
        if (!row) return;
        const enabled = row.enabled === true;
        const label = enabled ? '取消启用' : '启用';
        if (button.textContent !== label) button.textContent = label;
        button.classList.toggle('secondary', !enabled);
        button.setAttribute('aria-pressed', String(enabled));
        button.setAttribute('aria-label', `${label} ${row.name || row.title || '未命名'}`);
        button.disabled = NAI_ARTIST_TOGGLE_PENDING;
      });
    }
    async function toggleNaiArtistPreset(row) {
      if (!row?.name || NAI_ARTIST_TOGGLE_PENDING) return;
      const enabled = row.enabled !== true;
      NAI_ARTIST_TOGGLE_PENDING = true;
      updateNaiArtistControls();
      try {
        const res = await api('/api/prompt-presets/manage/save', {method:'POST', body:JSON.stringify({
          kind:'nai', name:row.name, enabled,
          revision:Number(PRESET_MANAGER_REVISIONS.nai || 0) || undefined,
        })});
        PRESET_MANAGER_REVISIONS.nai = Number(res.data?.revision || PRESET_MANAGER_REVISIONS.nai || 0);
        row.enabled = enabled;
        if (PRESET_KIND === 'nai') {
          const current = PRESET_MANAGE_ROWS.find(item => item.name === row.name);
          if (current) current.enabled = enabled;
          updateNaiArtistControls();
        }
        clearPickerCache('nai');
        if (PRESET_KIND === 'nai') await loadManagedPromptPresets('nai', {quiet:true});
        showToast(enabled ? '画师串已启用' : '画师串已取消启用', 'ok');
      } catch (e) {
        clearPickerCache('nai');
        if (PRESET_KIND === 'nai') await loadManagedPromptPresets('nai', {quiet:true});
        showToast(e.message || '画师串状态保存失败', 'bad');
      } finally {
        NAI_ARTIST_TOGGLE_PENDING = false;
        updateNaiArtistControls();
      }
    }
    function renderPresetManagerPager(kind) {
      const id = kind === 'cos' ? 'presetCosManagerPager' : kind === 'random' ? 'presetRandomManagerPager' : kind === 'naiPrompts' ? 'presetNaiPromptPager' : 'presetManagerPager';
      const wrap = $(id);
      if (!wrap) return;
      const total = PRESET_MANAGER_TOTALS[kind] || 0;
      const page = PRESET_MANAGER_PAGES[kind] || 1;
      const pages = Math.max(1, Math.ceil(total / PICKER_PAGE_SIZE));
      if (pages <= 1) { if (wrap.innerHTML) wrap.innerHTML = ''; return; }
      const start = (page - 1) * PICKER_PAGE_SIZE + 1;
      const end = Math.min(total, start + (kind === 'cos' ? COS_MANAGE_ROWS.length : kind === 'random' ? RANDOM_PROMPT_ROWS.length : kind === 'naiPrompts' ? NAI_PROMPT_ROWS.length : PRESET_MANAGE_ROWS.length) - 1);
      const renderKey = JSON.stringify([kind, page, pages, start, end, total]);
      if (wrap.__presetPagerRenderKey === renderKey && wrap.innerHTML) return;
      wrap.__presetPagerRenderKey = renderKey;
      wrap.innerHTML = `<span class="muted">${start}-${end} / ${total}</span><button class="secondary mini" type="button" data-manager-page="-1" ${page <= 1 ? 'disabled' : ''}>上一页</button><button class="secondary mini" type="button" data-manager-page="1" ${page >= pages ? 'disabled' : ''}>下一页</button>`;
      wrap.querySelectorAll('[data-manager-page]').forEach(button => button.onclick = () => {
        PRESET_MANAGER_PAGES[kind] = page + Number(button.dataset.managerPage);
        if (kind === 'cos') void loadManagedCosPool();
        else void loadManagedPromptPresets(kind);
      });
    }
    function schedulePresetManagerSearch(kind, value) {
      PRESET_MANAGER_QUERIES[kind] = String(value || '');
      PRESET_MANAGER_PAGES[kind] = 1;
      PRESET_LOAD_SEQ += 1;
      if (kind === 'random') cancelRandomPromptRequests('page:');
      if (kind === 'naiPrompts') cancelNaiPromptRequests('page:');
      clearTimeout(PRESET_MANAGER_SEARCH_TIMERS[kind]);
      PRESET_MANAGER_SEARCH_TIMERS[kind] = setTimeout(() => {
        if (PRESET_KIND !== kind) return;
        if (kind === 'cos') void loadManagedCosPool();
        else void loadManagedPromptPresets(kind);
      }, 250);
    }
    async function switchPresetKind(kind) {
      PRESET_KIND = ['cos', 'nai', 'random', 'naiPrompts'].includes(kind) ? kind : 'image';
      PRESET_LOAD_SEQ += 1;
      if (PRESET_KIND !== 'random') cancelRandomPromptRequests('page:');
      if (PRESET_KIND !== 'naiPrompts') {
        cancelNaiPromptRequests();
        closeNaiPromptDetail();
        $('presetNaiPromptList')?.setAttribute('aria-busy', 'false');
      }
      Object.values(PRESET_MANAGER_SEARCH_TIMERS).forEach(clearTimeout);
      for (const [value, id] of [['image', 'presetKindImage'], ['cos', 'presetKindCos'], ['random', 'presetKindRandom'], ['naiPrompts', 'presetKindNaiPrompts'], ['nai', 'presetKindNai']]) {
        const button = $(id), active = PRESET_KIND === value;
        button.classList.toggle('active', active);
        button.setAttribute('aria-selected', String(active));
        button.tabIndex = active ? 0 : -1;
      }
      $('presetManagerSearch').value = PRESET_MANAGER_QUERIES[PRESET_KIND] || '';
      $('presetManagerSearch').placeholder = PRESET_KIND === 'nai' ? '搜索画师名或画师串' : '搜索预设名或提示词';
      $('presetManagerSearch').setAttribute('aria-label', $('presetManagerSearch').placeholder);
      const imageFilterWrap = $('presetManagerFilterWrap');
      if (imageFilterWrap) imageFilterWrap.style.display = PRESET_KIND === 'image' ? '' : 'none';
      if (PRESET_KIND === 'image' && $('presetManagerFilter')) {
        $('presetManagerFilter').value = PRESET_MANAGER_FILTERS.image || '';
      }
      const isCos = PRESET_KIND === 'cos';
      const isRandom = PRESET_KIND === 'random';
      const isNaiPrompts = PRESET_KIND === 'naiPrompts';
      const naiPromptManager = $('presetNaiPromptManager');
      if (naiPromptManager) {
        naiPromptManager.hidden = !isNaiPrompts;
        naiPromptManager.style.display = isNaiPrompts ? '' : 'none';
      }
      const randomManager = $('presetRandomManager');
      if (randomManager) {
        randomManager.hidden = !isRandom;
        randomManager.style.display = isRandom ? '' : 'none';
      }
      const promptManager = $('presetPromptManager');
      const cosManager = $('presetCosManager');
      if (promptManager) {
        promptManager.hidden = isCos || isRandom || isNaiPrompts;
        promptManager.style.display = isCos || isRandom || isNaiPrompts ? 'none' : '';
      }
      if (cosManager) {
        cosManager.hidden = !isCos;
        cosManager.style.display = isCos ? '' : 'none';
      }
      if ($('presetAddBtn')) $('presetAddBtn').style.display = isCos || isRandom || isNaiPrompts ? 'none' : '';
      for (const id of ['presetImportBtn', 'presetExportBtn']) if ($(id)) $(id).style.visibility = isRandom || isNaiPrompts ? 'hidden' : '';
      presetManagerStatus(isCos ? 'COS 池管理' : '正在读取预设…');
      void loadPromptPackStatus();
      if (isCos) await loadManagedCosPool();
      else await loadManagedPromptPresets(PRESET_KIND);
    }
    function openPresetEditor(row = null, kind = PRESET_KIND) {
      PRESET_EDIT_KIND = kind === 'nai' ? 'nai' : 'image';
      PRESET_EDIT_ORIGINAL = row ? String(row.name || '') : '';
      $('presetEditorTitle').textContent = (row ? '编辑' : '新增') + (PRESET_EDIT_KIND === 'nai' ? '画师串' : '预设');
      $('presetName').value = row?.name || '';
      $('presetPrompt').value = row?.prompt || '';
      $('presetDescription').value = row?.description || '';
      $('presetAspect').value = row?.aspect_ratio || '';
      $('presetResolution').value = row?.resolution || '';
      $('presetExtraPrompt').value = row?.extra_prompt || '';
      $('presetAspectWrap').style.display = PRESET_EDIT_KIND === 'nai' ? 'none' : '';
      $('presetResolutionWrap').style.display = PRESET_EDIT_KIND === 'nai' ? 'none' : '';
      $('presetEditorStatus').textContent = '';
      $('presetEditorModal').classList.add('show');
      $('presetName').focus();
    }
    function closePresetEditor() {
      $('presetEditorModal').classList.remove('show');
      PRESET_EDIT_ORIGINAL = '';
    }
    async function saveManagedPromptPreset() {
      const body = {
        original_name: PRESET_EDIT_ORIGINAL,
        name: $('presetName').value.trim(),
        prompt: $('presetPrompt').value.trim(),
        description: $('presetDescription').value.trim(),
        aspect_ratio: $('presetAspect').value.trim(),
        resolution: $('presetResolution').value.trim(),
        extra_prompt: $('presetExtraPrompt').value.trim(),
        kind: PRESET_EDIT_KIND,
        revision: Number(PRESET_MANAGER_REVISIONS[PRESET_EDIT_KIND] || 0) || undefined,
      };
      if (!body.name || !body.prompt) {
        $('presetEditorStatus').textContent = '预设名和提示词不能为空';
        return;
      }
      $('presetEditorStatus').textContent = '保存中…';
      try {
        const isNew = !PRESET_EDIT_ORIGINAL;
        const res = await api('/api/prompt-presets/manage/save', {method:'POST', body:JSON.stringify(body)});
        closePresetEditor();
        if (isNew) PRESET_MANAGER_PAGES[body.kind] = 1;
        clearPickerCache(body.kind);
        if (body.kind === 'image') await refreshPromptCatalogViews(true);
        if (PRESET_KIND === body.kind) await loadManagedPromptPresets(body.kind);
        showToast((res.data && res.data.message) || '预设已保存', 'ok');
      } catch (e) {
        $('presetEditorStatus').textContent = e.message || '保存失败';
      }
    }
    async function deleteManagedPromptPreset(row) {
      if (!row || !row.name) return;
      const kind = PRESET_KIND;
      if (!await confirmAction(`确定删除预设「${row.name}」吗？`, {title:'删除预设', confirmText:'删除预设'})) return;
      try {
        const res = await api('/api/prompt-presets/manage/delete', {method:'POST', body:JSON.stringify({name:row.name, kind, revision:Number(PRESET_MANAGER_REVISIONS[kind] || 0) || undefined})});
        clearPickerCache(kind);
        if (kind === 'image') await refreshPromptCatalogViews(true);
        if (PRESET_KIND === kind) await loadManagedPromptPresets(kind);
        showToast((res.data && res.data.message) || '预设已删除', 'ok');
      } catch (e) {
        presetManagerStatus(e.message || '删除失败', true);
      }
    }
    function promptPresetFilePayload(rows = PRESET_MANAGE_ROWS, kind = PRESET_KIND) {
      return {
        version: 1,
        type: 'selfie-image-prompt-presets',
        kind,
        presets: rows.map(item => ({
          name: item.name || item.title || '', prompt: item.prompt || '', description: item.description || '',
          aspect_ratio: item.aspect_ratio || '', resolution: item.resolution || '', extra_prompt: item.extra_prompt || '',
          ...(kind === 'nai' ? {enabled:item.enabled === true} : {})
        }))
      };
    }
    async function openPresetExport() {
      if (PRESET_KIND === 'cos') {
        exportCosPool();
        return;
      }
      const kind = PRESET_KIND;
      try {
        const res = await api('/api/prompt-presets/manage?kind=' + encodeURIComponent(kind));
        if (PRESET_KIND !== kind) return;
        const data = res.data;
        const loadStatus = Array.isArray(data) ? res.load_status : data?.load_status;
        if (loadStatus && loadStatus.ok === false) throw new Error(loadStatus.error || '预设读取失败');
        const rows = Array.isArray(data) ? data : (Array.isArray(data?.presets) ? data.presets : []);
        const label = kind === 'nai' ? 'nai-artist-presets' : 'image-presets';
        downloadJsonFile(promptPresetFilePayload(rows, kind), `selfie-image-${label}-${new Date().toISOString().slice(0,10)}.json`);
        showToast(`${kind === 'nai' ? 'NAI 画师串' : '生图预设'}文件已导出`, 'ok');
      } catch (e) {
        showToast(e.message || '预设导出失败', 'bad');
      }
    }
    function openPresetImport() {
      if (PRESET_KIND === 'cos') {
        openCosPoolImport();
        return;
      }
      const kind = PRESET_KIND;
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = 'application/json,.json';
      input.onchange = async () => {
        const file = input.files?.[0];
        if (!file) return;
        try {
          const parsed = JSON.parse(await file.text());
          await importPromptPresetFilePayload(parsed, kind);
        } catch (e) {
          presetManagerStatus(e.message || '预设文件导入失败', true);
        }
      };
      input.click();
    }
    async function importPromptPresetFilePayload(parsed, kind) {
      if (parsed?.type && parsed.type !== 'selfie-image-prompt-presets') throw new Error('文件类型不是生图预设或 NAI 画师串');
      if (parsed?.kind && parsed.kind !== kind) throw new Error('文件分类与当前选中的预设类型不一致');
      const presets = Array.isArray(parsed) ? parsed : parsed && (parsed.presets || parsed.items || parsed);
      if (!Array.isArray(presets) && (!presets || typeof presets !== 'object')) {
        throw new Error('没有找到 presets 数组');
      }
      const res = await api('/api/prompt-presets/manage/import', {method:'POST', body:JSON.stringify({presets, kind, revision:Number(PRESET_MANAGER_REVISIONS[kind] || 0) || undefined})});
      PRESET_MANAGER_REVISIONS[kind] = Number(res.data?.revision || PRESET_MANAGER_REVISIONS[kind] || 0);
      PRESET_MANAGER_PAGES[kind] = 1;
      clearPickerCache(kind);
      if (kind === 'image') await refreshPromptCatalogViews(true);
      if (PRESET_KIND === kind) await loadManagedPromptPresets(kind);
      showToast((res.data && res.data.message) || `${kind === 'nai' ? 'NAI 画师串' : '生图预设'}已导入`, 'ok');
    }
    function renderCosPanel(panelId, targetInputId, open) {
      const panel = $(panelId);
      if (!panel) return;
      if (!open) { panel.classList.remove('open'); panel.innerHTML = ''; return; }
      panel.classList.add('open');
      if (PICKER_LOADING.has(panelId)) { panel.innerHTML = '<div class="status">正在加载 COS 池…</div>'; return; }
      const state = catalogPickerState(panelId);
      if (state.error) {
        panel.innerHTML = `<div class="status">${escapeHtml(state.error)} <button type="button" class="secondary mini" data-picker-retry>重试</button></div>`;
        panel.querySelector('[data-picker-retry]')?.addEventListener('click', () => void loadCatalogPickerPage(panelId, 'cos', state.page, true));
        return;
      }
      if (!state.loaded) {
        panel.innerHTML = '<div class="status">正在加载 COS 池…</div>';
        if (!state.autoLoadScheduled) {
          state.autoLoadScheduled = true;
          queueMicrotask(() => { state.autoLoadScheduled = false; void loadCatalogPickerPage(panelId, 'cos', state.page); });
        }
        return;
      }
      const rows = state.items;
      const pages = Math.max(1, Math.ceil(state.total / PICKER_PAGE_SIZE));
      panel.innerHTML = `<div class="catalog-picker-controls"><div class="cos-panel-toolbar"><button class="secondary mini" type="button" data-cos-maintain>维护 COS 池</button><span class="muted">第 ${state.page}/${pages} 页 · 共 ${state.total} 项</span></div><input class="studio-node-search" data-cos-search type="search" placeholder="搜索 COS" aria-label="搜索 COS" value="${escapeHtml(state.query)}">${catalogPickerFilterMarkup(state, 'cos')}</div><div class="catalog-picker-items">` + (rows.length ? rows.map((item, idx) => {
        const title = escapeHtml(item.title || item.id || '未命名套装');
        const compatibility = item.compatibility && item.compatibility.variation_enabled
          ? '可随机姿势/场景'
          : '固定构图';
        const source = item.source === 'custom' ? '自定义' : (item.favorite ? '已收藏' : '内置');
        return `<div class="cos-pool-row"><button type="button" class="preset-chip" data-cos-idx="${idx}" title="${title} · ${compatibility}">${title}<small>${escapeHtml(source)}</small></button><button type="button" class="secondary mini cos-favorite-btn" data-cos-favorite="${idx}" title="${item.favorite ? '取消收藏' : '收藏'}" aria-label="${item.favorite ? '取消收藏' : '收藏'}">${item.favorite ? '★' : '☆'}</button>${item.source === 'custom' ? `<button type="button" class="danger mini cos-delete-btn" data-cos-delete="${idx}" title="删除自定义 COS" aria-label="删除自定义 COS">×</button>` : ''}</div>`;
      }).join('') : `<div class="status">${state.query ? '没有匹配的 COS 项目' : 'COS 池为空'}</div>`) + '</div>' + pickerPagerMarkup(state);
      panel.querySelector('[data-cos-maintain]')?.addEventListener('click', openCosPoolModal);
      bindCatalogPickerControls(panel, panelId, 'cos');
      panel.querySelectorAll('[data-cos-idx]').forEach(btn => {
        btn.onclick = () => {
          const item = rows[Number(btn.getAttribute('data-cos-idx'))];
          if (!item) return;
          applyCatalogPickerItem(panelId, targetInputId, item);
          panel.querySelectorAll('.preset-chip').forEach(el => el.classList.remove('active'));
          btn.classList.add('active');
        };
      });
      panel.querySelectorAll('[data-cos-favorite]').forEach(btn => btn.onclick = async event => {
        event.stopPropagation();
        const item = rows[Number(btn.dataset.cosFavorite)];
        if (!item?.id) return;
        try {
          const res = await api('/api/cos-pools/favorite', {method:'POST', body: JSON.stringify({id:item.id, enabled:!item.favorite, revision:currentCosPoolRevision()})});
          updateCosPoolRevision(res.data);
          await refreshCosCatalogViews(true);
        } catch (e) { showToast(e.message || '收藏失败', 'bad'); }
      });
      panel.querySelectorAll('[data-cos-delete]').forEach(btn => btn.onclick = async event => {
        event.stopPropagation();
        const item = rows[Number(btn.dataset.cosDelete)];
        if (!item?.id || !await confirmAction(`确定删除自定义 COS「${item.title || item.id}」吗？`, {title:'删除自定义 COS', confirmText:'删除'})) return;
        try {
          const res = await api('/api/cos-pools/custom/delete', {method:'POST', body: JSON.stringify({id:item.id, revision:currentCosPoolRevision()})});
          updateCosPoolRevision(res.data);
          await refreshCosCatalogViews(true);
          showToast('自定义 COS 已删除', 'ok');
        } catch (e) { showToast(e.message || '删除失败', 'bad'); }
      });
    }
    function cosPoolSort(a, b) {
      if (!!a.favorite !== !!b.favorite) return a.favorite ? -1 : 1;
      if (String(a.source || '') !== String(b.source || '')) return a.source === 'custom' ? -1 : 1;
      return String(a.title || a.id || '').localeCompare(String(b.title || b.id || ''), 'zh');
    }
    async function ensureCosLooksLoaded(force = false) {
      return refreshCosCatalogViews(force);
    }
    async function refreshCosCatalogViews(force = true) {
      clearPickerCache('cos');
      const jobs = [];
      const openPanels = [
        ['catalogCosPanel', CATALOG_PICKER?.kind === 'cos'],
      ];
      for (const [panelId, isOpen] of openPanels) {
        if (!isOpen) continue;
        const state = catalogPickerState(panelId);
        jobs.push(loadCatalogPickerPage(panelId, 'cos', state.page, force));
      }
      if (PRESET_KIND === 'cos' && document.querySelector('nav.page-nav button.active')?.dataset.tab === 'presets') {
        jobs.push(loadManagedCosPool(true));
      }
      await Promise.all(jobs);
    }
    async function refreshPromptCatalogViews(force = true) {
      clearPickerCache('image');
      const jobs = [];
      const openPanels = [
        ['catalogPresetPanel', CATALOG_PICKER?.kind === 'image'],
      ];
      for (const [panelId, isOpen] of openPanels) {
        if (!isOpen) continue;
        const state = catalogPickerState(panelId);
        jobs.push(loadCatalogPickerPage(panelId, 'image', state.page, force));
      }
      await Promise.all(jobs);
    }
    function openCosPoolModal() {
      ['cosCustomId','cosCustomTitle','cosCustomPrompt','cosCustomTags'].forEach(id => { if ($(id)) $(id).value = ''; });
      if ($('cosPoolStatus')) $('cosPoolStatus').textContent = '普通自定义 COS 使用兼容矩阵；带 mode=special 的固定 COS 会完整保留自己的场景、风格、姿势和镜头。';
      $('cosPoolModal')?.classList.add('show');
      $('cosCustomId')?.focus();
    }
    function closeCosPoolModal() { $('cosPoolModal')?.classList.remove('show'); }
    async function saveCustomCos() {
      const id = String($('cosCustomId')?.value || '').trim();
      const title = String($('cosCustomTitle')?.value || '').trim();
      const prompt = String($('cosCustomPrompt')?.value || '').trim();
      const status = $('cosPoolStatus');
      if (!id || !title || !prompt) { if (status) status.textContent = 'ID、名称和服饰提示词不能为空'; return; }
      try {
        const res = await api('/api/cos-pools/custom/save', {method:'POST', body: JSON.stringify({id, title, prompt, tags:String($('cosCustomTags')?.value || '').split(/[,，]/).map(v => v.trim()).filter(Boolean), revision:currentCosPoolRevision()})});
        updateCosPoolRevision(res.data);
        await ensureCosLooksLoaded(true);
        closeCosPoolModal();
        showToast('自定义 COS 已保存', 'ok');
      } catch (e) { if (status) status.textContent = e.message || '保存失败'; }
    }
    function downloadJsonFile(payload, filename) {
      const blob = new Blob([JSON.stringify(payload, null, 2)], {type:'application/json;charset=utf-8'});
      const url = URL.createObjectURL(blob); const link = document.createElement('a');
      link.href = url; link.download = filename;
      document.body.appendChild(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    function exportCosPool() {
      api('/api/cos-pools/export').then(res => {
        downloadJsonFile(res.data || {}, `selfie-image-cos-pool-${new Date().toISOString().slice(0,10)}.json`);
      }).catch(e => showToast(e.message || '导出失败', 'bad'));
    }
    function openCosPoolImport() {
      const input = document.createElement('input'); input.type = 'file'; input.accept = 'application/json,.json';
      input.onchange = async () => {
        const file = input.files?.[0]; if (!file) return;
        try {
          const payload = JSON.parse(await file.text());
          payload.revision = currentCosPoolRevision();
          const res = await api('/api/cos-pools/import', {method:'POST', body: JSON.stringify(payload)});
          updateCosPoolRevision(res.data);
          await ensureCosLooksLoaded(true); closeCosPoolModal();
          showToast('COS 池已导入', 'ok');
        } catch (e) { if ($('cosPoolStatus')) $('cosPoolStatus').textContent = e.message || '导入失败'; }
      };
      input.click();
    }
    function toggleTestPresets() {
      openCatalogPicker('image', 'testPrompt', 'testPresetBtn');
    }
    function toggleTestCos() {
      openCatalogPicker('cos', 'testPrompt', 'testCosBtn');
    }
