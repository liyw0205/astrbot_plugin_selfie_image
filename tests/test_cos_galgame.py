"""Check the approved Galgame costumes through catalog selection and prompts."""

import json
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import (
    COS_LOOK_SETS,
    build_cos_look_action,
    cos_query_has_series_constraint,
    get_cos_look_by_id,
    list_cos_look_sets,
    match_cos_look_sets,
    pick_cos_look_set,
)
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.webui.services import flatten_cos_pool_rows, paginate_catalog_rows


LOOKS_DIR = Path(__file__).resolve().parents[1] / "data" / "cos" / "looks"
SERIES_IDS = {
    "千恋万花": (
        "senren_yoshino_miko", "senren_mako_ninja",
        "senren_murasame_violet_wafuku", "senren_lena_blue_casual",
    ),
    "魔女的夜宴": (
        "sanoba_nene_witch", "sanoba_meguru_pink_vest",
        "sanoba_tsumugi_dark_suit", "sanoba_touko_white_school_knit",
    ),
    "星光咖啡馆与死神之蝶": (
        "stella_kanna_reaper", "stella_natsume_long_maid",
        "stella_nozomi_yellow_cafe", "stella_mei_sailor_school",
    ),
    "RIDDLE JOKER": (
        "riddle_ayase_red_cape", "riddle_nanami_agent_dress",
        "riddle_mayu_labcoat", "riddle_hazuki_school_uniform",
    ),
    "苍之彼方的四重奏": (
        "aokana_asuka_summer_uniform", "aokana_misaki_summer_uniform",
        "aokana_mashiro_dark_sailor", "aokana_rika_takafuji_uniform",
    ),
    "ATRI": ("atri_atri_white_sailor_coat", "atri_minamo_school_uniform"),
    "Summer Pockets": (
        "summer_shiroha_sailor_uniform", "summer_ao_sailor_uniform",
        "summer_kamome_navy_cape_dress", "summer_tsumugi_yellow_vest_uniform",
    ),
    "WHITE ALBUM2": ("wa2_setsuna_school_uniform", "wa2_kazusa_school_uniform"),
}
NEW_IDS = tuple(look_id for ids in SERIES_IDS.values() for look_id in ids)
SERIES_ALIASES = {
    "千恋万花": ("千恋＊万花", "千恋*万花", "Senren Banka"),
    "魔女的夜宴": ("サノバウィッチ", "Sabbat of the Witch", "Sanoba Witch"),
    "星光咖啡馆与死神之蝶": (
        "喫茶ステラと死神の蝶", "Cafe Stella",
        "Cafe Stella and the Reaper's Butterflies", "Café Stella and the Reaper's Butterflies",
    ),
    "RIDDLE JOKER": ("リドルジョーカー", "RiddleJoker", "RJ"),
    "苍之彼方的四重奏": ("蒼の彼方のフォーリズム", "Aokana", "あおかな"),
    "ATRI": ("ATRI -My Dear Moments-", "ATRI My Dear Moments"),
    "Summer Pockets": ("サマーポケッツ", "夏日口袋", "Summer Pockets REFLECTION BLUE"),
    "WHITE ALBUM2": ("WHITE ALBUM 2", "白色相簿2", "白色相簿 2", "WA2"),
}
CHARACTER_ALIASES = {
    "senren_yoshino_miko": ("芳乃", "朝武芳乃", "Yoshino Tomotake"),
    "senren_mako_ninja": ("茉子", "常陸茉子", "Mako Hitachi"),
    "senren_murasame_violet_wafuku": ("丛雨", "叢雨", "ムラサメ", "Murasame"),
    "senren_lena_blue_casual": ("蕾娜", "レナ・リヒテナウアー", "Lena Liechtenauer"),
    "sanoba_nene_witch": ("宁宁", "綾地寧々", "Nene Ayachi"),
    "sanoba_meguru_pink_vest": ("因幡巡", "因幡めぐる", "Meguru Inaba"),
    "sanoba_tsumugi_dark_suit": ("椎叶紬", "椎葉紬", "Tsumugi Shiiba"),
    "sanoba_touko_white_school_knit": ("户隐憧子", "戸隠憧子", "Touko Togakushi"),
    "stella_kanna_reaper": ("栞那", "明月栞那", "Kanna Akizuki"),
    "stella_natsume_long_maid": ("夏目", "四季ナツメ", "Natsume Shiki"),
    "stella_nozomi_yellow_cafe": ("墨染希", "Nozomi Sumizome"),
    "stella_mei_sailor_school": ("火打谷爱衣", "火打谷愛衣", "Mei Hiuchidani"),
    "riddle_ayase_red_cape": ("三司绫濑", "三司あやせ", "Ayase Mitsukasa"),
    "riddle_nanami_agent_dress": ("在原七海", "Nanami Arihara"),
    "riddle_mayu_labcoat": ("式部茉优", "式部茉優", "Mayu Shikibe"),
    "riddle_hazuki_school_uniform": ("二条院羽月", "Hazuki Nijouin"),
    "aokana_asuka_summer_uniform": ("仓科明日香", "倉科明日香", "Asuka Kurashina"),
    "aokana_misaki_summer_uniform": ("鸢泽美咲", "鳶沢みさき", "Misaki Tobisawa"),
    "aokana_mashiro_dark_sailor": ("有坂真白", "Mashiro Arisaka"),
    "aokana_rika_takafuji_uniform": ("市之濑莉佳", "市ノ瀬莉佳", "Rika Ichinose"),
    "atri_atri_white_sailor_coat": ("亚托莉", "アトリ"),
    "atri_minamo_school_uniform": ("神白水菜萌", "水菜萌", "Minamo Kamishiro"),
    "summer_shiroha_sailor_uniform": ("鸣濑白羽", "鳴瀬しろは", "Shiroha Naruse"),
    "summer_ao_sailor_uniform": ("空门苍", "空門蒼", "Ao Sorakado"),
    "summer_kamome_navy_cape_dress": ("久岛鸥", "久島鴎", "Kamome Kushima"),
    "summer_tsumugi_yellow_vest_uniform": ("紬·文德斯", "紬ヴェンダース", "Tsumugi Wenders"),
    "wa2_setsuna_school_uniform": ("小木曾雪菜", "小木曽雪菜", "Setsuna Ogiso"),
    "wa2_kazusa_school_uniform": ("冬马和纱", "冬馬かずさ", "Kazusa Touma"),
}


@pytest.mark.parametrize("series", SERIES_IDS)
def test_galgame_files_and_index_register_each_four_field_costume_once(series):
    index = json.loads((LOOKS_DIR / "index.json").read_text(encoding="utf-8"))
    entries = [entry for entry in index["files"] if entry["cos_type"] == series]
    assert len(entries) == 1
    entry = entries[0]
    payload = json.loads((LOOKS_DIR / entry["file"]).read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["cos_type"] == series
    assert len(payload["items"]) == entry["count"] == len(SERIES_IDS[series])
    assert tuple(item["id"] for item in payload["items"]) == SERIES_IDS[series]
    for item in payload["items"]:
        assert set(item) == {"id", "title", "cos_type", "prompt"}
        assert item["cos_type"] == series
        assert all(isinstance(value, str) and value.strip() for value in item.values())
        assert item["prompt"].startswith("以形象图中的人为COS主体")
        assert index["order"].count(item["id"]) == 1
        assert sum(look["id"] == item["id"] for look in COS_LOOK_SETS) == 1
    assert tuple(index["order"][-len(NEW_IDS):]) == NEW_IDS


@pytest.mark.parametrize("series", SERIES_IDS)
def test_galgame_series_aliases_and_random_selection_do_not_leave_the_series(series):
    expected = set(SERIES_IDS[series])
    for alias in (series, *SERIES_ALIASES[series]):
        assert {item["id"] for item in match_cos_look_sets(alias)} == expected, alias
        assert pick_cos_look_set(query=alias)["id"] in expected
        assert match_cos_look_sets(f"{alias} 原神") == []
        assert pick_cos_look_set(query=f"{alias} 西施") == {}


@pytest.mark.parametrize("look_id", NEW_IDS)
def test_galgame_character_names_and_full_titles_select_one_costume(look_id):
    look = get_cos_look_by_id(look_id)
    assert look
    for alias in (look["title"], *CHARACTER_ALIASES[look_id]):
        assert [item["id"] for item in match_cos_look_sets(alias)] == [look_id], alias
        assert [item["id"] for item in match_cos_look_sets(f"{look['cos_type']} {alias}")] == [look_id], alias


def test_atri_character_name_does_not_select_the_entire_series():
    assert [item["id"] for item in match_cos_look_sets("亚托莉")] == ["atri_atri_white_sailor_coat"]
    assert {item["id"] for item in match_cos_look_sets("ATRI")} == set(SERIES_IDS["ATRI"])
    assert match_cos_look_sets("ATRI 亚托莉 水菜萌") == []
    assert match_cos_look_sets("Summer Pockets 椎叶紬") == []


@pytest.mark.parametrize("camera", ["third", "first", "selfie"])
@pytest.mark.parametrize("look_id", NEW_IDS)
def test_galgame_outfit_survives_each_camera_without_replacing_the_subject(tmp_path, look_id, camera):
    look = get_cos_look_by_id(look_id)
    action = build_cos_look_action("冷白洗手台", force_id=look_id, camera=camera, has_refs=True)
    final = PersonaManager(str(tmp_path)).build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=True,
        has_external_reference=False,
    )
    assert f"【cos:{look_id}】" in final
    assert "【cos_scene:cool_washbasin】" in final
    assert final.count(look["prompt"].split("。", 1)[0]) == 1
    assert "保留本人脸型轮廓、五官比例" in final
    assert "COS 只改变服装、配饰、角色假发/发型和妆容" in final
    assert "用户提供的引用图片作为本次主角身份来源" in final


@pytest.mark.parametrize("series", ["Summer Pockets", "WHITE ALBUM2"])
def test_unverified_parts_are_omitted_without_prohibiting_model_completion(series):
    payload = json.loads((LOOKS_DIR / f"{series}.json").read_text(encoding="utf-8"))
    for item in payload["items"]:
        assert "佩戴" in item["prompt"]
        assert any(term in item["prompt"] for term in ("穿白色", "穿深蓝色"))
        for restriction in ("只还原已核", "不补写", "未经确认", "已可见", "未核", "待核"):
            assert restriction not in item["prompt"], item["id"]
        if series == "WHITE ALBUM2":
            assert "裙长" not in item["prompt"] and "鞋袜" not in item["prompt"]


@pytest.mark.parametrize("series", SERIES_IDS)
def test_galgame_dashboard_catalog_supports_series_search_and_pagination(series):
    catalog = list_cos_look_sets()
    expected = set(SERIES_IDS[series])
    looks = {item["id"]: item for item in catalog}
    assert expected <= looks.keys()
    for look_id in expected:
        assert looks[look_id]["series"] == series
        assert looks[look_id]["mode"] == "random"
        assert set(SERIES_ALIASES[series]) <= set(looks[look_id]["series_aliases"])
    rows = flatten_cos_pool_rows({"builtin": catalog, "custom": []})
    first = paginate_catalog_rows(rows, offset=0, limit=1, query=series, fields=("cos_type",))
    remaining = paginate_catalog_rows(rows, offset=1, limit=30, query=series, fields=("cos_type",))
    assert first["total"] == remaining["total"] == len(expected)
    assert len(first["items"]) == 1
    assert {item["id"] for item in [*first["items"], *remaining["items"]]} == expected


@pytest.mark.parametrize("query", ["Senren Banka", "Sanoba Witch", "Nene Ayachi", "wa2000", "matrix"])
def test_short_series_aliases_do_not_match_inside_unrelated_latin_words(query):
    expected = query in {"Senren Banka", "Sanoba Witch"}
    assert cos_query_has_series_constraint(query) is expected
    assert {item["cos_type"] for item in match_cos_look_sets(query)}.isdisjoint({"蔚蓝档案", "ATRI"})


def test_latin_series_shorthand_remains_usable_next_to_character_names():
    assert {item["cos_type"] for item in match_cos_look_sets("BA")} == {"蔚蓝档案"}
    assert [item["id"] for item in match_cos_look_sets("WA2 冬马和纱")] == ["wa2_kazusa_school_uniform"]
    assert [item["id"] for item in match_cos_look_sets("Senren Banka 芳乃")] == ["senren_yoshino_miko"]
    assert [item["id"] for item in match_cos_look_sets("Sanoba Witch Nene Ayachi")] == ["sanoba_nene_witch"]
    assert [item["id"] for item in match_cos_look_sets("Mei Terumi")] == ["naruto_mei_private_blue_slit_gown"]
