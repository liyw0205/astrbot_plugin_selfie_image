"""Compact two-column model status image, independent of the bot runtime."""

from collections.abc import Mapping
from functools import lru_cache
import math
import os
import time
from typing import Any, Callable


STATUS_COLORS = {
    "正常": ("#078568", "#e8f6ef"),
    "降级": ("#a76b09", "#fbf1dc"),
    "限流": ("#a76b09", "#fbf1dc"),
    "异常": ("#cd4346", "#fff0ef"),
    "断流": ("#cd4346", "#fff0ef"),
    "验证失败": ("#cd4346", "#fff0ef"),
}

RECOMMENDATION_COLORS = {
    "建议优先": ("#087f5b", "#e8f6ef"),
    "可作备选": ("#936b0b", "#fbf1dc"),
    "样本不足": ("#66737a", "#edf0f1"),
    "暂不推荐": ("#b33d42", "#fff0ef"),
}


def status_page_size(page_size: int | None = None) -> int:
    """Model-status page size defaults to 10 and is clamped to 1..10."""
    if page_size is None:
        return 10
    try:
        value = int(page_size)
    except (TypeError, ValueError):
        return 10
    return max(1, min(10, value))


def render_model_status_report(
    status: Mapping[str, Any],
    *,
    font_loader: Callable[[int], Any],
    error_label: Callable[[str], str],
    page: int = 1,
    page_size: int | None = None,
):
    # Keep Pillow optional for installations that use the text fallback.
    from PIL import Image, ImageDraw

    models = [item for item in status.get("models", []) if isinstance(item, Mapping)]
    size = status_page_size(page_size if page_size is not None else 10)
    page_count = max(1, math.ceil(len(models) / size))
    safe_page = max(1, min(int(page or 1), page_count))
    rows = models[(safe_page - 1) * size:safe_page * size]
    # Always reserve at least 6 card slots (3 rows) so short pages keep the
    # same card shape via blank placeholder cards; 7-10 models use 5 rows.
    grid_rows = 5 if len(rows) > 6 else 3
    card_height, pitch_y = 200, 216
    footer_y = 384 + grid_rows * pitch_y + 16
    image = Image.new("RGB", (1080, footer_y + 120), "#eef7f8")
    draw = ImageDraw.Draw(image)
    ink, muted = "#20272b", "#707b80"

    @lru_cache(maxsize=None)
    def font(font_size):
        face = font_loader(font_size)
        if face is None:
            raise ValueError("未找到支持中文的状态图字体")
        return face

    def text(x, y, value, font_size=24, color=ink, *, bold=False, width=None, right=False):
        value = str(value)
        face = font(font_size)
        if width is not None and draw.textlength(value, font=face) > width:
            while value and draw.textlength(value + "…", font=face) > width:
                value = value[:-1]
            value += "…"
        if right:
            x -= draw.textlength(value, font=face)
        draw.text((x, y), value, font=face, fill=color, anchor="lt",
                  stroke_width=1 if bold else 0, stroke_fill=color)

    def box(x, y, width, height, fill, *, outline=None, radius=8):
        draw.rounded_rectangle((x, y, x + width, y + height), radius,
                               fill=fill, outline=outline)

    def badge(x, y, label):
        color, fill = STATUS_COLORS.get(label, ("#748088", "#edf0f1"))
        width = int(draw.textlength(label, font=font(18))) + 30
        left = x - width
        box(left, y, width, 30, fill, radius=4)
        draw.ellipse((left + 10, y + 12, left + 16, y + 18), fill=color)
        text(left + 22, y + 4, label, 18, color)

    def recommendation_badge(x, y, label):
        color, fill = RECOMMENDATION_COLORS.get(label, ("#66737a", "#edf0f1"))
        width = int(draw.textlength(label, font=font(16))) + 20
        box(x, y, width, 24, fill, radius=4)
        text(x + 10, y + 3, label, 16, color)

    def history(x, y, value):
        markers = str(value or "-")[:24].ljust(24, "-")
        palette = {"■": "#2ba88a", "▲": "#e3b149", "×": "#dc7272"}
        step = (432 + 4) / 24
        for index, marker in enumerate(markers):
            box(round(x + index * step), y, int(step - 4), 10,
                palette.get(marker, "#e5eae9"), radius=2)

    seconds = int(status.get("window_seconds") or 0)
    window_label = {
        3600: "最近 1 小时", 86400: "最近 24 小时",
        604800: "最近 7 天", 2592000: "最近 30 天",
    }.get(seconds, f"最近 {max(1, seconds // 3600)} 小时")
    try:
        updated = float(status.get("updated_at") or time.time())
        updated_text = time.strftime("%Y.%m.%d  %H:%M:%S", time.localtime(updated))
    except (TypeError, ValueError, OverflowError, OSError):
        updated = time.time()
        updated_text = "未知"

    text(48, 36, "SELFIE IMAGE / MODEL OVERVIEW", 18, "#007eaa")
    text(48, 76, "生图模型运行状态", 48, bold=True)
    badge(1032, 84, str(status.get("overall_status") or "未知"))
    text(48, 148, window_label, 24, muted)
    text(1032, 152, updated_text, 20, muted, right=True)
    kpis = [
        ("模型总数", int(status.get("model_count") or 0)),
        ("渠道总数", int(status.get("channel_count") or 0)),
        ("可用模型", int(status.get("available_count") or 0)),
        ("告警模型", int(status.get("alert_count") or 0)),
    ]
    for index, (label, value) in enumerate(kpis):
        x = 48 + index * 252
        text(x, 212, label, 18, muted)
        text(x, 238, value, 40, "#007eaa" if index == 2 else ink, bold=True)

    # Overall window totals (not per-model): attempts / successes / failures / rate.
    total_attempts = int(status.get("total_attempts") or sum(int(m.get("attempts") or 0) for m in models))
    total_successes = int(status.get("total_successes") or sum(int(m.get("successes") or 0) for m in models))
    total_failures = int(status.get("total_failures") or max(0, total_attempts - total_successes))
    overall_rate = status.get("overall_success_rate")
    if overall_rate is None:
        overall_rate = (total_successes / total_attempts) if total_attempts else 0.0
    rate_text = f"{float(overall_rate) * 100:.1f}%" if total_attempts else "—"
    elapsed_sum = 0.0
    elapsed_weight = 0
    for m in models:
        attempts = int(m.get("attempts") or 0)
        avg = float(m.get("average_elapsed_seconds") or 0)
        if attempts and avg > 0:
            elapsed_sum += avg * attempts
            elapsed_weight += attempts
    avg_elapsed_text = f"{(elapsed_sum / elapsed_weight):.1f}s" if elapsed_weight else "—"
    total_kpis = [
        ("总请求", total_attempts, ink),
        ("成功数", total_successes, "#078568"),
        ("失败数", total_failures, "#cd4346" if total_failures else muted),
        ("总成功率", rate_text, "#007eaa"),
        ("平均耗时", avg_elapsed_text, ink),
    ]
    box(48, 296, 984, 68, "#ffffff", outline="#d9e6e8", radius=8)
    for index, (label, value, color) in enumerate(total_kpis):
        x = 68 + index * 194
        text(x, 304, label, 16, muted)
        text(x, 326, value, 26, color, bold=True)

    for index in range(grid_rows * 2):
        x = 48 + index % 2 * 504
        y = 384 + index // 2 * pitch_y
        if index >= len(rows):
            # Blank placeholder keeps 6+ cards per page and stable card size.
            box(x, y, 480, card_height, "#f6fafb", outline="#e6efef")
            continue
        item = rows[index]
        box(x, y, 480, card_height, "#ffffff", outline="#d9e6e8")
        state = str(item.get("status") or "未知")
        badge_width = int(draw.textlength(state, font=font(18))) + 30
        text(x + 20, y + 16, item.get("channel") or "模型", 18, muted,
             width=432 - badge_width - 12)
        badge(x + 460, y + 12, state)
        text(x + 20, y + 44, item.get("model") or item.get("label") or "未命名模型",
             26, bold=True, width=432)
        recommendation = str(item.get("recommendation") or "").strip()
        if recommendation:
            recommendation_badge(x + 20, y + 76, recommendation)
        attempts = int(item.get("attempts") or 0)
        successes = int(item.get("successes") or 0)
        rate = f"{float(item.get('success_rate') or 0) * 100:.1f}%" if attempts else "—"
        elapsed = float(item.get("average_elapsed_seconds") or 0)
        rate_y = y + 104 if recommendation else y + 92
        text(x + 20, rate_y, rate, 32, bold=True)
        text(x + 460, rate_y + 6, f"{elapsed:.2f}s" if elapsed > 0 else "—", 22, right=True)
        text(x + 20, y + 140, f"成功率 · {successes}/{attempts} 次", 16, muted, width=296)
        text(x + 460, y + 140, "平均耗时", 16, muted, right=True)
        history(x + 20, y + 162, item.get("history"))
        errors = item.get("error_categories")
        errors = errors if isinstance(errors, Mapping) else {}
        parts = [f"{error_label(str(key))} {int(value)}" for key, value in list(errors.items())[:3]]
        streak = int(item.get("consecutive_failures") or 0)
        if streak:
            parts.append(f"连续失败 {streak} 次")
        error_text = " · ".join(parts) or ("尚无请求记录" if not attempts else "暂无错误")
        text(x + 20, y + 176, error_text, 16, muted, width=432)

    if not rows and len(models) == 0:
        text(48, 384 + 3 * pitch_y + 28, "暂无模型记录", 28, bold=True)
        text(48, 384 + 3 * pitch_y + 68, "配置生图模型后，运行状态将在这里显示。", 20, muted)

    draw.line((48, footer_y, 1032, footer_y), fill="#e3e9e8")
    text(48, footer_y + 24, "历史", 18, muted)
    for x, color, label in [
        (112, "#2ba88a", "正常"), (232, "#e3b149", "波动 / 慢"),
        (400, "#dc7272", "失败"), (520, "#88928f", "无请求"),
    ]:
        box(x, footer_y + 28, 12, 12, color, radius=2)
        text(x + 24, footer_y + 24, label, 18, muted)
    text(1032, footer_y + 24, f"第 {safe_page} / {page_count} 页", 20, muted, right=True)
    text(48, footer_y + 64, "数据来自最近生图请求记录", 18, muted)
    if page_count > 1:
        token = {3600: "1h", 86400: "24h", 604800: "7d", 2592000: "30d"}.get(seconds, "7d")
        text(1032, footer_y + 64, f"下一页：/生图状态 {token} {safe_page % page_count + 1}",
             18, muted, right=True)
    return image


class ImageStatusService:
    """Format model status for text fallback and persist rendered reports."""

    ERROR_LABELS = {
        "auth": "鉴权失败",
        "authentication": "鉴权失败",
        "unauthorized": "鉴权失败",
        "forbidden": "鉴权失败",
        "rate_limit": "限流",
        "quota": "额度/限流",
        "timeout": "超时",
        "timeout_create": "创建超时",
        "timeout_poll": "轮询超时",
        "network": "网络错误",
        "server": "上游错误",
        "safety": "安全审核",
        "param": "参数错误",
        "not_found": "模型不存在",
    }

    @staticmethod
    def format_age(timestamp: Any, now: Any = None) -> str:
        try:
            value = float(timestamp or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            return "无请求"
        age = max(0, int(float(now if now is not None else time.time()) - value))
        if age < 60:
            return f"{age} 秒前"
        if age < 3600:
            return f"{age // 60} 分钟前"
        if age < 86400:
            return f"{age // 3600} 小时前"
        return f"{age // 86400} 天前"

    @classmethod
    def error_label(cls, category: Any) -> str:
        value = str(category or "").strip().lower()
        return cls.ERROR_LABELS.get(value, str(category or "未知错误"))

    def format_text(
        self,
        status: Mapping[str, Any],
        *,
        page: int = 1,
        page_size: int = 6,
        error_label: Callable[[str], str] | None = None,
        age_formatter: Callable[[Any, Any], str] | None = None,
    ) -> str:
        label = error_label or self.error_label
        format_age = age_formatter or self.format_age
        models = [item for item in status.get("models", []) if isinstance(item, Mapping)]
        safe_page_size = max(1, int(page_size or 6))
        page_count = max(1, (len(models) + safe_page_size - 1) // safe_page_size)
        safe_page = max(1, min(int(page or 1), page_count))
        start = (safe_page - 1) * safe_page_size
        current_models = models[start : start + safe_page_size]
        window_seconds = int(status.get("window_seconds") or 0)
        window_label = {
            3600: "最近 1 小时",
            86400: "最近 24 小时",
            7 * 86400: "最近 7 天",
            30 * 86400: "最近 30 天",
        }.get(window_seconds, f"最近 {window_seconds // 3600} 小时")
        updated = status.get("updated_at") or time.time()
        try:
            updated_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(updated)))
        except (TypeError, ValueError, OverflowError, OSError):
            updated_text = "未知"
        txt_attempts = int(status.get("total_attempts") or sum(int(m.get("attempts") or 0) for m in models))
        txt_successes = int(status.get("total_successes") or sum(int(m.get("successes") or 0) for m in models))
        txt_failures = int(status.get("total_failures") or max(0, txt_attempts - txt_successes))
        txt_rate = status.get("overall_success_rate")
        if txt_rate is None:
            txt_rate = (txt_successes / txt_attempts) if txt_attempts else 0.0
        txt_rate_text = f"{float(txt_rate) * 100:.2f}%" if txt_attempts else "—"
        lines = [
            "生图模型运行状态",
            f"统计窗口：{window_label}",
            f"更新时间：{updated_text}",
            f"整体状态：{status.get('overall_status') or '未知'}",
            "",
            f"模型总数：{int(status.get('model_count') or 0)}　渠道总数：{int(status.get('channel_count') or 0)}",
            f"可用模型：{int(status.get('available_count') or 0)}　告警模型：{int(status.get('alert_count') or 0)}　未使用：{int(status.get('unused_count') or 0)}",
            "",
            f"窗口总计：请求 {txt_attempts} 次，成功 {txt_successes}，失败 {txt_failures}，成功率 {txt_rate_text}",
            f"第 {safe_page}/{page_count} 页",
        ]
        recommended = [
            str(item).strip()
            for item in status.get("recommended_models", [])
            if str(item).strip()
        ]
        if recommended:
            lines.extend(["", "建议优先模型（仅供参考，不会修改配置）：", "、".join(recommended[:6])])
        elif any(str(item.get("recommendation") or "").strip() for item in current_models):
            lines.extend(["", "模型建议：当前没有达到建议优先门槛的模型。"])
        now = time.time()
        for index, item in enumerate(current_models, start=start + 1):
            attempts = int(item.get("attempts") or 0)
            successes = int(item.get("successes") or 0)
            success_rate = float(item.get("success_rate") or 0) * 100
            average = float(item.get("average_elapsed_seconds") or 0)
            average_text = f"{average:.2f} 秒" if average > 0 else "-"
            last_success = item.get("last_success")
            if last_success is True:
                recent = "正常"
            elif last_success is False:
                recent = label(item.get("last_error_category"))
            else:
                recent = "无请求"
            error_counts = item.get("error_categories")
            error_counts = error_counts if isinstance(error_counts, Mapping) else {}
            error_text = "、".join(
                f"{label(key)} {int(value)}"
                for key, value in list(error_counts.items())[:3]
            )
            lines.extend(
                [
                    "",
                    f"{index}. {item.get('label') or '未命名模型'}",
                    f"   状态：{item.get('status') or '未知'}",
                    f"   请求：成功 {successes} / 总计 {attempts}",
                    f"   可用性：{success_rate:.2f}%",
                    f"   平均耗时：{average_text}",
                    f"   最近请求：{format_age(item.get('last_timestamp'), now)}",
                    f"   最近状态：{recent}",
                    f"   历史：{item.get('history') or '-'}",
                ]
            )
            recommendation = str(item.get("recommendation") or "").strip()
            if recommendation:
                lines.append(f"   建议：{recommendation}（仅供参考，不会修改配置）")
            if error_text:
                lines.append(f"   主要错误：{error_text}")
            if int(item.get("consecutive_failures") or 0) > 0:
                lines.append(f"   连续失败：{int(item.get('consecutive_failures') or 0)} 次")
        alerts = [str(item).strip() for item in status.get("alerts", []) if str(item).strip()]
        if alerts:
            lines.extend(["", "告警："])
            lines.extend(f"- {item}" for item in alerts[:8])
        if page_count > 1:
            window_token = {
                3600: "1h",
                86400: "24h",
                7 * 86400: "7d",
                30 * 86400: "30d",
            }.get(window_seconds, "7d")
            next_page = safe_page + 1 if safe_page < page_count else 1
            lines.extend(["", f"下一页：/生图状态 {window_token} {next_page}"])
        return "\n".join(lines)

    @staticmethod
    def wrap_text(
        draw: Any,
        text: str,
        font: Any,
        max_width: int,
        max_lines: int = 2,
    ) -> list[str]:
        raw = str(text or "").strip()
        if not raw:
            return [""]
        lines: list[str] = []
        current = ""
        for char in raw:
            candidate = current + char
            if current and draw.textbbox((0, 0), candidate, font=font)[2] > max_width:
                lines.append(current)
                current = char
                if len(lines) >= max_lines:
                    break
            else:
                current = candidate
        if len(lines) < max_lines and current:
            lines.append(current)
        if len(lines) == max_lines and draw.textbbox((0, 0), lines[-1], font=font)[2] > max_width:
            while lines[-1] and draw.textbbox((0, 0), lines[-1] + "…", font=font)[2] > max_width:
                lines[-1] = lines[-1][:-1]
            lines[-1] = lines[-1].rstrip() + "…"
        return lines[:max_lines]

    def render_to_file(
        self,
        status: Mapping[str, Any],
        *,
        data_dir: str,
        font_loader: Callable[[int], Any],
        error_label: Callable[[str], str] | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> str:
        image = render_model_status_report(
            status,
            font_loader=font_loader,
            error_label=error_label or self.error_label,
            page=page,
            page_size=page_size,
        )
        report_dir = os.path.join(data_dir, "status_reports")
        os.makedirs(report_dir, exist_ok=True)
        try:
            old_reports = sorted(
                (
                    os.path.join(report_dir, name)
                    for name in os.listdir(report_dir)
                    if name.startswith("model_status_") and name.endswith(".png")
                ),
                key=os.path.getmtime,
            )
            for stale in old_reports[:-20]:
                try:
                    os.unlink(stale)
                except OSError:
                    pass
        except OSError:
            pass
        path = os.path.join(report_dir, f"model_status_{time.time_ns()}.png")
        image.save(path, format="PNG", optimize=True)
        return path
