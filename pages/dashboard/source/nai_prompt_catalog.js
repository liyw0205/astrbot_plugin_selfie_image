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
    function naiPool() {
      return NAI_PROMPT_POOL === 'nsfw' ? 'nsfw' : 'sfw';
    }
    let naiSavingPool = '', naiPoolFailure = '', naiStatusSeq = 0;
    function renderNaiPoolStatus() {
      const active = $('presetNaiPoolActive'), apply = $('presetNaiPoolApply');
      const serverSnapshot = typeof CONFIG_SERVER_SNAPSHOT !== 'undefined' ? CONFIG_SERVER_SNAPSHOT : null;
      const confirmed = serverSnapshot?.image?.random_nai_pool === 'nsfw' ? 'nsfw' : 'sfw';
      const available = naiPool() !== 'nsfw' || NAI_NSFW_STATUS?.installed;
      if (apply) apply.disabled = !!naiSavingPool || !available || !serverSnapshot || confirmed === naiPool();
      if (active) {
        const missing = confirmed === 'nsfw' && NAI_NSFW_STATUS && !NAI_NSFW_STATUS.installed;
        active.textContent = `命令用池：${serverSnapshot ? confirmed.toUpperCase() : '待确认'}`
          + (missing ? '（包不可用）' : '') + (naiSavingPool ? `，正在保存 ${naiSavingPool.toUpperCase()}…` : naiPoolFailure);
        active.classList.toggle('bad', !!naiPoolFailure || !!missing);
      }
      const wrap = $('presetNaiPoolStatus');
      if (!wrap) return;
      const status = NAI_NSFW_STATUS;
      wrap.classList.remove('bad');
      if (!status) { wrap.textContent = ''; return; }
      const download = $('presetNaiNsfwDownload');
      const remove = $('presetNaiNsfwDelete');
      const cancel = $('presetNaiNsfwCancel');
      if (cancel) cancel.hidden = true;
      if (download) download.hidden = Boolean(status.installed);
      if (remove) remove.hidden = !status.installed;
      if (status.error) {
        wrap.textContent = status.error;
        wrap.classList.add('bad');
        return;
      }
      if (!status.installed) {
        wrap.textContent = '';
        return;
      }
      const counts = status.counts || {};
      const total = Number(counts['nai4.5'] || 0) + Number(counts['nai5'] || 0);
      const size = (Number(status.total_bytes || 0) / 1024 / 1024).toFixed(1);
      wrap.textContent = `已安装 · ${Number(status.files || 0)} 个分片 · ${total} 条 · ${size} MB`;
    }
    async function loadNaiNsfwStatus(force = false) {
      if (NAI_NSFW_STATUS && !force) { renderNaiPoolStatus(); return NAI_NSFW_STATUS; }
      if (NAI_NSFW_STATUS_REQUEST && !force) return NAI_NSFW_STATUS_REQUEST;
      const seq = ++naiStatusSeq;
      const request = (async () => {
        try {
          const response = await api('/api/nai-prompts/nsfw/status');
          if (seq !== naiStatusSeq) return NAI_NSFW_STATUS;
          NAI_NSFW_STATUS = response.data || null;
        } catch (error) {
          if (seq !== naiStatusSeq) return NAI_NSFW_STATUS;
          NAI_NSFW_STATUS = {installed:false, error:error.message || 'NSFW 包状态读取失败'};
        } finally {
          if (NAI_NSFW_STATUS_REQUEST === request) NAI_NSFW_STATUS_REQUEST = null;
        }
        renderNaiPoolStatus();
        resumeNaiNsfwDownload();
        return NAI_NSFW_STATUS;
      })();
      NAI_NSFW_STATUS_REQUEST = request;
      return request;
    }
    function naiDownloadActive(task) {
      return Boolean(task && (task.status === 'queued' || task.status === 'running'));
    }
    function formatNaiBytes(value) {
      const bytes = Number(value || 0);
      if (bytes >= 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + ' MB';
      if (bytes >= 1024) return (bytes / 1024).toFixed(0) + ' KB';
      return bytes + ' B';
    }
    function renderNaiDownloadProgress(task) {
      const wrap = $('presetNaiPoolStatus');
      if (!wrap || !naiDownloadActive(task)) return;
      const percent = Math.max(0, Math.min(100, Number(task.percent || 0)));
      const parts = [task.message || '正在下载…'];
      if (task.total) parts.push(`${formatNaiBytes(task.downloaded)} / ${formatNaiBytes(task.total)}（${percent}%）`);
      if (task.speed_bps) parts.push(formatNaiBytes(task.speed_bps) + '/s');
      if (task.elapsed_seconds) parts.push(`已用 ${task.elapsed_seconds}s`);
      wrap.textContent = parts.join(' · ');
      wrap.classList.remove('bad');
      const download = $('presetNaiNsfwDownload');
      const cancel = $('presetNaiNsfwCancel');
      if (download) { download.hidden = true; download.disabled = true; }
      if (cancel) { cancel.hidden = false; cancel.disabled = false; }
    }
    function stopNaiDownloadPoll() {
      if (NAI_NSFW_POLL_TIMER) clearTimeout(NAI_NSFW_POLL_TIMER);
      NAI_NSFW_POLL_TIMER = null;
    }
    async function pollNaiNsfwDownload(taskId) {
      stopNaiDownloadPoll();
      try {
        const response = await api('/api/nai-prompts/nsfw/download/status');
        const task = response.data || {};
        NAI_NSFW_DOWNLOAD = task;
        if (naiDownloadActive(task)) {
          renderNaiDownloadProgress(task);
          NAI_NSFW_POLL_TIMER = setTimeout(() => void pollNaiNsfwDownload(taskId), 1200);
          return;
        }
        const cancel = $('presetNaiNsfwCancel');
        if (cancel) { cancel.hidden = true; cancel.disabled = false; }
        const download = $('presetNaiNsfwDownload');
        if (download) download.disabled = false;
        if (task.status === 'succeeded') {
          safeStorageRemove('selfieNaiNsfwDownloadTask');
          clearNaiPromptCache();
          await loadNaiNsfwStatus(true);
          if (naiPool() === 'nsfw') void loadManagedNaiPrompts();
          showToast(task.message || 'NSFW 提示词包已安装', 'ok');
        } else if (task.status === 'failed' || task.status === 'cancelled') {
          safeStorageRemove('selfieNaiNsfwDownloadTask');
          await loadNaiNsfwStatus(true);
          const wrap = $('presetNaiPoolStatus');
          if (wrap) {
            wrap.textContent = task.status === 'cancelled' ? '下载已取消' : (task.message || task.error || '下载失败');
            wrap.classList.toggle('bad', task.status === 'failed');
          }
          if (task.status === 'failed') showToast(task.message || task.error || '下载失败', 'bad');
        } else {
          renderNaiPoolStatus();
        }
      } catch (error) {
        const wrap = $('presetNaiPoolStatus');
        if (wrap) { wrap.textContent = error.message || '下载进度读取失败'; wrap.classList.add('bad'); }
      } finally {
        NAI_NSFW_DOWNLOAD = NAI_NSFW_DOWNLOAD || null;
      }
    }
    function resumeNaiNsfwDownload() {
      const task = NAI_NSFW_STATUS?.download_task;
      if (naiDownloadActive(task)) {
        NAI_NSFW_DOWNLOAD = task;
        safeStorageSet('selfieNaiNsfwDownloadTask', task.task_id || '');
        renderNaiDownloadProgress(task);
        void pollNaiNsfwDownload(task.task_id || '');
        return true;
      }
      if (task && task.status === 'succeeded' && safeStorageGet('selfieNaiNsfwDownloadTask')) {
        safeStorageRemove('selfieNaiNsfwDownloadTask');
        void loadNaiNsfwStatus(true);
      }
      return false;
    }
    async function downloadNaiNsfwPack() {
      const button = $('presetNaiNsfwDownload');
      if (!button || button.disabled) return;
      button.disabled = true;
      $('presetNaiPoolStatus').classList.remove('bad');
      $('presetNaiPoolStatus').textContent = '正在启动下载任务…';
      try {
        const response = await api('/api/nai-prompts/nsfw/download', {method:'POST', body:'{}'});
        const task = response.data || {};
        NAI_NSFW_DOWNLOAD = task;
        if (task.task_id) safeStorageSet('selfieNaiNsfwDownloadTask', task.task_id);
        renderNaiDownloadProgress(task);
        void pollNaiNsfwDownload(task.task_id || '');
      } catch (error) {
        $('presetNaiPoolStatus').textContent = error.message || '下载启动失败';
        $('presetNaiPoolStatus').classList.add('bad');
        button.disabled = false;
      }
    }
    async function cancelNaiNsfwDownload() {
      const button = $('presetNaiNsfwCancel');
      if (button) button.disabled = true;
      try {
        const response = await api('/api/nai-prompts/nsfw/download/cancel', {method:'POST', body:'{}'});
        NAI_NSFW_DOWNLOAD = response.data || {};
        renderNaiDownloadProgress(NAI_NSFW_DOWNLOAD);
        showToast('已请求取消下载', 'ok');
      } catch (error) {
        showToast(error.message || '取消失败', 'bad');
      } finally {
        if (button) button.disabled = false;
      }
    }
    async function deleteNaiNsfwPack() {
      const button = $('presetNaiNsfwDelete');
      if (!button || button.disabled) return;
      if (!window.confirm('删除已下载的 NSFW 提示词包？')) return;
      button.disabled = true;
      try {
        const response = await api('/api/nai-prompts/nsfw/delete', {method:'POST', body:'{}'});
        NAI_NSFW_STATUS = response.data || null;
        clearNaiPromptCache();
        renderNaiPoolStatus();
        showToast(response.message || 'NSFW 提示词包已删除', 'ok');
      } catch (error) {
        showToast(error.message || '删除失败', 'bad');
      } finally {
        button.disabled = false;
      }
    }
    async function persistNaiPoolChoice(pool) {
      if (typeof CONFIG_SERVER_SNAPSHOT === 'undefined' || naiSavingPool || !CONFIG_SERVER_SNAPSHOT || !['sfw','nsfw'].includes(pool)) return false;
      if (pool === 'nsfw' && !NAI_NSFW_STATUS?.installed) return false;
      naiSavingPool = pool;
      naiPoolFailure = '';
      renderNaiPoolStatus();
      try {
        return await enqueueConfigWrite(async () => {
          const res = await api('/api/config', {method:'POST', body:JSON.stringify(configWriteBody({image:{random_nai_pool:pool}}))});
          if (!res.data?.image || res.data.image.random_nai_pool !== pool) throw new Error('服务端未确认提示词池');
          if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
          rememberConfigServerSnapshot(res.data);
          CONFIG.image = {...CONFIG.image, random_nai_pool:pool};
          showToast(`命令用池已设为 ${pool.toUpperCase()}`, 'ok');
          return true;
        });
      } catch (error) {
        naiPoolFailure = error.status === 409 ? '，配置冲突，请核对后重新应用' : '，保存未确认，请刷新核对';
        showToast(naiPoolFailure.slice(1), 'bad');
        // Recheck only this field. Keep the old revision on conflict so a
        // pending form write cannot overwrite a different administrator's changes.
        try {
          const current = (await api('/api/config')).data?.image?.random_nai_pool;
          if (['sfw','nsfw'].includes(current)) {
            CONFIG.image = {...CONFIG.image, random_nai_pool:current};
            rememberConfigServerSnapshot({...CONFIG_SERVER_SNAPSHOT,
              image:{...CONFIG_SERVER_SNAPSHOT.image, random_nai_pool:current}});
          }
        } catch (_) { /* keep the most recent confirmed selection */ }
        return false;
      } finally {
        naiSavingPool = '';
        renderNaiPoolStatus();
      }
    }
    async function switchNaiPool(pool) {
      NAI_PROMPT_POOL = pool === 'nsfw' ? 'nsfw' : 'sfw';
      NAI_POOL_USER_SET = true;
      renderNaiPoolStatus();
      if ($('presetNaiPromptPool')) $('presetNaiPromptPool').value = NAI_PROMPT_POOL;
      clearNaiPromptCache();
      await loadNaiNsfwStatus();
      if (NAI_PROMPT_POOL === 'nsfw' && !NAI_NSFW_STATUS?.installed) {
        $('presetNaiPromptList').innerHTML = '<div class="status">下载 NSFW 包后可浏览。要用于随机命令，请再点击「设为命令用池」。</div>';
        $('presetNaiPromptPager').innerHTML = '';
        presetManagerStatus('NSFW 提示词包未安装');
        return;
      }
      await loadManagedNaiPrompts();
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
      const pool = naiPool();
      const index = await fetchNaiPromptCached('index:' + pool, '/api/nai-prompts/index?pool=' + pool);
      if (version !== NAI_PROMPT_CACHE_VERSION) return null;
      if (!index.revision || !Array.isArray(index.model_options) || !Array.isArray(index.category_options)) {
        throw new Error('NAI 提示词目录格式错误');
      }
      if (NAI_PROMPT_INDEX && NAI_PROMPT_INDEX.revision !== index.revision) {
        cancelNaiPromptRequests('page:');
        cancelNaiPromptRequests('detail:');
        for (const key of [...NAI_PROMPT_CACHE.keys()]) if (!key.startsWith('index:')) NAI_PROMPT_CACHE.delete(key);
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
      await loadNaiNsfwStatus();
      if (seq !== PRESET_LOAD_SEQ || PRESET_KIND !== 'naiPrompts') return;
      if (naiPool() === 'nsfw' && !NAI_NSFW_STATUS?.installed) {
        wrap.setAttribute('aria-busy', 'false');
        wrap.innerHTML = '<div class="status">点击「下载 NSFW 包」后可浏览。</div>';
        $('presetNaiPromptPager').innerHTML = '';
        presetManagerStatus('NSFW 提示词包未安装');
        return;
      }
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
        const params = new URLSearchParams({model:NAI_PROMPT_MODEL_FILTER, category, search:query, pool:naiPool(),
          limit:String(PICKER_PAGE_SIZE), offset:String((page - 1) * PICKER_PAGE_SIZE), revision:index.revision});
        const key = 'page:' + JSON.stringify([index.revision, NAI_PROMPT_MODEL_FILTER, category, query, page, naiPool()]);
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
      const params = new URLSearchParams({id, revision:index.revision, pool:naiPool()});
      const data = await fetchNaiPromptCached('detail:' + JSON.stringify([index.revision, id, naiPool()]), '/api/nai-prompts/detail?' + params);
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
