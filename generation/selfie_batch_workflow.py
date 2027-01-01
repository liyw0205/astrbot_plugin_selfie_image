"""Prepare per-shot selfie actions before using the shared batch executor."""

from __future__ import annotations

import re
import random
import logging
import asyncio
import hashlib
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Tuple

from ..core.providers import ImageReference
from ..core.utils import event_user_id
from ..cos.cos_looks import keep_cos_outfit_requested
from ..cos.leg_focus import (
    LegFocusDataError,
    LEGFOCUS_POSE_BY_ID,
    has_leg_focus_contract,
    parse_requested_leg_camera,
    parse_requested_leg_crop_mode,
    parse_requested_leg_pose,
    parse_requested_legwear,
)
from ..features.reference_collector import CosReferenceSelection
from ..features.model_selection import strip_natural_model_hint
from .identity_roles import (
    IdentityRoleError, MAX_ROLE_IMAGES, MAX_ROLE_INPUT_CHARS,
    apply_role_bindings, bind_generation_roles, current_identity_candidates,
)
from ..prompts.prompt_templates import extract_user_prompt, has_viewpoint_change_request
from ..prompts.group_prompt_pool import (
    group_composition_aspect_ratio, group_outfit_record_context,
    has_group_composition_contract, requested_group_aspect_ratio,
    strip_group_outfit_contract,
)


LEGWEAR_RANDOM_CATEGORIES = (
    "sheer", "opaque", "fishnet", "knee_high", "ankle_sock", "thigh_high",
)
logger = logging.getLogger(__name__)


def _plan_legwear_categories(total: int, categories=LEGWEAR_RANDOM_CATEGORIES) -> List[str]:
    """Keep hosiery at or below half of a batch and interleave bare-leg shots."""
    count = max(0, int(total))
    if count < 2:
        return []
    hosiery_count = count // 2
    bare_count = count - hosiery_count
    hosiery = []
    for _ in range(hosiery_count):
        choices = [category for category in categories
                   if not hosiery or category != hosiery[-1]]
        if not choices:
            choices = list(categories)
        hosiery.append(random.choice(choices))
    planned = []
    for category in hosiery:
        planned.extend(("bare_legs", category))
    if bare_count > hosiery_count:
        planned.append("bare_legs")
    return planned


class SelfieBatchWorkflow:
    """Retain user choices while varying random framing across a single batch."""

    def __init__(
        self,
        plugin: Any,
        task_id: str,
        event: Any,
        action: str,
        extra_refs: List[ImageReference],
        source: str,
        requested_count: int,
        aspect: str,
        resolution: str,
        fail_label: str,
        rebuild_extra_request: str = "",
        rebuild_match_query: str = "",
        rebuild_special_preset_variants: Optional[List[str]] = None,
        cos_selection: Optional[CosReferenceSelection] = None,
        reference_selection: Optional[Mapping[str, Any]] = None,
        model_request: str = "",
        original_prompt: str = "",
        suppress_cos_pose: bool = False,
    ) -> None:
        self.plugin = plugin
        self.task_id = task_id
        self.event = event
        self.action = action
        self.extra_refs = extra_refs
        self.source = source
        self.total = plugin._normalize_count(requested_count)
        self.aspect = aspect
        self.resolution = resolution
        self.fail_label = fail_label
        self.rebuild_extra_request = rebuild_extra_request
        self.rebuild_match_query = rebuild_match_query
        self.rebuild_special_preset_variants = rebuild_special_preset_variants
        self.cos_selection = cos_selection
        self.reference_selection = reference_selection
        self.model_request = model_request
        self.original_prompt = original_prompt or action
        self.suppress_cos_pose = bool(suppress_cos_pose)
        self._role_lock = asyncio.Lock()
        self._role_metadata: Optional[Dict[str, Any]] = None
        self._role_ref_order: Optional[Tuple[Any, ...]] = None
        self._role_error: Optional[IdentityRoleError] = None

    @staticmethod
    def _reference_order(refs: List[ImageReference]) -> Tuple[Any, ...]:
        if len(refs) > MAX_ROLE_IMAGES:
            raise IdentityRoleError("自拍最终参考图超过数量上限，未截断或提交。")
        order = []
        for ref in refs:
            if not isinstance(getattr(ref, "data", None), (bytes, bytearray)) or not ref.data:
                raise IdentityRoleError("自拍最终参考图数据无效，未提交。")
            order.append((hashlib.sha256(ref.data).hexdigest(), getattr(ref, "source_url", ""),
                          bool(getattr(ref, "is_action_template", False))))
        return tuple(order)

    def _selected_reference_roles(self, refs: List[ImageReference], selection: Optional[CosReferenceSelection]) -> List[Dict[str, Any]]:
        """Use the selected objects, not the original extra_refs image numbers."""
        roles = []
        extra_data = {bytes(ref.data) for ref in self.extra_refs}
        for index, ref in enumerate(refs, 1):
            if selection is not None and ref is selection.identity_ref:
                role, instruction = "主体身份", "只锚定主体身份，保留本张自拍的动作与构图，不推测头像未显示的身材"
            elif selection is not None and ref is selection.wardrobe_ref:
                role, instruction = "服装", "只参考衣服，不迁移服装模特的身份、动作或构图"
            elif getattr(ref, "is_action_template", False):
                role, instruction = "动作模板", "仅按本张自拍合同参考动作，不替换主体身份或服装"
            elif selection is None and index == 1 and bytes(ref.data) not in extra_data:
                # Legacy builder prepends the configured persona before extras.
                role, instruction = "主体身份", "保持既有自拍人物身份，不迁移动作、服装或构图"
            else:
                role, instruction = "参考", "按本张自拍已有合同使用，不自动替换主体身份"
            roles.append({"image_index": index, "role": role, "instruction": instruction})
        return roles

    async def _bind_final_roles(self, prompt: str, refs: List[ImageReference], selection: Optional[CosReferenceSelection] = None) -> Tuple[str, Dict[str, Any]]:
        """Plan once after final selection, then render onto each rebuilt shot."""
        original = str(getattr(self.event, "message_str", "") or self.original_prompt)
        if len(prompt) > MAX_ROLE_INPUT_CHARS or len(original) > MAX_ROLE_INPUT_CHARS:
            raise IdentityRoleError("自拍角色绑定材料超长，未截断或提交。")
        order = self._reference_order(refs)
        async with self._role_lock:
            if self._role_error is not None:
                raise self._role_error
            if self._role_metadata is None:
                try:
                    candidates = current_identity_candidates(self.plugin, self.event, original)
                    roles = self._selected_reference_roles(refs, selection)
                    if not candidates:
                        metadata = {"identity_targets": [], "reference_roles": roles, "identity_candidates": []}
                    else:
                        ready = None
                        if len(candidates) == 1 and candidates[0]["kind"] == "current_sender":
                            avatar_index = next((index for index, ref in enumerate(refs, 1)
                                                 if getattr(ref, "source_url", "") == candidates[0]["avatar"]), None)
                            if avatar_index is not None:
                                target = {"user_id": candidates[0]["user_id"], "image_index": avatar_index,
                                          "role": "主体身份", "instruction": "本次身份绑定优先于既有默认人物身份，只锚定当前发话人身份，保留本张自拍动作与构图，不推测身材"}
                                for role in roles:
                                    if role["role"] == "主体身份" and role["image_index"] != avatar_index:
                                        role.update(role="原主体参考", instruction=f"本次主体身份由参考图{avatar_index}当前发话人替换，本图不得覆盖身份；动作与构图由本张自拍合同决定")
                                roles[avatar_index - 1] = {key: target[key] for key in ("image_index", "role", "instruction")}
                                ready = {"identity_targets": [target], "reference_roles": roles}
                        _, bound_refs, metadata = await bind_generation_roles(
                            self.plugin, self.event, prompt, refs, ready_binding=ready,
                            allow_additional_refs=False,
                        )
                        if self._reference_order(bound_refs) != order:
                            raise IdentityRoleError("自拍角色绑定改变了最终参考图顺序，未提交。")
                    self._role_metadata = metadata
                    self._role_ref_order = order
                except IdentityRoleError as exc:
                    self._role_error = exc
                    raise
            elif self._role_ref_order != order:
                raise IdentityRoleError("自拍批次的最终参考图顺序改变，不能复用身份角色，未提交。")
            metadata = self._role_metadata
        # Never reuse the first shot's full model prompt: it contains a different
        # pose. Validate the actual provider prompt every time, including shot 1.
        return apply_role_bindings(prompt, metadata, original), metadata

    async def run(self) -> Dict[str, Any]:
        self._prepare_rebuild()
        self.round_actions = self._build_actions()
        return await self.plugin._run_counted_generation_shots(
            task_id=self.task_id,
            event=self.event,
            total=self.total,
            fail_label=self.fail_label,
            run_one=self._run_one,
            log_prefix="selfie batch",
        )

    def _prepare_rebuild(self) -> None:
        action, source = self.action, self.source
        self.rebuild_each = source in {
            "command-look-legs", "command-selfie", "command-look-you", "command-look-cos",
        } or (
            source == "command-group-selfie" and bool(self.rebuild_special_preset_variants)
        ) or (
            "看看腿" in str(action or "")
            or "【legs:outfit】" in str(action or "")
            or "看看COS" in str(action or "")
            or "【shot:" in str(action or "")
            or "【pose:" in str(action or "")
            or "【cos:" in str(action or "")
        )
        self.last_pose = ""
        self.last_shot = ""
        self.last_cos = ""
        self.last_cam = ""
        self.last_cos_pose = ""
        self.used_cos_poses: set[str] = set()
        self.used_cos_scenes: set[str] = set()
        self.used_cos_framings: set[str] = set()
        self.used_cos_compositions: set[str] = set()
        self.used_cos_cameras: set[str] = set()
        self.used_leg_combinations: set[Tuple[str, str]] = set()
        self.used_leg_combos: set[str] = set()
        self.used_leg_details: set[Tuple[str, str]] = set()
        self.extra_keep = ""
        self.force_legwear = ""
        self.legwear_categories: List[str] = []
        self.current_legwear_category = ""
        self.force_leg_pose = ""
        self.force_leg_camera = ""
        self.leg_camera_plan: List[str] = []
        self.force_leg_crop_mode = ""
        self.keep_cos_outfit = False
        if not self.rebuild_each:
            return
        # Keep the whole user supplement; punctuation inside preset text is
        # meaningful, while generated selection tags must not lock later shots.
        match = re.search(r"(?:用户补充要求优先|用户补充要求|用户指定内容|额外要求)[:：]\s*(.+)", str(action or ""), flags=re.S)
        if match:
            self.extra_keep = str(match.group(1) or "").strip()
            self.extra_keep = strip_group_outfit_contract(self.extra_keep, strip_rule=False)
            self.extra_keep = re.sub(r"\s*【(?:pose|pose_detail|shot|cos|cam|cos_mode|cos_staging|cos_profile|cos_eye|cos_pose|cos_scene|cos_style|cos_expression|cos_makeup|cos_framing|cos_composition|cos_view|legs|legs_face|leg_view|leg_scene|leg_support|leg_capture_style|leg_state|face_mode|crop_mode|leg_expression|wear|outfit|frame|legwear_category|hosiery|leg_accessory):[a-z0-9_|,\u4e00-\u9fff]+】\s*", " ", self.extra_keep)
            self.extra_keep = re.sub(r"\s*【leg_view_title:[^】]+】\s*", " ", self.extra_keep)
            self.extra_keep = re.sub(r"\s*【(?:combo|angle):[^】]+】\s*", " ", self.extra_keep)
            self.extra_keep = re.sub(r"\s*【(?:姿势池|场景池)·[^】]+】\s*", " ", self.extra_keep)
            self.extra_keep = re.sub(r"\s+", " ", self.extra_keep).strip(" 。")
        if self.rebuild_extra_request:
            self.extra_keep = str(self.rebuild_extra_request).strip()
        if source == "command-look-legs" or has_leg_focus_contract(action):
            self.force_legwear = parse_requested_legwear(self.extra_keep)
            self.force_leg_pose = parse_requested_leg_pose(self.extra_keep)
            self.force_leg_camera = parse_requested_leg_camera(self.extra_keep)
            self.force_leg_crop_mode = parse_requested_leg_crop_mode(self.extra_keep)
            if source == "command-look-legs" and not self.extra_keep and not self.force_leg_camera and self.total > 1:
                selfie_count = min(self.total, max(1, (self.total + 3) // 4))
                self.leg_camera_plan = ["selfie"] * selfie_count + ["third"] * (self.total - selfie_count)
                random.shuffle(self.leg_camera_plan)
            if not self.force_legwear and self.total > 1:
                requested_kneeling = bool(
                    (self.force_leg_pose and LEGFOCUS_POSE_BY_ID[self.force_leg_pose]["posture"] == "kneeling")
                    or re.search(r"跪姿|跪坐|跪着|跪立", self.extra_keep)
                )
                categories = ("ankle_sock",) if requested_kneeling else LEGWEAR_RANDOM_CATEGORIES
                self.legwear_categories = _plan_legwear_categories(self.total, categories)
        pose = re.search(r"【pose:([a-z_]+)】", str(action or ""))
        if pose:
            self.last_pose = str(pose.group(1) or "")
        shot = re.search(r"【shot:([a-z_]+)】", str(action or ""))
        if shot:
            self.last_shot = str(shot.group(1) or "")
        cos = re.search(r"【cos:([a-z0-9_]+)】", str(action or ""))
        if cos:
            self.last_cos = str(cos.group(1) or "")
        camera = re.search(r"【cam:(selfie|first|third)】", str(action or ""))
        if camera:
            self.last_cam = str(camera.group(1) or "")
        cos_pose = re.search(r"【cos_pose:([a-z_]+)】", str(action or ""))
        if cos_pose:
            self.last_cos_pose = str(cos_pose.group(1) or "")
        self.keep_cos_outfit = source == "command-look-cos" and keep_cos_outfit_requested(self.extra_keep)

    def _build_actions(self) -> List[str]:
        actions = []
        for index in range(self.total):
            self.current_legwear_category = (
                self.legwear_categories[index]
                if index < len(self.legwear_categories) else ""
            )
            round_action = self.action
            if self.rebuild_each and self.total > 1:
                variant_extra = (
                    self.rebuild_special_preset_variants[index]
                    if self.rebuild_special_preset_variants and index < len(self.rebuild_special_preset_variants)
                    else self.extra_keep
                )
                round_action = self._rebuild_action(variant_extra, index)
            leg_combo = re.search(r"【combo:(combo_[0-9]{2})】", round_action)
            if leg_combo:
                self.used_leg_combos.add(leg_combo.group(1))
            leg_pose = re.search(r"【pose:([a-z_]+)】", round_action)
            leg_view = re.search(r"【leg_view:([a-z_]+)】", round_action)
            if leg_pose and leg_view:
                self.used_leg_combinations.add((leg_pose.group(1), leg_view.group(1)))
            leg_detail = re.search(r"【pose_detail:([a-z_]+)】", round_action)
            if leg_pose and leg_detail:
                self.used_leg_details.add((leg_pose.group(1), leg_detail.group(1)))
            if self.source == "command-look-legs":
                camera = re.search(r"【cam:(selfie|third)】", round_action)
                pose = re.search(r"【pose:([a-z_]+)】", round_action)
                view = re.search(r"【leg_view:([a-z_]+)】", round_action)
                combo = re.search(r"【combo:(combo_[0-9]{2})】", round_action)
                logger.info(
                    "[SelfieImage] leg shot plan %s/%s cam=%s pose=%s view=%s combo=%s",
                    index + 1, self.total,
                    camera.group(1) if camera else "unknown",
                    pose.group(1) if pose else "unknown",
                    view.group(1) if view else "unknown",
                    combo.group(1) if combo else "none",
                )
            actions.append(round_action)
        return actions

    def _rebuild_action(self, variant_extra: str, index: int) -> str:
        plugin, action, source = self.plugin, self.action, self.source
        if source == "command-group-selfie" or (
            plugin._looks_like_group_selfie_intent(action) and not plugin._is_cos_action(action)
        ):
            round_action = plugin._build_group_selfie_action(
                variant_extra, bool(self.extra_refs), avoid_shot=self.last_shot,
            )
            shot = re.search(r"【shot:([a-z_]+)】", round_action)
            if shot:
                self.last_shot = str(shot.group(1) or self.last_shot)
        elif source == "command-look-legs" or "看看腿" in str(action or "") or "【legs:outfit】" in str(action or "") or "【pose:" in str(action or ""):
            prefer_combo = source == "command-look-legs" and not variant_extra.strip() and (
                len(self.used_leg_combos) < (self.total * 3 + 9) // 10
            )
            planned_camera = self.leg_camera_plan[index] if index < len(self.leg_camera_plan) else ""
            leg_action_options = dict(
                avoid_pose=self.last_pose,
                force_legwear=self.force_legwear,
                force_legwear_category="" if prefer_combo else self.current_legwear_category,
                force_pose=self.force_leg_pose,
                force_camera=self.force_leg_camera or planned_camera,
                force_crop_mode=self.force_leg_crop_mode,
                avoid_combinations=self.used_leg_combinations,
                avoid_pose_details=self.used_leg_details,
                avoid_combos=self.used_leg_combos,
                prefer_combo=prefer_combo,
            )
            try:
                round_action = plugin._build_leg_focus_action(
                    variant_extra, bool(self.extra_refs), **leg_action_options,
                )
            except LegFocusDataError:
                if not leg_action_options["force_legwear_category"] or self.force_legwear:
                    raise
                # Random batch hosiery must not make an otherwise valid pose fail.
                logger.debug(
                    "leg batch category %s is incompatible; retrying bare legs",
                    leg_action_options["force_legwear_category"],
                )
                leg_action_options["force_legwear_category"] = "bare_legs"
                round_action = plugin._build_leg_focus_action(
                    variant_extra, bool(self.extra_refs), **leg_action_options,
                )
            pose = re.search(r"【pose:([a-z_]+)】", round_action)
            if pose:
                self.last_pose = str(pose.group(1) or self.last_pose)
        elif source == "command-look-cos" or (source == "llm-generate-selfie" and plugin._is_cos_action(action)):
            round_action = plugin._build_cos_look_action(
                variant_extra,
                bool(self.extra_refs),
                avoid_id=self.last_cos,
                avoid_camera=self.last_cam,
                avoid_pose=self.last_cos_pose,
                avoid_poses=self.used_cos_poses,
                avoid_scenes=self.used_cos_scenes,
                avoid_framings=self.used_cos_framings,
                avoid_compositions=self.used_cos_compositions,
                avoid_cameras=self.used_cos_cameras,
                match_query=self.rebuild_match_query or self.extra_keep,
                force_id=self.last_cos if self.keep_cos_outfit else "",
                suppress_cos_pose=self.suppress_cos_pose,
            )
            self._remember_cos_action(round_action)
        elif source == "command-look-you" or "看看你模式" in str(action or ""):
            round_action = plugin._build_third_person_look_action(
                variant_extra, bool(self.extra_refs), avoid_shot=self.last_shot,
            )
            shot = re.search(r"【shot:([a-z_]+)】", round_action)
            if shot:
                self.last_shot = str(shot.group(1) or self.last_shot)
        else:
            round_action = plugin._build_selfie_look_action(
                variant_extra, bool(self.extra_refs), avoid_shot=self.last_shot,
            )
            shot = re.search(r"【shot:([a-z_]+)】", round_action)
            if shot:
                self.last_shot = str(shot.group(1) or self.last_shot)
        return round_action

    def _remember_cos_action(self, action: str) -> None:
        cos = re.search(r"【cos:([a-z0-9_]+)】", action)
        if cos:
            self.last_cos = str(cos.group(1) or self.last_cos)
        camera = re.search(r"【cam:(selfie|first|third)】", action)
        if camera:
            self.last_cam = str(camera.group(1) or self.last_cam)
            self.used_cos_cameras.add(self.last_cam)
        pose = re.search(r"【cos_pose:([a-z_]+)】", action)
        if pose:
            self.last_cos_pose = str(pose.group(1) or self.last_cos_pose)
            self.used_cos_poses.add(self.last_cos_pose)
        scene = re.search(r"【cos_scene:([a-z_]+)】", action)
        if scene:
            self.used_cos_scenes.add(str(scene.group(1) or ""))
        framing = re.search(r"【cos_framing:([a-z0-9_]+)】", action)
        if framing:
            self.used_cos_framings.add(str(framing.group(1) or ""))
        composition = re.search(r"【cos_composition:([a-z0-9_]+)】", action)
        if composition:
            self.used_cos_compositions.add(str(composition.group(1) or ""))

    async def _run_one(self, index: int) -> Dict[str, Any]:
        plugin = self.plugin
        action = self.round_actions[index]
        requested_model = str(self.model_request or "").strip()
        is_llm_source = str(self.source or "").startswith("llm-")
        if requested_model:
            # A queued batch can outlive the channel settings or access rights
            # checked at admission. Validate each shot before preparing references.
            validate = getattr(plugin, "_command_model_error", None)
            if callable(validate):
                error = validate(self.event, requested_model)
                if error:
                    return {"success": False, "error": error, "files": []}
            if is_llm_source:
                action = strip_natural_model_hint(action, requested_model)
        aspect = self.aspect
        if not aspect and has_group_composition_contract(action):
            aspect = requested_group_aspect_ratio(
                extract_user_prompt(action), group_composition_aspect_ratio(action),
            )
        selection = self.cos_selection
        selector = getattr(plugin, "_select_selfie_references", None)
        if selection is None and callable(selector) and hasattr(plugin, "persona"):
            # The prompt builder otherwise resolves this internally, hiding the
            # identity/wardrobe roles. Resolve the same contract, without edits.
            # Legacy custom builders without persona retain their smaller hook.
            try:
                selection = selector(action, self.extra_refs)
            except Exception:
                # The real builder resolves and reports the same failure below.
                # A legacy/custom builder may deliberately ignore selection.
                selection = None
        if selection is None:
            # Keep the legacy hook's positional signature when no COS selection
            # exists; older integrations provide that smaller call contract.
            prompt, refs, prompt_en_meta = await plugin._build_selfie_prompt_and_refs_for_event(
                self.event, action, self.extra_refs,
            )
        else:
            prompt, refs, prompt_en_meta = await plugin._build_selfie_prompt_and_refs_for_event(
                self.event, action, self.extra_refs, cos_selection=selection,
            )
        prompt, identity_context = await self._bind_final_roles(prompt, refs, selection)
        route_context = {
            "requested_model": requested_model,
            **group_outfit_record_context(action),
        }
        route_context_builder = getattr(plugin, "_model_request_record_context", None)
        llm_target_resolver = getattr(plugin, "_resolve_llm_generation_targets", None)
        filtered_llm_targets = is_llm_source and callable(llm_target_resolver) and hasattr(plugin, "config")
        explicit_resolver = getattr(plugin, "_explicit_model_targets", None)
        if requested_model and callable(explicit_resolver):
            # A named model is a deliberate override, so any enabled channel counts
            # even when it is missing from the rotation list.
            target_pool = explicit_resolver(self.event)
        else:
            target_pool = (
                plugin._resolve_generation_targets(self.event)
                if requested_model or filtered_llm_targets
                else []
            )
        if filtered_llm_targets:
            target_pool = llm_target_resolver(self.event, target_pool, requested_model)
        routed_targets, _, _ = plugin._resolve_model_request_targets(
            target_pool, requested_model
        )
        if callable(route_context_builder):
            route_context.update(route_context_builder(
                self.task_id,
                self.total,
                requested_model,
                self.event,
                target_pool,
            ))
        reference_fidelity = str(route_context.get("reference_fidelity") or "").strip().lower()
        if not reference_fidelity and refs and has_viewpoint_change_request(action):
            reference_fidelity = "low"
        return await plugin._run_image_generation(
            prompt,
            aspect,
            self.resolution,
            refs,
            targets=routed_targets if requested_model or filtered_llm_targets else None,
            source=self.source,
            audit_user_id=event_user_id(self.event),
            event=self.event,
            original_prompt=action if self.rebuild_each else self.original_prompt,
            prompt_en_meta=prompt_en_meta,
            record_context={
                "task_id": self.task_id,
                "requested_count": self.total,
                "raw_reference_image_count": len(self.extra_refs),
                "reference_fidelity": reference_fidelity,
                "identity_context": identity_context,
                "reference_roles": identity_context["reference_roles"],
                **route_context,
            },
            reference_selection=self.reference_selection or (selection.summary() if selection else None),
            reference_fidelity=reference_fidelity,
        )
