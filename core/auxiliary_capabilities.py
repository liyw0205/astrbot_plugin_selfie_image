"""Fixed, side-effect free model probes and short-lived capability evidence."""
from __future__ import annotations

import json
import re
import time
from io import BytesIO
from threading import RLock

MODES = ('chat', 'vision', 'json', 'tools')
TOOL = {'name': 'report_sample', 'description': 'Report the sample number.',
        'parameters': {'type': 'object', 'properties': {'number': {'type': 'integer'}},
                       'required': ['number']}}
TOOL_PROMPT = 'Call report_sample once with number 17. Do not answer in text.'
_LOCK = RLock()


def sample(mode):
    if mode == 'vision':
        from PIL import Image
        buf = BytesIO()
        Image.new('RGB', (128, 128), '#0000ff').save(buf, 'PNG')
        return '只回答这张纯色图片的颜色名称。', [buf.getvalue()]
    if mode == 'json':
        return '只输出 JSON 对象，唯一字段 number 的值为整数 17，不要使用代码块。', []
    return 'hi', []


def validate_tool(name, args):
    if isinstance(args, str):
        args = json.loads(args)
    if name != TOOL['name'] or args != {'number': 17} or type(args['number']) is not int:
        raise ValueError('工具调用结构或参数不符合样例')
    return '工具名称及参数校验通过，未执行工具。'


def validate_sample(mode, text):
    if mode == 'json':
        data = json.loads(text)
        if data != {'number': 17} or type(data['number']) is not int:
            raise ValueError('JSON 输出不符合样例')
    if mode == 'vision' and not re.search(r'蓝|藍|\bblue\b|#0000ff', text, re.I):
        # Legacy clients use success for transport, not semantic verification.
        return False
    return bool(text.strip())


def failure_status(mode, error):
    if re.search(r'\b(?:404|408|429|5\d\d)\b|timeout|超时', error, re.I):
        return 'temporary'
    subject = {'vision': r'vision|image[_ ]?url|images?|图片|视觉', 'tools': r'tools?|function.calling|工具',
               'json': r'json', 'chat': r'chat.completions|文本输入'}[mode]
    if re.search(rf'(?:does not support|不支持|unsupported)\s*(?:{subject})|(?:{subject}) (?:is |are )?not supported', error, re.I):
        return 'unsupported'
    return 'temporary'


def snapshot(host, model_id, mode=None, status=None, elapsed=None):
    """Store only diagnostic metadata in this plugin instance. Never retain prompt or response."""
    with _LOCK:
        cache = vars(host).setdefault('_auxiliary_probes', {})
        row = cache.get(model_id, {})
        if mode:
            now = time.time()
            previous = row.get(mode, {})
            row[mode] = {'status': status, 'elapsed_seconds': round(elapsed, 3), 'checked_at': now,
                         'last_success': now if status == 'supported' else previous.get('last_success')}
            cache[model_id] = row
            if len(cache) > 512:
                cache.pop(next(iter(cache)))
        return {key: dict(row.get(key, {'status': 'unknown'})) for key in MODES}


def require_capability(host, model_id, mode):
    if not model_id or not getattr(host, '_auxiliary_probes', None):
        return
    evidence = snapshot(host, model_id)[mode]
    if evidence['status'] == 'unsupported' and time.time() - evidence['checked_at'] < 1800:
        raise RuntimeError(f'模型明确不支持 {mode}，请重新检测或选择其他模型')


def rank_for_capability(host, candidates, mode):
    """Order candidate model ids for a task without mutating configuration or silently switching.

    Explicitly unsupported models for that task go last; verified-supported models come
    before unknown/untested ones; temporary failures keep middle priority.
    """
    order = {'supported': 0, 'unknown': 1, 'temporary': 2, 'unsupported': 3}
    items = list(candidates)
    with _LOCK:
        probes = {key: dict(value) for key, value in vars(host).get('_auxiliary_probes', {}).items()}
    def key(model_id):
        evidence = probes.get(str(model_id), {}).get(mode, {'status': 'unknown'})
        status = evidence.get('status', 'unknown')
        if status == 'unsupported' and time.time() - float(evidence.get('checked_at') or 0) > 1800:
            status = 'unknown'
        return (order.get(status, 1), -float(evidence.get('last_success') or 0))
    return sorted(items, key=key)
