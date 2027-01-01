"""User-facing acknowledgement, failure, and tool response text helpers."""

from __future__ import annotations

import random
import re
from collections.abc import Callable

from ..core.utils import redact_sensitive_text


_RETRY_MESSAGES = {
    "model_unavailable": "重绘需要的文本模型暂不可用。请检查模型配置后再试，本次未提交重绘。",
    "model_call_failed": "整理重绘要求时，文本模型调用失败。请稍后再试，本次未提交重绘。",
    "image_call_failed": "整理重绘要求时，带图调用失败。请稍后再试或检查模型的图片输入设置，本次未提交重绘。",
    "invalid_output": "模型返回的重绘方案不完整或格式有误。请换个说法再试，本次未提交重绘。",
    "invalid_input": "重绘材料无法处理。请精简要求或减少参考图后再试，本次未提交重绘。",
    "reference_invalid": "没有找到可用的原图或参考图。请重新上传图片，或换个说法描述完整画面，本次未提交重绘。",
    "identity_binding": "人物和参考图的关系没能确认。请换个说法说明每张图对应谁，或补一张清晰头像，本次未提交生图。",
    "generation_failed": "图片生成失败。请查看任务详情中的失败原因，再决定是否重试。",
    "delivery_unknown": "图片已生成，发送回执未知。请先查看聊天记录，避免重复生成。",
    "preparation_timeout": "读取图片或整理重绘要求超时。请先查看生图任务，避免重复提交。",
}


def retry_error_message(code: str) -> str:
    """Select fixed chat text without forwarding provider responses or prompts."""
    return _RETRY_MESSAGES.get(code, "重绘准备失败。请检查原图和修改要求，本次未提交重绘。")


def retry_error_code(text: str) -> str:
    """Classify legacy errors that reach the chat formatter as plain strings."""
    if any(token in text for token in ("回执未知", "投递结果未知", "发送结果未知", "delivery_unknown")):
        return "delivery_unknown"
    if "重绘规划或引用读取超时" in text:
        return "preparation_timeout"
    if any(token in text for token in ("引用图片已失效", "引用图片读取失败", "参考图已失效", "参考图片数据无效")):
        return "reference_invalid"
    if "重绘规划失败" in text or "重绘计划" in text:
        if any(token in text for token in ("没有可用的原始画面", "没有可用参考图片", "缺少有效图片数据")):
            return "reference_invalid"
        if any(token in text for token in ("输入过长", "历史修订数据", "参考图片最多")):
            return "invalid_input"
        if "未配置" in text or "模型不可用" in text:
            return "model_unavailable"
        if "带图调用失败" in text:
            return "image_call_failed"
        if "调用失败" in text:
            return "model_call_failed"
        return "invalid_output"
    if text.strip("。！! ") in {"生图失败", "图片生成失败", "生成失败", "generation_failed"}:
        return "generation_failed"
    return ""


def command_model_name(value: str) -> str:
    """Return only the model portion for chat command captions."""
    text = str(value or "").strip()
    if "/" in text:
        _, _, model = text.partition("/")
        if model.strip():
            return model.strip()
    return text


def strip_command_model_route(text: str) -> str:
    """Hide a leading ``channel/model:`` route from command errors."""
    value = str(text or "").strip()
    return re.sub(r"^[^:\n]{1,160}/[^:\n]{1,240}\s*[:：]\s*", "", value, count=1)


def compact_for_repeat_check(text: str) -> str:
    return re.sub(
        r"[\s`*_~\"'“”‘’「」『』《》()\[\]{}，。！？、；：,.!?;:\-_/\\|]+",
        "",
        str(text or ""),
    ).lower()


def ack_repeats_request(ack_message: str, user_request: str) -> bool:
    request = str(user_request or "").strip()
    if not request:
        return False
    ack_compact = compact_for_repeat_check(ack_message)
    request_compact = compact_for_repeat_check(request)
    if len(request_compact) >= 8 and request_compact in ack_compact:
        return True
    for piece in re.split(r"[\s，。！？、；：,.!?;:]+", request):
        piece_compact = compact_for_repeat_check(piece)
        if len(piece_compact) >= 8 and piece_compact in ack_compact:
            return True
    return False


def looks_like_non_chinese_ack(text: str) -> bool:
    raw = str(text or "")
    if not raw:
        return False
    chinese_count = len(re.findall(r"[\u4e00-\u9fff]", raw))
    latin_count = len(re.findall(r"[A-Za-z]", raw))
    if chinese_count == 0 and latin_count >= 4:
        return True
    return latin_count > chinese_count * 2 and latin_count >= 12


def clean_ack_message(ack_message: str, user_request: str) -> str:
    custom = re.sub(r"\s+", " ", str(ack_message or "")).strip()
    if not custom or looks_like_non_chinese_ack(custom):
        return ""
    if ack_repeats_request(custom, user_request):
        return ""
    stiff_markers = (
        "沿着",
        "顺着",
        "照着",
        "按这个",
        "按照这个",
        "根据你的提示",
        "根据用户",
        "用户需求",
        "用户要求",
        "提示词",
        "prompt",
        "生图",
        "工具",
        "配置",
        "正在生成",
        "开始生成",
        "为你生成",
        "帮你生成",
        "收到",
        "已收到",
    )
    low = custom.lower()
    if any(marker.lower() in low for marker in stiff_markers):
        return ""
    return custom[:80]


def natural_ack_fallback(kind: str, count: int, bot_name: str = "") -> str:
    name = str(bot_name or "").strip() or "我"
    multi = count > 1
    if kind == "selfie":
        options = [
            f"{name}去找一下角度。",
            "等我一下，我对下光线。",
            "我换个顺眼点的构图。",
            "我先把画面收一下。",
            "稍等，我抓个自然点的瞬间。",
            "我试个更日常的角度。",
            "等我，我把镜头感压轻一点。",
            "我先看一下怎么拍更舒服。",
        ]
        if multi:
            options.extend(["我多试几个角度。", f"{name}多拍几张看看。", "我换几版构图。"])
        return random.choice(options)
    options = [
        f"{name}先把画面理一下。",
        "我先想一下构图。",
        "等我一下，我搭个画面。",
        "我试着把这个感觉做出来。",
        "稍等，我换个画面方向。",
        "我先对一下主体和光线。",
    ]
    if multi:
        options.extend(["我多试几版构图。", f"{name}多跑几张看看。"])
    return random.choice(options)


def natural_fail_fallback(kind: str = "") -> str:
    options_by_kind = {
        "legs": [
            "刚刚那版腿部比例不太顺。",
            "这次腿部构图没出来。",
            "刚才那张下半身有点乱。",
            "这版角度不太对。",
            "刚刚那张效果不行。",
        ],
        "selfie": [
            "刚刚那版不太像我。",
            "这次镜头感有点跑偏。",
            "刚才那张效果不太对。",
            "这版没出来想要的感觉。",
            "刚刚那张不太行。",
        ],
        "group": [
            "刚刚那版同框效果不太对。",
            "这次合影站位有点乱。",
            "刚才那张人物关系没处理好。",
            "这版合照没出来想要的感觉。",
        ],
        "image": [
            "刚刚那版画面不太对。",
            "这次效果没出来。",
            "刚才那张没成。",
            "这版构图有点跑偏。",
        ],
    }
    return random.choice(options_by_kind.get(kind) or options_by_kind["image"])


def friendly_user_error_message(
    error: str,
    fallback: str = "",
    default_fail: Callable[[], str] | None = None,
) -> str:
    text = str(error or "").strip()
    if not text:
        return fallback or "我刚刚没抓稳这个感觉，换个方向再试试好不好。"
    code = retry_error_code(text)
    if code:
        return retry_error_message(code)
    # Internal identity/planning diagnostics (candidate IDs, mention checks,
    # retry-plan validation) must never be shown in chat. Keep the technical
    # detail in logs and give the user a short, actionable sentence instead.
    internal_markers = (
        "人物与参考图绑定失败", "不可绑定的身份", "未使用昵称代替头像",
        "平台身份标记", "身份规划", "身份参考图", "完整提示词超长",
        "输出无效",
        "模型选择了", "已有身份绑定", "候选列表",
        "身份角色", "图片角色", "参考图角色", "参考图序号",
        "选中身份头像", "无法安全读取选中身份头像", "人物头像加入后",
        "模型返回了无效", "必须包含 image_index", "绑定材料",
    )
    if any(marker in text for marker in internal_markers):
        return retry_error_message("identity_binding")
    audit_reason = re.search(r"(?:提示词审核未通过|图片内容审核未通过)[：:]\s*([\s\S]*)", text)
    if audit_reason:
        text = audit_reason.group(1).strip()
    if "可使用人员白名单" in text:
        return "这个功能现在还只对少数人开放。"
    if "用户黑名单" in text:
        return "现在先不方便给你看这类内容。"
    if "今日生图次数已用完" in text:
        return "我今天已经拍得有点多了，明天再来找我好不好。"
    if "请求太频繁" in text:
        return "先让我缓一小会儿，我等下就继续给你看。"
    if "提示词包含禁用词" in text:
        return "这次这个方向我不太方便照着来，换个说法或者换个感觉试试。"
    if (
        "当前没有可用的生图模型" in text
        or "未配置可用出图审核模型" in text
        or "未启用" in text
    ):
        return random.choice(["这会儿接口没接上，晚点再试。", "现在暂时出不了图，等配置恢复再来。"])
    if "缺少生图提示词" in text or "请输入提示词" in text:
        return "你想让我往什么感觉走？也可以直接丢张参考图给我。"
    detail = strip_command_model_route(redact_sensitive_text(text))
    detail = re.sub(r"[\r\n\t]+", " ", detail)
    detail = re.sub(r"Traceback \(most recent call last\):.*", "", detail, flags=re.I)
    detail = re.sub(r"\s+", " ", detail).strip(" ：:;；")
    if detail:
        return detail[:180] + ("…" if len(detail) > 180 else "")
    return fallback or (default_fail() if default_fail else natural_fail_fallback("image"))


def tool_soft_fail(
    error: str,
    fallback: str = "",
    error_formatter: Callable[[str, str], str] | None = None,
) -> str:
    formatter = error_formatter or friendly_user_error_message
    message = formatter(error, fallback)
    return f"[TOOL_FAILED] {message}\n用简体中文如实说明失败阶段和原因；不要编造人格借口、审核拒绝或自动补画承诺，也不要自动重试。"


def tool_unavailable(fallback: str) -> str:
    return f"[TOOL_UNAVAILABLE] {fallback}\n明确说明本轮未提交任务，不说正在生成或已发图，不编造拒绝原因或自动补画承诺。"


def tool_success(kind: str = "image", count: int = 1) -> str:
    label = "照片" if kind == "selfie" else "图片"
    count_text = f"，共 {count} 张" if count > 1 else ""
    return (
        f"[TOOL_SUCCESS] {label}已经发给用户{count_text}。\n"
        "请用简体中文、按当前人格自然收尾一句，也可以很短。"
        "不要复述请求，不要说生成、绘制、工具、调用、任务、已完成、已发送、配置、模型、提示词或审核。"
    )
