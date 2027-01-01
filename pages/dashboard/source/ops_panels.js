    /* P3-A task and record operations panels. Loaded after monitoring.js and
     * record_details.js. All renderers tolerate missing fields (显示「未知」)
     * and extension hooks are idempotent. */
    const OPS_STAGE_FLOW = [
      ['reference', '参考读取'],
      ['processing', '处理'],
      ['audit', '审核'],
      ['generating', '生成'],
      ['delivery', '发送'],
    ];
    const OPS_STAGE_GROUP_MAP = {
      queue: 'reference', preflight: 'reference', reference: 'reference',
      reference_fetch: 'reference', preparing: 'reference',
      processing: 'processing', prompt_translation: 'processing',
      image_to_text: 'processing', select_model: 'processing',
      audit: 'audit', prompt_audit: 'audit', output_audit: 'audit',
      generating: 'generating', provider: 'generating', generate: 'generating',
      image_validation: 'generating', image_cache_write: 'generating', image_digest: 'generating',
      delivery: 'delivery', sending: 'delivery', delivery_receipt: 'delivery',
    };
    const OPS_TIMINGS_LABELS = {
      reference_fetch: '参考图读取', image_to_text: '图转文/反推',
      prompt_audit: '提示词审核', output_audit: '结果审核',
      provider_attempts: '渠道请求与回退', provider_response_parse: '响应解析',
      image_response_extract: '图片提取', image_base64_decode: 'Base64 解码',
      result_url_download: '结果下载', gif_composition: 'GIF 合成',
      image_validation: '图片校验', image_cache_write: '缓存写入',
      image_digest: '图片摘要', delivery_receipt: '发送回执',
    };
    const OPS_MATCH_LABELS = {
      default: '默认路由（未指定模型）', channel_exact: '渠道/模型精确匹配',
      exact: '模型名精确匹配', model_substring: '模型名子串匹配',
      channel_substring: '渠道名子串匹配', ambiguous: '名称歧义匹配',
      unmatched: '未匹配到模型', nai4_alias: 'NAI4 别名匹配', nai5_alias: 'NAI5 别名匹配',
    };
    const OPS_PROMPT_SOURCE_LABELS = {
      inline: '本轮输入正文', inline_controls: '仅参数（正文来自预设/空）',
      quote: '引用消息正文', forward: '合并转发正文',
      metadata_text: '原图元数据提示词', metadata: '图片元数据',
      empty: '空正文', preset: '提示词预设', command: '命令提示词', llm: 'LLM 生成提示词',
    };
    const OPS_COUNT_SOURCE_LABELS = {
      default: '默认值（1 张）', explicit_option: '显式 -c 参数',
      legacy_count: '正文数量词', legacy_attached: '正文连写数量',
    };
    const OPS_STAGE_DURATION_KEYS = {
      reference: ['reference_fetch'],
      processing: ['image_to_text'],
      audit: ['prompt_audit', 'output_audit'],
      generating: ['provider_attempts', 'provider_response_parse', 'image_response_extract', 'image_base64_decode', 'result_url_download', 'gif_composition', 'image_validation', 'image_cache_write', 'image_digest'],
      delivery: ['delivery_receipt'],
    };
    const OPS_ACTIVE_RESENDS = new Set();
    const OPS_RESEND_OUTCOMES = new Map();

    function opsValuePresent(value) {
      return value !== undefined && value !== null && value !== '' && !(Array.isArray(value) && !value.length);
    }
    function opsTextOrUnknown(value, map = null) {
      if (!opsValuePresent(value)) return '未知';
      const text = String(value);
      if (map && Object.prototype.hasOwnProperty.call(map, text)) return map[text];
      return text;
    }
    function opsSeconds(value) {
      if (value === null || value === undefined || typeof value === 'boolean' || value === '') return null;
      const num = Number(value);
      return Number.isFinite(num) && num >= 0 ? num : null;
    }
    function opsFormatSeconds(value) {
      const seconds = opsSeconds(value);
      if (seconds === null) return '';
      return seconds < 10 ? `${seconds.toFixed(1)}s` : `${Math.round(seconds * 10) / 10}s`;
    }
    function opsStageGroup(task) {
      const explicit = String(task?.stage_group_key || task?.stage_group || '').trim();
      if (OPS_STAGE_FLOW.some(([key]) => key === explicit)) return explicit;
      const stage = String(task?.generation_stage || '').trim().toLowerCase();
      return OPS_STAGE_GROUP_MAP[stage] || '';
    }
    function opsStageGroupTimings(task) {
      const result = {};
      const rawGroup = task?.stage_group_timings;
      const raw = task?.stage_timings;
      for (const [key] of OPS_STAGE_FLOW) {
        const direct = opsSeconds(rawGroup?.[key]);
        if (direct !== null) { result[key] = direct; continue; }
        const values = (OPS_STAGE_DURATION_KEYS[key] || [])
          .map(field => opsSeconds(raw?.[field]))
          .filter(value => value !== null);
        if (values.length) result[key] = values.reduce((sum, item) => sum + item, 0);
      }
      return result;
    }
    function opsTaskStageFlow(task) {
      if (Array.isArray(task?.stages) && task.stages.length === 5) return task.stages;
      const status = String(task?.status || '').toLowerCase();
      const terminal = ['succeeded', 'partial_success', 'failed', 'delivery_failed', 'cancelled', 'expired'].includes(status);
      const group = opsStageGroup(task);
      const keys = OPS_STAGE_FLOW.map(([key]) => key);
      const currentIdx = keys.indexOf(group);
      const groupDurations = opsStageGroupTimings(task);
      return OPS_STAGE_FLOW.map(([key, label], index) => {
        let state = 'todo';
        if ((status === 'delivery_failed' && key === 'delivery') || (status === 'failed' && !terminal && index === currentIdx)) {
          state = 'failed';
        } else if (status === 'failed' && key === 'generating') {
          state = 'failed';
        } else if (['cancelled', 'expired'].includes(status) && (index === currentIdx || currentIdx === -1 && index === 0)) {
          state = 'failed';
        } else if (!terminal && index === currentIdx) {
          state = 'current';
        } else if (currentIdx > index || terminal && status === 'succeeded' || terminal && status === 'delivery_failed' && key !== 'delivery' || terminal && status === 'partial_success') {
          state = 'done';
        } else if (groupDurations[key] !== undefined && index !== currentIdx) {
          state = 'done';
        }
        return {key, label, status: state, elapsed_seconds: groupDurations[key] ?? null};
      });
    }
    function opsTaskTimingLine(task, nowMs) {
      const active = task?.status === 'queued' || task?.status === 'running';
      if (!active) return '';
      const now = typeof nowMs === 'number' ? nowMs : Date.now();
      const nowSec = now / 1000;
      let stageElapsed = opsSeconds(task.current_stage_elapsed_seconds);
      const started = Number(task.stage_started_ts || 0);
      if (stageElapsed === null && started > 0 && nowSec >= started) stageElapsed = nowSec - started;
      const remaining = opsSeconds(task.remaining_timeout_seconds);
      const stageRemaining = opsSeconds(task.stage_remaining_timeout_seconds);
      const timeoutBudget = opsSeconds(task.timeout_seconds);
      const parts = [];
      if (stageElapsed !== null) parts.push(`当前阶段已耗时 ${opsFormatSeconds(stageElapsed)}`);
      if (stageRemaining !== null) parts.push(`本阶段剩余超时 ${opsFormatSeconds(stageRemaining)}`);
      else if (remaining !== null) parts.push(`剩余全局超时 ${opsFormatSeconds(remaining)}`);
      else if (timeoutBudget !== null) parts.push(`超时上限 ${opsFormatSeconds(timeoutBudget)}`);
      return parts.join(' · ');
    }
    function opsTaskLiveMarkup(task) {
      const steps = opsTaskStageFlow(task);
      const groupDurations = opsStageGroupTimings(task);
      const labelState = {done: '已完成', current: '进行中', failed: '未通过', todo: '未开始'};
      const stepsHtml = steps.map(step => {
        const state = String(step?.status || 'todo');
        const duration = opsSeconds(step?.elapsed_seconds);
        const durationText = duration !== null ? `耗时 ${opsFormatSeconds(duration)}` : (state === 'current' ? '' : '无计时');
        return `<div class="ops-stage-step ops-step-${escapeHtml(state)}"><strong>${escapeHtml(step.label)}</strong><span class="ops-stage-state">${labelState[state] || escapeHtml(state)}</span>${durationText ? `<span class="ops-stage-time">${escapeHtml(durationText)}</span>` : ''}</div>`;
      }).join('');
      const meta = [];
      const queueReason = String(task.queue_reason || '').trim() || (task.queue_waiting || task.generation_stage === 'queue' ? String(task.generation_stage_label || '等待调度') : '');
      if (queueReason) meta.push(`排队原因：${escapeHtml(queueReason)}`);
      if (opsValuePresent(task.queue_position) && Number(task.queue_position) > 0) meta.push(`队列位置：第 ${escapeHtml(String(task.queue_position))} 位`);
      const queueWait = opsSeconds(task.queue_wait_seconds);
      if (queueWait !== null && queueWait > 0) meta.push(`排队已等 ${opsFormatSeconds(queueWait)}`);
      const timingLine = opsTaskTimingLine(task);
      if (timingLine) meta.push(escapeHtml(timingLine));
      if (task.timeout_warning) meta.push(escapeHtml(String(task.timeout_warning)));
      const modeLabel = String(task.generation_mode_label || (task.generation_mode === 'img2img' ? '图生图' : task.generation_mode === 'text2img' ? '文生图' : '')).trim() || '未知';
      const refCount = task.reference_image_count === null || task.reference_image_count === undefined || task.reference_image_count === ''
        ? '未知' : `${escapeHtml(String(task.reference_image_count))} 张`;
      meta.push(`类型：${escapeHtml(modeLabel)} · 参考图：${refCount}`);
      return `<div class="ops-panel ops-task-live" data-ops-task-stage="${escapeHtml(String(task.generation_stage || ''))}"><div class="ops-panel-title"><h3>阶段进度</h3><span class="muted">${escapeHtml(task.generation_stage_label || '')}</span></div><div class="ops-stage-flow">${stepsHtml}</div><div class="ops-live-meta">${meta.map(item => `<span>${item}</span>`).join('')}</div></div>`;
    }
    function opsTaskDiagnosticGrid(task) {
      const field = (label, value) => `<div><label>${escapeHtml(label)}</label><div class="status">${escapeHtml(value)}</div></div>`;
      const timingGroups = opsStageGroupTimings(task);
      const groupText = OPS_STAGE_FLOW.map(([key, label]) => {
        const value = opsSeconds(timingGroups[key]);
        return `${label} ${value !== null ? opsFormatSeconds(value) : '未记录'}`;
      }).join(' · ');
      const fineTimings = task.stage_timings && typeof task.stage_timings === 'object' && !Array.isArray(task.stage_timings) ? task.stage_timings : {};
      const fineChips = Object.entries(fineTimings)
        .filter(([, value]) => opsSeconds(value) !== null)
        .map(([key, value]) => `<span class="ops-timing-chip">${escapeHtml(OPS_TIMINGS_LABELS[key] || key)} ${escapeHtml(opsFormatSeconds(value))}</span>`)
        .join('');
      const pool = [
        task.nai_prompt_pool || task.request_data?.nai_prompt_pool || '',
        task.nai_prompt_id || task.request_data?.nai_prompt_id || '',
        task.nai_prompt_version || task.request_data?.nai_prompt_version || '',
      ].filter(Boolean).join(' · ');
      const countSource = task.count_source_label || OPS_COUNT_SOURCE_LABELS[task.count_source || task.request_data?.count_source] || (task.count_source || task.request_data?.count_source || '');
      const promptSource = task.prompt_source_label || OPS_PROMPT_SOURCE_LABELS[task.prompt_source || task.request_data?.prompt_source] || (task.prompt_source || task.request_data?.prompt_source || '');
      const matchMode = task.model_match_label || OPS_MATCH_LABELS[task.model_match_mode || task.request_data?.model_match_mode] || (task.model_match_mode || task.request_data?.model_match_mode || '');
      const fallbackRows = Array.isArray(task.fallback_attempts) ? task.fallback_attempts : [];
      const fallbackHtml = fallbackRows.length
        ? `<div class="ops-fallback-list">${fallbackRows.map((row, index) => {
            const badge = row.success === true ? '成功' : row.success === false ? '失败/回退' : '状态未知';
            const reason = row.reason ? ` · ${escapeHtml(String(row.reason))}` : '';
            const elapsed = opsSeconds(row.elapsed_seconds) !== null ? ` · ${escapeHtml(opsFormatSeconds(row.elapsed_seconds))}` : '';
            return `<div class="ops-fallback-row"><strong>${escapeHtml(String(row.attempt || index + 1))}. ${escapeHtml(String(row.label || '未知渠道'))}</strong>（${badge}${elapsed}）${reason}</div>`;
          }).join('')}</div>`
        : (task.fallback_summary ? `<div class="status">${escapeHtml(String(task.fallback_summary))}</div>` : `<div class="status">${escapeHtml(task.attempts_note || '未知（尚无渠道尝试记录）')}</div>`);
      return `<div class="ops-panel ops-task-diagnostics"><div class="ops-panel-title"><h3>路由与诊断详情</h3></div><div class="ops-detail-grid">
        ${field('用户指定模型', task.requested_model || task.request_data?.requested_model || '未知（未指定或旧记录未保存）')}
        ${field('实际模型', task.used_model || '未知')}
        ${field('解析模型', task.resolved_model || task.request_data?.resolved_model || '未知')}
        ${field('匹配方式', matchMode || '未知')}
        ${field('请求数量', task.requested_count || task.request_data?.requested_count || '未知')}
        ${field('数量来源', countSource || '未知')}
        ${field('正文来源', promptSource || '未知')}
        ${field('提示词池 / ID / 版本', pool || '未知（非提示词池任务或未记录）')}
        ${field('文生图 / 图生图', (task.generation_mode_label || (task.generation_mode === 'img2img' ? '图生图' : task.generation_mode === 'text2img' ? '文生图' : '')) || '未知')}
        ${field('参考图数', task.reference_image_count !== null && task.reference_image_count !== undefined && task.reference_image_count !== '' ? `${task.reference_image_count} 张` : '未知')}
        ${field('尝试过的渠道', task.attempted_channels_summary || '未知')}
      </div>
      <div style="margin-top:10px"><label>各阶段耗时</label><div class="status">${escapeHtml(groupText)}</div>${fineChips ? `<div class="ops-timing-chips">${fineChips}</div>` : ''}</div>
      <div style="margin-top:10px"><label>渠道尝试与回退原因</label>${fallbackHtml}</div></div>`;
    }

    function opsTaskStageInlineText(task, label) {
      if (task?.status !== 'queued' && task?.status !== 'running') return label;
      const steps = opsTaskStageFlow(task);
      const current = steps.find(step => step.status === 'current');
      const doneNames = steps.filter(step => step.status === 'done').map(step => step.label);
      const progressLabel = current ? current.label : label;
      const flowText = steps.map(step => {
        const mark = step.status === 'done' ? '✓' : step.status === 'current' ? '▸' : step.status === 'failed' ? '✗' : '·';
        return `${mark}${step.label}`;
      }).join(' ');
      return `${label || progressLabel}（${flowText}）`;
    }
    function opsRecordFieldSources(record) {
      const req = record?.request_data && typeof record.request_data === 'object' ? record.request_data : {};
      return {
        requestedModel: record?.requested_model || req.requested_model || '',
        resolvedModel: record?.resolved_model || req.resolved_model || '',
        usedModel: record?.used_model || record?.model || '',
        matchMode: record?.model_match_mode || req.model_match_mode || '',
        promptSource: record?.prompt_source || req.prompt_source || '',
        countSource: record?.count_source || req.count_source || '',
        pool: record?.nai_prompt_pool || req.nai_prompt_pool || '',
        poolId: record?.nai_prompt_id || req.nai_prompt_id || record?.random_nai_prompt_id || req.random_nai_prompt_id || '',
        poolVersion: record?.nai_prompt_version || req.nai_prompt_version || '',
        count: record?.requested_count || req.requested_count || record?.count || '',
        refCount: record?.reference_images ?? record?.reference_image_count ?? req.reference_image_count ?? '',
      };
    }
    function opsRecordDiagnosticsMarkup(record) {
      const s = opsRecordFieldSources(record);
      const field = (label, value) => `<div><label>${escapeHtml(label)}</label><div class="status">${escapeHtml(value || '未知')}</div></div>`;
      const timings = record?.stage_timings && typeof record.stage_timings === 'object' && !Array.isArray(record.stage_timings) ? record.stage_timings : {};
      const groupTimings = {};
      if (record?.stage_group_timings && typeof record.stage_group_timings === 'object') {
        for (const [key] of OPS_STAGE_FLOW) {
          const dur = opsSeconds(record.stage_group_timings[key]);
          if (dur !== null) groupTimings[key] = dur;
        }
      }
      for (const [key] of OPS_STAGE_FLOW) {
        if (groupTimings[key] !== undefined) continue;
        const vals = (OPS_STAGE_DURATION_KEYS[key] || []).map(name => opsSeconds(timings[name])).filter(v => v !== null);
        if (vals.length) groupTimings[key] = vals.reduce((a, b) => a + b, 0);
      }
      const groupText = OPS_STAGE_FLOW.map(([key, label]) => `${label} ${groupTimings[key] !== undefined ? opsFormatSeconds(groupTimings[key]) : '未记录'}`).join(' · ');
      const timingChips = Object.entries(timings).filter(([, value]) => opsSeconds(value) !== null)
        .map(([key, value]) => `<span class="ops-timing-chip">${escapeHtml(OPS_TIMINGS_LABELS[key] || key)} ${escapeHtml(opsFormatSeconds(value))}</span>`).join('');
      const modeLabel = record?.generation_mode_label || (record?.generation_mode === 'img2img' ? '图生图' : record?.generation_mode === 'text2img' ? '文生图' : '');
      const poolText = [s.pool, s.poolId, s.poolVersion].filter(Boolean).join(' · ');
      const matchLabel = OPS_MATCH_LABELS[s.matchMode] || s.matchMode;
      const promptLabel = OPS_PROMPT_SOURCE_LABELS[s.promptSource] || s.promptSource;
      const countLabel = OPS_COUNT_SOURCE_LABELS[s.countSource] || s.countSource;
      return `<div class="ops-panel ops-record-diagnostics"><div class="ops-panel-title"><h3>请求与模型溯源</h3></div><div class="ops-detail-grid">
        ${field('用户指定模型', s.requestedModel || '未知（未指定或旧记录未保存）')}
        ${field('实际使用模型', s.usedModel || '未知')}
        ${field('解析目标模型', s.resolvedModel || '未知')}
        ${field('匹配方式', matchLabel || '未知')}
        ${field('请求数量', s.count ? `${s.count} 张` : '未知')}
        ${field('数量来源', countLabel || '未知')}
        ${field('正文来源', promptLabel || '未知')}
        ${field('提示词池 / ID / 版本', poolText || '未知（非提示词池任务或未记录）')}
        ${field('生成类型', modeLabel || '未知')}
        ${field('参考图数', s.refCount !== '' && s.refCount !== null && s.refCount !== undefined ? `${s.refCount} 张` : '未知')}
      </div><div style="margin-top:10px"><label>各阶段耗时（仅显示真实记录的阶段）</label><div class="status">${escapeHtml(groupText)}</div>${timingChips ? `<div class="ops-timing-chips">${timingChips}</div>` : ''}</div></div>`;
    }
    function opsResendRecordIdFromButton(button) {
      return String(button?.dataset?.recordId || CURRENT_RECORD?.id || '').trim();
    }
    async function resendRecordImage(recordId, button = null) {
      const id = String(recordId || CURRENT_RECORD?.id || '').trim();
      if (!id) {
        showToast('缺少记录 ID，无法重发', 'bad');
        return false;
      }
      if (OPS_ACTIVE_RESENDS.has(id)) return false;
      const statusEl = (button?.closest('.ops-panel, .ops-resend-block, div')?.querySelector('.ops-resend-status'))
        || $('recordResendStatus')
        || $('recordRetryStatus');
      const setStatus = (text, tone = '') => {
        if (statusEl) {
          statusEl.textContent = text;
          statusEl.className = `ops-resend-status${tone ? ` ops-tone-${tone}` : ''}`;
        }
      };
      const post = confirmFlag => api('/api/records/' + encodeURIComponent(id) + '/resend', {
        method: 'POST',
        body: JSON.stringify({confirm: confirmFlag}),
      });
      OPS_ACTIVE_RESENDS.add(id);
      const escaped = typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(id) : id.replace(/["\\]/g, '\\$&');
      const buttons = [...document.querySelectorAll(`button[data-ops-resend-record="${escaped}"], .ops-resend-btn[data-record-id="${escaped}"]`)];
      buttons.forEach(item => { item.disabled = true; });
      setStatus('正在请求重发（仅发送缓存图片，不重新生图）…', 'info');
      try {
        let res = await post(false);
        let data = res?.data || {};
        if (data.requires_confirmation === true) {
          const promptText = `${data.message || '该图片此前已发送或投递回执未知。'}\n确认重发缓存图片（不会重新生成）吗？`;
          const accepted = await confirmAction(promptText, {title: '确认重发图片', confirmText: '确认重发', danger: false});
          if (!accepted) {
            setStatus('已取消重发');
            showToast('已取消重发', 'info');
            return false;
          }
          setStatus('正在确认重发…', 'info');
          res = await post(true);
          data = res?.data || {};
        }
        const message = String(data.message || '').trim();
        if (data.status === 'sent' || data.success === true) {
          const text = message || '已重新发送缓存图片（未重新生成）';
          setStatus(text, 'ok');
          showToast(text, 'ok');
          OPS_RESEND_OUTCOMES.set(id, {ok: true, text});
          return true;
        }
        if (data.busy || data.status === 'busy') {
          const text = message || '该图片正在重发中，请稍后再试';
          setStatus(text, 'info');
          showToast(text, 'info');
          return false;
        }
        const text = message || `重发未完成（状态：${data.status || data.state || '未知'}）`;
        setStatus(text, 'bad');
        showToast(text, 'bad');
        OPS_RESEND_OUTCOMES.set(id, {ok: false, text});
        return false;
      } catch (error) {
        const text = error?.message || '重发请求失败';
        setStatus(text, 'bad');
        showToast(text, 'bad');
        return false;
      } finally {
        OPS_ACTIVE_RESENDS.delete(id);
        buttons.forEach(item => { item.disabled = false; });
      }
    }
    function opsBindResendButtons(root) {
      if (!root || typeof root.querySelectorAll !== 'function') return;
      root.querySelectorAll('button[data-ops-resend-record]:not([data-ops-bound])').forEach(button => {
        button.setAttribute('data-ops-bound', '1');
        button.addEventListener('click', event => {
          event.preventDefault();
          event.stopPropagation();
          const id = String(button.getAttribute('data-ops-resend-record') || '').trim();
          void resendRecordImage(id, button);
        });
      });
    }
    function opsTaskResendMarkup(task) {
      const ids = [];
      const push = value => {
        const text = String(value || '').trim();
        if (text && !ids.includes(text)) ids.push(text);
      };
      if (Array.isArray(task?.record_ids)) task.record_ids.forEach(push);
      push(task?.retry_record_id);
      if (!ids.length) return '';
      return `<div class="ops-panel ops-resend-block"><div class="ops-panel-title"><h3>重发缓存图片（不重新生成）</h3><span class="muted">关联 ${ids.length} 条记录</span></div><div class="ops-resend-row">${
        ids.slice(0, 6).map((id, index) => `<button class="secondary ops-resend-btn" type="button" data-ops-resend-record="${escapeHtml(id)}" data-record-id="${escapeHtml(id)}">${ids.length > 1 ? `重发图 ${index + 1}` : '重发图片'}</button>`).join('')
      }<span class="ops-resend-status" id="taskResendStatus">仅重发已生成缓存，不扣新生成额度</span></div></div>`;
    }
    function opsRecordResendBlock(record) {
      const id = String(record?.id || '').trim();
      if (!id) return '';
      const genOk = record.generation_success === true || (record.generation_success == null && record.success === true);
      const hint = genOk ? '仅重发已生成并缓存的图片，不重新生图' : '仅可重发已通过审核且有缓存的生成图';
      return `<div class="ops-panel ops-record-resend-panel"><div class="ops-panel-title"><h3>重发图片</h3><span class="muted">走原会话与权限校验</span></div><div class="ops-resend-row"><button class="ok ops-resend-btn" type="button" data-ops-resend-record="${escapeHtml(id)}" data-record-id="${escapeHtml(id)}">重发缓存图片</button><span id="recordResendStatus" class="ops-resend-status">${hint}</span></div></div>`;
    }

    function opsEnhanceTaskDetailBody(task) {
      const body = $('taskDetailBody');
      if (!body || !task) return;
      const grid = body.querySelector(':scope > .grid');
      if (!grid || body.querySelector(':scope > .ops-task-live')) return;
      grid.insertAdjacentHTML('afterend', opsTaskLiveMarkup(task));
      const anchor = body.querySelector(':scope > .task-attempt-table')?.parentElement || body.lastElementChild;
      if (anchor) anchor.insertAdjacentHTML('afterend', opsTaskDiagnosticGrid(task) + opsTaskResendMarkup(task));
      else body.insertAdjacentHTML('beforeend', opsTaskDiagnosticGrid(task) + opsTaskResendMarkup(task));
      opsBindResendButtons(body);
    }

    function opsEnhanceRecordDetailBody(record) {
      const body = $('recordDetailBody');
      if (!body || !record || !body.querySelector('.record-detail-grid')) return;
      if (!body.querySelector('.ops-record-resend-panel')) {
        const retryHeading = [...body.querySelectorAll('.detail-title h3')].find(h => h.textContent.trim() === '重试生成');
        const retryContainer = retryHeading?.parentElement;
        const html = opsRecordDiagnosticsMarkup(record) + opsRecordResendBlock(record);
        if (retryContainer) retryContainer.insertAdjacentHTML('beforebegin', html);
        else body.insertAdjacentHTML('beforeend', html);
      }
      opsBindResendButtons(body);
    }

    // Patch monitoring.js renderers with idempotent wrappers. In the current
    // architecture monitoring.js, record_details.js and ops_panels.js share one
    // classic script scope, so rebinding the outer function identifiers makes
    // all callers (including inline onclick handlers) hit the wrapped version.
    if (typeof window !== 'undefined' && !window.__OPS_PANELS_INSTALLED) {
      window.__OPS_PANELS_INSTALLED = true;
    }

    if (typeof globalThis !== 'undefined' && !globalThis.__OPS_PANELS_GLOBAL_BOUND) {
      globalThis.__OPS_PANELS_GLOBAL_BOUND = true;
      const expose = (name, value) => {
        if (typeof value === 'function') {
          try { globalThis[name] = value; } catch (_) {}
        }
      };
      expose('resendRecordImage', resendRecordImage);
      expose('opsRecordDiagnosticsMarkup', opsRecordDiagnosticsMarkup);
      expose('opsTaskLiveMarkup', opsTaskLiveMarkup);
      expose('opsTaskDiagnosticGrid', opsTaskDiagnosticGrid);
      if (typeof document !== 'undefined' && typeof MutationObserver === 'function') {
        const observer = new MutationObserver(() => {
          const recordBody = $('recordDetailBody');
          if (recordBody && recordBody.querySelector('.record-detail-grid') && !recordBody.querySelector('.ops-record-resend-panel')) {
            if (typeof CURRENT_RECORD !== 'undefined' && CURRENT_RECORD) opsEnhanceRecordDetailBody(CURRENT_RECORD);
          }
        });
        const startObserver = () => {
          if (document.body && !observer.__started) {
            observer.__started = true;
            observer.observe(document.body, {childList: true, subtree: true});
          }
        };
        if (document.body) startObserver();
        else document.addEventListener('DOMContentLoaded', startObserver, {once: true});
      }
    }
