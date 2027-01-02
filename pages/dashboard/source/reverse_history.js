    /* P3-B Reverse prompt history panel */
    const REVERSE_HISTORY_STATE = {
      page: 1,
      pageSize: 20,
      total: 0,
      totalPages: 1,
      items: [],
      loading: false,
      loadedOnce: false,
      requestSeq: 0,
      compareIds: [],
      highlightId: '',
      returnFocus: null,
      bound: false,
    };

    function rhEscape(value) {
      if (typeof escapeHtml === 'function') return escapeHtml(value);
      return String(value == null ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function rhToast(message, kind = 'ok') {
      if (typeof showToast === 'function') {
        showToast(message, kind);
      } else {
        const status = document.getElementById('reverseHistoryStatus');
        if (status) status.textContent = String(message || '');
      }
    }

    function rhUnwrapData(response) {
      let data = response && typeof response === 'object' && 'data' in response ? response.data : response;
      if (data && typeof data === 'object' && data.data && typeof data.data === 'object'
          && !Array.isArray(data.items) && Array.isArray(data.data.items)) {
        data = data.data;
      }
      return data || {};
    }

    function rhNormalizeItem(item) {
      const row = Object.assign({}, item || {});
      row.positive = String(row.positive || row.prompt || '');
      row.negative = String(row.negative || row.negative_prompt || '');
      row.characters = Array.isArray(row.characters)
        ? row.characters.map(value => String(value || '')).filter(Boolean)
        : (row.characters ? [String(row.characters)] : (row.character ? [String(row.character)] : []));
      row.character_prompts = Array.isArray(row.character_prompts) ? row.character_prompts : [];
      row.image_paths = Array.isArray(row.image_paths) ? row.image_paths.filter(Boolean).map(String) : [];
      row.thumbnail_path = String(row.thumbnail_path || row.image_paths[0] || '');
      row.format = String(row.format || row.prompt_format || 'plain');
      return row;
    }

    function rhFormatLabel(format) {
      const value = String(format || '').toLowerCase();
      if (value === 'nai' || value === 'novelai') return 'NAI';
      if (value === 'anima') return 'Anima';
      return '中文描述';
    }

    function rhModelLabel(value) {
      const text = String(value || '').trim();
      if (!text) return '未知模型';
      return text.replace(/^auxiliary:/i, '');
    }

    function rhApplyThumbnailSrc(root) {
      if (!root) return;
      // Only images still carrying a data-rh-cache-path (not yet assigned src).
      const imgs = Array.from(root.querySelectorAll('img[data-rh-cache-path]'));
      const assign = img => {
        if (!img.isConnected) return;
        const path = img.getAttribute('data-rh-cache-path') || '';
        if (!path) return;
        img.removeAttribute('data-rh-cache-path');
        const placeholder = img.parentElement?.querySelector('.rh-thumb-placeholder');
        img.addEventListener('load', () => { if (placeholder) placeholder.hidden = true; }, {once: true});
        img.addEventListener('error', () => {
          img.hidden = true;
          if (placeholder) { placeholder.hidden = false; placeholder.textContent = '缓存已清理'; }
        }, {once: true});
        getProtectedMediaVariant(path, 'thumbnail').then(entry => {
          if (img.isConnected) img.src = protectedMediaUrl(entry);
        }).catch(() => img.dispatchEvent(new Event('error')));
      };
      if (typeof window.IntersectionObserver !== 'function') {
        imgs.forEach(assign);
        return;
      }
      const observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          observer.unobserve(entry.target);
          assign(entry.target);
        }
      }, {rootMargin: '160px 0px', threshold: 0.01});
      imgs.forEach(img => observer.observe(img));
    }

    function rhCharacterPromptsHtml(item) {
      const rows = Array.isArray(item.character_prompts) ? item.character_prompts : [];
      if (!rows.length) return '';
      const parts = [];
      rows.forEach((row, index) => {
        const pos = String(row?.prompt || row?.positive || '');
        const neg = String(row?.negative_prompt || row?.negative || '');
        if (!pos && !neg) return;
        parts.push(`<div class="rh-char-block"><div class="rh-char-title">角色 ${index + 1} 分区</div>`
          + `<div>正向：${rhEscape(pos || '（空）')}</div>`
          + (neg ? `<div style="margin-top:4px">负向：${rhEscape(neg)}</div>` : '')
          + '</div>');
      });
      return parts.join('');
    }

    function rhCardHtml(item) {
      const id = String(item.id || '');
      const selected = REVERSE_HISTORY_STATE.compareIds.includes(id);
      const uncertainChar = Boolean(item.character_uncertain || item?.uncertainty?.character);
      const workText = String(item.work || '').trim() || '作品未知';
      const charsText = item.characters.length ? item.characters.join('、') : '角色未确认';
      const elapsed = Number(item.elapsed_seconds || 0);
      const elapsedText = elapsed > 0 ? `${elapsed.toFixed(2)}s` : '未记录耗时';
      const modelText = item.model ? rhModelLabel(item.model) : (item.prompt_source === 'metadata' ? '元数据读取' : '未知模型');
      const codeText = item.image_code ? `编号 ${item.image_code}` : `ID ${id.slice(-8)}`;
      const thumb = item.thumbnail_path
        ? `<img loading="lazy" decoding="async" data-rh-cache-path="${rhEscape(item.thumbnail_path)}" alt="反推图片缩略图"><span class="rh-thumb-placeholder">加载中</span>`
        : `<span class="rh-thumb-placeholder">${item.input_type === 'text' ? '文字整理' : '无缩略图'}</span>`;
      const charSection = rhCharacterPromptsHtml(item);
      const extra = String(item.extra_notes || '').trim();

      return `<article class="rh-card${REVERSE_HISTORY_STATE.highlightId === id ? ' rh-highlight' : ''}" data-rh-card="${rhEscape(id)}">
        <div class="rh-card-top">
          <div class="rh-thumb-wrap">${thumb}</div>
          <div class="rh-head-meta">
            <div class="rh-code-line">
              <span class="rh-code">${rhEscape(codeText)}</span>
              <span class="rh-badge">${rhEscape(item.source_type || '未知来源')}</span>
              <span class="rh-badge">${rhEscape(rhFormatLabel(item.format))}</span>
              ${uncertainChar ? '<span class="rh-badge warn" title="角色未能可靠确认">角色存疑</span>' : ''}
            </div>
            <div class="rh-sub">${rhEscape(item.created_at || '')} · ${rhEscape(item.source_type || '')}</div>
            <div class="rh-sub">作品：${rhEscape(workText)} ｜ 角色：${rhEscape(charsText)}</div>
          </div>
          <label class="rh-check" title="选择两条记录进行对比"><input type="checkbox" data-rh-compare="${rhEscape(id)}" ${selected ? 'checked' : ''}>对比</label>
        </div>
        <div class="rh-tags">
          <span class="rh-tag">模型：${rhEscape(modelText)}</span>
          <span class="rh-tag">耗时：${rhEscape(elapsedText)}</span>
          ${item.prompt_source === 'metadata' ? `<span class="rh-tag">PNG 元数据${item.metadata_source ? ' · ' + rhEscape(item.metadata_source) : ''}</span>` : ''}
        </div>
        <div class="rh-sections">
          <details class="rh-details" data-rh-section="positive">
            <summary>正向提示词（${item.positive.length} 字）</summary>
            <div class="rh-details-body"><div class="rh-details-copy-row"><button type="button" class="secondary mini" data-rh-copy-section="positive" data-rh-id="${rhEscape(id)}">复制正向提示词</button></div>${rhEscape(item.positive || '（空）')}</div>
          </details>
          <details class="rh-details" data-rh-section="negative">
            <summary>负向提示词（${item.negative.length} 字）</summary>
            <div class="rh-details-body"><div class="rh-details-copy-row"><button type="button" class="secondary mini" data-rh-copy-section="negative" data-rh-id="${rhEscape(id)}" ${item.negative ? '' : 'disabled'}>复制负向提示词</button></div>${rhEscape(item.negative || '（无负向提示词）')}</div>
          </details>
          ${charSection ? `<details class="rh-details" data-rh-section="characters"><summary>角色分区（${item.character_prompts.length} 组）</summary><div class="rh-details-body"><div class="rh-details-copy-row"><button type="button" class="secondary mini" data-rh-copy-section="characters" data-rh-id="${rhEscape(id)}">复制角色分区</button></div>${charSection}</div></details>` : ''}
          ${extra ? `<details class="rh-details" data-rh-section="notes"><summary>服饰与补充说明</summary><div class="rh-details-body">${rhEscape(extra)}</div></details>` : ''}
        </div>
        <div class="rh-actions">
          <button type="button" class="secondary" data-rh-action="rederive" data-rh-id="${rhEscape(id)}">重新反推</button>
          <button type="button" class="secondary" data-rh-action="test" data-rh-id="${rhEscape(id)}">带入快速试画</button>
          <button type="button" class="secondary" data-rh-action="compare" data-rh-id="${rhEscape(id)}">对比结果</button>
          <button type="button" class="secondary" data-rh-action="copy" data-rh-id="${rhEscape(id)}">复制提示词</button>
        </div>
      </article>`;
    }

    function renderReverseHistoryList() {
      const list = document.getElementById('reverseHistoryList');
      const status = document.getElementById('reverseHistoryStatus');
      const pager = document.getElementById('reverseHistoryPager');
      const st = REVERSE_HISTORY_STATE;
      if (status) {
        status.classList.remove('bad');
        if (st.loading) status.textContent = '正在加载反推历史…';
        else if (!st.items.length) status.textContent = st.loadedOnce ? '暂无符合条件的反推记录。可在聊天中发送 /查看生图提示词 或 /查看nai提示词 生成记录。' : '';
        else status.textContent = `共 ${st.total} 条记录，当前第 ${st.page} / ${st.totalPages} 页`;
      }
      if (list) {
        list.setAttribute('aria-busy', st.loading ? 'true' : 'false');
        list.innerHTML = st.items.map(rhCardHtml).join('');
        rhApplyThumbnailSrc(list);
      }
      if (pager) {
        const canPrev = st.page > 1 && !st.loading;
        const canNext = st.page < st.totalPages && !st.loading;
        pager.innerHTML = `<div class="rh-pager-btns">
            <button type="button" class="secondary" data-rh-page="${st.page - 1}" ${canPrev ? '' : 'disabled'}>上一页</button>
            <button type="button" class="secondary" data-rh-page="${st.page + 1}" ${canNext ? '' : 'disabled'}>下一页</button>
          </div>
          <label class="rh-check" style="min-height:42px">每页
            <select data-rh-page-size aria-label="每页条数">
              ${[10, 20, 50].map(size => `<option value="${size}" ${st.pageSize === size ? 'selected' : ''}>${size}</option>`).join('')}
            </select> 条 · 第 ${st.page}/${st.totalPages} 页</label>`;
      }
      rhUpdateCompareButton();
    }

    function rhUpdateCompareButton() {
      const btn = document.getElementById('rhCompareBtn');
      if (btn) {
        const n = REVERSE_HISTORY_STATE.compareIds.length;
        btn.disabled = n !== 2;
        btn.textContent = `对比所选 (${n}/2)`;
      }
      document.querySelectorAll('#reverseHistoryList input[data-rh-compare]').forEach(input => {
        input.checked = REVERSE_HISTORY_STATE.compareIds.includes(input.getAttribute('data-rh-compare'));
      });
    }

    function rhReadFilters() {
      const keyword = document.getElementById('rhKeyword')?.value.trim() || '';
      const sourceType = document.getElementById('rhSourceType')?.value || '';
      const format = document.getElementById('rhFormat')?.value || '';
      return { keyword, sourceType, format };
    }

    async function loadReverseHistory(page) {
      const st = REVERSE_HISTORY_STATE;
      if (page !== undefined && page !== null) {
        const nextPage = Number(page);
        if (Number.isFinite(nextPage) && nextPage >= 1) st.page = Math.floor(nextPage);
      }
      const seq = ++st.requestSeq;
      st.loading = true;
      renderReverseHistoryList();
      const filters = rhReadFilters();
      const params = new URLSearchParams({
        page: String(st.page),
        page_size: String(st.pageSize),
        keyword: filters.keyword,
        source_type: filters.sourceType,
        format: filters.format,
      });
      try {
        const response = await api(`/api/reverse-history?${params.toString()}`);
        if (seq !== st.requestSeq) return REVERSE_HISTORY_STATE.items;
        const data = rhUnwrapData(response);
        st.items = Array.isArray(data.items) ? data.items.map(rhNormalizeItem) : [];
        st.total = Number(data.total || 0);
        st.pageSize = Math.max(1, Number(data.page_size || st.pageSize));
        st.totalPages = Math.max(1, Number(data.total_pages || Math.ceil(st.total / st.pageSize) || 1));
        if (data.page && Number(data.page) !== st.page && st.items.length === 0) {
          st.page = Number(data.page);
        }
        st.loadedOnce = true;
      } catch (error) {
        if (seq !== st.requestSeq) return st.items;
        st.items = [];
        st.total = 0;
        const status = document.getElementById('reverseHistoryStatus');
        if (status) {
          status.classList.add('bad');
          status.textContent = `读取失败：${error.message || '接口暂不可用'}`;
        }
      } finally {
        if (seq === st.requestSeq) {
          st.loading = false;
          renderReverseHistoryList();
          rhScrollToHighlight();
        }
      }
      return st.items;
    }

    function rhFindItem(id) {
      return REVERSE_HISTORY_STATE.items.find(item => String(item.id) === String(id)) || null;
    }

    function rhScrollToHighlight() {
      const id = REVERSE_HISTORY_STATE.highlightId;
      if (!id) return;
      const card = document.querySelector(`#reverseHistoryList [data-rh-card="${(window.CSS && CSS.escape) ? CSS.escape(id) : id}"]`);
      if (card) {
        card.querySelectorAll('details.rh-details').forEach((details, index) => { if (index < 2) details.open = true; });
        try { card.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (_) {}
        REVERSE_HISTORY_STATE.highlightId = '';
      }
    }

    function initReverseHistoryPanel() {
      const list = document.getElementById('reverseHistoryList');
      const pager = document.getElementById('reverseHistoryPager');
      if (!list && !document.getElementById('reverseHistoryModal')) return false;
      if (!REVERSE_HISTORY_STATE.bound) {
        REVERSE_HISTORY_STATE.bound = true;
        if (list) {
          list.addEventListener('click', event => {
            const copyPart = event.target.closest('button[data-rh-copy-section]');
            if (copyPart) {
              void reverseHistoryCopy(
                copyPart.getAttribute('data-rh-id') || '',
                copyPart.getAttribute('data-rh-copy-section') || '',
              );
              return;
            }
            const btn = event.target.closest('button[data-rh-action]');
            if (!btn) return;
            const id = btn.getAttribute('data-rh-id') || '';
            const action = btn.getAttribute('data-rh-action');
            if (action === 'rederive') void reverseHistoryRederive(id, btn);
            else if (action === 'test') reverseHistoryToTest(id);
            else if (action === 'compare') reverseHistoryAddCompare(id);
            else if (action === 'copy') void reverseHistoryCopy(id);
          });
          list.addEventListener('change', event => {
            const input = event.target.closest('input[data-rh-compare]');
            if (!input) return;
            const id = input.getAttribute('data-rh-compare') || '';
            toggleReverseCompare(id, input.checked);
          });
        }
        if (pager) {
          pager.addEventListener('click', event => {
            const btn = event.target.closest('button[data-rh-page]');
            if (!btn || btn.disabled) return;
            void loadReverseHistory(Number(btn.getAttribute('data-rh-page')));
          });
          pager.addEventListener('change', event => {
            const select = event.target.closest('select[data-rh-page-size]');
            if (!select) return;
            REVERSE_HISTORY_STATE.pageSize = Math.max(1, Number(select.value) || 20);
            void loadReverseHistory(1);
          });
        }
        document.addEventListener('keydown', event => {
          if (event.key !== 'Escape') return;
          const compareModal = document.getElementById('reverseCompareModal');
          if (compareModal && compareModal.classList.contains('show')) {
            closeReverseCompare();
            return;
          }
          const modal = document.getElementById('reverseHistoryModal');
          if (modal && modal.classList.contains('show')) closeReverseHistoryDrawer();
        });
      }
      const openBtn = document.getElementById('openReverseHistoryBtn');
      if (openBtn && !openBtn.dataset.rhBound) {
        openBtn.dataset.rhBound = '1';
        openBtn.addEventListener('click', () => { void openReverseHistoryDrawer(); });
      }
      return true;
    }

    async function openReverseHistoryDrawer(recordId) {
      if (typeof initReverseHistoryPanel === 'function') initReverseHistoryPanel();
      REVERSE_HISTORY_STATE.returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const modal = document.getElementById('reverseHistoryModal');
      if (modal) {
        modal.hidden = false;
        modal.classList.add('show');
        document.querySelectorAll('#reverseHistoryList details.rh-details').forEach(d => { d.open = false; });
        modal.querySelector('.rh-modal-head button')?.focus({ preventScroll: true });
      } else {
        // Inline container mode: ensure the container is visible.
        const inline = document.getElementById('reverseHistoryPanel');
        if (inline) inline.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
      const targetId = String(recordId || '').trim();
      REVERSE_HISTORY_STATE.highlightId = targetId;
      if (targetId) {
        const keywordInput = document.getElementById('rhKeyword');
        if (keywordInput && !rhFindItem(targetId)) keywordInput.value = '';
      }
      await loadReverseHistory(1);
      if (targetId && !rhFindItem(targetId)) {
        const params = new URLSearchParams({ page: '1', page_size: '100', keyword: targetId, source_type: '', format: '' });
        try {
          const data = rhUnwrapData(await api(`/api/reverse-history?${params.toString()}`));
          const found = (Array.isArray(data.items) ? data.items.map(rhNormalizeItem) : []).find(row => String(row.id) === targetId);
          if (found) {
            REVERSE_HISTORY_STATE.items = [found, ...REVERSE_HISTORY_STATE.items.filter(row => row.id !== found.id)];
            renderReverseHistoryList();
          }
        } catch (_) { /* already surfaced above */ }
      }
      rhScrollToHighlight();
    }

    function closeReverseHistoryDrawer() {
      const modal = document.getElementById('reverseHistoryModal');
      if (modal) {
        modal.classList.remove('show');
        modal.hidden = true;
      }
      if (REVERSE_HISTORY_STATE.returnFocus && document.contains(REVERSE_HISTORY_STATE.returnFocus)) {
        REVERSE_HISTORY_STATE.returnFocus.focus({ preventScroll: true });
      }
      REVERSE_HISTORY_STATE.returnFocus = null;
    }

    async function reverseHistoryRederive(id, buttonEl) {
      if (!id) return;
      const safeId = (window.CSS && CSS.escape) ? CSS.escape(id) : id.replace(/"/g, '\\"');
      const buttons = document.querySelectorAll(`[data-rh-action="rederive"][data-rh-id="${safeId}"]`);
      buttons.forEach(btn => { btn.disabled = true; btn.dataset.rhOriginal = btn.textContent; btn.textContent = '正在重新反推…'; });
      if (buttonEl) buttonEl.setAttribute('aria-busy', 'true');
      try {
        const response = await api(`/api/reverse-history/${encodeURIComponent(id)}/rederive`, {
          method: 'POST',
          body: JSON.stringify({}),
        });
        const data = rhUnwrapData(response);
        const newId = String(data.history_id || data.record?.id || data.item?.id || '');
        rhToast(data.message || '重新反推完成', 'ok');
        await loadReverseHistory(REVERSE_HISTORY_STATE.page);
        if (newId) {
          REVERSE_HISTORY_STATE.highlightId = newId;
          rhScrollToHighlight();
        }
        return data;
      } catch (error) {
        rhToast(`重新反推失败：${error.message || '未知错误'}`, 'bad');
        const status = document.getElementById('reverseHistoryStatus');
        if (status) {
          status.classList.add('bad');
          status.textContent = `重新反推失败：${error.message || '未知错误'}`;
        }
        throw error;
      } finally {
        buttons.forEach(btn => { btn.disabled = false; btn.textContent = btn.dataset.rhOriginal || '重新反推'; });
        if (buttonEl) buttonEl.removeAttribute('aria-busy');
      }
    }

    function reverseHistoryTestPayload(item, target = 'auto') {
      let mode = target;
      if (mode === 'auto' || !mode) {
        mode = item.format === 'nai' ? 'nai' : 'zh';
      }
      const charExtra = (item.character_prompts || []).map(row => String(row?.prompt || row?.positive || '').trim()).filter(Boolean);
      let positive = String(item.positive || '');
      if (charExtra.length) positive = (positive ? positive + '\n' : '') + charExtra.join('\n');
      return {
        prompt: positive,
        negative: mode === 'nai' ? String(item.negative || '') : '',
        model: String(item.model || ''),
      };
    }

    function reverseHistoryToTest(id, target = 'auto') {
      const item = rhFindItem(id);
      if (!item) { rhToast('未找到该反推记录', 'bad'); return false; }
      const payload = reverseHistoryTestPayload(item, target);
      const textarea = document.getElementById('testPrompt')
        || document.querySelector('#test textarea');
      if (!textarea) { rhToast('未找到试画提示词输入框（#testPrompt）', 'bad'); return false; }
      textarea.value = payload.prompt;
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
      textarea.dispatchEvent(new Event('change', { bubbles: true }));

      // If the model label matches an existing option in #testModel, preselect it
      // (never invent models and never submit the form).
      if (payload.model && !/^auxiliary:/i.test(payload.model) && payload.model !== '当前会话 LLM' && payload.model !== 'PNG 元数据（未调用模型）') {
        const modelSelect = document.getElementById('testModel');
        if (modelSelect && typeof modelSelect.querySelector === 'function') {
          const match = Array.from(modelSelect.options || []).find(opt => opt.value === payload.model || opt.text === payload.model);
          if (match) modelSelect.value = match.value;
        }
      }

      closeReverseHistoryDrawer();
      let navigated = false;
      if (typeof navigateToTab === 'function') {
        try { navigateToTab('test'); navigated = true; } catch (_) {}
      }
      if (!navigated) {
        document.querySelector('nav.page-nav button[data-tab="test"]')?.click();
      }
      try { textarea.focus({ preventScroll: false }); } catch (_) {}
      rhToast('已填入试画提示词（不会自动生图），请确认后手动点击「开始试画」。', 'ok');
      return true;
    }

    function toggleReverseCompare(id, checked) {
      const st = REVERSE_HISTORY_STATE;
      const list = st.compareIds;
      const index = list.indexOf(id);
      if (checked && index < 0) {
        list.push(id);
        if (list.length > 2) {
          list.shift();
          rhToast('最多选择 2 条记录进行对比，已替换最早选择的一条', 'ok');
        }
      } else if (!checked && index >= 0) {
        list.splice(index, 1);
      }
      rhUpdateCompareButton();
    }

    function reverseHistoryAddCompare(id) {
      const st = REVERSE_HISTORY_STATE;
      if (st.compareIds.includes(id)) {
        st.compareIds = st.compareIds.filter(value => value !== id);
        rhUpdateCompareButton();
        rhToast('已取消该记录的对比选择', 'ok');
        return;
      }
      if (st.compareIds.length >= 2) {
        rhToast('已选满 2 条记录，将打开对比；如需换一条请先取消勾选。', 'ok');
        openReverseCompare();
        return;
      }
      // Convenience: clicking "对比结果" on a card selects it; if another one
      // is already selected, open the comparison directly.
      const otherId = st.compareIds[0] || '';
      st.compareIds = otherId && otherId !== id ? [otherId, id] : [id, ...st.compareIds.filter(v => v !== id)];
      rhUpdateCompareButton();
      if (st.compareIds.length === 2) {
        openReverseCompare();
      } else {
        rhToast('已选中本条，请再点另一条记录的「对比结果」（或勾选 2 条）', 'ok');
      }
    }

    function rhTokenSet(text) {
      return String(text || '').split(/[,，\n]+/).map(part => part.trim()).filter(Boolean);
    }

    function rhDiffHtml(leftText, rightText, side) {
      // side = 'left' (highlight removed relative to right) or 'right' (highlight added).
      const left = rhTokenSet(leftText);
      const right = rhTokenSet(rightText);
      const rightSet = new Set(right.map(t => t.toLowerCase()));
      const leftSet = new Set(left.map(t => t.toLowerCase()));
      const parts = (side === 'left' ? left : right).map(token => {
        const changed = side === 'left' ? !rightSet.has(token.toLowerCase()) : !leftSet.has(token.toLowerCase());
        const escaped = rhEscape(token);
        if (!changed) return escaped;
        return side === 'left' ? `<span class="rh-diff-removed">${escaped}</span>` : `<span class="rh-diff-added">${escaped}</span>`;
      });
      return parts.join(', ') || '（空）';
    }

    function rhCompareSection(title, leftHtml, rightHtml) {
      return `<div class="rh-diff-label">${rhEscape(title)}</div>`
        + `<div class="rh-compare-grid"><div class="rh-compare-col">${leftHtml || '（无）'}</div><div class="rh-compare-col">${rightHtml || '（无）'}</div></div>`;
    }

    function openReverseCompare() {
      const st = REVERSE_HISTORY_STATE;
      if (st.compareIds.length !== 2) {
        rhToast('请先选择 2 条记录进行对比', 'bad');
        return false;
      }
      const [left, right] = st.compareIds.map(rhFindItem);
      if (!left || !right) {
        rhToast('所选记录已不在当前列表中，请重新选择', 'bad');
        return false;
      }
      const body = document.getElementById('reverseCompareBody');
      if (!body) return false;
      const metaCol = item => `<strong>${rhEscape(item.image_code ? '编号 ' + item.image_code : item.id)}</strong>
        <div class="rh-sub">${rhEscape(item.created_at || '')} · ${rhEscape(item.source_type || '')} · ${rhEscape(rhFormatLabel(item.format))}</div>
        <div class="rh-sub">作品：${rhEscape(item.work || '未知')} ｜ 角色：${rhEscape(item.characters.join('、') || '未确认')}</div>
        <div class="rh-sub">模型：${rhEscape(rhModelLabel(item.model))} · 耗时：${Number(item.elapsed_seconds || 0).toFixed(2)}s</div>`;
      const charText = item => (item.character_prompts || []).map((row, index) => {
        const pos = row?.prompt || row?.positive || '';
        const neg = row?.negative_prompt || row?.negative || '';
        return `角色${index + 1} 正向：${pos}\n角色${index + 1} 负向：${neg || '（无）'}`;
      }).join('\n\n');

      body.innerHTML = `<div class="rh-sub" style="margin-bottom:8px">标注：删除线 = 左侧有而右侧无；绿色底 = 右侧新增而左侧无（按英文逗号 / 换行分隔标签对比）。</div>
        <div class="rh-compare-grid"><div class="rh-compare-col">${metaCol(left)}</div><div class="rh-compare-col">${metaCol(right)}</div></div>`
        + rhCompareSection('正向提示词差异', rhDiffHtml(left.positive, right.positive, 'left'), rhDiffHtml(left.positive, right.positive, 'right'))
        + rhCompareSection('负向提示词差异', rhDiffHtml(left.negative, right.negative, 'left'), rhDiffHtml(left.negative, right.negative, 'right'))
        + `<div class="rh-diff-label">角色分区与原始完整内容</div><div class="rh-compare-grid"><div class="rh-compare-col" style="white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px">${rhEscape(charText(left) || '（无角色分区）')}</div><div class="rh-compare-col" style="white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px">${rhEscape(charText(right) || '（无角色分区）')}</div></div>`;
      const modal = document.getElementById('reverseCompareModal');
      if (modal) {
        modal.hidden = false;
        modal.classList.add('show');
        modal.querySelector('button')?.focus({ preventScroll: true });
      }
      return true;
    }

    function closeReverseCompare() {
      const modal = document.getElementById('reverseCompareModal');
      if (modal) {
        modal.classList.remove('show');
        modal.hidden = true;
      }
    }

    function reverseHistoryFullText(item) {
      const lines = [];
      if (item.image_code) lines.push(`【编号】${item.image_code}`);
      if (item.positive) lines.push(`【正向提示词】\n${item.positive}`);
      if (item.negative) lines.push(`【负向提示词】\n${item.negative}`);
      const chars = (item.character_prompts || []).filter(row => row?.prompt || row?.negative_prompt);
      if (chars.length) {
        const blocks = chars.map((row, index) => `角色 ${index + 1} 正向：${row.prompt || ''}` + (row.negative_prompt ? `\n角色 ${index + 1} 负向：${row.negative_prompt}` : ''));
        lines.push(`【角色分区】\n${blocks.join('\n\n')}`);
      }
      return lines.join('\n\n') || String(item.positive || '');
    }

    function reverseHistorySectionText(item, section) {
      if (section === 'positive') return String(item.positive || '');
      if (section === 'negative') return String(item.negative || '');
      if (section === 'characters') {
        return (item.character_prompts || [])
          .filter(row => row?.prompt || row?.negative_prompt)
          .map((row, index) => `角色 ${index + 1} 正向：${row.prompt || ''}`
            + (row.negative_prompt ? `\n角色 ${index + 1} 负向：${row.negative_prompt}` : ''))
          .join('\n\n');
      }
      return '';
    }

    async function copyTextFallback(text) {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
      const helper = document.createElement('textarea');
      helper.value = text;
      helper.style.position = 'fixed';
      helper.style.opacity = '0';
      document.body.appendChild(helper);
      helper.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
      helper.remove();
      return ok;
    }

    async function reverseHistoryCopy(id, section = '') {
      const item = rhFindItem(id);
      if (!item) { rhToast('未找到该反推记录', 'bad'); return false; }
      const text = section ? reverseHistorySectionText(item, section) : reverseHistoryFullText(item);
      if (!text) { rhToast('该部分没有可复制的提示词', 'bad'); return false; }
      try {
        const ok = await copyTextFallback(text);
        const partLabel = section === 'negative' ? '负向提示词' : section === 'characters' ? '角色分区' : '正向提示词';
        rhToast(ok ? (section ? `${partLabel}已复制到剪贴板` : '提示词已复制到剪贴板') : '复制失败，请展开后手动复制', ok ? 'ok' : 'bad');
        return ok;
      } catch (error) {
        rhToast('复制失败：' + (error.message || '浏览器拒绝剪贴板访问'), 'bad');
        return false;
      }
    }

    // Expose explicit window globals so inline onclick and lazy evaluators find them.
    window.initReverseHistoryPanel = initReverseHistoryPanel;
    window.openReverseHistoryDrawer = openReverseHistoryDrawer;
    window.closeReverseHistoryDrawer = closeReverseHistoryDrawer;
    window.loadReverseHistory = loadReverseHistory;
    window.renderReverseHistoryList = renderReverseHistoryList;
    window.toggleReverseCompare = toggleReverseCompare;
    window.openReverseCompare = openReverseCompare;
    window.closeReverseCompare = closeReverseCompare;
    window.reverseHistoryRederive = reverseHistoryRederive;
    window.reverseHistoryToTest = reverseHistoryToTest;
    window.reverseHistoryCopy = reverseHistoryCopy;

    // Auto-bind on DOM ready without making network requests until opened.
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => { initReverseHistoryPanel(); }, { once: true });
    } else {
      initReverseHistoryPanel();
    }
