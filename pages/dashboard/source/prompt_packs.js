let PROMPT_PACK_STATUS = {};
    let PROMPT_PACK_POLL_TIMER = null;
    const PROMPT_PACK_UI = {
      cos: {id:'Cos', packet:'cos', label:'COS 数据包'},
      random_image: {id:'Random', packet:'random_image', label:'随机提示词数据包'},
      random_nai_sfw: {id:'NaiSfw', packet:'random_nai_sfw', label:'常规 NAI 提示词数据包'},
      anima_characters: {id:'AnimaCharacters', packet:'anima_characters', label:'Anima 角色库数据包'}
    };
    function promptPackUi(key) {
      return PROMPT_PACK_UI[key] || null;
    }
    function promptPackFormatBytes(value) {
      let size = Math.max(0, Number(value || 0));
      const units = ['B', 'KB', 'MB', 'GB'];
      let index = 0;
      while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
      return `${size.toFixed(index ? 1 : 0)} ${units[index]}`;
    }
    function promptPackTaskActive(task) {
      return task && (task.status === 'queued' || task.status === 'running');
    }
    function promptPackStatusText(pack) {
      if (!pack) return '状态不可用';
      const task = pack.download_task || {};
      if (promptPackTaskActive(task)) {
        const percent = Math.max(0, Math.min(100, Number(task.percent || 0)));
        const speed = Number(task.speed_bps || 0);
        return `${task.message || '正在下载'} ${percent}%${speed ? ` · ${promptPackFormatBytes(speed)}/s` : ''}`;
      }
      if (task.status === 'failed') return `下载失败：${task.error || task.message || '未知错误'}`;
      if (pack.installed) {
        const suffix = pack.bundled_fallback ? '（使用随包数据）' : '';
        return `已安装${suffix}${pack.release ? ` · ${pack.release}` : ''}`;
      }
      if (pack.corrupt) return '数据损坏 · 首次使用会自动重新下载';
      return `未安装 · 首次使用 ${pack.command_hint || ''} 会自动下载`;
    }
    function renderPromptPackStatus() {
      for (const [key, ui] of Object.entries(PROMPT_PACK_UI)) {
        const pack = PROMPT_PACK_STATUS?.[ui.packet] || null;
        const task = pack?.download_task || {};
        const active = promptPackTaskActive(task);
        const status = $(`promptPack${ui.id}Status`);
        if (status) {
          status.textContent = promptPackStatusText(pack);
          status.classList.toggle('progress-text', active);
        }
        const download = $(`promptPack${ui.id}Download`);
        if (download) {
          download.hidden = active || pack?.installed === true;
          download.disabled = active;
        }
        const cancel = $(`promptPack${ui.id}Cancel`);
        if (cancel) cancel.hidden = !active;
        const remove = $(`promptPack${ui.id}Delete`);
        if (remove) remove.hidden = active || pack?.installed !== true || pack?.bundled_fallback === true;
      }
    }
    async function loadPromptPackStatus() {
      try {
        const response = await api('/api/prompt-packs');
        PROMPT_PACK_STATUS = response.data?.packs || {};
        renderPromptPackStatus();
        schedulePromptPackPoll();
      } catch (error) {
        for (const ui of Object.values(PROMPT_PACK_UI)) {
          const status = $(`promptPack${ui.id}Status`);
          if (status) status.textContent = error.message || '状态读取失败';
        }
      }
      return PROMPT_PACK_STATUS;
    }
    function schedulePromptPackPoll() {
      clearTimeout(PROMPT_PACK_POLL_TIMER);
      PROMPT_PACK_POLL_TIMER = null;
      const active = Object.values(PROMPT_PACK_STATUS || {}).some(pack => promptPackTaskActive(pack?.download_task));
      if (!active) return;
      PROMPT_PACK_POLL_TIMER = setTimeout(async () => {
        if ($('presets')?.classList.contains('active') && document.visibilityState !== 'hidden') {
          await loadPromptPackStatus();
        } else {
          schedulePromptPackPoll();
        }
      }, 1500);
    }
    async function downloadPromptPack(key) {
      const ui = promptPackUi(key);
      if (!ui) return;
      const button = $(`promptPack${ui.id}Download`);
      if (button) button.disabled = true;
      try {
        const response = await api('/api/prompt-packs/download', {method:'POST', body: JSON.stringify({pack: ui.packet})});
        PROMPT_PACK_STATUS[ui.packet] = {...(PROMPT_PACK_STATUS[ui.packet] || {}), download_task: response.data || null};
        renderPromptPackStatus();
        schedulePromptPackPoll();
        showToast(`${ui.label}开始下载`, 'ok');
      } catch (error) {
        showToast(error.message || '下载启动失败', 'bad');
        if (button) button.disabled = false;
      }
    }
    async function cancelPromptPack(key) {
      const ui = promptPackUi(key);
      if (!ui) return;
      try {
        await api('/api/prompt-packs/cancel', {method:'POST', body: JSON.stringify({pack: ui.packet})});
        await loadPromptPackStatus();
      } catch (error) {
        showToast(error.message || '取消失败', 'bad');
      }
    }
    async function deletePromptPack(key) {
      const ui = promptPackUi(key);
      if (!ui) return;
      if (!await confirmAction(`删除${ui.label}？删除后需要重新下载才能使用。`, {title:'确认删除数据包', confirmText:'确认删除'})) return;
      try {
        const response = await api('/api/prompt-packs/delete', {method:'POST', body: JSON.stringify({pack: ui.packet})});
        PROMPT_PACK_STATUS[ui.packet] = response.data || {};
        renderPromptPackStatus();
        clearPickerCache();
        showToast(response.message || `${ui.label}已删除`, 'ok');
      } catch (error) {
        showToast(error.message || '删除失败', 'bad');
      }
    }
    function bindPromptPackControls() {
      if (window.__selfiePromptPackBound) return;
      window.__selfiePromptPackBound = true;
      for (const [key, ui] of Object.entries(PROMPT_PACK_UI)) {
        $(`promptPack${ui.id}Download`)?.addEventListener('click', () => void downloadPromptPack(key));
        $(`promptPack${ui.id}Cancel`)?.addEventListener('click', () => void cancelPromptPack(key));
        $(`promptPack${ui.id}Delete`)?.addEventListener('click', () => void deletePromptPack(key));
      }
    }
