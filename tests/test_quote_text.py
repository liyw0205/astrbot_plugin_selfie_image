"""Quoted-text-as-prompt coverage.

A quoted image already acts as a reference.  These tests pin the matching
behaviour for quoted *text*: a bare ``/画`` should use the quoted body, while
task/model/preset management commands must keep ignoring it.
"""

from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot_plugin_selfie_image.core.utils import (  # noqa: E402
    QUOTE_TEXT_MAX_CHARS,
    QUOTE_PROMPT_PREFIXES,
    REFERENCE_IMAGE_COMMANDS,
    extract_command_message,
    extract_quote_text,
)


class _Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class _Image:
    """Stands in for an image component: no usable text."""


class _Reply:
    def __init__(self, chain, message_str: str = "") -> None:
        self.chain = chain
        self.message_str = message_str
        # Mirrors AstrBot's deprecated field so tests can prove it is ignored.
        self.text = ""


def _event(message_str: str, message=None, quote=None, raw_message=None):
    message_obj = SimpleNamespace(
        message_str=message_str,
        message=message if message is not None else [_Plain(message_str)],
        quote=quote,
        raw_message=raw_message,
    )
    return SimpleNamespace(message_str=message_str, message_obj=message_obj)


class QuoteTextExtractionTest(unittest.TestCase):
    def test_reads_text_from_reply_chain(self) -> None:
        event = _event("/画", quote=_Reply([_Plain("白色长袖衬衫配藏蓝百褶裙")]))
        self.assertEqual(extract_quote_text(event), "白色长袖衬衫配藏蓝百褶裙")

    def test_reads_reply_component_from_astrbot_message_chain(self) -> None:
        """OneBot puts the resolved Reply component in message_obj.message."""
        event = _event(
            "/画",
            message=[_Reply([_Plain("窗边自然光下的白色连衣裙")]), _Plain("/画")],
        )
        self.assertEqual(extract_quote_text(event), "窗边自然光下的白色连衣裙")

    def test_command_uses_reply_component_from_astrbot_message_chain(self) -> None:
        event = _event(
            "/画",
            message=[_Reply([_Plain("海边黄昏的白色长裙")]), _Plain("/画")],
        )
        self.assertEqual(
            extract_command_message(event, ("画", "生图"), include_quote_text=True),
            "海边黄昏的白色长裙",
        )

    def test_reads_astrbot_reply_message_str(self) -> None:
        """AstrBot's Reply exposes the parsed body in ``message_str``."""
        event = _event("/画", quote=_Reply([], message_str="坐在窗边看雨"))
        self.assertEqual(extract_quote_text(event), "坐在窗边看雨")

    def test_deprecated_reply_text_field_does_not_shadow_body(self) -> None:
        reply = _Reply([_Plain("海边黄昏")], message_str="海边黄昏")
        event = _event("/画", quote=reply)
        self.assertEqual(extract_quote_text(event), "海边黄昏")

    def test_reads_onebot_raw_message_dict(self) -> None:
        raw = {
            "type": "reply",
            "data": {"id": "42"},
            "message": [{"type": "text", "data": {"text": "坐在窗边看雨"}}],
        }
        event = _event("/画", quote=None, raw_message={"quote": raw})
        self.assertEqual(extract_quote_text(event), "坐在窗边看雨")

    def test_skips_media_components(self) -> None:
        event = _event("/画", quote=_Reply([_Image(), _Plain("露肩白礼服"), _Image()]))
        self.assertEqual(extract_quote_text(event), "露肩白礼服")

    def test_strips_cq_codes_and_placeholder_tokens(self) -> None:
        quote = _Reply(
            [_Plain("[CQ:image,file=a.jpg]"), _Plain("露肩白礼服"), _Plain("图片")]
        )
        event = _event("/画", quote=quote)
        self.assertEqual(extract_quote_text(event), "露肩白礼服")

    def test_keeps_sentence_that_merely_starts_with_media_word(self) -> None:
        event = _event("/画", quote=_Reply([_Plain("图片里的女孩穿白色连衣裙")]))
        self.assertEqual(extract_quote_text(event), "图片里的女孩穿白色连衣裙")

    def test_preserves_multiline_body_and_blank_lines(self) -> None:
        event = _event("/画", quote=_Reply([_Plain("第一行\n第二行")]))
        self.assertEqual(extract_quote_text(event), "第一行\n第二行")
        event = _event("/画", quote=_Reply([_Plain("海边\n\n负向：模糊")]))
        self.assertEqual(extract_quote_text(event), "海边\n\n负向：模糊")

    def test_truncates_overlong_body(self) -> None:
        event = _event("/画", quote=_Reply([_Plain("云" * 9000)]))
        self.assertEqual(len(extract_quote_text(event)), QUOTE_TEXT_MAX_CHARS)

    def test_returns_empty_without_quote(self) -> None:
        self.assertEqual(extract_quote_text(_event("/画")), "")
        self.assertEqual(extract_quote_text(None), "")


class QuoteTextAsCommandArgumentTest(unittest.TestCase):
    def test_generation_prompts_drop_display_mentions_and_preserve_text_and_controls(self) -> None:
        from astrbot_plugin_selfie_image.prompts.command_parser import extract_command_count, parse_prompt_options

        mentions = (
            "@小明(12345678)", "@小红（23456789）", "@Nice Name(34567890)",
            "[CQ:at,qq=12345678]", "[At:12345678]", "<@!12345678>",
            '<qqbot-at-user id="12345678" />', "@12345678",
        )
        for command in REFERENCE_IMAGE_COMMANDS:
            for mention in mentions:
                with self.subTest(command=command, mention=mention):
                    event = _event(f"/{command} {mention} -c 2 海边黄昏 {mention} --ar 2:3")
                    cleaned = extract_command_message(event, command, include_quote_text=True)
                    prompt, count = extract_command_count(cleaned, 100, allow_trailing=True)
                    self.assertEqual((parse_prompt_options(prompt), count), (("海边黄昏", "2:3", "自动"), 2))
                    self.assertIn(mention, event.message_str)

    def test_mentions_do_not_override_a_quoted_prompt_or_return_through_fallback(self) -> None:
        mention = "@小明(12345678)"
        for inline, expected in ((mention, "海边黄昏"), (f"{mention} -c 3", "海边黄昏 -c 3")):
            with self.subTest(inline=inline):
                event = _event(f"/合影 {inline}", quote=_Reply([], message_str="生图 海边黄昏 @小红（23456789）"))
                self.assertEqual(
                    extract_command_message(event, "合影", include_quote_text=True), expected,
                )
        self.assertEqual(extract_command_message(_event(f"/合影 {mention}"), "合影", mention, include_quote_text=True), "")
        self.assertEqual(extract_command_message(_event(""), "合影", f"{mention} 海边", include_quote_text=True), "海边")

    def test_prompt_mention_cleanup_keeps_literal_handles_addresses_and_parentheses(self) -> None:
        prompt = "招牌写 @artist，联系 art@example.com 和 help@studio.example (12345678)；衣服文字 @label(style)，(red dress:1.2)，第2人穿白衣"
        self.assertEqual(
            extract_command_message(_event(f"/生图 @小明(12345678) {prompt}"), "生图", include_quote_text=True), prompt,
        )

    def test_management_and_raw_command_extraction_keep_mentions(self) -> None:
        mention = "@小明(12345678)"
        self.assertEqual(extract_command_message(_event(f"/合影 {mention}"), "合影"), mention)
        self.assertEqual(extract_command_message(_event(f"/生图加白 {mention}"), "生图加白", include_quote_text=True), mention)

    def test_generation_quotes_strip_only_the_leading_command_token(self) -> None:
        for prefix in QUOTE_PROMPT_PREFIXES:
            for marker in ("", "/", "!", "！", "."):
                with self.subTest(prefix=prefix, marker=marker):
                    event = _event("/文生图", quote=_Reply([], message_str=f"{marker}{prefix.upper()} 海边黄昏"))
                    self.assertEqual(
                        extract_command_message(event, "文生图", include_quote_text=True), "海边黄昏",
                    )
                    self.assertTrue(extract_quote_text(event).endswith(" 海边黄昏"))

    def test_generation_quote_keeps_unseparated_text_and_long_unknown_heads(self) -> None:
        for text in ("自拍感照片", "看看窗外的雨", "奈良的夜景", "nailpolish portrait", "nai5style portrait", "文生图：海边", "自定义绘图 海边", "自定义绘图器 海边", "abcde 海边", "abcdef 海边", "abc", "abcd"):
            with self.subTest(text=text):
                event = _event("/画", quote=_Reply([], message_str=text))
                self.assertEqual(extract_command_message(event, "画", include_quote_text=True), text)

    def test_only_known_short_invocation_prefixes_are_removed(self) -> None:
        for prefix in ("绘", "奈", "abc", "abcd"):
            for marker in ("", "/", "!", "！", "."):
                for space in (" ", "  ", "\t", "\n", "\u3000"):
                    with self.subTest(prefix=prefix, marker=marker, space=space):
                        event = _event("/文生图 -c 3", quote=_Reply([], message_str=f"{marker}{prefix}{space}海边黄昏"))
                        self.assertEqual(
                            extract_command_message(event, "文生图", include_quote_text=True), "海边黄昏 -c 3",
                        )

    def test_arbitrary_short_quote_heads_are_prompt_content(self) -> None:
        for text in ("雪山 日出 远景", "a girl by the window", "12 一只猫"):
            with self.subTest(text=text):
                event = _event("/文生图", quote=_Reply([], message_str=text))
                self.assertEqual(extract_command_message(event, "文生图", include_quote_text=True), text)

    def test_prefix_cleanup_runs_once_and_leaves_the_remaining_words(self) -> None:
        for text, expected in (("海边 自拍 合影", "海边 自拍 合影"), ("a girl by the window", "a girl by the window"), ("看看COS 海边 黄昏", "海边 黄昏")):
            with self.subTest(text=text):
                event = _event("/画", quote=_Reply([], message_str=text))
                self.assertEqual(extract_command_message(event, "画", include_quote_text=True), expected)
                self.assertEqual(extract_quote_text(event), text)

    def test_controls_only_inline_uses_quote_and_current_options_win(self) -> None:
        from astrbot_plugin_selfie_image.prompts.command_parser import extract_command_count, parse_prompt_options

        for controls in ("-c 3", "-c3", "-c=3", "3", "3张"):
            with self.subTest(controls=controls):
                event = _event(f"/文生图 {controls} --ar 2:3 --res 2K", quote=_Reply([], message_str="奈 海边黄昏 -c 2 --ratio 1:1 --quality 4K"))
                merged = extract_command_message(event, "文生图", include_quote_text=True)
                prompt, count = extract_command_count(merged, 100, allow_trailing=True)
                prompt, aspect, resolution = parse_prompt_options(prompt)
                self.assertEqual((prompt, count, aspect, resolution), ("海边黄昏", 3, "2:3", "2K"))

    def test_controls_can_override_legacy_quoted_count_and_size_alias(self) -> None:
        from astrbot_plugin_selfie_image.prompts.command_parser import extract_command_count, parse_prompt_options

        event = _event("/看看COS -c 3 --size 2K", quote=_Reply([], message_str="看看COS 2旗袍 --resolution 4K"))
        merged = extract_command_message(event, "看看COS", include_quote_text=True)
        prompt, count = extract_command_count(merged, 100, allow_attached=True)
        prompt, _, resolution = parse_prompt_options(prompt)
        self.assertEqual((prompt, count, resolution), ("旗袍", 3, "2K"))

    def test_quote_options_survive_unrelated_current_controls(self) -> None:
        from astrbot_plugin_selfie_image.prompts.command_parser import extract_command_count, parse_prompt_options

        event = _event("/文生图 --ar 2:3", quote=_Reply([], message_str="/nai5 海边 -c 2 --res 4K"))
        merged = extract_command_message(event, "文生图", include_quote_text=True)
        prompt, count = extract_command_count(merged, 100, allow_trailing=True)
        self.assertEqual((parse_prompt_options(prompt), count), (("海边", "2:3", "4K"), 2))

    def test_template_controls_can_accompany_a_quoted_prompt(self) -> None:
        from astrbot_plugin_selfie_image.prompts.command_parser import extract_template_options

        event = _event("/画 --场景 海边", quote=_Reply([], message_str="生图 {角色}在{场景} --场景 夜店"))
        merged = extract_command_message(event, "画", include_quote_text=True)
        self.assertEqual(extract_template_options(merged), ("{角色}在{场景}", {"scene": "海边"}, False))

    def test_weighted_prompt_text_is_not_rewritten(self) -> None:
        text = "2girls, 1.5::profile::, {white dress}, -2::shadows::"
        event = _event("/文生图 -c 3", quote=_Reply([], message_str=f"奈 {text}"))
        self.assertEqual(extract_command_message(event, "文生图", include_quote_text=True), f"{text} -c 3")

    def test_inline_prompt_and_unknown_options_still_override_quote(self) -> None:
        for inline in ("夜景 -c 3", "--unknown value", "nai5 街景"):
            event = _event(f"/画 {inline}", quote=_Reply([], message_str="奈 海边"))
            self.assertEqual(extract_command_message(event, "画", include_quote_text=True), inline)

    def test_non_generation_quote_keeps_original_command_head(self) -> None:
        event = _event("/衣橱添加", quote=_Reply([], message_str="奈 海边"))
        self.assertEqual(extract_command_message(event, "衣橱添加", include_quote_text=True), "奈 海边")

    def test_parameter_only_request_without_usable_quote_keeps_parameters(self) -> None:
        for quote in (None, _Reply([_Image()]), _Reply([], message_str="文生图")):
            event = _event("/文生图 -c 3", quote=quote)
            self.assertEqual(extract_command_message(event, "文生图", include_quote_text=True), "-c 3")

    def test_bare_generation_command_uses_quoted_text(self) -> None:
        event = _event("/画", quote=_Reply([_Plain("海边黄昏的白色长裙")]))
        self.assertEqual(
            extract_command_message(event, ("画", "生图"), include_quote_text=True),
            "海边黄昏的白色长裙",
        )

    def test_inline_text_wins_over_quoted_text(self) -> None:
        event = _event("/画 雨夜霓虹", quote=_Reply([_Plain("海边黄昏")]))
        self.assertEqual(
            extract_command_message(event, ("画", "生图"), include_quote_text=True),
            "雨夜霓虹",
        )

    def test_image_only_quote_yields_no_prompt(self) -> None:
        event = _event("/画", quote=_Reply([_Image()]))
        self.assertEqual(
            extract_command_message(event, ("画", "生图"), include_quote_text=True), ""
        )

    def test_quote_is_ignored_by_default(self) -> None:
        """Task / model / preset commands must never read a quoted body."""
        event = _event("/生图取消", quote=_Reply([_Plain("3")]))
        self.assertEqual(extract_command_message(event, "生图取消"), "")

    def test_fallback_still_used_when_nothing_available(self) -> None:
        event = _event("/画")
        self.assertEqual(
            extract_command_message(event, ("画", "生图"), "默认提示词"), "默认提示词"
        )


if __name__ == "__main__":
    unittest.main()
