"""Style/source descriptions and NAI syntax without a live model call."""

import json

import pytest

from astrbot_plugin_selfie_image.generation.reverse_prompt import (
    MAX_PROMPT_LENGTH,
    parse_reverse_prompt_response,
    reverse_prompt_description,
    reverse_prompt_instruction,
    reverse_prompt_reply_parts,
    text_prompt_instruction,
)


def response(**changes):
    return json.dumps({
        "style": "动漫", "source_type": "动漫", "work": "葬送的芙莉莲", "character": "芙莉莲",
        "outfit": "银白双马尾，白色高领披衣与金色滚边，黑色长裤、棕色短靴",
        "prompt": "1girl, 1.2::white capelet, gold trim::, {silver hair}, [background], black pants",
        "negative_prompt": "lowres, bad anatomy, text, watermark", **changes,
    }, ensure_ascii=False)


def test_nai_preserves_weighted_groups_and_deduplicates_complete_tags():
    source = response(prompt="1girl, 1.2::white capelet, gold trim::, {silver hair}, [background], black pants, 1girl")
    result = parse_reverse_prompt_response(f"```json\n{source}\n```", nai=True)
    assert result["prompt"] == "1girl, 1.2::white capelet, gold trim::, {silver hair}, [background], black pants"
    assert result["negative_prompt"] == "lowres, bad anatomy, text, watermark"
    assert result["outfit"].endswith("棕色短靴")


@pytest.mark.parametrize("source_type,work,expected", [
    ("影视", "示例电影", "影视《示例电影》"),
    ("动漫", "示例动画", "动漫《示例动画》"),
    ("游戏", "示例游戏", "游戏《示例游戏》"),
    ("原创", "", "作品来源：原创"),
    ("未知", "猜测作品", "无法确认（不等同于原创）"),
    ("游戏", "", "无法确认（不等同于原创）"),
    ("unsupported", "猜测作品", "无法确认（不等同于原创）"),
])
def test_source_type_requires_a_work_and_unknown_is_not_original(source_type, work, expected):
    result = parse_reverse_prompt_response(response(source_type=source_type, work=work), nai=True)
    description = reverse_prompt_description(result)
    assert expected in description
    if result["source_type"] == "未知":
        assert "猜测作品" not in description and "芙莉莲" not in description


def test_landscape_has_no_invented_costume_or_character():
    result = parse_reverse_prompt_response(response(
        style="landscape", source_type="unknown", work="", character="", outfit="",
        prompt="scenery, mountain, river, sunset", negative_prompt="",
    ), nai=True)
    assert result["style"] == "风景" and result["outfit"] == "不适用"
    assert result["prompt"] == "scenery, mountain, river, sunset"
    assert result["negative_prompt"] == ""


def test_standard_json_keeps_descriptions_separate_from_the_chinese_prompt():
    result = parse_reverse_prompt_response(response(prompt="银发角色身穿白色高领短披衣，黑色长裤与棕色短靴。"))
    assert result["style"] == "动漫"
    assert result["source_type"] == "动漫" and result["work"] == "葬送的芙莉莲"
    assert result["character"] == "芙莉莲" and "金色滚边" in result["outfit"]
    assert result["prompt"] == "银发角色身穿白色高领短披衣，黑色长裤与棕色短靴。"
    assert "negative_prompt" not in result


@pytest.mark.parametrize("text", ["description", "```\n旧模型纯中文描述\n```"])
def test_standard_legacy_plain_response_remains_compatible(text):
    assert parse_reverse_prompt_response(text) == text.replace("```\n", "").replace("\n```", "")


@pytest.mark.parametrize("text", [
    "I cannot describe this image.", "{}", "[]", '{"ok":false,"prompt":"1girl"}',
    response(prompt=""), response(prompt=["1girl"]), response(prompt="少女，白裙"),
    response(prompt="1girl, (white dress:1.2)"), response(prompt="1girl, <lora:example:1>"),
    response(negative_prompt=["bad hands"]), response(negative_prompt="模糊"),
    response(prompt="x" * (MAX_PROMPT_LENGTH + 1)), response(negative_prompt="x" * (MAX_PROMPT_LENGTH + 1)),
    "x" * (MAX_PROMPT_LENGTH * 4 + 1),
])
def test_nai_rejects_invalid_model_output_instead_of_returning_it_as_tags(text):
    with pytest.raises(ValueError):
        parse_reverse_prompt_response(text, nai=True)


def test_instructions_keep_visible_details_and_distinct_nai_syntax():
    instruction = reverse_prompt_instruction(nai=True)
    for term in ("COS 池", "材质", "剪裁", "层次", "袜类", "鞋靴", "配饰", "遮挡", "不把无法识别当作原创", "1.2::tag::", "negative_prompt"):
        assert term in instruction


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_instructions_require_standalone_detailed_prompt_not_just_metadata(nai):
    instruction = reverse_prompt_instruction(nai=nai)
    for term in (
        "prompt 是主要产出", "先组织完整的 prompt", "不能只在 outfit 中写细节",
        "不能用服装类型或风格名称代替具体描述", "衣装分层", "扣件", "袜鞋", "穿着关系",
        "躯干朝向", "手脚位置", "支撑或接触关系", "裁切范围", "主体与背景的位置关系",
        "光照方向", "明暗分布", "主要配色", "不补写被遮挡的肢体",
        "不为增加篇幅或标签数量编造细节",
    ):
        assert term in instruction
    assert instruction.index("prompt（") < instruction.index("outfit（")


def test_standard_reverse_instructions_prefer_reconstruction_over_brief_caption():
    instruction = reverse_prompt_instruction()
    assert "不是几句图片简介" in instruction
    assert "将上述可见细节自然融入中文正文" in instruction
    assert "不要在正文中输出编号、免责声明或说明字段标题" in instruction
    assert "这不表示省略已确认的作品名、角色名和服饰细节" in instruction
    assert "不要在正文中重复编号、来源判断" not in instruction
    assert "negative_prompt" not in instruction


def test_nai_reverse_instructions_keep_tags_concise_without_simplifying_detail():
    instruction = reverse_prompt_instruction(nai=True)
    assert "单个标签简洁不等于整体细节少" in instruction
    assert "将 outfit 中已确认的细节逐项转换为英文标签" in instruction
    assert "不要把中文说明直接拼进标签" in instruction


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("text_only", [False, True])
def test_prompt_instructions_require_confirmed_identity_and_detail_in_positive_prompt(nai, text_only):
    instruction = (
        text_prompt_instruction("已知作品与角色，披肩长发，帽尾小绒球", nai=nai)
        if text_only else reverse_prompt_instruction(nai=nai)
    )
    assert "已确认的作品名和角色名必须写入正向 prompt" in instruction
    assert "不能只填 work、character" in instruction
    assert "不能用少女、人物或服装类型代替已确认的角色名" in instruction
    for term in ("发长", "刘海", "末端装饰", "字段一致性自检", "style、work、character、outfit", "遗漏时补齐 prompt"):
        assert term in instruction
    assert "自检仅在本次输出前完成" in instruction
    assert "不输出检查过程" in instruction
    assert "本次要求明确排除的内容不补回" in instruction
    assert "未知、无法确认、被裁切或遮挡的部分不补写" in instruction
    if nai:
        assert "作品与角色采用可靠的英文名或罗马字标签" in instruction
        assert "不把中文说明拼进标签" in instruction


@pytest.mark.parametrize("nai", [False, True])
def test_identity_and_detail_self_check_runs_after_custom_requirements(nai):
    requirements = "只描述帽子，不写作品或角色名"
    instruction = reverse_prompt_instruction(nai=nai, requirements=requirements)
    assert instruction.index(requirements) < instruction.index("字段一致性自检")
    assert "本次要求明确排除的内容不补回" in instruction


@pytest.mark.parametrize("nai", [False, True])
def test_detailed_prompt_survives_parsing_and_reply_without_summary_or_truncation(nai):
    if nai:
        prompt = ", ".join(f"visible_detail_{index}" for index in range(200))
        prompt += ", 1.2::white collar, gold trim::, mary janes"
    else:
        prompt = "深蓝色长卷发，白色蕾丝发箍，宝石蝴蝶结领结，白色拼接前襟与黑色排扣，袖口金色纹样。" * 70
        prompt += "白色花边短袜，带横跨带和金属扣的玛丽珍粗跟鞋，侧光照亮鞋面。"
    assert 1000 < len(prompt) < MAX_PROMPT_LENGTH
    result = parse_reverse_prompt_response(response(prompt=prompt), nai=nai)
    assert result["prompt"] == prompt
    record = {
        "image_code": "PZ43RE", "prompt_format": "nai" if nai else "plain",
        "prompt": result["prompt"], "prompt_details": result,
        "negative_prompt": result.get("negative_prompt", ""),
    }
    label, prompts = reverse_prompt_reply_parts(record)
    assert "反推编号：PZ43RE" in label
    assert prompt not in label
    assert prompts[0] == prompt
    if nai:
        assert prompts[1] == "lowres, bad anatomy, text, watermark"


@pytest.mark.parametrize("negative", ["lowres, bad anatomy, text, watermark", ""])
def test_nai_reply_keeps_both_copyable_prompts_with_the_numbered_metadata(negative):
    details = parse_reverse_prompt_response(response(negative_prompt=negative), nai=True)
    record = {
        "image_code": "X88HHD", "prompt_format": "nai", "prompt_details": details,
        "prompt": details["prompt"], "negative_prompt": details["negative_prompt"],
    }
    label, prompts = reverse_prompt_reply_parts(record)
    assert prompts == ((details["prompt"], negative) if negative else (details["prompt"],))
    assert "反推编号：X88HHD" in label
    assert "非原始提示词" in label
    notice = "以下依次为正向、负向提示词。" if negative else "负向为空"
    assert notice in label


@pytest.mark.parametrize("legacy", [False, True])
def test_plain_reply_moves_all_description_fields_to_the_numbered_message(legacy):
    prompt = "银发角色身穿白色披衣。\n提示词：这是正文中的原有文字。"
    fields = {
        "style": "动漫", "source_type": "动漫", "work": "葬送的芙莉莲", "character": "芙莉莲",
        "outfit": "白色高领披衣与金色滚边\n黑色长裤、棕色短靴",
    }
    description = reverse_prompt_description(fields)
    record = {"image_code": "X88HHD", "prompt": prompt}
    if legacy:
        record["prompt"] = description + "\n\n提示词：\n" + prompt
    else:
        record["prompt_details"] = fields
    label, prompts = reverse_prompt_reply_parts(record)
    assert description in label
    assert "反推编号：X88HHD" in label
    assert prompts == (prompt,)


def test_unstructured_legacy_prompt_is_not_split_on_incidental_prompt_labels():
    prompt = "原图中的文字：\n\n提示词：\n保持这段正文，不要拆开。"
    label, prompts = reverse_prompt_reply_parts({"image_code": "X88HHD", "prompt": prompt})
    assert label == "反推编号：X88HHD\nLLM 反推结果，非原始提示词。"
    assert prompts == (prompt,)
