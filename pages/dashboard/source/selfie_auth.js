    function renderSelfieDailySchedule(payload, stateMessage = '') {
      const root = $('selfieDailySchedule');
      if (!root) return;
      const expanded = root.querySelector('details')?.open || false;
      const schedule = payload && payload.schedule;
      if (!schedule || !Array.isArray(schedule.events) || !schedule.events.length) {
        root.innerHTML = `<div class="daily-schedule-head"><div class="daily-schedule-title"><strong>今日穿搭与日程</strong><span class="muted">今日日程暂不可用</span></div></div><div class="daily-current-event"><span class="daily-event-status">${escapeHtml(stateMessage || '暂无今日日程，正在等待恢复。')}</span><button type="button" class="secondary" id="ensureSelfieDailySchedule">重新加载今日日程</button></div>`;
        root.hidden = false;
        $('ensureSelfieDailySchedule').onclick = retrySelfieDailySchedule;
        return;
      }
      const currentId = payload.current_event && String(payload.current_event.id || '');
      const renderField = (label, value) => value
        ? `<div class="daily-event-field"><span class="daily-event-field-label">${escapeHtml(label)}</span><span class="daily-event-field-value">${escapeHtml(String(value))}</span></div>`
        : '';
      const outfitFor = event => schedule.outfits?.[event.outfit_ref]
        || (['main', 'same', ''].includes(event.outfit_ref || '') ? schedule.outfits?.main : event.outfit_ref) || '';
      const timeFor = event => `${event.day_offset ? '次日 ' : ''}${event.start || ''} - ${event.end || ''}`;
      const events = schedule.events.map(event => {
        const outfit = outfitFor(event);
        const ended = Number.isFinite(payload.minute) && scheduleEventMinute(event, 'end') <= payload.minute;
        return `<div class="daily-event${String(event.id || '') === currentId ? ' current' : ''}">
          <div class="daily-event-time"><strong>${escapeHtml(timeFor(event))}</strong><span class="daily-schedule-current">${String(event.id || '') === currentId ? '当前' : ended ? '已过时段' : '后续计划'}</span></div>
          <div class="daily-event-body">
            <div class="daily-event-heading"><div class="daily-event-title">${escapeHtml(event.title || '日程事件')}</div>${event.status ? `<div class="daily-event-status">${escapeHtml(event.status)}</div>` : ''}</div>
            <div class="daily-event-fields">
              ${renderField('活动', event.activity)}
              ${renderField('地点', event.location)}
              ${renderField('场景', event.scene)}
              ${renderField('动作', event.action)}
              ${renderField('穿搭', outfit)}
              ${renderField('变化', event.outfit_change)}
            </div>
          </div>
        </div>`;
      }).join('');
      const currentEvent = payload.current_event;
      const sourceLabel = ({local:'本地日程', fallback:'本地兜底', llm:'LLM生成'})[String(schedule.source || '')] || String(schedule.source || '日程');
      const facts = [
        ['今日主题', schedule.theme],
        ['当前心情', schedule.mood],
        ['时令氛围', schedule.occasion],
      ].filter(([, value]) => String(value || '').trim());
      const factMarkup = facts.map(([label, value]) => `<div class="daily-schedule-fact"><span class="daily-schedule-fact-label">${escapeHtml(label)}</span><span class="daily-schedule-fact-value">${escapeHtml(value)}</span></div>`).join('');
      const currentMarkup = currentEvent
        ? `<div class="daily-current-event"><div class="daily-current-event-head"><strong class="daily-current-event-title">${escapeHtml(currentEvent.title || '当前安排')}</strong><span class="daily-current-event-time">${escapeHtml(timeFor(currentEvent))}</span></div><div class="daily-event-fields">${renderField('活动', currentEvent.activity || currentEvent.status)}${renderField('地点', currentEvent.location)}${renderField('穿搭', payload.current_outfit || outfitFor(currentEvent))}</div></div>`
        : `<div class="daily-current-event"><strong>自由时间 / 转场</strong><div class="daily-event-fields">${renderField('穿搭', payload.current_outfit)}</div></div>`;
      root.innerHTML = `<div class="daily-schedule-head"><div class="daily-schedule-title"><strong>今日穿搭与日程</strong><span class="muted">${escapeHtml(schedule.date || '今日')} · ${escapeHtml(sourceLabel)}</span></div><span class="daily-schedule-current">${schedule.events.length} 个安排</span></div>${factMarkup ? `<div class="daily-schedule-facts">${factMarkup}</div>` : ''}${currentMarkup}<details class="daily-schedule-details"><summary><span>全天安排</span><span>${schedule.events.length} 个时段</span></summary><div class="daily-schedule-list">${events}</div></details>`;
      const adjacent = [['上一段安排', payload.previous_event], ['接下来计划', payload.next_event]]
        .filter(([, event]) => event).map(([label, event]) => renderField(label, `${timeFor(event)} ${event.title || ''}`)).join('');
      root.querySelector('.daily-current-event')?.insertAdjacentHTML('beforeend', adjacent);
      root.querySelector('details').open = expanded;
      root.hidden = false;
    }

    function updateScheduleInjectionStatus(pending = false) {
      const label = $('scheduleInjectionStatus');
      if (label) label.textContent = pending ? '待保存…' : CONFIG.schedule?.inject_into_chat === false ? '未接入' : '已接入';
    }

    let SELFIE_DAILY_ENSURE_REQUEST = null;
    let SELFIE_DAILY_LOAD_SEQ = 0;
    let SELFIE_DAILY_DATA = null;
    let SELFIE_DAILY_LOADED_AT = 0;
    let SELFIE_DAILY_CLOCK_AT = 0;
    let SELFIE_DAILY_TIMER = null;
    let SELFIE_DAILY_ROLLOVER = '';
    function scheduleEventMinute(event, field) {
      const [hour, minute] = String(event[field] || '00:00').split(':').map(Number);
      return Number(event.day_offset || 0) * 1440 + hour * 60 + minute;
    }
    function stopSelfieDailyClock() {
      clearTimeout(SELFIE_DAILY_TIMER);
      SELFIE_DAILY_TIMER = null;
    }
    function tickSelfieDailyClock() {
      stopSelfieDailyClock();
      if (document.hidden || !document.body.classList.contains('authed') || !$('selfie')?.classList.contains('active') || $('selfieViewSchedule')?.hidden) return;
      const payload = SELFIE_DAILY_DATA?.schedule;
      if (!payload?.schedule || !Number.isFinite(payload.minute) || !payload.now) return;
      const seconds = Number(payload.now.slice(17, 19)) || 0;
      const elapsed = Math.max(0, performance.now() - SELFIE_DAILY_CLOCK_AT);
      const minute = payload.minute + seconds / 60 + elapsed / 60000;
      const [h, m] = String(payload.business_day_start || '05:00').split(':').map(Number);
      if (minute >= 1440 + h * 60 + m) {
        if (SELFIE_DAILY_ROLLOVER !== payload.schedule.date) {
          SELFIE_DAILY_ROLLOVER = payload.schedule.date;
          void refreshSelfieDailySchedule(true);
        }
        return;
      }
      const events = payload.schedule.events;
      const current = events.find(event => scheduleEventMinute(event, 'start') <= minute && minute < scheduleEventMinute(event, 'end')) || null;
      const previous = [...events].reverse().find(event => scheduleEventMinute(event, 'end') <= minute) || null;
      const next = events.find(event => scheduleEventMinute(event, 'start') > minute) || null;
      const outfitEvent = current || previous;
      const outfitRef = outfitEvent?.outfit_ref || 'main';
      renderSelfieDailySchedule({...payload, minute, current_event: current, previous_event: previous, next_event: next,
        current_outfit: payload.schedule.outfits?.[outfitRef] || (outfitRef === 'main' || outfitRef === 'same' ? payload.schedule.outfits?.main : outfitRef)});
      SELFIE_DAILY_TIMER = setTimeout(tickSelfieDailyClock, Math.max(250, 60000 - (seconds * 1000 + elapsed) % 60000));
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) stopSelfieDailyClock();
      else if (document.body.classList.contains('authed') && $('selfie')?.classList.contains('active') && !$('selfieViewSchedule')?.hidden) {
        void refreshSelfieDailySchedule(true);
      }
    });
    const SELFIE_READ_CACHE_TTL_MS = 15000;
    let SELFIE_MUTATION_SEQ = 0;
    function invalidateSelfieDailySchedule() {
      stopSelfieDailyClock();
      SELFIE_DAILY_LOAD_SEQ += 1;
      SELFIE_DAILY_LOADED_AT = 0;
      // A mutation must not reuse an ensure request that started against the
      // previous wardrobe/schedule snapshot. The old promise may still settle;
      // its identity check keeps it from clearing a newer request.
      SELFIE_DAILY_ENSURE_REQUEST = null;
    }
    function beginSelfieMutation({daily = true} = {}) {
      SELFIE_MUTATION_SEQ += 1;
      SELFIE_IDENTITY_LOADED_AT = 0;
      SELFIE_REFERENCE_VERSION += 1;
      SELFIE_REFERENCE_DATA_URL = '';
      SELFIE_REFERENCE_REQUEST = null;
      if (daily) invalidateSelfieDailySchedule();
      return SELFIE_MUTATION_SEQ;
    }
    function applySelfieDailyData(schedule, wardrobe, error = '') {
      SELFIE_DAILY_DATA = {schedule, wardrobe, error};
      SELFIE_DAILY_CLOCK_AT = performance.now();
      SELFIE_DAILY_LOADED_AT = schedule?.schedule?.events?.length ? Date.now() : 0;
      if (wardrobe) renderWardrobe(wardrobe);
      renderSelfieDailySchedule(schedule, error);
      tickSelfieDailyClock();
    }
    async function loadSelfieDailySchedule(force = false) {
      if (!force && SELFIE_DAILY_LOADED_AT && Date.now() - SELFIE_DAILY_LOADED_AT < SELFIE_READ_CACHE_TTL_MS) {
        return {...SELFIE_DAILY_DATA, loadSeq: SELFIE_DAILY_LOAD_SEQ};
      }
      let request = SELFIE_DAILY_ENSURE_REQUEST;
      if (!request) {
        const loadSeq = ++SELFIE_DAILY_LOAD_SEQ;
        request = {loadSeq, promise: null};
        const promise = api('/api/selfie-profile/ensure-today', {method:'POST', body:'{}'})
          .then(res => ({
            schedule: res.data?.daily_schedule || null,
            wardrobe: res.data?.wardrobe || null,
            error: '',
          }))
          .catch(e => ({schedule: null, wardrobe: null, error: e.message || '今日日程恢复失败'}))
          .finally(() => {
            if (SELFIE_DAILY_ENSURE_REQUEST === request) SELFIE_DAILY_ENSURE_REQUEST = null;
          });
        request.promise = promise;
        SELFIE_DAILY_ENSURE_REQUEST = request;
      }
      const result = await request.promise;
      return {...result, loadSeq: request.loadSeq};
    }

    async function refreshSelfieDailySchedule(force = false) {
      if (!force && SELFIE_DAILY_LOADED_AT && Date.now() - SELFIE_DAILY_LOADED_AT < SELFIE_READ_CACHE_TTL_MS) return SELFIE_DAILY_DATA;
      const root = $('selfieDailySchedule');
      if (root && !SELFIE_DAILY_DATA?.schedule?.schedule?.events?.length) {
        root.hidden = false;
        root.textContent = '正在读取今日日程…';
      }
      const result = await loadSelfieDailySchedule(force);
      if (result.loadSeq !== SELFIE_DAILY_LOAD_SEQ) return;
      applySelfieDailyData(result.schedule, result.wardrobe, result.error || (
        result.schedule?.schedule?.events?.length ? '' : '服务暂未返回今日日程，请重试。'
      ));
      return result;
    }
    async function retrySelfieDailySchedule() {
      const button = $('ensureSelfieDailySchedule');
      if (button) { button.disabled = true; button.textContent = '正在恢复…'; }
      const result = await refreshSelfieDailySchedule(true);
      if (result?.schedule?.schedule) showToast('今日日程已恢复', 'ok');
    }

    let WARDROBE_BATCH_BUSY = false;
    let WARDROBE_BATCH_CANCELLED = false;
    let WARDROBE_PENDING_UPLOADS = null;
    let WARDROBE_MAX_IMAGE_BYTES = 25 * 1024 * 1024;
    let WARDROBE_MAX_ARCHIVE_BYTES = 16 * 1024 * 1024;
    const WARDROBE_PAGE_SIZE = 24;
    let WARDROBE_PAGE = 1;
    let WARDROBE_LAST_PAYLOAD = null;
    let WARDROBE_RENDER_SEQ = 0;
    const WARDROBE_THUMBNAIL_CACHE = new Map();
    const WARDROBE_NAME_DRAFTS = new Map();

    function rememberWardrobeNameDraft(id, name) {
      const key = String(id || '');
      if (!key) return;
      WARDROBE_NAME_DRAFTS.set(key, String(name ?? ''));
    }
    function wardrobeNameValue(id, name) {
      const key = String(id || '');
      return WARDROBE_NAME_DRAFTS.has(key) ? WARDROBE_NAME_DRAFTS.get(key) : String(name || '');
    }
    function forgetWardrobeNameDraft(id, name) {
      const key = String(id || '');
      if (WARDROBE_NAME_DRAFTS.get(key) === String(name ?? '')) WARDROBE_NAME_DRAFTS.delete(key);
    }
    function captureWardrobeNameDrafts(root) {
      root.querySelectorAll('.wardrobe-name').forEach(input => {
        const row = input.closest('[data-wardrobe-id]');
        if (row?.dataset?.wardrobeId) rememberWardrobeNameDraft(row.dataset.wardrobeId, input.value);
      });
    }

    function renderWardrobe(payload) {
      const root = $('selfieWardrobeList');
      if (!root) return;
      WARDROBE_LAST_PAYLOAD = payload || {};
      const renderSeq = ++WARDROBE_RENDER_SEQ;
      captureWardrobeNameDrafts(root);
      const items = payload && Array.isArray(payload.items) ? payload.items : [];
      const currentIds = new Set(items.map(item => String(item.id || '')).filter(Boolean));
      for (const id of WARDROBE_NAME_DRAFTS.keys()) {
        if (!currentIds.has(id)) WARDROBE_NAME_DRAFTS.delete(id);
      }
      if ($('wardrobeSelectionMode')) $('wardrobeSelectionMode').value = payload?.selection_mode || 'random';
      if (payload?.outfit_source && $('selfieOutfitSource')) {
        $('selfieOutfitSource').value = payload.outfit_source === 'wardrobe' ? 'wardrobe' : 'built_in';
      }
      if (payload?.outfit_source && $('selfieOutfitSourceHint')) $('selfieOutfitSourceHint').textContent = payload.outfit_source === 'wardrobe'
        ? '当前选择衣橱；已有日程保留原服饰，重新生成日程后应用。'
        : '当前选择内置服饰；已有日程保留原服饰，重新生成日程后应用。';
      if (payload?.max_image_bytes > 0) WARDROBE_MAX_IMAGE_BYTES = payload.max_image_bytes;
      if (payload?.max_archive_bytes > 0) WARDROBE_MAX_ARCHIVE_BYTES = payload.max_archive_bytes;
      if ($('wardrobeCurrent')) $('wardrobeCurrent').textContent = payload?.current_item_name
        ? `今日：${payload.current_item_name}${payload.manual_today ? ' · 手动指定' : ''}` : '今日服装：待选择';
      window.__selfieWardrobeItems = items;
      const pageCount = Math.max(1, Math.ceil(items.length / WARDROBE_PAGE_SIZE));
      WARDROBE_PAGE = Math.max(1, Math.min(WARDROBE_PAGE, pageCount));
      const pagination = $('wardrobePagination');
      if (pagination) pagination.hidden = items.length <= WARDROBE_PAGE_SIZE;
      if ($('wardrobePageStatus')) $('wardrobePageStatus').textContent = `${WARDROBE_PAGE} / ${pageCount} · 共 ${items.length} 套`;
      if ($('wardrobePagePrevious')) $('wardrobePagePrevious').disabled = WARDROBE_PAGE <= 1;
      if ($('wardrobePageNext')) $('wardrobePageNext').disabled = WARDROBE_PAGE >= pageCount;
      if (!items.length) {
        root.innerHTML = '<div class="muted">衣橱为空。添加服装图后，可在形象设置中选择衣橱作为自拍服饰。</div>';
        return;
      }
      const start = (WARDROBE_PAGE - 1) * WARDROBE_PAGE_SIZE;
      const pageItems = items.slice(start, start + WARDROBE_PAGE_SIZE);
      const categories = payload?.categories || {};
      root.innerHTML = pageItems.map((item, index) => `<div class="daily-event wardrobe-item${item.id === payload?.current_item_id ? ' current' : ''}" data-wardrobe-id="${escapeHtml(item.id || '')}">
        <div class="wardrobe-thumb"><span class="muted">图片加载中</span><img data-wardrobe-thumb="${escapeHtml(item.id || '')}" alt="${escapeHtml(item.name || '衣橱服饰')}" hidden></div>
        <div class="daily-event-body">
          <div class="daily-event-heading"><input class="wardrobe-name" maxlength="120" value="${escapeHtml(wardrobeNameValue(item.id, item.name))}" aria-label="衣橱名称"><span class="daily-event-status">${start + index + 1} · ${item.enabled ? '启用' : '停用'}${item.id === payload?.current_item_id ? ' · 今日服装' : ''}</span></div>
          <div class="daily-event-fields"><span class="wardrobe-category">分类：${escapeHtml(categories[item.category] || categories.unclassified || '未分类')}</span><span class="muted">${escapeHtml((item.tags || []).join(', '))}</span><span class="muted">${escapeHtml(item.id || '')}</span></div>
          <div class="actions"><button type="button" class="secondary wardrobe-wear" ${item.enabled ? '' : 'disabled'}>今天穿这套</button><button type="button" class="secondary wardrobe-save">保存</button><button type="button" class="secondary wardrobe-toggle">${item.enabled ? '停用' : '启用'}</button><button type="button" class="danger wardrobe-delete">删除</button></div>
        </div>
      </div>`).join('');
      void loadWardrobeThumbnails(pageItems.map(item => String(item.id || '')).filter(Boolean), renderSeq);
      root.querySelectorAll('.wardrobe-name').forEach(input => {
        const row = input.closest('[data-wardrobe-id]');
        if (row?.dataset?.wardrobeId) input.oninput = () => rememberWardrobeNameDraft(row.dataset.wardrobeId, input.value);
      });
      root.querySelectorAll('.wardrobe-save').forEach(button => button.onclick = () => updateWardrobe(button.closest('[data-wardrobe-id]').dataset.wardrobeId));
      root.querySelectorAll('.wardrobe-toggle').forEach(button => button.onclick = () => toggleWardrobe(button.closest('[data-wardrobe-id]').dataset.wardrobeId));
      root.querySelectorAll('.wardrobe-delete').forEach(button => button.onclick = () => deleteWardrobe(button.closest('[data-wardrobe-id]').dataset.wardrobeId));
      root.querySelectorAll('.wardrobe-wear').forEach(button => button.onclick = () => wearWardrobe(button));
    }

    async function loadWardrobeThumbnails(ids, renderSeq) {
      const missing = ids.filter(id => !WARDROBE_THUMBNAIL_CACHE.has(id));
      if (missing.length) {
        try {
          const res = await api(`/api/selfie-wardrobe/thumbnails?ids=${encodeURIComponent(missing.join(','))}`);
          for (const item of res.data?.items || []) {
            if (item?.id && item?.data_url) WARDROBE_THUMBNAIL_CACHE.set(String(item.id), item.data_url);
          }
        } catch (_) {}
      }
      if (renderSeq !== WARDROBE_RENDER_SEQ) return;
      const root = $('selfieWardrobeList');
      if (!root) return;
      root.querySelectorAll('[data-wardrobe-thumb]').forEach(image => {
        const dataUrl = WARDROBE_THUMBNAIL_CACHE.get(image.dataset.wardrobeThumb);
        if (dataUrl) {
          image.src = dataUrl;
          image.hidden = false;
          image.previousElementSibling?.remove();
        } else if (image.previousElementSibling) {
          image.previousElementSibling.textContent = '暂无预览';
        }
      });
    }

    let SELFIE_IDENTITY_DATA = null;
    let SELFIE_IDENTITY_LOAD_REQUEST = null;
    let SELFIE_IDENTITY_LOAD_SEQ = 0;
    let SELFIE_IDENTITY_LOADED_AT = 0;
    let SELFIE_STATE_SCOPE = '';
    let SELFIE_IDENTITY_THUMBNAILS = new Map();
    let SELFIE_IDENTITY_THUMBNAIL_REQUEST = null;
    let SELFIE_IDENTITY_THUMBNAIL_VERSION = 0;
    let SELFIE_IDENTITY_THUMBNAILS_LOADED_VERSION = -1;
    function switchSelfieView(view) {
      const availableViews = ['appearance', 'schedule', 'wardrobe'];
      if (!availableViews.includes(view)) return;
      for (const tab of document.querySelectorAll('[data-selfie-view]')) {
        const active = tab.dataset.selfieView === view;
        tab.classList.toggle('active', active);
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        const panel = $(tab.getAttribute('aria-controls'));
        if (panel) panel.hidden = !active;
      }
      tickSelfieDailyClock();
    }
    function switchAuditView(view) {
      const availableViews = ['review', 'recognition', 'translation'];
      if (!availableViews.includes(view)) return;
      for (const tab of document.querySelectorAll('[data-audit-view]')) {
        const active = tab.dataset.auditView === view;
        tab.classList.toggle('active', active);
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        const panel = $(tab.getAttribute('aria-controls'));
        if (panel) panel.hidden = !active;
      }
    }
    function ensureSelfieStateScope() {
      const scope = protectedMediaScope();
      if (SELFIE_STATE_SCOPE && SELFIE_STATE_SCOPE !== scope) {
        beginSelfieMutation();
        SELFIE_IDENTITY_LOAD_SEQ += 1;
        SELFIE_IDENTITY_LOAD_REQUEST = null;
        SELFIE_IDENTITY_DATA = null;
        SELFIE_DAILY_DATA = null;
        WARDROBE_NAME_DRAFTS.clear();
        stopSelfieDailyClock();
        const scheduleToggle = $('scheduleInjectIntoChat');
        if (scheduleToggle) { scheduleToggle.disabled = true; scheduleToggle.setAttribute('aria-busy', 'true'); }
        invalidateSelfieIdentityThumbnails();
        for (const id of ['selfieImagePoolPanel', 'selfiePersonaPoolPanel', 'selfieDailySchedule']) {
          if ($(id)) $(id).hidden = true;
        }
        const checkbox = $('selfiePersonaEnabled');
        if (checkbox) { checkbox.disabled = true; checkbox.indeterminate = true; }
      }
      SELFIE_STATE_SCOPE = scope;
    }
    function invalidateSelfieIdentityThumbnails() {
      SELFIE_IDENTITY_THUMBNAIL_VERSION += 1;
      SELFIE_IDENTITY_THUMBNAILS_LOADED_VERSION = -1;
      SELFIE_IDENTITY_THUMBNAILS.clear();
      SELFIE_IDENTITY_THUMBNAIL_REQUEST = null;
      SELFIE_ORIGINAL_IMAGES.clear();
    }
    function identityPoolLimit(data) {
      const value = Number(data?.pool_limit);
      return Number.isFinite(value) && value > 0 ? Math.min(10, Math.max(1, Math.floor(value))) : 10;
    }
    function identityMode(data) {
      return data?.identity_mode === 'persona' || data?.use_persona_pool === true ? 'persona' : 'image';
    }
    function hasIdentityPoolPayload(data) {
      return Boolean(data && typeof data === 'object' && (
        'identity_mode' in data || 'use_persona_pool' in data || 'image_pool' in data || 'persona_pool' in data
      ));
    }
    function renderSelfieIdentity(data) {
      data = data || {};
      const previous = SELFIE_IDENTITY_DATA;
      if (previous && (previous.active_image_slot !== data.active_image_slot
          || previous.updated_at !== data.updated_at || identityMode(previous) !== identityMode(data))) {
        SELFIE_REFERENCE_VERSION += 1;
        SELFIE_REFERENCE_DATA_URL = '';
        SELFIE_REFERENCE_REQUEST = null;
      }
      SELFIE_IDENTITY_DATA = data;
      SELFIE_IDENTITY_LOADED_AT = Date.now();
      const mode = identityMode(data);
      const limit = identityPoolLimit(data);
      const imagePool = Array.isArray(data.image_pool) ? data.image_pool : [];
      const personaPool = Array.isArray(data.persona_pool) ? data.persona_pool : [];
      const imageBySlot = new Map(imagePool.map(item => [Number(item.slot), item]));
      const personaBySlot = new Map(personaPool.map(item => [Number(item.slot), item]));
      const imagePanel = $('selfieImagePoolPanel');
      const personaPanel = $('selfiePersonaPoolPanel');
      if ($('selfiePersonaEnabled')) {
        $('selfiePersonaEnabled').checked = mode === 'persona';
        $('selfiePersonaEnabled').indeterminate = false;
        $('selfiePersonaEnabled').disabled = false;
        $('selfiePersonaEnabled').removeAttribute('aria-busy');
      }
      document.querySelectorAll('[data-identity-mode]').forEach(button => {
        button.disabled = false;
        button.setAttribute('aria-pressed', String(button.dataset.identityMode === mode));
        button.parentElement.dataset.mode = mode;
      });
      if ($('selfieAppearanceType')) $('selfieAppearanceType').value = data.appearance_type || 'auto';
      if ($('useLogoWhenNoPersona')) $('useLogoWhenNoPersona').disabled = mode === 'persona';
      if (imagePanel) imagePanel.hidden = mode !== 'image';
      if (personaPanel) personaPanel.hidden = mode !== 'persona';
      if ($('selfieIdentityModeHint')) $('selfieIdentityModeHint').textContent = mode === 'persona'
        ? '当前使用文字人设池；切换不会修改另一种池中的内容。'
        : '当前使用形象图池；切换不会修改另一种池中的内容。';
      const activeImageSlot = Number(data.active_image_slot) || 0;
      const activePersonaSlot = Number(data.active_persona_slot) || 0;
      if ($('selfieOutfitSource')) $('selfieOutfitSource').value = data.selfie_outfit_source === 'wardrobe' ? 'wardrobe' : 'built_in';
      if ($('selfieOutfitSourceHint')) $('selfieOutfitSourceHint').textContent = data.selfie_outfit_source === 'wardrobe'
        ? '当前选择衣橱；已有日程保留原服饰，重新生成日程后应用。'
        : '当前选择内置服饰；已有日程保留原服饰，重新生成日程后应用。';
      const imageRows = [];
      for (let slot = 1; slot <= limit; slot += 1) {
        const item = imageBySlot.get(slot);
        const occupied = Boolean(item && (item.mime_type || item.available !== undefined || item.active));
        const available = occupied && item.available !== false;
        const active = slot === activeImageSlot || item?.active === true;
        const status = !occupied ? '空位' : available ? '' : '文件缺失';
        imageRows.push(`<div class="selfie-identity-row${active ? ' active' : ''}" data-selfie-image-slot="${slot}">
          <span class="selfie-identity-slot">${slot}</span>
          <div class="selfie-identity-thumb" data-selfie-identity-thumb="${slot}"></div>
          <div class="selfie-identity-copy"><strong>形象图 ${slot}</strong>${status ? `<span>${status}</span>` : ''}</div>
          <div class="actions">${occupied && available && !active ? '<button type="button" class="secondary selfie-image-select">选择</button>' : ''}${occupied ? '<button type="button" class="danger selfie-image-remove">移除</button>' : ''}</div>
        </div>`);
      }
      if ($('selfieImagePoolList')) $('selfieImagePoolList').innerHTML = imageRows.join('');
      const imageCount = imagePool.filter(item => item && (item.mime_type || item.available !== undefined)).length;
      if ($('selfieImagePoolCount')) $('selfieImagePoolCount').textContent = `${imageCount}/${limit}`;
      if ($('uploadSelfie')) {
        $('uploadSelfie').disabled = imageCount >= limit;
        $('uploadSelfie').title = imageCount >= limit ? '形象图池已满，请先移除一项' : '';
      }
      $('selfieImagePoolList')?.querySelectorAll('.selfie-image-select').forEach(button => {
        button.onclick = () => selfieIdentityAction({action:'image_select', slot:Number(button.closest('[data-selfie-image-slot]').dataset.selfieImageSlot)}, '形象图已切换');
      });
      $('selfieImagePoolList')?.querySelectorAll('.selfie-image-remove').forEach(button => {
        button.onclick = () => removeSelfieImage(Number(button.closest('[data-selfie-image-slot]').dataset.selfieImageSlot));
      });
      renderSelfieIdentityThumbnails(imagePool.map(item => Number(item.slot)));
      if (mode === 'image') void loadSelfieIdentityThumbnails(imagePool);

      const personaRows = [];
      for (let slot = 1; slot <= limit; slot += 1) {
        const item = personaBySlot.get(slot);
        if (!item || (!item.name && !item.prompt)) continue;
        const active = slot === activePersonaSlot || item.active === true;
        personaRows.push(`<div class="selfie-identity-row selfie-persona-row${active ? ' active' : ''}" data-selfie-persona-slot="${slot}">
          <span class="selfie-identity-slot">${slot}</span>
          <div class="selfie-identity-copy"><strong>${escapeHtml(item.name || `人设 ${slot}`)}${active ? ' · 当前使用' : ''}</strong><span class="selfie-persona-description" tabindex="0" aria-label="形象描述">${escapeHtml(item.prompt || '未填写描述')}</span></div>
          <div class="actions">${active ? '' : '<button type="button" class="secondary selfie-persona-select">选择</button>'}<button type="button" class="danger selfie-persona-remove">移除</button></div>
        </div>`);
      }
      if ($('selfiePersonaPoolList')) $('selfiePersonaPoolList').innerHTML = personaRows.length
        ? personaRows.join('') : '<div class="muted">暂无人设，请添加一个固定的人物描述。</div>';
      const personaCount = personaPool.filter(item => item && (item.name || item.prompt)).length;
      if ($('selfiePersonaPoolCount')) $('selfiePersonaPoolCount').textContent = `${personaCount}/${limit}`;
      if ($('addSelfiePersona')) {
        $('addSelfiePersona').disabled = personaCount >= limit;
        $('addSelfiePersona').title = personaCount >= limit ? '形象人设池已满，请先移除一项' : '';
      }
      $('selfiePersonaPoolList')?.querySelectorAll('.selfie-persona-select').forEach(button => {
        button.onclick = () => selfieIdentityAction({action:'persona_select', slot:Number(button.closest('[data-selfie-persona-slot]').dataset.selfiePersonaSlot)}, '形象人设已切换');
      });
      $('selfiePersonaPoolList')?.querySelectorAll('.selfie-persona-remove').forEach(button => {
        button.onclick = () => removeSelfiePersona(Number(button.closest('[data-selfie-persona-slot]').dataset.selfiePersonaSlot));
      });
      const image = data.has_image && mode === 'image' ? SELFIE_REFERENCE_DATA_URL : '';
      const preview = $('selfiePreview');
      if (preview && activeImageSlot) bindSelfieImagePreview(preview, activeImageSlot);
      if (preview && image && mode === 'image') {
        preview.src = image;
        preview.style.display = 'block';
      } else if (preview) {
        preview.removeAttribute('src');
        preview.style.display = 'none';
      }
      const appearanceLabel = ({auto:'自动', real:'真人', real_emoji:'真人-emoji', real_white_circle:'真人-白色圆块', anime:'动漫-偏柔光京阿尼', anime_cel:'动漫-赛璐璐', anime_retro_cel:'动漫-复古赛璐璐', anime_clean_line:'动漫-现代清线', anime_watercolor:'动漫-水彩淡彩', anime_dreamy:'动漫-少女梦幻', anime_manga_ink:'动漫-漫画墨线', anime_painterly:'动漫-厚涂电影感', anime_cool_translucent:'动漫-清冷通透', anime_refined_cel:'动漫-精致赛璐璐', anime_shinkai:'动漫-新海诚'})[data.appearance_type || 'auto'] || '自动';
      if ($('selfieStatus')) $('selfieStatus').textContent = `${mode === 'persona' ? '使用形象人设池' : (data.has_image ? '形象参考图已设置' : '尚未设置形象参考图')} · 类型：${appearanceLabel}`;
      if (mode === 'image' && data.has_image && !image) void loadSelfiePreview();
    }
    async function loadSelfiePreview() {
      const version = SELFIE_REFERENCE_VERSION;
      const image = await loadSelfieReferenceDataUrl();
      if (version !== SELFIE_REFERENCE_VERSION || identityMode(SELFIE_IDENTITY_DATA) !== 'image') return;
      const preview = $('selfiePreview');
      if (preview && image) { preview.src = image; preview.style.display = 'block'; }
    }
    const SELFIE_ORIGINAL_IMAGES = new Map();
    function bindSelfieImagePreview(image, slot) {
      let button = image.closest('.media-zoom-shell');
      if (!button) {
        button = document.createElement('button');
        button.type = 'button'; button.className = 'media-zoom-shell';
        button.title = '查看形象原图'; button.setAttribute('aria-label', '查看形象原图');
        image.parentNode.insertBefore(button, image); button.appendChild(image);
      }
      button.onclick = () => openSelfieIdentityImage(slot);
    }
    function openSelfieIdentityImage(slot) {
      const version = SELFIE_IDENTITY_THUMBNAIL_VERSION;
      const key = `${version}:${slot}`;
      const load = () => {
        if (SELFIE_ORIGINAL_IMAGES.has(key)) return SELFIE_ORIGINAL_IMAGES.get(key);
        const request = api(`/api/selfie-reference?view=original&slot=${encodeURIComponent(slot)}`).then(res => {
          const image = String(res.data?.image || '');
          if (!image.startsWith('data:image/')) throw new Error('形象图不存在');
          return {dataUrl:image};
        }).catch(error => { SELFIE_ORIGINAL_IMAGES.delete(key); throw error; });
        SELFIE_ORIGINAL_IMAGES.set(key, request);
        while (SELFIE_ORIGINAL_IMAGES.size > 10) SELFIE_ORIGINAL_IMAGES.delete(SELFIE_ORIGINAL_IMAGES.keys().next().value);
        return request;
      };
      openMediaLightbox(`selfie:${key}`, `形象图 ${slot}`, {load, download:async () => {
        try { triggerProtectedDownload(await load(), `selfie-${slot}`); }
        catch (error) { showToast(error.message || '下载失败', 'bad'); }
      }});
    }
    function showSelfieIdentityThumbnailError(slot, message) {
      const frame = $('selfieImagePoolList')?.querySelector(`[data-selfie-identity-thumb="${slot}"]`);
      if (!frame) return;
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'secondary selfie-identity-thumb-retry';
      retry.title = `${message || '缩略图加载失败'}，点击重试`;
      retry.setAttribute('aria-label', `重新加载形象图 ${slot} 缩略图`);
      retry.innerHTML = mediaRetryIconSvg();
      retry.onclick = () => {
        retry.disabled = true;
        void loadSelfieIdentityThumbnails(SELFIE_IDENTITY_DATA?.image_pool || []);
      };
      frame.replaceChildren(retry);
    }
    function renderSelfieIdentityThumbnails(slots) {
      const version = SELFIE_IDENTITY_THUMBNAIL_VERSION;
      for (const slot of slots) {
        const frame = $('selfieImagePoolList')?.querySelector(`[data-selfie-identity-thumb="${slot}"]`);
        const dataUrl = SELFIE_IDENTITY_THUMBNAILS.get(slot);
        if (!frame || !dataUrl) continue;
        const image = document.createElement('img');
        image.alt = `形象图 ${slot} 缩略图`;
        image.onerror = () => {
          if (version !== SELFIE_IDENTITY_THUMBNAIL_VERSION || !frame.isConnected || !frame.contains(image)) return;
          SELFIE_IDENTITY_THUMBNAILS.delete(slot);
          SELFIE_IDENTITY_THUMBNAILS_LOADED_VERSION = -1;
          showSelfieIdentityThumbnailError(slot, '缩略图无法解码');
        };
        frame.replaceChildren(image);
        bindSelfieImagePreview(image, slot);
        image.src = dataUrl;
      }
    }
    function loadSelfieIdentityThumbnails(imagePool) {
      const slots = imagePool.filter(item => item && item.available !== false).map(item => Number(item.slot)).filter(Number.isInteger);
      if (!slots.length || SELFIE_IDENTITY_THUMBNAILS_LOADED_VERSION === SELFIE_IDENTITY_THUMBNAIL_VERSION
          || SELFIE_IDENTITY_THUMBNAIL_REQUEST?.version === SELFIE_IDENTITY_THUMBNAIL_VERSION) return;
      const version = SELFIE_IDENTITY_THUMBNAIL_VERSION;
      const request = {version, promise: null};
      request.promise = api('/api/selfie-identity-thumbnails').then(res => {
        if (version !== SELFIE_IDENTITY_THUMBNAIL_VERSION) return;
        const items = Array.isArray(res.data?.items) ? res.data.items : [];
        SELFIE_IDENTITY_THUMBNAILS = new Map(items
          .filter(item => Number.isInteger(Number(item.slot)) && String(item.data_url || '').startsWith('data:image/'))
          .map(item => [Number(item.slot), String(item.data_url)]));
        SELFIE_IDENTITY_THUMBNAILS_LOADED_VERSION = slots.every(slot => SELFIE_IDENTITY_THUMBNAILS.has(slot)) ? version : -1;
        renderSelfieIdentityThumbnails(slots);
        for (const slot of slots.filter(slot => !SELFIE_IDENTITY_THUMBNAILS.has(slot))) {
          showSelfieIdentityThumbnailError(slot, '未能读取缩略图');
        }
      }).catch(error => {
        if (version !== SELFIE_IDENTITY_THUMBNAIL_VERSION) return;
        for (const slot of slots.filter(slot => !SELFIE_IDENTITY_THUMBNAILS.has(slot))) {
          showSelfieIdentityThumbnailError(slot, error.message);
        }
      }).finally(() => {
        if (SELFIE_IDENTITY_THUMBNAIL_REQUEST === request) SELFIE_IDENTITY_THUMBNAIL_REQUEST = null;
      });
      SELFIE_IDENTITY_THUMBNAIL_REQUEST = request;
    }
    async function selfieIdentityAction(payload, successMessage = '') {
      if (payload?.action === 'image_remove') invalidateSelfieIdentityThumbnails();
      const mutationSeq = beginSelfieMutation({daily: false});
      try {
        const res = await api('/api/selfie-identity', {method:'POST', body: JSON.stringify({...payload, view:'summary'})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        const data = res.data || {};
        renderSelfieIdentity(data);
        if (successMessage) showToast(successMessage, 'ok');
        return true;
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) {
          renderSelfieIdentity(SELFIE_IDENTITY_DATA || {});
          showToast(e.message || '形象池操作失败', 'bad');
        }
        return false;
      }
    }
    async function removeSelfieImage(slot) {
      if (!await confirmAction(`确定移除形象图 ${slot} 吗？编号会保留，后续添加会优先补这个空位。`, {title:'移除形象图', confirmText:'移除'})) return;
      await selfieIdentityAction({action:'image_remove', slot}, `形象图 ${slot} 已移除`);
    }
    async function removeSelfiePersona(slot) {
      if (!await confirmAction(`确定移除形象人设 ${slot} 吗？`, {title:'移除形象人设', confirmText:'移除'})) return;
      await selfieIdentityAction({action:'persona_remove', slot}, `形象人设 ${slot} 已移除`);
    }
    async function addSelfiePersona() {
      const button = $('addSelfiePersona');
      if (button?.disabled) return;
      const name = ($('selfiePersonaName')?.value || '').trim();
      const prompt = ($('selfiePersonaPrompt')?.value || '').trim();
      if (!name || !prompt) { showToast('请填写人设名称和形象描述', 'bad'); return; }
      if (button) button.disabled = true;
      try {
        const added = await selfieIdentityAction({action:'persona_add', name, prompt}, '形象人设已添加');
        if (added) {
          if ($('selfiePersonaName')) $('selfiePersonaName').value = '';
          if ($('selfiePersonaPrompt')) $('selfiePersonaPrompt').value = '';
        }
      } finally {
        if (button) button.disabled = (SELFIE_IDENTITY_DATA?.persona_pool?.length || 0) >= identityPoolLimit(SELFIE_IDENTITY_DATA);
      }
    }
    async function saveSelfieIdentityMode() {
      const checkbox = $('selfiePersonaEnabled');
      if (!checkbox) return;
      const requested = checkbox.checked ? 'persona' : 'image';
      const previous = identityMode(SELFIE_IDENTITY_DATA || {});
      const mutationSeq = beginSelfieMutation({daily: false});
      checkbox.disabled = true;
      document.querySelectorAll('[data-identity-mode]').forEach(button => { button.disabled = true; });
      try {
        const res = await api('/api/selfie-identity', {method:'POST', body: JSON.stringify({action:'mode', identity_mode: requested, view:'summary'})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        const data = res.data || {};
        renderSelfieIdentity(data);
        showToast(requested === 'persona' ? '已切换到形象人设池' : '已切换到形象图池', 'ok');
      } catch (e) {
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        checkbox.checked = previous === 'persona';
        renderSelfieIdentity(SELFIE_IDENTITY_DATA || {});
        showToast(e.message || '形象池切换失败', 'bad');
      } finally {
        checkbox.disabled = false;
        document.querySelectorAll('[data-identity-mode]').forEach(button => { button.disabled = false; });
      }
    }
    async function refreshSelfieIdentity(force = false) {
      if (!force && SELFIE_IDENTITY_DATA && SELFIE_IDENTITY_LOADED_AT
          && Date.now() - SELFIE_IDENTITY_LOADED_AT < SELFIE_READ_CACHE_TTL_MS) return SELFIE_IDENTITY_DATA;
      const mutationSeq = SELFIE_MUTATION_SEQ;
      if (!force && SELFIE_IDENTITY_LOAD_REQUEST?.mutationSeq === mutationSeq) return SELFIE_IDENTITY_LOAD_REQUEST.promise;
      const loadSeq = ++SELFIE_IDENTITY_LOAD_SEQ;
      if (!SELFIE_IDENTITY_DATA) {
        const checkbox = $('selfiePersonaEnabled');
        if (checkbox) { checkbox.disabled = true; checkbox.indeterminate = true; checkbox.setAttribute('aria-busy', 'true'); }
        if ($('selfieIdentityModeHint')) $('selfieIdentityModeHint').textContent = '正在读取形象模式…';
      }
      const request = {mutationSeq, promise: null};
      request.promise = (async () => {
        try {
          let res;
          try {
            res = await api('/api/selfie-identity?view=summary');
            if (!hasIdentityPoolPayload(res.data)) throw Object.assign(new Error('形象池接口尚未提供完整状态'), {status: 404});
          } catch (error) {
            if (error?.status !== 404 && error?.status !== 405) throw error;
            res = await api('/api/selfie-reference');
          }
          if (mutationSeq !== SELFIE_MUTATION_SEQ || loadSeq !== SELFIE_IDENTITY_LOAD_SEQ) return null;
          const data = res.data || {};
          renderSelfieIdentity(data);
          return data;
        } catch (e) {
          if (mutationSeq !== SELFIE_MUTATION_SEQ || loadSeq !== SELFIE_IDENTITY_LOAD_SEQ) return null;
          if (!SELFIE_IDENTITY_DATA) {
            $('selfiePersonaEnabled')?.removeAttribute('aria-busy');
            if ($('selfieStatus')) $('selfieStatus').textContent = '形象信息暂不可用';
            if ($('selfieIdentityModeHint')) $('selfieIdentityModeHint').textContent = e.message || '形象模式读取失败';
          }
          showToast(e.message || '形象信息读取失败', 'bad');
          return null;
        }
      })().finally(() => {
        if (SELFIE_IDENTITY_LOAD_REQUEST === request) SELFIE_IDENTITY_LOAD_REQUEST = null;
      });
      SELFIE_IDENTITY_LOAD_REQUEST = request;
      return request.promise;
    }

    async function refreshSelfie(notify = false) {
      ensureSelfieStateScope();
      if (notify) {
        invalidateSelfieIdentityThumbnails();
        SELFIE_REFERENCE_VERSION += 1;
        SELFIE_REFERENCE_DATA_URL = '';
        SELFIE_REFERENCE_REQUEST = null;
      }
      // Each section renders as soon as its own small response is ready.
      const [identity, daily] = await Promise.all([
        refreshSelfieIdentity(notify), refreshSelfieDailySchedule(notify),
      ]);
      if (notify && identity && daily?.schedule?.schedule) showToast('形象参考已刷新', 'ok');
    }
    async function uploadWardrobe() {
      if (WARDROBE_BATCH_BUSY) return;
      const files = Array.from($('wardrobeFile')?.files || []);
      const name = ($('wardrobeName')?.value || '').trim();
      const queue = WARDROBE_PENDING_UPLOADS || files.map((file, index) => ({file,
        name: name ? (files.length > 1 ? `${name.slice(0, 110)} ${index + 1}` : name) : file.name.replace(/\.[^.]+$/, ''),
        description: ($('wardrobeDescription')?.value || '').trim(),
        tags: ($('wardrobeTags')?.value || '').trim(),
      }));
      if (!queue.length) { showToast('请选择服装图片或 ZIP 压缩包', 'bad'); return; }
      WARDROBE_BATCH_BUSY = true;
      const batchMutationSeq = beginSelfieMutation();
      WARDROBE_BATCH_CANCELLED = false;
      const controlIds = ['uploadWardrobe', 'wardrobeFile', 'wardrobeName', 'wardrobeDescription', 'wardrobeTags', 'importWardrobeBtn'];
      controlIds.forEach(id => { if ($(id)) $(id).disabled = true; });
      $('wardrobeBatchProgressWrap').hidden = false;
      $('wardrobeBatchCancel').hidden = false;
      $('wardrobeBatchCancel').disabled = false;
      $('wardrobeBatchResult').textContent = '';
      $('wardrobeBatchProgress').max = queue.length;
      $('wardrobeBatchProgress').value = 0;
      let succeeded = 0, processed = 0;
      const pending = [], failures = [];
      try {
        for (const [index, task] of queue.entries()) {
          if (WARDROBE_BATCH_CANCELLED) { pending.push(...queue.slice(index)); break; }
          $('wardrobeBatchProgressLabel').textContent = `正在导入 ${index + 1}/${queue.length} · ${task.file.name}`;
          try {
            const isArchive = task.file.name.toLowerCase().endsWith('.zip')
              || ['application/zip', 'application/x-zip-compressed'].includes(task.file.type);
            const maxBytes = isArchive ? WARDROBE_MAX_ARCHIVE_BYTES : WARDROBE_MAX_IMAGE_BYTES;
            if (task.file.size > maxBytes) throw new Error(isArchive ? '压缩包超过 16MB 限制' : '图片超过大小限制');
            const image = await readFileDataUrl(task.file);
            if (WARDROBE_BATCH_CANCELLED) { pending.push(...queue.slice(index)); break; }
            const result = await api('/api/selfie-wardrobe/add', {method:'POST', body: JSON.stringify({
              [isArchive ? 'archive' : 'image']: image,
              mime_type: task.file.type, name: isArchive ? name : task.name,
              description: task.description, tags: task.tags,
            })});
            const archiveResult = result.data?.archive_import;
            if (archiveResult) {
              succeeded += Number(archiveResult.added || 0);
              for (const message of archiveResult.skipped || []) failures.push(`${task.file.name}：${message}`);
              if (!archiveResult.added && !archiveResult.skipped?.length) failures.push(`${task.file.name}：没有导入图片`);
            } else {
              succeeded++;
            }
          } catch (error) { pending.push(task); failures.push(`${task.file.name}：${error.message || '读取失败'}`); }
          processed++;
          $('wardrobeBatchProgress').value = processed;
        }
        WARDROBE_PENDING_UPLOADS = pending.length ? pending : null;
        if (!pending.length) $('wardrobeFile').value = '';
        const message = `${WARDROBE_BATCH_CANCELLED ? '已停止' : '导入完成'}：成功 ${succeeded} 张，失败 ${failures.length} 张${queue.length > processed ? `，未处理 ${queue.length - processed} 张` : ''}`;
        $('wardrobeBatchProgressLabel').textContent = message;
        $('wardrobeBatchResult').textContent = failures.join('\n');
        if (batchMutationSeq !== SELFIE_MUTATION_SEQ) return;
        await refreshSelfie();
        if (batchMutationSeq !== SELFIE_MUTATION_SEQ) return;
        showToast(message, failures.length ? 'bad' : 'ok');
      } finally {
        WARDROBE_BATCH_BUSY = false;
        controlIds.forEach(id => { if ($(id)) $(id).disabled = false; });
        $('wardrobeBatchCancel').hidden = true;
        $('uploadWardrobe').textContent = WARDROBE_PENDING_UPLOADS ? '重试未完成的图片' : '添加到衣橱';
      }
    }
    function cancelWardrobeBatch() {
      WARDROBE_BATCH_CANCELLED = true;
      $('wardrobeBatchCancel').disabled = true;
      $('wardrobeBatchProgressLabel').textContent = '正在停止，等待当前图片处理完成';
    }
    async function saveWardrobeMode() {
      const select = $('wardrobeSelectionMode');
      select.disabled = true;
      const mutationSeq = beginSelfieMutation();
      try {
        const res = await api('/api/selfie-wardrobe/settings', {method:'POST', body: JSON.stringify({selection_mode:select.value})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        renderWardrobe(res.data);
        showToast('轮换方式已保存，今天的服装保留', 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) { showToast(e.message || '轮换方式保存失败', 'bad'); await refreshSelfie(); }
      }
      finally { select.disabled = false; }
    }
    async function saveSelfieOutfitSource() {
      const select = $('selfieOutfitSource');
      if (!select) return;
      select.disabled = true;
      const mutationSeq = beginSelfieMutation({daily: false});
      try {
        const res = await api('/api/selfie-wardrobe/settings', {method:'POST', body: JSON.stringify({outfit_source:select.value})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        const data = res.data || {};
        select.value = data.outfit_source === 'wardrobe' ? 'wardrobe' : 'built_in';
        if ($('selfieOutfitSourceHint')) $('selfieOutfitSourceHint').textContent = select.value === 'wardrobe'
          ? '当前选择衣橱；已有日程保留原服饰，重新生成日程后应用。'
          : '当前选择内置服饰；已有日程保留原服饰，重新生成日程后应用。';
        renderWardrobe(data);
        showToast(data.outfit_source_fallback ? '衣橱没有可用服饰，已切回内置服饰' : '自拍服饰选择已保存', data.outfit_source_fallback ? 'bad' : 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) { showToast(e.message || '自拍服饰选择保存失败', 'bad'); await refreshSelfie(); }
      } finally { select.disabled = false; }
    }
    async function classifyWardrobe() {
      const items = (window.__selfieWardrobeItems || []).filter(item => item?.id);
      if (!items.length) { showToast('衣橱为空，没有可分类的服饰', 'bad'); return; }
      const button = $('classifyWardrobe');
      const status = $('wardrobeClassifyStatus');
      const reset = $('resetWardrobeCategories');
      if (button) button.disabled = true;
      if (reset) reset.disabled = true;
      const mutationSeq = beginSelfieMutation({daily: false});
      let classified = 0, unclassified = 0;
      const batches = [];
      for (let offset = 0; offset < items.length; offset += 4) batches.push(items.slice(offset, offset + 4));
      try {
        for (const [index, batch] of batches.entries()) {
          if (status) status.textContent = `正在识图分类 ${index + 1}/${batches.length}（${Math.min((index + 1) * 4, items.length)}/${items.length}）`;
          const res = await api('/api/selfie-wardrobe/classify', {method:'POST', body: JSON.stringify({ids:batch.map(item => item.id)})});
          if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
          classified += res.data?.classified?.length || 0;
          unclassified += Number(res.data?.unclassified_count || 0);
          if (res.data) WARDROBE_LAST_PAYLOAD = res.data;
        }
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        renderWardrobe(WARDROBE_LAST_PAYLOAD);
        if (status) status.textContent = `分类完成：${classified} 套已分类，${unclassified} 套未识别。日程中的服饰不会立即变化。`;
        showToast(`衣橱分类完成：${classified} 套`, 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) {
          if (status) status.textContent = `分类中断：已完成 ${classified} 套；${e.message || '识图失败'}`;
          showToast(e.message || '衣橱识图分类失败', 'bad');
          await refreshSelfie();
        }
      } finally {
        if (button) button.disabled = false;
        if (reset) reset.disabled = false;
      }
    }
    async function resetWardrobeCategories() {
      if (!await confirmAction('确定将所有衣橱服饰分类重置为“未分类”吗？此操作不会改变当前日程。', {title:'重置衣橱分类', confirmText:'重置分类'})) return;
      const button = $('resetWardrobeCategories');
      if (button) button.disabled = true;
      const mutationSeq = beginSelfieMutation({daily: false});
      try {
        const res = await api('/api/selfie-wardrobe/settings', {method:'POST', body: JSON.stringify({action:'reset_categories'})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        renderWardrobe(res.data);
        if ($('wardrobeClassifyStatus')) $('wardrobeClassifyStatus').textContent = `已重置 ${Number(res.data?.categories_reset || 0)} 套服饰分类。日程中的服饰不会立即变化。`;
        showToast('衣橱分类已重置', 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '衣橱分类重置失败', 'bad');
      } finally { if (button) button.disabled = false; }
    }
    async function wearWardrobe(button) {
      const id = button.closest('[data-wardrobe-id]').dataset.wardrobeId;
      button.disabled = true;
      const mutationSeq = beginSelfieMutation();
      try {
        const res = await api('/api/selfie-wardrobe/select', {method:'POST', body: JSON.stringify({id})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        applySelfieDailyData(res.data?.daily_schedule, res.data?.wardrobe);
        showToast('今日服装已指定，明天继续自动轮换', 'ok');
      } catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '今日服装设置失败', 'bad'); }
      finally { button.disabled = false; }
    }
    async function updateWardrobe(id) {
      const row = document.querySelector(`[data-wardrobe-id="${CSS.escape(id)}"]`);
      if (!row) return;
      const name = row.querySelector('.wardrobe-name')?.value || '';
      rememberWardrobeNameDraft(id, name);
      const mutationSeq = beginSelfieMutation();
      try {
        await api('/api/selfie-wardrobe/update', {method:'POST', body: JSON.stringify({id, name})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        forgetWardrobeNameDraft(id, name);
        await refreshSelfie();
        showToast('衣橱服装已更新', 'ok');
      } catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '衣橱服装更新失败', 'bad'); }
    }
    async function toggleWardrobe(id) {
      const item = (window.__selfieWardrobeItems || []).find(value => String(value.id) === String(id));
      const mutationSeq = beginSelfieMutation();
      try {
        await api('/api/selfie-wardrobe/toggle', {method:'POST', body: JSON.stringify({id, enabled: !(item && item.enabled)})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        await refreshSelfie();
      } catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '衣橱服装状态更新失败', 'bad'); }
    }
    async function deleteWardrobe(id) {
      if (!await confirmAction('确定删除这套衣橱服装吗？', {title:'删除衣橱服装', confirmText:'删除'})) return;
      const mutationSeq = beginSelfieMutation();
      try {
        await api('/api/selfie-wardrobe/delete', {method:'POST', body: JSON.stringify({id})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        await refreshSelfie();
        showToast('衣橱服装已删除', 'ok');
      } catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '衣橱服装删除失败', 'bad'); }
    }
    async function refreshDailySelfieLocal() {
      if (!await confirmAction('重新生成会替换今天已有的安排，不会清空衣橱中的服装。', {title:'重新生成今日日程', confirmText:'重新生成'})) return;
      const mutationSeq = beginSelfieMutation();
      try {
        const res = await api('/api/selfie-profile/refresh-local', {method:'POST', body:'{}'});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        applySelfieDailyData(res.data && res.data.daily_schedule, res.data && res.data.wardrobe);
        showToast('今日日程已重新生成', 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message, 'bad');
      }
    }
    async function uploadSelfie() {
      const file = $('selfieFile').files[0];
      if (!file) { showToast('请选择图片', 'bad'); return; }
      invalidateSelfieIdentityThumbnails();
      const mutationSeq = beginSelfieMutation({daily: false});
      const uploadButton = $('uploadSelfie');
      if (uploadButton) uploadButton.disabled = true;
      try {
        const image = await readFileDataUrl(file);
        const res = await api('/api/selfie-reference', {method:'POST', body: JSON.stringify({image, mime_type:file.type, filename:file.name})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        if (hasIdentityPoolPayload(res.data)) {
          renderSelfieIdentity(res.data);
          $('selfieFile').value = '';
          showToast('形象图已添加并选中', 'ok');
        } else {
          await refreshSelfie();
          showToast('参考图已更新', 'ok');
        }
      } catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '参考图上传失败', 'bad'); }
      finally {
        if (uploadButton) {
          const limit = identityPoolLimit(SELFIE_IDENTITY_DATA || {});
          const count = Array.isArray(SELFIE_IDENTITY_DATA?.image_pool)
            ? SELFIE_IDENTITY_DATA.image_pool.filter(item => item && (item.mime_type || item.available !== undefined)).length : 0;
          uploadButton.disabled = count >= limit;
        }
      }
    }
    async function clearSelfie() {
      const slot = Number(SELFIE_IDENTITY_DATA?.active_image_slot) || 0;
      if (slot) return removeSelfieImage(slot);
      if (!await confirmAction('确定清除当前自拍形象参考图吗？清除后后续生成将不再使用这张形象图。', {title:'清除形象参考图', confirmText:'清除参考图'})) return;
      const mutationSeq = beginSelfieMutation();
      try { await api('/api/selfie-reference/clear', {method:'POST', body:'{}'}); if (mutationSeq !== SELFIE_MUTATION_SEQ) return; await refreshSelfie(); showToast('参考图已清除', 'ok'); }
      catch (e) { if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message || '参考图清除失败', 'bad'); }
    }
    async function saveAppearanceType() {
      const mutationSeq = beginSelfieMutation({daily: false});
      try {
        const appearance_type = ($('selfieAppearanceType') && $('selfieAppearanceType').value) || 'auto';
        const res = await api('/api/selfie-appearance-type', {method:'POST', body: JSON.stringify({appearance_type})});
        if (mutationSeq !== SELFIE_MUTATION_SEQ) return;
        const data = res.data || {};
        const hasIdentity = hasIdentityPoolPayload(data);
        if (hasIdentity) renderSelfieIdentity(data);
        if ($('selfieAppearanceType')) $('selfieAppearanceType').value = data.appearance_type || appearance_type;
        if (!hasIdentity) {
          const appearanceLabel = ({auto:'自动', real:'真人', real_emoji:'真人-emoji', real_white_circle:'真人-白色圆块', anime:'动漫-偏柔光京阿尼', anime_cel:'动漫-赛璐璐', anime_retro_cel:'动漫-复古赛璐璐', anime_clean_line:'动漫-现代清线', anime_watercolor:'动漫-水彩淡彩', anime_dreamy:'动漫-少女梦幻', anime_manga_ink:'动漫-漫画墨线', anime_painterly:'动漫-厚涂电影感', anime_cool_translucent:'动漫-清冷通透', anime_refined_cel:'动漫-精致赛璐璐', anime_shinkai:'动漫-新海诚'})[data.appearance_type || appearance_type] || '自动';
          $('selfieStatus').textContent = `${data.has_image ? '形象参考图已设置' : '尚未设置形象参考图'} · 类型：${appearanceLabel}`;
        }
        showToast('形象类型已保存', 'ok');
      } catch (e) {
        if (mutationSeq === SELFIE_MUTATION_SEQ) showToast(e.message, 'bad');
      }
    }

    function escapeHtml(text) {
      return String(text ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }
    function escapeJs(text) {
      return String(text ?? '')
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/\\/g, '\\\\')
        .replace(/'/g, "\\'")
        .replace(/\n/g, '\\n')
        .replace(/\r/g, '');
    }
    function setStatus(id, text) { $(id).textContent = text; }
    function setMultiStatus(text, type = 'info') {
      if (text) showToast(text, type);
    }
    let STARTUP_REFRESH_REQUEST = null;
    async function refreshDashboardAfterStartupReady() {
      if (STARTUP_REFRESH_REQUEST) return STARTUP_REFRESH_REQUEST;
      STARTUP_REFRESH_REQUEST = (async () => {
        for (let attempt = 0; attempt < 40; attempt += 1) {
          await new Promise(resolve => setTimeout(resolve, 1500));
          let health;
          try {
            const response = await api('/api/health');
            health = response.data || {};
          } catch (_) {
            continue;
          }
          const startup = health.startup || {};
          if (startup.status === 'error') {
            showToast(startup.error || '启动数据加载失败，请查看运行状态', 'bad');
            return false;
          }
          if (startup.status !== 'ready') continue;
          // The first login request may have observed the temporary empty
          // state. Refresh only pages the user has actually opened.
          const refreshes = [];
          if (DASHBOARD_VISITED_TABS.has('selfie')) {
            invalidateSelfieDailySchedule();
            refreshes.push(refreshSelfie(true));
          }
          if (DASHBOARD_VISITED_TABS.has('monitor')) {
            invalidateMetricsRequests();
            TASK_LOAD_SEQ += 1;
            TASK_REQUESTS.clear();
            refreshes.push(loadRecords(true), loadMetrics(), loadTasks(false));
          }
          if (DASHBOARD_VISITED_TABS.has('assets')) refreshes.push(loadAssets(true), loadAssetTags(true));
          await Promise.all(refreshes);
          await checkHealth();
          return true;
        }
        return false;
      })().finally(() => { STARTUP_REFRESH_REQUEST = null; });
      return STARTUP_REFRESH_REQUEST;
    }
    async function enterApp(silent = false) {
      if (!silent && $('loginStatus')) $('loginStatus').textContent = '登录中...';
      if (isDashboardPage()) {
        AUTH_TOKEN = '';
        document.body.classList.add('dashboard-embedded');
        if ($('loginPage')) $('loginPage').style.display = 'none';
        if ($('logoutBtn')) $('logoutBtn').style.display = 'none';
      } else {
        AUTH_TOKEN = ($('loginToken')?.value || '').trim();
      }
      ensureProtectedMediaScope();
      ensureSelfieStateScope();
      // Record and asset caches are restored by their own page loaders.
      try {
        const res = await api('/api/config');
        CONFIG = res.data || {};
        if (Number(res.revision) > 0) CONFIG_REVISION = Number(res.revision);
        rememberConfigServerSnapshot(CONFIG);
        markConfigLoaded();
        if (!isDashboardPage()) {
          if (AUTH_TOKEN) safeStorageSet('selfieImageToken', AUTH_TOKEN);
          else safeStorageRemove('selfieImageToken');
          safeStorageRemove('aicatToken');
        }
        fillForms();
        document.body.classList.add('authed');
        if (isDashboardPage()) {
          document.body.classList.add('dashboard-embedded');
          document.documentElement.classList.add('embedded-dashboard', 'embedded-dashboard-ready');
          if ($('loginPage')) $('loginPage').style.display = 'none';
          if ($('logoutBtn')) $('logoutBtn').style.display = 'none';
        }
        if ($('loginStatus')) $('loginStatus').textContent = '';
        const activeTab = document.querySelector('main.app-shell > section.active')?.id;
        if (activeTab && activeTab !== 'base') navigateToTab(activeTab, {force:true});
        const health = await checkHealth();
        // The base tab only needs config and health. Heavy data pages load when
        // their tab is first opened and reuse their own caches thereafter.
        await resumeImageTestTask();
        if (health?.status === 'starting' || health?.startup?.status === 'loading') {
          void refreshDashboardAfterStartupReady();
        }
      } catch (e) {
        document.body.classList.remove('authed');
        const message = e.message || '登录失败';
        if (isDashboardPage()) {
          document.documentElement.classList.add('embedded-dashboard');
          document.documentElement.classList.remove('embedded-dashboard-ready');
          if ($('loginPage')) $('loginPage').style.display = 'none';
          if ($('embeddedBootPage')) $('embeddedBootPage').style.display = '';
          if ($('embeddedBootMessage')) $('embeddedBootMessage').textContent = message;
          if ($('embeddedBootRetry')) $('embeddedBootRetry').hidden = false;
          return;
        }
        if (!silent || AUTH_TOKEN) {
          if ($('loginStatus')) $('loginStatus').textContent = message;
        }
      }
    }
    function logout() {
      if (isDashboardPage()) {
        showToast('当前已登录，无需退出', 'ok');
        return;
      }
      AUTH_TOKEN = '';
      stopSelfieDailyClock();
      ensureSelfieStateScope();
      clearProtectedMediaCache();
      clearGalleryPickerCache();
      clearRecordPageCache();
      clearAssetPageCache();
      clearPickerCache();
      clearAssetCollectionsCache();
      for (const namespace of ['record-page', 'asset-page', 'picker-page', 'managed-page', 'asset-tags', 'gallery-picker', 'asset-collections']) {
        clearDashboardPersistNamespace(namespace);
      }
      safeStorageRemove('selfieImageToken');
      safeStorageRemove('aicatToken');
      if ($('loginToken')) $('loginToken').value = '';
      document.body.classList.remove('authed');
      if ($('loginStatus')) $('loginStatus').textContent = '已退出登录';
    }
    function setupAutoSave(scope = document) {
      // 仅配置型页面字段自动保存；渠道弹窗/试画/记录/高级 JSON 排除。
      // 渠道新增/编辑：点「保存渠道」；列表启停/删/复制/优先级：scheduleChannelListAutoSave。
      const allowSections = new Set(['base', 'image', 'selfie', 'audit']);
      scope.querySelectorAll('main.app-shell input, main.app-shell select, main.app-shell textarea').forEach(el => {
        if (el.type === 'file' || el.id === 'configText') return;
        if (el.closest('#channelModal') || el.closest('#recordModal')) return;
        if (el.closest('#test') || el.closest('#monitor') || el.closest('#assets') || el.closest('#raw')) return;
        // 渠道页里除 priority 隐藏域外，列表操作走专用 schedule，不绑通用 input 自动保存
        if (el.closest('#channels') && el.id !== 'priorityList') return;
        const section = el.closest('section');
        if (section && section.id && !allowSections.has(section.id) && section.id !== 'channels') return;
        if (section?.id === 'selfie' && !['selfieAspect', 'useLogoWhenNoPersona', 'scheduleInjectIntoChat'].includes(el.id)) return;
        const eventName = el.tagName === 'SELECT' || el.type === 'checkbox' || el.type === 'number' ? 'change' : 'input';
        el.addEventListener(eventName, () => {
          // A pending autosave is still local state. Invalidate config reads
          // immediately so changing tabs cannot repaint the old server form.
          CONFIG_MUTATION_SEQ += 1;
          CONFIG_LOADED_MUTATION_SEQ = -1;
          CONFIG_LOADED_AT = 0;
          if (el.id === 'scheduleInjectIntoChat') updateScheduleInjectionStatus(true);
          scheduleFormAutoSave();
        });
      });
    }


    function studioCacheUrl(path) {
      return cacheImageUrl(path);
    }
    async function studioApi(path, opts = {}) {
      return api(path, opts);
    }
    function studioStopPoll() {
      if (STUDIO.pollTimer) { clearInterval(STUDIO.pollTimer); STUDIO.pollTimer = null; }
    }
    function fillStudioAspect() {
      const aspects = ['自动','1:1','2:3','3:2','3:4','4:3','4:5','5:4','9:16','16:9','21:9'];
      setSelectOptions('studioAspect', aspects, (STUDIO.current && STUDIO.current.graph && STUDIO.current.graph.aspect_ratio) || '自动');
    }
    function studioActiveTemplateId() {
      if (STUDIO.current && STUDIO.current.template) return String(STUDIO.current.template);
      return 'blank';
    }
