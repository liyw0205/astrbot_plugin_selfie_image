"""Prompt builders and intent checks for selfie-style image commands."""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from typing import Iterable, List, Tuple

from ..cos.cos_looks_loader import COS_JSON_REAR_HAIR_REQUEST_TERMS
from ..features.persona import (
    APPEARANCE_TYPE_LABELS,
    appearance_type_output_instruction,
    current_period,
    extra_overrides_outfit,
    has_explicit_work_request,
    group_style_lines,
)
from ..features.action_intent import (
    HANDHELD_CAMERA_RE,
    ActionCameraIntent,
    classify_action_camera_intent,
    is_positive_request_match,
)
from .group_prompt_pool import (
    GROUP_COMPOSITIONS, GROUP_COMPOSITIONS_BY_ID, GROUP_EXPLICIT_COMPOSITIONS,
    group_outfit_prompt,
)
from .prompt_templates import explicit_selfie_action_mode, has_explicit_gaze_request, resolve_appearance_type


SELFIE_SHOT_POOL = (
    ("arm_half", 3),
    ("mirror_half", 2),
    ("mirror_full", 2),
    ("window_side", 2),
    ("desk_sit", 2),
    ("sofa_casual", 2),
    ("high_angle", 1),
    ("close_portrait", 1),
    ("back_three_quarter", 2),
    ("side_profile", 1),
)

SELFIE_SHOT_LINES = {
    "arm_half": "手机自拍臂中近景：手臂自然伸向镜头，头部到腰线入镜，上衣版型与搭配层次清楚，表情松弛。",
    "timer_half": "画外固定机位定时自拍：手机与支架均留在画面外，主角不持机、不伸手臂向镜头；竖屏半身构图，头部到腰部入镜，手势在胸前完整呈现，手部比例自然。",
    "mirror_half": "镜前中近景自拍：头部到胯部上方入镜，手机不挡住主要服装，展示今日穿搭的上下层次。",
    "mirror_full": "全身镜前穿搭自拍：头部、上衣、下装和鞋履完整入镜，手机自然持握且不遮挡衣服，人物与倒影比例一致。",
    "window_side": "窗边侧光自拍：身体略侧，头部到腰线入镜，衣服层次清楚。",
    "desk_sit": "书桌前坐姿自拍：略俯视中近景，头部到腰部入镜，可自然扶桌沿，今日上衣和配饰清晰。",
    "sofa_casual": "沙发上随手自拍：靠垫只在背景边缘，头部到腰线入镜，穿搭不被抱枕遮挡，姿态放松。",
    "high_angle": "稍高机位自拍：镜头略高于眼，轻微向下拍到腰线，不要过度俯拍变形。",
    "close_portrait": "近景胸像自拍：脸与肩为主，五官清晰，浅景深。",
    "back_view": "竖屏半身中近景的纯背面自拍构图，主角背对镜头，肩胯和头部朝向一致，不回头、不回眸、不扭颈，不要求露出正脸；双手按当前小动作自然配合，不强制垂放，不凭空增加栏杆或道具。",
    "back_three_quarter": "竖屏半身中近景的背后三分之四自拍构图，镜头同时看到后背和一侧肩胯；头部顺着身体方向，不回头硬露正脸，双手按当前小动作自然配合，不凭空增加栏杆或道具。",
    "back_lookback": "背面或侧后方自拍构图，身体保持背向镜头，按用户要求略微回头，肩颈连贯，只呈现自然可见的侧脸；不为露出完整正脸过度扭颈，双手继续完成用户指定动作，景别与画幅按用户要求。",
    "activity": "画外固定机位活动自拍：手机和支架留在画面外，人物不持机、不伸持机手臂；机位方向按用户要求，用户未指定景别时采用中景或更宽取景，指定景别仅在能完整容纳动作与支撑关系时沿用，否则使用满足动作的最小有效取景，不用脸部或胸像近景截断动作；双手用于完成指定活动。",
    "pose": "竖屏姿势主体自拍中近景：按用户指定自拍方式取景；手部空闲时允许一只手自然持机，若双手均需动作则设备留在画外；画面涵盖坐卧、跪姿或下蹲所需的身体范围与支撑接触，不用胸像近景裁掉姿势，不为持机改变动作。",
    "side_profile": "竖屏侧身半身中近景自拍，身体和头部自然朝向同一侧，肩胯约四十五度侧向镜头，不回头硬露正脸，颈部和肩线保持自然。",
}

SELFIE_GESTURES = (
    "嘴角轻微笑意",
    "一只手整理发丝或衣领",
    "托腮听人说话的轻松感",
    "一只手比很小的 OK 手势",
    "双手捧杯刚抬眼",
    "刚坐好整理袖口",
    "重心落在一条腿上，肩膀自然放松",
    "手指轻碰耳侧，侧头听人说话",
    "双手自然交叠在身前，动作停住",
    "一侧手肘轻轻收在腰侧，视线自然停留",
    "抬手把发尾拢到肩后，另一只手放松",
    "下巴微收，手臂自然垂落",
)

_DAILY_GESTURE_POOLS = {
    "support": (
        "一手轻扶场景已有的支撑物，另一手自然整理衣摆，身体保持当前朝向",
        "手肘轻搭在场景已有的支撑边缘，头部转向光线方向，肩背放松",
        "手指轻扶支撑处，重心落在一条腿上，动作自然停住",
    ),
    "drink": (
        "单手轻扶杯身，视线从杯沿自然抬起",
        "双手捧着杯子，手指自然收拢，肩膀放松",
        "放下杯子后手指轻搭在杯沿旁，微微侧头",
    ),
    "reading": (
        "低头翻页后手指压住书页，肩背自然放松",
        "合上书时指尖夹住书签，抬眼看向光落下的方向",
        "手肘轻靠桌面，笔尖停在刚写完的一行旁",
    ),
    "meal": (
        "坐在桌边自然用餐，一只手轻扶餐具，另一只手放松",
        "用餐后把餐巾或手边小物整理好，肩背放松",
        "端起杯子抿一口，随后把杯子放回桌面",
    ),
    "grooming": (
        "抬手把发丝拢到耳后，另一只手整理衣领",
        "手指轻碰耳饰，随后低头整理袖口",
        "低头理顺衣摆，重心落在一条腿上",
    ),
    "walking": (
        "迈步后自然停住，一脚在前，手臂随步伐放松",
        "脚步放缓，侧头看向光线方向，肩膀不耸起",
        "走到画面边缘时停步，一手轻碰随身衣物或包带",
    ),
    "seated": (
        "坐稳后一手搭在膝上，另一手轻托脸侧",
        "身体微微前倾，前臂搭在桌边，视线沿活动方向停留",
        "靠回椅背，双手自然放在身前，肩膀放松",
    ),
    "standing": (
        "双脚自然错开，重心落在一条腿上，手指轻碰耳侧",
        "肩膀微侧，双手在身前自然交叠，动作停住",
        "抬手整理发尾，另一只手自然垂落",
    ),
}

SELFIE_CANDID_FINISHES = (
    "手机自动曝光略偏亮，局部高光稍微发白，但脸和服装颜色仍清楚",
    "取景没有完全居中，画框有一点点歪，保留普通人临时举手机的感觉",
    "轻微手持抖动只落在画面边缘，眼睛、脸部和穿搭主体保持清晰",
    "前置镜头白平衡稍偏冷，暗部有一点细颗粒，不加明显滤镜",
)

SELFIE_MIRROR_FINISHES = (
    "镜中取景略偏一侧，留白不太均匀，但人物和衣服轮廓完整",
    "手机直出色彩稍淡，室内光线不完全均匀，穿搭细节仍清楚可辨",
)

THIRD_PERSON_SHOT_POOL = (
    ("half_front", 3),
    ("three_quarter", 3),
    ("env_mid", 2),
    ("walk_candid", 1),
    ("close_smile", 2),
    ("low_over", 1),
    ("lean_wall", 2),
    ("back_three_quarter", 2),
    ("side_profile", 1),
)

THIRD_PERSON_SHOT_LINES = {
    "half_front": "竖屏正面半身平视他拍，头部到腰线入镜。",
    "three_quarter": "竖屏三分之四侧身他拍，头部到大腿上段入镜；头部顺着身体方向自然转向，不做突然回头动作。",
    "env_mid": "竖屏中远景环境人像：人物从头到鞋完整入镜，周围场景清楚，AI 仍是主体。",
    "walk_candid": "竖屏走路抓拍，侧前方取景，头部到膝上入镜，步伐自然。",
    "close_smile": "竖屏近景胸像：脸与肩，浅景深，五官清晰。",
    "low_over": "竖屏轻微低机位侧前方半身他拍，头部到腰线入镜；头颈保持自然，不做过肩回望，不要过度仰拍变形。",
    "lean_wall": "竖屏靠墙他拍，头部到大腿上段入镜，肩背轻靠场景已有支撑面，双手自然。",
    "back_view": "竖屏半身中近景的纯背面他拍构图，人物背对镜头，肩胯和头部朝向一致，不回头、不回眸、不扭颈；双手按动作自然配合，不强制垂放或凭空增加道具。",
    "back_three_quarter": "竖屏半身中近景的背后三分之四他拍构图，镜头同时看到后背和一侧肩胯；头部顺着身体方向，不回头硬露正脸，双手按动作自然配合，不凭空增加栏杆或道具。",
    "back_lookback": "背面或侧后方他拍构图，身体保持背向镜头，按用户要求略微回头，肩颈连贯，只呈现自然可见的侧脸；不为露出完整正脸过度扭颈，双手继续完成用户指定动作，景别与画幅按用户要求。",
    "activity": "机位方向按用户要求，景别仅在能容纳动作与支撑关系时沿用用户指定，否则使用满足活动的最小有效取景；为相关器材留出自然空间，双手用于完成活动，不额外加入持机或无关摆拍动作。",
    "pose": "稳定画外机位的姿势主体中近景：完整容纳坐卧、跪姿或下蹲姿势及其支撑接触，不用胸像近景裁掉动作；不额外加入道具或摆拍动作。",
    "side_profile": "竖屏半身中近景的纯侧身他拍，身体、肩线和面部朝向一致，呈自然侧面轮廓，不回头、不为露正脸扭转脖子。",
}

THIRD_PERSON_ACTIONS = (
    "端着杯子刚抬眼",
    "托腮听人说话",
    "整理袖口或发丝",
    "翻书停顿抬头",
    "双手插兜靠站",
    "拎袋子自然侧身停步",
    "刚坐下整理衣角",
    "整理衣领后自然停留",
)

THIRD_PERSON_SIDE_ACTIONS = (
    "端杯自然停留，视线顺着身体方向",
    "整理袖口或发丝，不转头看镜头",
    "翻书继续阅读，肩线保持侧向",
    "靠墙放松站立，手臂自然下垂",
    "行走中自然停步，头部顺着行进方向",
)

SELFIE_ENVIRONMENT_TERMS = (
    "窗边", "窗前", "窗户旁", "书桌", "桌前", "阳台", "镜前", "沙发", "床边",
    "床沿", "椅子", "座位", "栏杆", "护栏", "门框", "墙边", "窗台", "窗框", "立柱",
    "咖啡馆", "咖啡店", "咖啡厅", "街边", "树荫", "书店", "夜灯房间", "厨房",
    "卧室", "客厅", "室内", "室外", "街道", "雨夜", "霓虹", "海边", "沙滩",
    "校园", "教室", "走廊", "车站", "雪地", "樱花", "河边", "天台", "屋顶",
    "楼梯", "浴室", "温泉", "舞台", "草地", "花丛", "竹林", "和室", "地毯",
    "场景不变", "背景不变", "保持场景", "保持背景",
)

SELFIE_LIGHT_TERMS = (
    "光线", "灯光", "日光", "阳光", "窗光", "逆光", "侧光", "柔光", "暖光",
    "冷光", "闪光灯", "过曝", "阴天", "昏暗", "霓虹",
)


def _requested_staging_orientation(text: str) -> str:
    compact = re.sub(r"\s+", "", str(text or ""))
    if any(_has_positive_staging_term(compact, term) for term in COS_JSON_REAR_HAIR_REQUEST_TERMS):
        return "back_three_quarter"
    if any(
        _has_positive_staging_term(compact, term)
        for term in (
            "背后三分之四", "背后三分之三", "背面侧身", "背身侧身", "背身侧面",
            "背面偏侧", "背侧", "侧后方背身",
        )
    ):
        return "back_three_quarter"
    if any(
        _has_positive_staging_term(compact, term)
        for term in (
            "背对镜头", "背向镜头", "背影", "背身", "背面", "背面合影", "背面构图",
        )
    ):
        return "back"
    if any(_has_positive_staging_term(compact, term) for term in ("侧身", "侧面", "侧后方", "侧前方")):
        return "side"
    return ""


def _has_explicit_lookback(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    return any(
        _has_positive_staging_term(compact, term) for term in ("回头", "回眸", "回望", "转头看")
    )


def _requested_heart_pose(text: str) -> str:
    """Return an explicit heart-hand pose without treating negated requests as intent."""
    compact = re.sub(r"\s+", "", str(text or ""))
    heart_pattern = re.compile(r"比心|比(?:一|个|一个)?心|(?:爱心|心形)(?:手势)?|手势爱心")
    negation_pattern = re.compile(
        r"不要|不需要|不必|不想|不允许|不能|不会|不可|别|避免|禁止|拒绝"
    )
    for match in heart_pattern.finditer(compact):
        clause_start = max(
            (compact.rfind(mark, 0, match.start()) for mark in "，,。；;！!？?\n"),
            default=-1,
        ) + 1
        context = compact[clause_start : match.start()]
        context = re.split(r"改成|改为|换成|改用|而是|不过|但是", context)[-1]
        if negation_pattern.search(context):
            continue
        if re.search(r"双手|两手|两只手", context):
            return "double"
        if re.search(r"单手|一只手|一手|手指", context):
            return "single"
        return random.choice(("single", "double"))
    return ""


def _has_explicit_action_override(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    terms = (
        "站立", "站着", "坐姿", "坐着", "坐在", "床沿", "跪坐", "跪姿", "躺下", "侧躺", "趴着",
        "行走", "走路", "散步", "奔跑", "跳跃", "托腮", "比心", "双手举起",
        "整理发丝", "整理袖口", "拿着", "端杯", "端着", "手持", "捧着", "抱着", "倚靠", "靠墙",
        "回头", "回眸", "回望", "转头", "弯腰", "前倾", "俯身", "伸手", "抬手", "举手",
        "叉腰", "插兜", "蹲下", "蹲着", "躺着",
    )
    intent = classify_action_camera_intent(
        text,
        is_work=has_explicit_work_request(text),
    )
    return intent.is_activity or intent.needs_action_framing or any(
        _has_positive_staging_term(compact, term) for term in terms
    )


def _has_positive_staging_term(text: str, term: str) -> bool:
    start = 0
    while True:
        index = text.find(term, start)
        if index < 0:
            return False
        prefix = text[max(0, index - 16) : index]
        if not re.search(
            r"(?:不要|不需要|不必|不想|不允许|不能|不会|不可|别|不|避免|禁止|拒绝)"
            r"(?:再|去|在|用|选择|采用|进行|继续|略微|稍微|轻轻|微微|自然)*$",
            prefix,
        ):
            return True
        start = index + len(term)


def _has_explicit_staging_scene(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    if "场景随机" in compact or "背景随机" in compact:
        return False
    intent = classify_action_camera_intent(text, is_work=has_explicit_work_request(text))
    return intent.explicit_scene or intent.needs_action_framing or any(
        _has_positive_staging_term(compact, term) for term in SELFIE_ENVIRONMENT_TERMS
    )


def _compatible_camera_request(text: str, intent: ActionCameraIntent) -> str:
    """Keep the selfie request while removing a handheld camera that conflicts with the action."""
    if not intent.requires_offscreen_camera:
        return text
    value = str(text or "")
    for match in reversed(list(HANDHELD_CAMERA_RE.finditer(value))):
        if is_positive_request_match(value, match):
            value = value[:match.start()] + "自拍成片" + value[match.end():]
    return value


def _has_explicit_staging_light(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    return any(_has_positive_staging_term(compact, term) for term in SELFIE_LIGHT_TERMS)


def _scene_contains(scene: str, *terms: str) -> bool:
    compact = re.sub(r"\s+", "", str(scene or "")).lower()
    return any(term.lower() in compact for term in terms)


def _event_context_tags(
    scene: str = "",
    action: str = "",
    tags: Iterable[str] = (),
) -> set[str]:
    """Normalize schedule metadata so one event controls one coherent shot."""
    text = f"{scene} {action}"
    compact = re.sub(r"\s+", "", text)
    action_compact = re.sub(r"\s+", "", str(action or ""))
    result = {str(item).strip().lower() for item in tags if str(item).strip()}
    if result.intersection({"back_orientation", "back_pose", "supports_back_pose"}):
        result.add("back_orientation")
    if result.intersection({"side_orientation", "side_pose", "supports_side_pose"}):
        result.add("side_orientation")
    if any(token in text for token in ("家中", "室内", "卧室", "客厅", "书店", "咖啡馆", "剧院", "温室", "餐廊", "厨房")):
        result.add("indoor")
    if any(token in text for token in ("天台", "河岸", "街", "海", "码头", "公园", "露台", "步道", "户外", "城市")):
        result.add("outdoor")
    if any(token in text for token in ("坐", "椅", "沙发", "桌", "床沿", "靠坐")):
        result.add("seated")
    if any(token in text for token in ("走", "步道", "经过", "散步", "行走")):
        result.add("walking")
    if any(token in text for token in ("栏杆", "窗台", "门框", "墙边", "靠墙", "立柱")):
        result.add("needs_support")
    if any(token in action_compact for token in ("背对镜头", "背向镜头", "背身", "背面", "背影", "服装后侧", "背部朝")):
        result.add("back_orientation")
    elif any(token in action_compact for token in ("侧身", "侧面", "侧后方", "侧前方", "身体微侧", "身体朝向一侧")):
        result.add("side_orientation")
    return result


def _scene_has_support(scene: str) -> bool:
    return _scene_contains(scene, "栏杆", "窗台", "门框", "窗框", "靠墙", "墙边", "立柱", "护栏", "wall", "door")


def _scene_supports_shot(scene: str, shot: str) -> bool:
    """Keep a randomly selected shot grounded in the selected environment."""
    if shot in {"back_view", "back_three_quarter", "back_lookback", "side_profile"} and _scene_contains(scene, "镜前", "镜面", "镜子", "mirror"):
        return False
    if shot in {"mirror_half", "mirror_full"}:
        return _scene_contains(scene, "镜", "mirror")
    if shot == "window_side":
        return _scene_contains(scene, "窗", "window", "阳台")
    if shot == "desk_sit":
        return _scene_contains(scene, "桌", "书桌", "table", "咖啡馆", "咖啡店")
    if shot == "sofa_casual":
        return _scene_contains(scene, "沙发", "床", "榻", "sofa", "bed")
    if shot == "lean_wall":
        return _scene_contains(scene, "墙", "门框", "窗框", "立柱", "wall", "door")
    if shot == "walk_candid":
        return _scene_contains(
            scene,
            "街", "树荫", "校园", "走廊", "车站", "海边", "沙滩", "河边",
            "天台", "屋顶", "楼梯", "草地", "花丛", "竹林", "street", "park",
        )
    if shot in {"mirror_half", "mirror_full", "window_side", "desk_sit", "sofa_casual", "lean_wall", "walk_candid"}:
        return False
    return True


def _work_staging_hints(text: str) -> tuple[str, str]:
    if not has_explicit_work_request(text):
        return "", ""
    compact = re.sub(r"\s+", "", str(text or "")).lower()
    home_work = bool(
        re.search(r"(?:在家|居家)(?:远程)?(?:办公|工作)|远程(?:办公|工作)|线上(?:办公|工作)|"
                  r"workingfromhome|workingathome|workfromhome|remote(?:work|office)|athome", compact)
    )
    meeting = any(
        token in compact
        for token in ("开会", "会议", "参加会议", "参与会议", "meeting")
    )
    workplace = any(
        token in compact
        for token in ("办公室", "办公桌", "工位", "公司", "写字楼", "office", "workplace", "workstation")
    )
    other_scene = any(
        token in compact
        for token in (
            "咖啡馆", "咖啡店", "书店", "图书馆", "卧室", "客厅", "厨房", "阳台", "海边", "公园", "街边",
            "cafe", "coffeeshop", "bookstore", "library", "bedroom", "livingroom", "kitchen", "balcony", "beach", "park",
        )
    )

    if home_work:
        scene = "居家书桌工位"
    elif meeting and (workplace or not other_scene):
        scene = "办公室会议桌旁"
    elif workplace or not other_scene:
        scene = "办公室工位"
    else:
        scene = ""

    if meeting:
        action = "自然参与会议并查看手边的会议资料"
    elif any(token in compact for token in ("写代码", "敲代码", "coding", "敲键盘", "typing")):
        action = "专注敲键盘处理工作，视线自然落在电脑屏幕上"
    elif any(token in compact for token in ("站着", "站立", "站在")):
        action = (
            "站在工位旁专注处理工作，视线自然落在手头资料上"
            if scene else "站着专注处理工作，视线自然落在手头资料上"
        )
    elif any(token in compact for token in ("坐着", "坐在", "坐姿")):
        action = (
            "坐在工位前专注处理工作，视线自然落在电脑屏幕或手头资料上"
            if scene else "坐着专注处理工作，视线自然落在电脑屏幕或手头资料上"
        )
    else:
        action = (
            "在工位前专注处理工作，视线自然落在电脑屏幕或手头资料上"
            if scene else "专注处理工作，视线自然落在电脑屏幕或手头资料上"
        )
    return scene, action


def _pick_staging_scene(scenes: List[str], orientation: str = "", shot: str = "") -> str:
    compatible = [scene for scene in scenes if not shot or _scene_supports_shot(scene, shot)]
    if orientation in {"back", "back_three_quarter"}:
        compatible = [scene for scene in compatible if "镜" not in scene]
    return random.choice(compatible or scenes)


def _shots_supported_by_scenes(
    shot_pool: List[Tuple[str, int]],
    scenes: List[str],
    explicit_scene_text: str = "",
) -> List[Tuple[str, int]]:
    source = [explicit_scene_text] if explicit_scene_text else list(scenes)
    compatible = [
        item for item in shot_pool
        if any(_scene_supports_shot(scene, item[0]) for scene in source)
    ]
    if compatible:
        return compatible
    if source:
        generic_shots = {
            "arm_half", "high_angle", "close_portrait", "half_front",
            "three_quarter", "env_mid", "close_smile", "low_over",
            "back_view", "back_three_quarter", "side_profile",
        }
        return [item for item in shot_pool if item[0] in generic_shots] or shot_pool
    return shot_pool


def _event_shot_pool(
    shot_pool: List[Tuple[str, int]],
    *,
    scene: str = "",
    action: str = "",
    tags: Iterable[str] = (),
) -> List[Tuple[str, int]]:
    """Restrict a daily event's random camera to its declared orientation."""
    context = _event_context_tags(scene, action, tags)
    if "back_orientation" in context:
        selected = [item for item in shot_pool if item[0] == "back_three_quarter"]
        if selected:
            return selected
        if any(item[0] == "back_view" for item in shot_pool):
            return [item for item in shot_pool if item[0] == "back_view"]
        return [("back_three_quarter", 1)]
    if "side_orientation" in context:
        selected = [item for item in shot_pool if item[0] == "side_profile"]
        return selected or shot_pool
    return shot_pool


def _daily_action_compatible(action: str, scene: str, shot: str) -> bool:
    """Reject actions that contradict the selected camera or available prop."""
    compact = re.sub(r"\s+", "", str(action or ""))
    if not compact:
        return False
    if shot in {"back_view", "back_three_quarter"} and any(token in compact for token in ("回头", "回眸", "回望", "看向镜头", "抬眼", "露出正脸")):
        return False
    if shot == "side_profile" and any(token in compact for token in ("背对", "背向", "正面看向镜头", "回头", "回眸", "回望", "看向镜头")):
        return False
    if any(token in compact for token in ("栏杆", "窗台", "门框", "靠墙", "搭在墙")) and not _scene_has_support(scene):
        return False
    if any(token in compact for token in ("杯", "饮品", "咖啡")) and not _scene_contains(scene, "杯", "咖啡", "厨房", "桌"):
        return False
    if any(token in compact for token in ("翻书", "书页", "书本")) and not _scene_contains(scene, "书", "阅读", "桌"):
        return False
    if any(token in compact for token in ("坐在床", "床沿", "坐在椅", "椅子", "沙发上", "座位边")) and not _scene_contains(
        scene, "床", "椅", "沙发", "座位", "bed", "chair", "sofa",
    ):
        return False
    if shot == "walk_candid" and any(token in compact for token in ("坐", "床", "沙发", "桌前")):
        return False
    if shot in {"desk_sit", "sofa_casual"} and any(token in compact for token in ("行走", "走过", "步道")):
        return False
    return True


def _daily_gesture_variants(action: str, scene: str, shot: str, *, selfie: bool) -> List[str]:
    """Turn one schedule pose into a small compatible pool instead of a fixed line."""
    compact = re.sub(r"\s+", "", str(action or ""))
    if not compact:
        return []
    if any(
        token in compact
        for token in ("栏杆", "窗台", "门框", "扶手", "扶住", "轻扶", "搭在", "靠墙", "靠坐", "倚靠", "靠在")
    ):
        key = "support"
    elif any(token in compact for token in ("书", "笔记", "书签", "地图", "唱片", "目录")):
        key = "reading"
    elif any(token in compact for token in ("用餐", "早餐", "午餐", "晚餐", "茶点", "简餐", "吃")):
        key = "meal"
    elif any(token in compact for token in ("杯", "饮品", "咖啡", "茶", "温水")):
        key = "drink"
    elif any(token in compact for token in ("发丝", "头发", "发尾", "耳饰", "衣领", "袖口", "衣袖", "衣摆", "外套", "围巾", "包带")):
        key = "grooming"
    elif any(token in compact for token in ("走", "散步", "步道", "停步", "经过", "迈步", "站台")):
        key = "walking"
    elif any(token in compact for token in ("坐", "沙发", "床沿", "床边", "椅")):
        key = "seated"
    elif any(token in compact for token in ("站", "停住", "等待", "看向远处")):
        key = "standing"
    else:
        key = ""
    candidates = list(_DAILY_GESTURE_POOLS.get(key, SELFIE_GESTURES))
    compatible = [item for item in candidates if _daily_action_compatible(item, scene, shot)]
    if compatible:
        return compatible
    fallback = _selfie_gestures_for_scene(scene, shot) if selfie else _third_person_actions_for_scene(scene, shot)
    return [item for item in fallback if _daily_action_compatible(item, scene, shot)] or fallback


def _normalized_pose_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip(" 。.,，；;")


def _pose_is_forbidden(value: str, forbidden_pose: Iterable[str]) -> bool:
    text = _normalized_pose_text(value)
    if not text:
        return False
    return any(term and term in text for term in map(_normalized_pose_text, forbidden_pose))


def _filter_forbidden_poses(values: Iterable[str], forbidden_pose: Iterable[str]) -> List[str]:
    return [item for item in values if not _pose_is_forbidden(item, forbidden_pose)]


def _neutral_daily_action(shot: str) -> str:
    if shot in {"back_view", "back_three_quarter"}:
        direction = "背后三分之四角度" if shot == "back_three_quarter" else "背部朝向镜头"
        return f"肩颈自然放松，双手留在画外，身体保持{direction}，头部顺着身体方向"
    if shot == "side_profile":
        return "身体和头部保持同一朝向，手臂放松"
    if shot == "walk_candid":
        return "脚步停在原地，手臂随身体自然放松"
    if shot in {"desk_sit", "sofa_casual"}:
        return "保持当前坐姿，手臂放在身体附近，动作停住"
    return "身体保持自然站姿，双手放松，动作刚好停住"


def _scheduled_daily_action(
    action: str,
    scene: str,
    shot: str,
    *,
    selfie: bool,
    allowed_pose: Iterable[str] = (),
    forbidden_pose: Iterable[str] = (),
) -> str:
    """Prefer a schedule's explicit pose pool; otherwise vary a compatible pose."""
    forbidden = [
        item for item in map(_normalized_pose_text, forbidden_pose)
        if item
    ]
    allowed = [
        re.sub(r"\s+", " ", str(item or "")).strip(" 。")
        for item in allowed_pose
        if str(item or "").strip()
    ]
    allowed = [
        item for item in allowed
        if _daily_action_compatible(item, scene, shot) and not _pose_is_forbidden(item, forbidden)
    ]
    if allowed:
        return random.choice(allowed)
    candidates = _filter_forbidden_poses(
        _daily_gesture_variants(action, scene, shot, selfie=selfie), forbidden,
    )
    if candidates:
        return random.choice(candidates)
    return _safe_daily_action(scene, shot, selfie=selfie, forbidden_pose=forbidden)


def _safe_daily_action(
    scene: str,
    shot: str,
    *,
    selfie: bool,
    forbidden_pose: Iterable[str] = (),
) -> str:
    forbidden = [item for item in map(_normalized_pose_text, forbidden_pose) if item]

    def choice(values: Iterable[str]) -> str:
        allowed = _filter_forbidden_poses(values, forbidden)
        return random.choice(allowed) if allowed else _neutral_daily_action(shot)

    if shot in {"back_view", "back_three_quarter"}:
        three_quarter = shot == "back_three_quarter"
        direction = "背后三分之四角度" if three_quarter else "背部朝向镜头"
        if _scene_has_support(scene):
            return choice((f"一手轻扶场景中已有的支撑物，另一手自然整理衣摆，身体保持{direction}，头部顺着身体方向",))
        if _scene_contains(scene, "床沿", "床边", "椅", "座位", "沙发", "bed", "chair", "sofa"):
            return choice((f"在场景中已有的床沿或座位边自然坐下，一手搭在腿上，身体保持{direction}，头部顺着身体方向",))
        if _scene_contains(scene, "走", "步道", "街", "走廊", "户外", "公园", "天台", "海边", "河边"):
            return choice((f"迈步后自然停顿，一脚向前，手臂随步伐放松，身体保持{direction}，头部顺着行进方向",))
        actions = (
            f"一只手抬到后脑自然整理发丝，另一只手放松，身体保持{direction}，头部顺着身体方向",
            f"双手在身前自然整理袖口，重心落在一条腿上，身体保持{direction}，头部顺着身体方向",
            f"若发型和发量允许，双手在后脑轻轻拢发，双肘自然展开；否则改为一手整理发丝，身体保持{direction}，不做夸张拉伸",
            f"一腿自然承重，另一脚轻轻错后，一手整理腰侧衣摆，身体保持{direction}，头部顺着身体方向",
        )
        return choice(actions)
    if shot == "side_profile":
        return choice(("身体和头部自然朝向同一侧，手臂放松，不回头硬露正脸",))
    if shot == "walk_candid":
        return choice(("行走中自然停步，头部顺着行进方向，手臂放松",))
    if shot in {"desk_sit", "sofa_casual"}:
        return choice(("在已有座位上自然坐好，手臂放松，动作刚好停住",))
    if selfie:
        return choice(_selfie_gestures_for_scene(scene, shot))
    return choice(_third_person_actions_for_scene(scene, shot))


def _requested_back_action(text: str, scene: str) -> str:
    """Translate common explicit back-view gestures into one coherent action line."""
    compact = re.sub(r"\s+", "", str(text or ""))
    if any(_has_positive_staging_term(compact, term) for term in ("坐在", "坐姿", "坐着", "床沿")):
        if not _scene_contains(scene, "床", "椅", "沙发", "座位", "bed", "chair", "sofa"):
            return ""
        if any(token in compact for token in ("整理发丝", "整理头发", "整理发尾", "拢发", "梳头")):
            return "在用户指定的床沿或座位边自然坐下，一只手整理发丝，另一只手轻搭在腿上"
        return "在用户指定的床沿或座位边自然坐下，双脚轻微错开，一手搭在腿上"
    if any(_has_positive_staging_term(compact, term) for term in ("行走", "走路", "迈步", "散步", "经过")):
        return "自然迈步后停顿，一脚向前，手臂随步伐放松"
    if any(_has_positive_staging_term(compact, term) for term in ("倚靠", "靠墙", "靠在", "扶栏杆", "扶着栏杆", "扶墙")):
        if _scene_has_support(scene):
            return "一手轻扶场景中已有的支撑物，另一手自然停在腰侧或衣摆旁"
    if any(_has_positive_staging_term(compact, term) for term in ("整理发丝", "整理头发", "整理发尾", "拢发", "梳头", "撩头发")):
        return "一只手自然整理发丝，另一只手放松垂在身侧"
    if any(_has_positive_staging_term(compact, term) for term in ("整理袖口", "整理衣领", "整理衣摆", "整理衣服", "理顺衣料")):
        return "双手在身前自然整理当前穿搭的一处衣料，重心落在一条腿上"
    if _has_positive_staging_term(compact, "抬手"):
        return "一只手自然抬到耳侧或后脑，另一只手放松，避免夸张拉伸"
    return ""


def _selfie_gestures_for_scene(scene: str, shot: str) -> List[str]:
    gestures = [str(gesture) for gesture in SELFIE_GESTURES]
    if not _scene_contains(scene, "杯", "咖啡馆", "咖啡店", "厨房", "cup", "cafe"):
        gestures = [gesture for gesture in gestures if "捧杯" not in gesture]
    if shot in {"mirror_half", "mirror_full"}:
        gestures = [gesture for gesture in gestures if "捧杯" not in gesture]
    return gestures or ["嘴角轻微笑意"]


def _third_person_actions_for_scene(scene: str, shot: str) -> List[str]:
    if shot == "lean_wall":
        return ["靠墙或门框放松站立，手臂自然下垂", "整理袖口或发丝，肩背轻靠支撑面"]
    if shot == "walk_candid":
        return ["行走中自然停步，头部顺着行进方向", "拎袋子自然侧身停步，脚步刚好被捕捉"]
    actions = list(THIRD_PERSON_SIDE_ACTIONS if shot == "side_profile" else THIRD_PERSON_ACTIONS)
    if not _scene_contains(scene, "杯", "咖啡馆", "咖啡店", "厨房", "cup", "cafe"):
        actions = [action for action in actions if "杯" not in action]
    if not _scene_contains(scene, "书店", "书桌", "图书", "阅读", "book", "desk"):
        actions = [action for action in actions if "翻书" not in action]
    return actions or ["整理袖口或发丝"]


def period_scene_light_pools(
    kind: str = "selfie", *, period: str = ""
) -> Tuple[List[str], List[str]]:
    period = str(period or current_period())
    if kind == "look_you":
        day_scenes = ["窗边沙发", "书桌前", "阳台栏杆", "厨房台边"]
        night_scenes = ["窗边沙发", "书桌前", "夜灯房间", "厨房台边"]
        cafe_day = ["咖啡馆座位", "楼下咖啡外摆", "街边树荫", "书店角落"]
        if period in {"morning", "noon"}:
            return day_scenes + cafe_day, ["窗光", "阴天柔光"]
        if period == "afternoon":
            return day_scenes + cafe_day, ["窗光", "阴天柔光"]
        if period == "evening":
            return night_scenes + ["阳台栏杆", "雨后屋檐"], ["暖台灯", "窗光"]
        return night_scenes, ["暖台灯", "夜灯房间柔光"]
    if period in {"morning", "noon"}:
        return ["浅色墙与窗边", "书桌与杯具", "阳台栏杆旁", "镜前整洁台面"], ["窗光柔和", "清晨清透光", "阴天漫射"]
    if period == "afternoon":
        return ["浅色墙与窗边", "书桌与杯具", "沙发与抱枕", "阳台栏杆旁", "镜前整洁台面"], ["窗光柔和", "阴天漫射"]
    if period == "evening":
        return ["暖灯房间一角", "沙发与抱枕", "书桌与杯具", "床边靠坐", "镜前整洁台面"], ["暖黄台灯", "窗光柔和"]
    return ["暖灯房间一角", "沙发与抱枕", "床边靠坐", "镜前整洁台面"], ["暖黄台灯"]


def looks_like_crop_waist_request(text: str) -> bool:
    raw = str(text or "")
    if not raw.strip():
        return False
    if any(
        key in raw
        for key in (
            "漏腰", "露腰", "露脐短上衣", "小蛮腰", "crop_waist",
            "crop top", "short top", "短上衣", "下摆缩短", "露出自然腰线", "露出腰线",
        )
    ):
        return True
    low = raw.lower()
    has_inner = (
        "露脐" in raw
        or "短上衣" in raw
        or "下摆缩短" in raw
        or "露出自然腰线" in raw
        or "露出腰线" in raw
        or "crop top" in low
        or "short top" in low
    )
    has_outer = (
        "外衫" in raw
        or "开衫" in raw
        or "半敞" in raw
        or ("衬衫" in raw and ("宽松" in raw or "敞开" in raw))
        or "oversized" in low
    )
    return has_inner and has_outer


def build_crop_waist_selfie_action(
    extra_request: str = "",
    has_refs: bool = False,
    *,
    appearance_type: str = "auto",
    action_intent: ActionCameraIntent | None = None,
) -> str:
    appearance_type = resolve_appearance_type(appearance_type, extra_request)
    extra = re.sub(r"\s+", " ", str(extra_request or ""))
    from ..studio.studio import default_image_preset_seed

    # Classify only the user's addition, not the built-in preset pose.
    builtin = default_image_preset_seed()["漏腰"]["prompt"]
    extra = extra.replace(re.sub(r"\s+", " ", builtin), "")
    if action_intent is None:
        action_intent = classify_action_camera_intent(
            extra,
            is_work=has_explicit_work_request(extra),
        )
    action_framing = bool(action_intent and action_intent.needs_action_framing)
    framing = "activity" if action_intent and action_intent.requires_offscreen_camera else "pose"
    base = (
        "【自拍 / 漏腰模式】"
        "以当前 AI 形象为主角的休闲自拍成片。"
        "唯一调整是将原有上衣的下摆缩短至露出自然腰线的长度，"
        "原有服装的款式、颜色、材质、领口、袖型、图案、配饰、层次和穿着方式全部保持不变，"
        "保持下装、人物身份、发型和脸部特征不变。"
        + (
            "由主角自行启动手机定时拍摄，手机与支架留在画面外；"
            if action_framing and action_intent and action_intent.requires_offscreen_camera else
            "按用户指定自拍方式成片；"
            if action_framing else ""
        )
        + (
            "参考图只提供身份和服装线索；姿势、机位、场景和光线按指定动作自然完成，不另加沙发或床。"
            if has_refs and action_framing else
            "本次机位：" + SELFIE_SHOT_LINES[framing] + "漏腰只约束上衣腰线细节，动作完整性优先；不为突出腰线裁掉动作所需肢体或支撑关系。"
            if action_framing else
            "姿势、表情、机位、场景和光线沿用参考图，不另加沙发或床。"
            if has_refs else
            "室内柔和自然光，略高机位，放松地坐在沙发边，以头部至胯部的竖屏构图清楚呈现腰线。"
        )
        + "保持 AI 身份长相与发色一致，画面干净得体。"
    )
    if has_refs:
        base = "参考用户附图的氛围或构图，" + base
    extra = extra.strip(" 。，,；;")
    if extra and extra not in base and extra not in {"漏腰", "露腰", "漏腰杀", "小蛮腰"}:
        base += f" 用户补充要求优先：{extra}。"
    return base + " 【shot:crop_waist】"


def build_selfie_look_action(
    extra_request: str = "",
    has_refs: bool = False,
    *,
    avoid_shot: str = "",
    appearance_type: str = "auto",
    scene_light_provider: Callable[[str], Tuple[List[str], List[str]]] = period_scene_light_pools,
    preferred_scene: str = "",
    preferred_gesture: str = "",
    preferred_activity: str = "",
    preferred_pose_pool: Iterable[str] = (),
    forbidden_pose_pool: Iterable[str] = (),
    preferred_tags: Iterable[str] = (),
) -> str:
    extra = re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。")
    appearance_type = resolve_appearance_type(appearance_type, extra)
    preferred_activity = re.sub(r"\s+", " ", str(preferred_activity or "")).strip(" 。")
    if looks_like_crop_waist_request(extra):
        return build_crop_waist_selfie_action(
            extra,
            has_refs,
            appearance_type=appearance_type,
        )
    work_scene, work_action = _work_staging_hints(extra)
    work_request = bool(work_action)
    action_intent = classify_action_camera_intent(extra, is_work=work_request)
    scenes, lights = scene_light_provider("selfie")
    explicit_scene = _has_explicit_staging_scene(extra)
    requested_orientation = _requested_staging_orientation(extra)
    outfit_override = extra_overrides_outfit(extra)
    scene_context_enabled = bool(
        preferred_scene
        and not explicit_scene
        and not requested_orientation
    )
    activity_context_enabled = bool(
        scene_context_enabled
        and not _has_explicit_action_override(extra)
    )
    schedule_context_enabled = bool(
        activity_context_enabled
        and not outfit_override
    )
    heart_pose = _requested_heart_pose(extra) or (
        _requested_heart_pose(preferred_gesture) if schedule_context_enabled else ""
    )
    shot_pool = [item for item in SELFIE_SHOT_POOL if item[0] != avoid_shot]
    if not shot_pool:
        shot_pool = list(SELFIE_SHOT_POOL)
    scene_source = [preferred_scene] if scene_context_enabled else scenes
    shot_pool = _shots_supported_by_scenes(
        shot_pool,
        scene_source,
        extra if explicit_scene else "",
    )
    shot_pool = _event_shot_pool(
        shot_pool,
        scene=preferred_scene if scene_context_enabled else "",
        action=preferred_gesture if activity_context_enabled else "",
        tags=preferred_tags if activity_context_enabled else (),
    )
    orientation = requested_orientation
    offscreen_camera = action_intent.requires_offscreen_camera or action_intent.explicit_camera == "offscreen"
    rear_hair_close_request = any(
        _has_positive_staging_term(extra, term) for term in COS_JSON_REAR_HAIR_REQUEST_TERMS
    )
    action_camera_priority = (
        action_intent.full_body_motion
        or action_intent.needs_support
        or action_intent.is_task
    )
    shot = (
        "activity" if action_camera_priority
        else "timer_half" if heart_pose
        else "activity" if action_intent.requires_offscreen_camera
        else "back_lookback" if orientation in {"back", "back_three_quarter"} and _has_explicit_lookback(extra)
        else "back_three_quarter" if orientation == "back_three_quarter"
        else "back_view" if orientation == "back"
        else "side_profile" if orientation == "side"
        else "pose" if action_intent.needs_pose_framing
        else "timer_half" if action_intent.explicit_camera == "offscreen"
        else "mirror_half" if action_intent.explicit_camera == "mirror"
        else "arm_half" if action_intent.explicit_camera == "handheld"
        else random.choices(
            [name for name, _ in shot_pool],
            weights=[weight for _, weight in shot_pool],
            k=1,
        )[0]
    )
    explicit_light = _has_explicit_staging_light(extra) or action_intent.needs_action_framing
    if shot in {"back_view", "back_three_quarter", "back_lookback"}:
        preferred_compatible = scene_context_enabled and _scene_supports_shot(preferred_scene, shot)
        scene = work_scene or ("" if explicit_scene else (preferred_scene if preferred_compatible else _pick_staging_scene(scenes, "back", shot)))
        requested_gesture = _requested_back_action(extra, extra if explicit_scene else scene)
        gesture = (
            "肩颈自然放松，双手留在画外，不遮挡后侧发型"
            if rear_hair_close_request
            else requested_gesture
            if requested_gesture
            else work_action
            if work_request
            else _scheduled_daily_action(
                preferred_gesture,
                scene,
                shot,
                selfie=True,
                allowed_pose=preferred_pose_pool,
                forbidden_pose=forbidden_pose_pool,
            )
            if schedule_context_enabled
            else _safe_daily_action(scene, shot, selfie=True)
        )
        light = "" if explicit_light else random.choice(lights)
    else:
        preferred_compatible = scene_context_enabled and _scene_supports_shot(preferred_scene, shot)
        scene = work_scene or ("" if explicit_scene else (preferred_scene if preferred_compatible else _pick_staging_scene(scenes, orientation, shot)))
        gesture_scene = scene or next(
            (item for item in scenes if _scene_supports_shot(item, shot)),
            "",
        )
        if heart_pose == "double":
            gesture = "双手在胸前自然组成清晰完整的爱心，左右手各一只，双臂从肩部自然连接"
        elif heart_pose == "single":
            gesture = "一只手在胸前自然比心，另一只手放松垂在身体侧边，双臂从肩部自然连接"
        elif work_request:
            gesture = work_action
        else:
            gesture = (
                _scheduled_daily_action(
                    preferred_gesture,
                    gesture_scene,
                    shot,
                    selfie=True,
                    allowed_pose=preferred_pose_pool,
                    forbidden_pose=forbidden_pose_pool,
                )
                if schedule_context_enabled
                else _safe_daily_action(gesture_scene, shot, selfie=True)
            )
        light = "" if explicit_light else random.choice(lights)
    rear_view = shot in {"back_view", "back_three_quarter", "back_lookback"}
    rear_three_quarter_view = shot == "back_three_quarter"
    rear_hair_close = rear_three_quarter_view and rear_hair_close_request
    side_view = shot == "side_profile"
    gaze_line = (
        "视线和表情按用户明确要求执行，不额外要求看镜头。"
        if has_explicit_gaze_request(extra)
        else "视线自然跟随活动，不强制看向镜头。"
        if action_intent.needs_action_framing
        else "必须看向镜头：眼睛对焦镜头方向，表情自然有神；不要眼神飘走或心不在焉。"
    )
    capture_finishes = SELFIE_MIRROR_FINISHES if shot in {"mirror_half", "mirror_full"} else SELFIE_CANDID_FINISHES
    capture_finish = random.choice(capture_finishes) if not extra and not heart_pose else ""
    if (
        _has_explicit_action_override(extra)
        and not work_request
        and not heart_pose
        and not rear_hair_close
        and not (rear_view and requested_gesture)
    ):
        gesture = ""
    base = (
        "【自拍 / 看看模式】展示 AI 现在的样子。"
        + (
            "由主角自行启动手机定时拍摄，拍摄者不入画；这是自摄成片，不要求出现手机或自拍手臂。"
            if rear_view or offscreen_camera
            else "自拍成片，拍摄者不入画。"
        )
        + (gaze_line if not rear_view and not side_view else "")
        + "保持 AI 当前形象、今日穿搭与气质一致。"
        + (
            "本次机位：竖幅背后三分之四头肩发型近景，从斜后侧约四十五度取景，发顶至肩胛上缘入画；"
            "头部随肩线自然朝向画外，不回头、不回眸、不扭颈，不要求露出正脸；不要扩展成腰部或全身构图。"
            if rear_hair_close
            else f"本次机位：{SELFIE_SHOT_LINES.get(shot, SELFIE_SHOT_LINES['arm_half'])}"
        )
        + (f"场景倾向：{scene}。" if scene else "")
        + (f"当前活动：{preferred_activity}。" if activity_context_enabled and preferred_activity else "")
        + (f"小动作：{gesture}。" if gesture else "")
        + (f"光线：{light}。" if light else "")
        + (f"手机随手拍质感：{capture_finish}。" if capture_finish else "")
        + "场景和镜头不得改变、增添或删减今日穿搭；服装的廓形、颜色和层次保持清楚。"
        + "画面干净日常，不要夸张摆拍。"
    )
    if has_refs:
        base = "参考用户提供的图片氛围、场景或构图，" + base + " 主角身份仍以 AI 形象为准。"
    if extra_overrides_outfit(extra):
        base = base.replace("今日穿搭", "用户指定穿搭").replace("今日上衣", "用户指定上衣")
    if extra:
        # A raw ``/自拍 ... COS ...`` request is still ordinary selfie mode;
        # keep the user's text without the COS contract marker used by the
        # downstream COS router.
        label = "用户指定内容" if re.search(r"\bcos\b|COS", extra, re.I) else "用户补充要求优先"
        base += f" {label}：{_compatible_camera_request(extra, action_intent)}。"
    return base + f" 【shot:{shot}】"


def build_third_person_look_action(
    extra_request: str = "",
    has_refs: bool = False,
    *,
    avoid_shot: str = "",
    appearance_type: str = "auto",
    scene_light_provider: Callable[[str], Tuple[List[str], List[str]]] = period_scene_light_pools,
    preferred_scene: str = "",
    preferred_action: str = "",
    preferred_activity: str = "",
    preferred_pose_pool: Iterable[str] = (),
    forbidden_pose_pool: Iterable[str] = (),
    preferred_tags: Iterable[str] = (),
) -> str:
    extra_request = re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。")
    preferred_activity = re.sub(r"\s+", " ", str(preferred_activity or "")).strip(" 。")
    scenes, lights = scene_light_provider("look_you")
    work_scene, work_action = _work_staging_hints(extra_request)
    work_request = bool(work_action)
    action_intent = classify_action_camera_intent(extra_request, is_work=work_request)
    explicit_scene = _has_explicit_staging_scene(extra_request)
    requested_orientation = _requested_staging_orientation(extra_request)
    outfit_override = extra_overrides_outfit(extra_request)
    shot_pool = [item for item in THIRD_PERSON_SHOT_POOL if item[0] != avoid_shot]
    if not shot_pool:
        shot_pool = list(THIRD_PERSON_SHOT_POOL)
    scene_context_enabled = bool(
        preferred_scene
        and not explicit_scene
        and not requested_orientation
    )
    activity_context_enabled = bool(
        scene_context_enabled
        and not _has_explicit_action_override(extra_request)
    )
    schedule_context_enabled = bool(
        activity_context_enabled
        and not outfit_override
    )
    scene_source = [preferred_scene] if scene_context_enabled else scenes
    shot_pool = _shots_supported_by_scenes(
        shot_pool,
        scene_source,
        extra_request if explicit_scene else "",
    )
    shot_pool = _event_shot_pool(
        shot_pool,
        scene=preferred_scene if scene_context_enabled else "",
        action=preferred_action if activity_context_enabled else "",
        tags=preferred_tags if activity_context_enabled else (),
    )
    orientation = requested_orientation
    shot = (
        "activity" if action_intent.requires_offscreen_camera
        else "back_lookback" if orientation in {"back", "back_three_quarter"} and _has_explicit_lookback(extra_request)
        else "back_three_quarter" if orientation == "back_three_quarter"
        else "back_view" if orientation == "back"
        else "side_profile" if orientation == "side"
        else "pose" if action_intent.needs_pose_framing
        else random.choices(
            [name for name, _ in shot_pool],
            weights=[weight for _, weight in shot_pool],
            k=1,
        )[0]
    )
    explicit_light = _has_explicit_staging_light(extra_request) or action_intent.needs_action_framing
    if shot in {"back_view", "back_three_quarter", "back_lookback"}:
        preferred_compatible = scene_context_enabled and _scene_supports_shot(preferred_scene, shot)
        scene = work_scene or ("" if explicit_scene else (preferred_scene if preferred_compatible else _pick_staging_scene(scenes, "back", shot)))
        requested_action = _requested_back_action(extra_request, extra_request if explicit_scene else scene)
        action = (
            requested_action
            if requested_action
            else work_action
            if work_request
            else _scheduled_daily_action(
                preferred_action,
                scene,
                shot,
                selfie=False,
                allowed_pose=preferred_pose_pool,
                forbidden_pose=forbidden_pose_pool,
            )
            if schedule_context_enabled
            else _safe_daily_action(scene, shot, selfie=False)
        )
        light = "" if explicit_light else random.choice(lights)
    else:
        preferred_compatible = scene_context_enabled and _scene_supports_shot(preferred_scene, shot)
        scene = work_scene or ("" if explicit_scene else (preferred_scene if preferred_compatible else _pick_staging_scene(scenes, orientation, shot)))
        action_scene = scene or next(
            (item for item in scenes if _scene_supports_shot(item, shot)),
            "",
        )
        action = (
            work_action
            if work_request
            else _scheduled_daily_action(
                preferred_action,
                action_scene,
                shot,
                selfie=False,
                allowed_pose=preferred_pose_pool,
                forbidden_pose=forbidden_pose_pool,
            )
            if schedule_context_enabled
            else _safe_daily_action(action_scene, shot, selfie=False)
        )
        light = "" if explicit_light else random.choice(lights)
    appearance_type = resolve_appearance_type(appearance_type, extra_request)
    rear_view = shot in {"back_view", "back_three_quarter", "back_lookback"}
    side_view = shot == "side_profile"
    if _has_explicit_action_override(extra_request) and not work_request and not (rear_view and requested_action):
        action = ""
    base = (
        "【他拍 / 看看你模式】展示 AI 当前样子的自然日常成片。"
        "别人视角的单人成品照：镜头已经对准主角拍下，画面里只有主角一个人；拍摄者完全在画面外，不要第二个人，不要有人举着手机拍主角。"
        + ("视线和表情按用户明确要求执行，不额外要求看镜头。"
           if has_explicit_gaze_request(extra_request)
           else "正面构图时可自然看向镜头。" if not rear_view and not side_view else "")
        + "保持 AI 当前形象、今日穿搭和生活状态一致。"
        + f"本次机位：{THIRD_PERSON_SHOT_LINES.get(shot, THIRD_PERSON_SHOT_LINES['half_front'])}"
        + (f"场景倾向：{scene}。" if scene else "")
        + (f"当前活动：{preferred_activity}。" if activity_context_enabled and preferred_activity else "")
        + (f"动作瞬间：{action}。" if action else "")
        + (f"光线：{light}。" if light else "")
        + "生活化随手记录感，不要影楼硬摆。"
    )
    if has_refs:
        base = "参考用户提供的图片氛围、场景或构图，" + base
    extra = re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。")
    if extra_overrides_outfit(extra):
        base = base.replace("今日穿搭", "用户指定穿搭")
    if extra:
        base += f" 用户补充要求优先：{extra}。"
    return base + f" 【shot:{shot}】"


def _select_group_outfit(composition: dict, extra_request: str) -> dict[str, str]:
    """Choose one scene-compatible theme while leaving explicit outfits alone."""
    text = str(extra_request or "")
    theme_names = {
        theme for item in GROUP_COMPOSITIONS for theme in item.get("outfit_themes", [])
    } | set(composition.get("outfit_themes", []))
    theme_patterns = {theme: re.escape(theme) for theme in theme_names}
    theme_patterns["泳装"] = r"泳装|泳衣|比基尼|swimwear|swimsuits?|bikinis?"
    theme_patterns["jk"] = r"jk|水手服|学院风制服"
    excluded = {
        theme for theme, pattern in theme_patterns.items()
        if any(not is_positive_request_match(text, match) for match in re.finditer(pattern, text, re.I))
    }
    candidates = [
        theme for theme in composition.get("outfit_themes", [])
        if not any(term.casefold() in theme.casefold() for term in excluded)
    ]
    clothing_terms = (
        r"衣服|服装|服饰|穿搭|原衣|换装|衬衫|西装|卫衣|背心|上衣|外套|"
        r"裙|裤|袍|泳衣|比基尼|制服|水手服|袜|靴|鞋|[tT]恤|"
        r"(?:穿|换)[^，,。；;]{0,16}(?:衣|裙|裤|袍|衫|袜|靴|鞋|服|装)|"
        r"\b(?:outfit|clothing|clothes|dress|wear|pajamas)\b"
    )
    if theme_names:
        clothing_terms += "|" + "|".join(re.escape(theme) for theme in sorted(theme_names, key=len, reverse=True))
    clothing = re.compile(clothing_terms, re.I)
    keep_clothes = re.compile(
        r"(?:不(?:用|要|需要|想)?(?:更换|改变|换|改)|别(?:换|改))[^，,。；;]{0,12}(?:衣服|服装|服饰|穿搭)",
    )
    outfit_clauses = [
        clause for clause in re.split(r"[，,。；;\n]+", text)
        if any(is_positive_request_match(clause, match) for match in clothing.finditer(clause))
        or any(is_positive_request_match(clause, match) for match in keep_clothes.finditer(clause))
    ]
    scoped = re.compile(
        r"主角|同伴|其他人|其余人|某人|仅|只给|图[一二三四五六七八九十\d]+|"
        r"第[一二三四五六七八九十\d]+(?:个人|位)|@\S+|(?:我|你|她|他)(?:穿|换|保留|沿用|保持)",
    )
    whole_group = re.compile(r"全员|全组|所有人|大家|每个人|都(?:穿|换|保留|沿用|保持)")
    explicit = bool(outfit_clauses)
    partial = explicit and all(scoped.search(clause) and not whole_group.search(clause) for clause in outfit_clauses)
    if explicit and not partial:
        return {"group_outfit_source": "user"}
    if not candidates:
        return {"group_outfit_source": "user" if explicit or excluded else "reference"}
    return {
        "group_outfit_source": "scene_pool",
        "group_outfit_theme": random.choice(candidates),
        "group_outfit_scope": "remaining" if partial else "all",
    }


def build_group_selfie_action(
    extra_request: str = "",
    has_refs: bool = False,
    *,
    avoid_shot: str = "",
    appearance_type: str = "auto",
    has_identity_reference: bool = False,
) -> str:
    orientation = _requested_staging_orientation(extra_request)
    if orientation == "back_three_quarter":
        group_shot = "rear_three_quarter_group"
    elif orientation == "back":
        group_shot = "back_view"
    elif orientation == "side":
        group_shot = "side_profile"
    else:
        shot_options = GROUP_COMPOSITIONS
        # Detailed staging is a default, not an override of an explicit request.
        remaining = re.sub(
            r"(?:[一二三四五六七八九十两\d]+[人位名]|多人|双人|大家|全员|一起|和我|跟我|我们|合影|合照|同框|拍照|拍"
            r"|(?:(?:场景|背景|姿势|构图|机位|视角)(?:都|全部)?)?(?:随机|随便|任意|不限)"
            r"|真人|写实|动漫|二次元|自动)",
            "", str(extra_request or ""),
        )
        if re.search(r"[\w\u4e00-\u9fff]", remaining):
            shot_options = [item for item in GROUP_EXPLICIT_COMPOSITIONS if item["orientation"] == "front"]
        available_options = [item for item in shot_options if str(item["id"]) != avoid_shot]
        if not available_options:
            available_options = shot_options
        group_shot = random.choices(
            [str(item["id"]) for item in available_options],
            weights=[int(item["weight"]) for item in available_options],
            k=1,
        )[0]
    composition = GROUP_COMPOSITIONS_BY_ID[group_shot]
    outfit_selection = _select_group_outfit(composition, extra_request)
    selection_tags = "".join(f"【{key}:{value}】" for key, value in outfit_selection.items())
    selection_tags += f"【shot:{group_shot}】"
    group_orientation = str(composition.get("orientation") or "front")
    group_framing = str(composition.get("framing") or "near")
    appearance_type = resolve_appearance_type(appearance_type, extra_request)
    explicit_light = _has_explicit_staging_light(extra_request)
    style_blob = " ".join(group_style_lines(appearance_type))
    identity_expression_line = (
        "表情与眼神随合影氛围自然变化，不照搬参考表情。"
        if has_identity_reference
        else "主角表情与眼神按合影氛围自然生成。"
    )
    reference_population_line = (
        "人数包含 AI 主角；指定同伴各自独立保留，服装或背景参考不增作人物，不增删或复制同伴。"
        if has_refs
        else "人数包含 AI 主角，其余同伴按用户要求或当前场景安排，不凭空增加人物。"
    )
    base = (
        "合影 / 合照 / 同框。AI 是主角之一，与指定同伴自然合影。"
        + (
            "主角身份、性别、脸型五官、发型发色与自然体态沿用当前形象参考。"
            if has_identity_reference
            else "主角身份按当前角色设定，未指定性别时默认成年女性。"
        )
        + identity_expression_line
        + reference_population_line
    )
    base += f"形象类型：{APPEARANCE_TYPE_LABELS[appearance_type]}。"
    base += style_blob
    group_staging = str(composition["prompt"])
    framing_prompt = {
        "near": "近景半身合影。",
        "medium": "采用中景，保证所有同框对象自然入镜。",
        "environment": "所有人保持中远景可辨识，留出足够环境空间。",
        "close_medium": "采用贴近的近景至中景，不使用远景。",
    }[group_framing]
    if group_shot in {"group_portrait", "group_environment"}:
        framing_prompt = ""
    orientation_prompt = {
        "front": "正面合影，视线按用户要求执行；" if has_explicit_gaze_request(extra_request) else "正面合影时可自然看向镜头；",
        "side": "人物侧身朝向场景或支撑物，头部顺着身体方向，不强迫回头或露出正脸；",
        "back": "人物背侧朝向场景纵深，头部顺着身体方向，不强迫回头或露出正脸；",
        "mixed": "同框人物的正面、侧面或背侧朝向自然错开，不要求所有人统一看向镜头；",
    }[group_orientation]
    lighting_prompt = (
        f"{'' if explicit_light else '窗光或暖灯，'}不要美颜滤镜、不要证件照站排。"
        if group_orientation == "front"
        else ""
    )
    if composition["compound"]:
        # A compound entry owns its camera, crop, gaze and lighting together.
        orientation_prompt = lighting_prompt = framing_prompt = ""
    base += (
        "全组处于同一场景，自然互动，透视、受光与遮挡一致。"
        + orientation_prompt
        + lighting_prompt
        + framing_prompt
        + group_staging
    )
    if not has_refs:
        base += " 没有合影对象参考图时，按文字要求生成自然同框完整人物；未指定性别时默认成年女性。"
    final_style_instruction = appearance_type_output_instruction(appearance_type)
    if final_style_instruction:
        base += final_style_instruction
    base += "\n" + group_outfit_prompt(selection_tags) + "\n"
    extra = re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。")
    if extra:
        base += f" 用户补充要求：{extra}。"
    return base + " " + selection_tags


def looks_like_group_selfie_intent(text: str) -> bool:
    value = str(text or "")
    explicit_mode = explicit_selfie_action_mode(value)
    if explicit_mode:
        return explicit_mode == "group"
    compact = re.sub(r"[\s，。！？、；：,.!?]", "", value.lower())
    compact_keywords = (
        "合影", "合照", "同框", "一起拍", "一起照", "和我", "跟我", "与我", "陪我",
        "和你", "跟你", "与你", "你和我", "我和你", "我们一起", "groupselfie",
        "groupphoto", "phototogether", "takeaphototogether", "takeapicturetogether",
        "sameframe", "inthesameframe", "sidebyside", "standingnextto", "twous", "ustogether",
    )
    if any(keyword in compact for keyword in compact_keywords):
        return True
    low = value.lower()
    phrase_keywords = (
        "group selfie", "group photo", "photo together", "take a photo together",
        "take a picture together", "same frame", "in the same frame", "side by side",
        "standing next to", "two of us", "us together", "with me", "with you",
    )
    for keyword in phrase_keywords:
        pattern = r"(?<![a-z0-9])" + re.escape(keyword).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
        if re.search(pattern, low):
            return True
    return False


def looks_like_selfie_intent(text: str, *, bot_name: str = "") -> bool:
    value = str(text or "")
    low = value.lower()
    keywords = [
        "自拍", "合影", "合照", "同框", "形象照", "和我", "跟我", "与我", "陪我",
        "和你", "跟你", "与你", "你和我", "我和你", "我们一起", "一起拍", "一起照",
        "你自己", "你的照片", "看看cos", "看看腿", "看腿", "看看你", "看下你",
        "看看现在的你", "看看你现在的样子",
    ]
    english_keywords = [
        "selfie", "group selfie", "group photo", "photo together", "take a photo together",
        "take a picture together", "together with me", "with me", "with you", "next to me",
        "next to you", "standing next to", "side by side", "same frame", "in the same frame",
        "two of us", "us together", "your photo", "yourself", "ai assistant", "catgirl", "ahwu",
    ]
    explicit = any(keyword and keyword.lower() in low for keyword in keywords) or any(
        keyword and keyword in low for keyword in english_keywords
    )
    if explicit:
        return True

    # A bot name is not enough to select the persona/selfie pipeline.  LLM
    # image prompts commonly mention the character name in a design sheet,
    # portrait, or story illustration request.  Only treat a name as a
    # selfie cue when it is paired with an unambiguous photo relationship.
    name = str(bot_name or "").strip()
    if not name:
        return False
    name_pos = value.find(name)
    if name_pos < 0:
        name_pos = low.find(name.lower())
    if name_pos < 0:
        return False
    nearby = value[max(0, name_pos - 18) : name_pos + len(name) + 18]
    relationship_tokens = (
        "自拍", "拍照", "照片", "形象照", "看镜头", "对镜", "换装", "穿上",
        "和我", "跟我", "与我", "陪我", "同框", "合影", "合照",
        "selfie", "photo", "portrait", "outfit", "wear", "with me", "next to me",
    )
    return any(token in nearby.lower() for token in relationship_tokens)
