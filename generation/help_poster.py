"""Generate and cache the two Pillow help images used by the bot commands."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from PIL import Image, ImageDraw, ImageFont

from ..prompts.random_image_pool import random_image_categories


HELP_IMAGE_LAYOUT_VERSION = "2026-12-31-llm-image-tools-v22"
WIDTH = 2200
MARGIN = 56
GAP = 28

COLORS = {
    "bg": "#f4faf8",
    "panel": "#ffffff",
    "ink": "#18332e",
    "muted": "#5c716b",
    "accent": "#087f72",
    "line": "#c5ddd6",
}

QUICK_SECTIONS = [
    ("常用生图", [
        ("/画 /生图", "按提示词选择文生图、图生图或自拍/COS/合影；我的头像读取用户头像，普通生图不带 AI 形象。"),
        ("/文生图 /图生图", "文生图只用文字；图生图必须附图或引用图。两者均不自动带入形象图。"),
        ("/随机生图 [类别] [数量]", "从内置 ImagePromptHub 与水仙站提示词库抽取不同提示词，始终文生图，不用参考图或形象图；省略类别则全库抽取。"),
        ("/随机提示词 [类别] [数量]", "发送标题、作者和完整提示词，默认 1 条，上限 5，不显示内部编号；类别见 /生图help。"),
        ("-c 3 / --ar 1:1", "-c 指定总张数，--ar 指定比例，--resolution 2K 指定分辨率；实际支持取决于模型。"),
        ("/nai /nai5", "nai 优先启用的 NAI4，其次 NAI5；nai5 只用 NAI5。附图会先反推，再仅用文字重新生成；支持 --seed 123 固定种子。"),
        ("/随机nai提示词 /随机nai5提示词", "分别从 NAI 4.5 与 NAI 5 池返回完整正负向及角色提示词，默认 1 条，最多 5 条。"),
        ("/随机nai生图 /随机nai5生图", "从对应版本池抽取不同提示词纯文生图，使用出图设置的 NAI 比例，不自动添加画师串；支持 --seed 123。"),
        ("/查看提示词", "按六位编号、最近或引用图片查最终提示词；/查看生图提示词 用所选识图模型反推，无图时由当前聊天 LLM 整理文字。"),
        ("/查看nai提示词", "附图优先读取 NAI 元数据，无元数据则反推正负标签；无图整理文字，可追加要求。加 --anima 输出 Anima 混合提示词，并查离线角色库锚定角色。"),
        ("数量与排队", "-c 3 表示本条共生成 3 张；旧的 /画 3 仍兼容。新任务自动排队，生成完成后发送图片。"),
    ]),
    ("自拍与形象", [
        ("/自拍 /看看 /看看你", "自拍使用当前形象；看看你使用他拍视角。/合影、/合照 可附图或 @ 对象。"),
        ("/看看COS /看看腿", "COS 随机换装，可写角色、类别、视角或预设；看看腿默认腿部穿搭近中景。"),
        ("/形象设置 [编号]", "附图添加并选中，写 1-10 切换；/形象移除 编号 删除，空位优先补齐。"),
        ("/形象切换 人设池 / 形象池", "分别用 /形象切换 人设池 或 /形象切换 形象池，切换自拍使用的身份池。"),
        ("/形象人设添加 名称 描述", "添加文字外貌；/形象人设设置 编号 选择。用 /形象切换 或管理页选择使用哪种池。"),
        ("/衣橱 /衣橱添加", "查看衣橱或附图添加服装；/衣橱穿 编号 指定今天穿哪套。"),
        ("/今日日程 /形象查看", "查看日程、穿搭与当前形象；/形象刷新 刷新今日状态。"),
    ]),
    ("模型与任务", [
        ("/生图模型", "查看列表；跟序号或 渠道/模型 切换当前会话默认模型，发 清除 恢复默认。"),
        ("/生图状态 [时间] [页码]", "查看成功率、耗时、错误和历史；每页 6-10 个模型；时间支持 1h、24h、7d、30d，默认 7d。"),
        ("/撤回（或 撤回/撤回这个/删除这个/不要发这个）", "引用我生成的图撤回；是否能撤由平台权限和时限决定，不带斜杠也可以。"),
        ("/生图任务 /生图取消", "查看指令、提示词、渠道并发和生图并发；跟列表序号查看或取消排队和进行中的任务。"),
        ("/生图重发", "重发本会话已生成但发送失败的缓存图片，不重新生成。"),
        ("/重发图片 [编号] [确认]", "按编号重发本人当前会话缓存图片；已发送或回执未知需加「确认」。"),
        ("/重发上一张 [确认]", "重发本人当前会话最近一张缓存图片，不重新生成。"),
        ("/最近生图记录", "最近 15 张合成图，3 列 5 行，不足留空；预览隐藏开启时发送 APNG；本人当前会话，管理员可查全局。"),
        ("/记录复用 记录ID", "从生成记录详情获取 ID，可追加修改要求，提交重新生成任务。"),
    ]),
    ("帮助与管理", [
        ("/生图帮助 /生图help", "分别发送速查图和完整说明图；完整图不可用时返回文字说明。"),
        ("/看看COS 全部", "浏览 COS 池标题；查看 [页码/套装名] 查看对应提示词。"),
        ("/nai 画师", "查看名称与启用项；开关只选择待用串。/nai 画师串 提示词 使用启用项，/nai 细腻厚涂 提示词 指定串；普通指令不自动添加。"),
        ("/预设 [页码]", "查看预设，名称可写入生图指令；管理员可用 /预设添加、/预设删除 维护。"),
        ("管理员名单", "用 /生图加黑、/生图加白、/生图释放，跟 ID 或 @用户 管理名单。"),
        ("管理面板", "AstrBot 插件详情打开 dashboard；独立 Web 地址与 Token 以插件配置为准。"),
    ]),
]

def _random_prompt_category_rows() -> list[tuple[str, str]]:
    try:
        return [
            (category.title, "可用名称：" + "、".join(dict.fromkeys(category.aliases)) + f"；{category.count} 条。")
            for category in random_image_categories()
        ]
    except Exception:
        return [("按需数据包", "首次使用 /随机提示词 或 /随机生图 时自动下载，也可在 Web 预设管理手动下载。")]


FULL_SECTIONS = [
    ("常用生图", [
        ("/画 /生图", "自动判断文生图、图生图或自拍/COS/合影；我的头像读取用户头像，引用表情包作模板；普通生图不会自动塞形象图。"),
        ("/文生图", "只用文字按原文出图，不走自拍人设，也不用形象图。"),
        ("/图生图", "必须附图或引用图，按原文改图，不自动使用形象图。"),
        ("/自拍 /看看", "用当前形象自拍；可写动作、场景和换装。"),
        ("/看看你", "以他拍视角生成当前形象的日常照片，可追加画面要求。"),
        ("/看看COS", "从 COS 池换装；可写角色、类别、预设和额外提示，支持 -c 数量。未指定视角时随机他拍、第一视角或自拍。"),
        ("/看看COS 全部", "浏览池内标题，也支持 列表；查看 [页码/套装名] 查看提示词，无参数从第一页开始。"),
        ("/看看腿", "默认腿部穿搭近中景，上身和头脸可自然入画；可指定服装、姿势、视角或全身。全身或明确露脸使用第三人称，请求图服装会保留。"),
        ("/合影 /合照", "和对象同框；可附图或 @ 对方，自己使用当前形象。"),
    ]),
    ("随机创作", [
        ("/随机生图 [类别] [数量]", "从内置 ImagePromptHub 与水仙站提示词库随机抽取并生图，默认 1 张；数量沿用生图批量上限，也支持 -c、--ar、--res。始终文生图，不读取附图、引用图或形象图。"),
        ("/随机提示词 [类别] [数量]", "发送中英文标题、作者和完整提示词，不显示内部编号；默认 1 条，上限 5，不下载图片、不生图、不消耗生图额度。"),
        ("抽取规则", "类别可省略或写 全部；全库或指定类内等概率，同批不重复。支持 摄影 3、3 摄影、摄影3 和 -c 3；未知类别报错。"),
    ]),
    ("随机提示词类别", _random_prompt_category_rows()),
    ("参数与参考图", [
        ("数量 -c 3", "指定本条总张数，可放在提示词任意位置；旧的 /画 3 仍可用。年龄如 20 岁不会当作数量。"),
        ("--ar / --res / -res", "如 --ar 1:1、--res 2K；清晰度按 --res/-res、提示词参数、出图设置的顺序取值。"),
        ("-model 模型名", "如 -model 神秘模型 只写模型名，自动匹配已启用的渠道；也可写 -model lyzm/gpt-image-2.6 指定渠道。作用于 /画、/生图、/文生图、/图生图，NAI 指令不适用；模型名不可用时直接报错，不会偷偷改用默认模型。"),
        ("256帧gif / --format gif", "GIF 默认9帧、每帧200ms，最多256帧；超过16帧且未返回GIF时尝试分镜合成，附带静态图一并发送。"),
        ("引用文字", "引用文字后发 /画、/自拍 等，会作为提示词；自己写的正文优先。引用图作为参考图。"),
        ("@ 用户头像", "指令前的 @ 仅用于唤醒，不取头像；指令后的 @ 用作参考，包括自己或再次 @ bot。普通 /画 也支持自己的头像。"),
        ("数量与并发", "总张数与「同时画几张上限」分别设置；新任务自动排队，超过并发上限才等待，图好后发送。"),
    ]),
    ("NovelAI", [
        ("/nai /nai5", "仅选启用的 NAI 模型，无需加入普通模型优先级；nai 优先 NAI4，再选 NAI5，nai5 只选 NAI5。"),
        ("/随机nai提示词 [数量]", "NAI 4.5 池共 2000 条，返回标题及完整正负向和角色提示词；默认 1 条，最多 5 条，支持 -c。"),
        ("/随机nai5提示词 [数量]", "NAI 5 池共 1309 条；与 4.5 池分开抽取，不下载图片、不调用 LLM、不生图。"),
        ("/随机nai生图 /随机nai5生图", "从对应池抽取不同提示词，每条生成一张；仅选对应版本模型，不跨版本回退，沿用批量上限、排队和渠道并发；支持 --seed 123。"),
        ("随机 NAI 参数", "支持 [数量]、-c 数量和 --seed 整数；省略种子时每张随机。尺寸仅用出图设置的 NAI 比例，不用全局清晰度、--ar 或 --res。"),
        ("/nai 画师 /nai 默认", "画师 查看名称与启用项；仅发画师名查看内容，默认 仅清除旧会话选择，不修改管理页开关。"),
        ("/nai 画师串 提示词", "本次合并管理页已启用的画师串；开关只保存选择，普通 nai/nai5 不自动添加。没有启用项时需先启用或直接指定名称。"),
        ("画师名 / [画师名] 提示词", "如 /nai 细腻厚涂 1girl, solo，仅用指定串，无需启用，也兼容 --artist。nai5 用法相同；NAI4 中文转英文标签，NAI5 保留原文。"),
        ("附图后重新生成", "优先读取 PNG/EXIF 提示词，否则用当前 LLM 识图，再合并修改要求；只向 NAI 发文字，不传原图。"),
        ("批量附图", "一次任务仅反推、合并一次；失败则停止。不保证复现原图人物、构图或种子。"),
    ]),
    ("形象池", [
        ("/形象设置 [编号]", "附图、引用图或图片 URL 添加并选中；写 1-10 选已有图片，也可设自动、真人、真人-emoji、真人-白色圆块或十一种动漫画风。"),
        ("/形象切换 人设池 / 形象池", "分别用 /形象切换 人设池 或 /形象切换 形象池；切换后另一池内容保留。"),
        ("/形象移除 编号", "删除指定形象图；/形象清除 只删当前图。两池各 10 位，删除不重排，新增优先补空位。"),
        ("/形象人设添加 名称 描述", "添加固定外貌，也支持 名称=小玉 描述=外貌特征；添加后需按编号选择。"),
        ("/形象人设设置 编号", "选择文字人设；/形象人设移除 编号 删除。内置小玉、祈枝枝o.o、奶包菜、燕子回来了、蛋姐。"),
        ("图片池 / 文字池", "用 /形象切换 人设池 或 /形象切换 形象池；管理页开关也可切换。选编号不切模式，只使用当前选中项。人设不固定服装或动作。"),
        ("/形象查看 /形象刷新", "查看当前形象、类型与今日状态；刷新今日穿搭，不改变当天手动指定的衣橱服装。"),
    ]),
    ("衣橱与日程", [
        ("/衣橱 /衣橱添加", "查看衣橱；附图添加服装，可写 名称=、描述=、标签=，支持多图。"),
        ("/衣橱穿 编号或ID", "指定今天的主服装；次日按原轮换方式自动选衣。"),
        ("/衣橱轮换 顺序或随机", "每天自动选衣；当天重复查看或重启不会推进顺序。"),
        ("/衣橱启用 /衣橱停用", "跟编号或 ID 调整可选服装；/衣橱删除 编号或ID 删除服装。"),
        ("/今日日程", "查看今日事件、穿搭变化和衣橱来源；衣橱与形象日程共用一套选择。"),
    ]),
    ("模型、任务与记录", [
        ("/生图模型", "跟序号或 渠道/模型 切换当前群/私聊默认模型，发 清除 恢复默认。"),
        ("/生图状态 [时间] [页码]", "默认最近 7 天，可选 1h、24h、7d、30d；每页 6-10 个模型，不足 6 个留空；兼容 /生图记录状态。"),
        ("/撤回（或 撤回/撤回这个/删除这个/不要发这个）", "引用我生成的图撤回，任何用户可用；能否撤掉以平台规则为准，不带斜杠也可以。"),
        ("/生图任务 /生图取消", "查看指令、提示词、渠道并发和生图并发；跟列表序号查看或取消排队和进行中的任务。"),
        ("/生图重发", "重发本会话已生成但发送失败且仍缓存的图片，不重新生成。"),
        ("/重发图片 [编号] [确认]", "按编号重发本人当前会话缓存图片，不重新生成；已发送或回执未知需加「确认」。"),
        ("/重发上一张 [确认]", "重发本人当前会话最近一张缓存图片，规则与 /重发图片 相同。"),
        ("/最近生图记录", "最近 15 张按时间从新到旧合成图，3 列 5 行、细线分隔，不足留空；预览隐藏开启时发送 APNG；本人当前会话，管理员全局。审核拦截图不发送。"),
        ("/记录复用 记录ID [修改要求]", "从生成记录详情取 ID，提交重新生成任务；兼容 /记录重生。"),
        ("/查看提示词 [六位编号|最近]", "查询最终提示词，也可引用图片；编号与正文分开发送。本人仅查当前会话，管理员可跨会话。"),
        ("/查看生图提示词 [额外要求或文字]", "附图由所选识图模型反推，未选择时用当前聊天 LLM；无图由当前聊天 LLM 整理引用或直接输入的文字。可追加额外要求，不查缓存编号。"),
        ("/查看nai提示词 [--anima] [额外要求或文字]", "附图优先读取 NAI 元数据，无元数据则识图；有元数据时追加要求只做文字整理，无图整理文字。兼容 /查看NAI提示词，正负标签同条发送，图片过大时提示压缩。加 --anima 改用 Anima 混合提示词（英文标签流＋英文自然语言），此时强制识图反推。角色名与常见外观查离线角色库（首次自动下载，约 5.8 MB）。"),
    ]),
    ("预设与权限", [
        ("/预设 [页码]", "查看列表；把预设名写入生图指令，如 /图生图 变猫娘。管理员用 /预设 查看 查详情。"),
        ("/预设添加 /预设删除", "管理员用 /预设添加 名称:内容 添加，/预设删除 名称 删除。"),
        ("动作与服装预设", "动作预设 随机动作；上身预设、下身预设 选择对应结构，特殊预设 同时选择上下身结构。"),
        ("/生图加黑 /生图加白", "管理员跟 ID 或 @用户，可追加理由；实际访问和额度以权限配置为准。"),
        ("/生图释放 ID或@用户", "管理员将该用户同时移出黑名单和白名单。"),
    ]),
    ("帮助与管理", [
        ("/生图帮助 /生图help", "分别发送速查图和完整说明图；完整图不可用时返回同内容的文字说明。"),
        ("AstrBot 内嵌页", "在插件详情打开 dashboard，跟随 AstrBot 登录态。"),
        ("独立 Web", "按配置开启后访问对应地址，使用插件 Web Token 登录；入口配置变更需重载插件。"),
    ]),
]


def _wrap(draw: ImageDraw.ImageDraw, value: str, face: Any, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in str(value).split("\n"):
        current = ""
        for char in paragraph:
            candidate = current + char
            left, _, right, _ = draw.textbbox((0, 0), candidate, font=face)
            if current and max(right - left, draw.textlength(candidate, font=face)) > width:
                lines.append(current)
                current = char
            else:
                current = candidate
        lines.append(current)
    return lines


def _fallback_font(size: int, *, bold: bool = False) -> Any:
    candidates = (
        "/system/fonts/NotoSansCJK-Bold.ttc" if bold else "/system/fonts/NotoSansCJK-Regular.ttc",
        "/system/fonts/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans-Bold.ttf" if bold else "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans.ttf",
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=max(8, int(size)))
    except TypeError:  # Pillow < 10.1 has no scalable default font
        return ImageFont.load_default()


def _font(font_loader: Callable[..., Any] | None, size: int, *, bold: bool = False) -> Any:
    if callable(font_loader):
        try:
            face = font_loader(size, bold=bold)
        except TypeError:
            face = font_loader(size)
        if face is not None:
            return face
    return _fallback_font(size, bold=bold)


def _add_logo(canvas: Image.Image, logo_path: str, x: int, y: int, size: int) -> None:
    if not logo_path or not os.path.isfile(logo_path):
        return
    try:
        logo = Image.open(logo_path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), radius=18, fill=255)
        canvas.paste(logo, (x, y), mask)
    except Exception:
        return


def _text_layout(draw: ImageDraw.ImageDraw, value: str, face: Any, width: int) -> tuple[list[str], int]:
    lines = _wrap(draw, value, face, width)
    boxes = [draw.textbbox((0, 0), line or "国Ag", font=face, anchor="lt") for line in lines]
    return lines, max(bottom - top for _, top, _, bottom in boxes) + 7


def _draw_lines(draw: ImageDraw.ImageDraw, x: int, y: int, lines: list[str], step: int, face: Any, color: str) -> int:
    for line in lines:
        left = draw.textbbox((0, 0), line, font=face, anchor="lt")[0]
        draw.text((x - left, y), line, font=face, fill=color, anchor="lt")
        y += step
    return y


def _item_height(draw: ImageDraw.ImageDraw, width: int, title: str, body: str, font_loader: Callable[..., Any] | None) -> int:
    title_lines, title_step = _text_layout(draw, title, _font(font_loader, 23, bold=True), width - 26)
    body_lines, body_step = _text_layout(draw, body, _font(font_loader, 18), width - 26)
    return len(title_lines) * title_step + 7 + len(body_lines) * body_step + 14


def _draw_item(draw: ImageDraw.ImageDraw, x: int, y: int, width: int, title: str, body: str, font_loader: Callable[..., Any] | None) -> int:
    title_face = _font(font_loader, 23, bold=True)
    body_face = _font(font_loader, 18)
    draw.ellipse((x, y + 9, x + 9, y + 18), fill=COLORS["accent"])
    text_x = x + 22
    title_lines, title_step = _text_layout(draw, title, title_face, width - 26)
    body_lines, body_step = _text_layout(draw, body, body_face, width - 26)
    body_y = _draw_lines(draw, text_x, y, title_lines, title_step, title_face, COLORS["ink"]) + 7
    return _draw_lines(draw, text_x, body_y, body_lines, body_step, body_face, COLORS["muted"]) + 14


def _panel_header_height(draw: ImageDraw.ImageDraw, width: int, title: str, font_loader: Callable[..., Any] | None) -> int:
    lines, step = _text_layout(draw, title, _font(font_loader, 25, bold=True), width - 48)
    return 26 + len(lines) * step + 24


def _panel(draw: ImageDraw.ImageDraw, x: int, y: int, width: int, height: int, title: str, font_loader: Callable[..., Any] | None) -> None:
    draw.rounded_rectangle((x, y, x + width, y + height), 16, fill=COLORS["panel"], outline=COLORS["line"], width=2)
    draw.rectangle((x, y, x + width, y + 8), fill=COLORS["accent"])
    face = _font(font_loader, 25, bold=True)
    lines, step = _text_layout(draw, title, face, width - 48)
    _draw_lines(draw, x + 24, y + 26, lines, step, face, COLORS["accent"])


def _render(sections: Iterable[tuple[str, list[tuple[str, str]]]], *, full: bool, logo_path: str, font_loader: Callable[..., Any] | None) -> Image.Image:
    sections = list(sections)
    faces: dict[tuple[int, bool], Any] = {}

    def load_font(size: int, *, bold: bool = False) -> Any:
        key = (size, bold)
        if key not in faces:
            faces[key] = _font(font_loader, size, bold=bold)
        return faces[key]

    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    header = []
    y = 40
    for value, size, color, bold in (
        ("SELFIE IMAGE", 24, COLORS["accent"], True),
        ("生图完整说明" if full else "生图指令速查", 48, COLORS["ink"], True),
        ("FULL COMMAND GUIDE" if full else "COMMANDS AT A GLANCE", 20, COLORS["muted"], False),
    ):
        face = load_font(size, bold=bold)
        lines, step = _text_layout(draw, value, face, WIDTH - MARGIN - 360)
        header.append((188, y, lines, step, face, color))
        y += len(lines) * step + 10
    y = max(y, 140) + 26
    content_width = WIDTH - MARGIN * 2
    columns = 4 if full else 3
    col_width = (content_width - GAP * (columns - 1)) // columns
    item_width = col_width - 48
    panels = []

    def panel_height(width: int, title: str, chunks: list[list[tuple[str, str]]]) -> int:
        return _panel_header_height(draw, width, title, load_font) + 20 + max(
            sum(_item_height(draw, item_width, item_title, body, load_font) for item_title, body in chunk)
            for chunk in chunks
        )

    # Measure with the exact drawing widths before allocating the final canvas.
    if sections:
        title, items = sections[0]
        chunks = [items[index::columns] for index in range(columns)]
        height = panel_height(content_width, title, chunks)
        panels.append((MARGIN, y, content_width, height, title, chunks))
        y += height + GAP

    for start in range(1, len(sections), columns):
        row = sections[start:start + columns]
        row_height = max(panel_height(col_width, title, [items]) for title, items in row)
        for column, (title, items) in enumerate(row):
            x = MARGIN + column * (col_width + GAP)
            panels.append((x, y, col_width, row_height, title, [items]))
        y += row_height + GAP

    footer = "/生图帮助 速查图　/生图help 完整说明图" if full else "/生图help 查看完整说明"
    footer_face = load_font(22, bold=True)
    footer_lines, footer_step = _text_layout(draw, footer, footer_face, content_width)
    image = Image.new("RGB", (WIDTH, y + 22 + len(footer_lines) * footer_step + 28), COLORS["bg"])
    draw = ImageDraw.Draw(image)
    _add_logo(image, logo_path, MARGIN, 36, 104)
    for x, text_y, lines, step, face, color in header:
        _draw_lines(draw, x, text_y, lines, step, face, color)
    draw.text((WIDTH - MARGIN, 54), "HELP" if full else "QUICK", font=load_font(22, bold=True), fill=COLORS["accent"], anchor="rt")
    for x, panel_y, width, height, title, chunks in panels:
        _panel(draw, x, panel_y, width, height, title, load_font)
        for column, chunk in enumerate(chunks):
            item_y = panel_y + _panel_header_height(draw, width, title, load_font)
            item_x = x + column * (col_width + GAP) + 24
            for item_title, body in chunk:
                item_y = _draw_item(draw, item_x, item_y, item_width, item_title, body, load_font)
    draw.line((MARGIN, y, WIDTH - MARGIN, y), fill=COLORS["line"], width=2)
    _draw_lines(draw, MARGIN, y + 22, footer_lines, footer_step, footer_face, COLORS["accent"])
    return image


def _write_atomic(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        image.save(temporary, format="PNG", optimize=True)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def ensure_help_images(data_dir: str, *, logo_path: str = "", font_loader: Callable[..., Any] | None = None) -> Mapping[str, str]:
    """Create both help images once per layout version and return their paths."""
    root = Path(data_dir)
    quick_path = root / "help_poster.png"
    full_path = root / "help_poster_full.png"
    marker_path = root / "help_poster.version"
    try:
        marker = marker_path.read_text(encoding="ascii").strip() if marker_path.is_file() else ""
        valid = marker == HELP_IMAGE_LAYOUT_VERSION and quick_path.is_file() and full_path.is_file()
        if not valid:
            _write_atomic(_render(QUICK_SECTIONS, full=False, logo_path=logo_path, font_loader=font_loader), quick_path)
            _write_atomic(_render(FULL_SECTIONS, full=True, logo_path=logo_path, font_loader=font_loader), full_path)
            marker_path.write_text(HELP_IMAGE_LAYOUT_VERSION + "\n", encoding="ascii")
        return {"quick": str(quick_path), "full": str(full_path)}
    except Exception:
        return {"quick": "", "full": ""}
