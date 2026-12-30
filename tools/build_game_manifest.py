"""Build the browser runtime manifest from extracted PowerPoint inventory."""

from __future__ import annotations

import argparse
import json
import shutil
import struct
from pathlib import Path

try:
    import olefile
except ImportError:  # pragma: no cover - optional when running without olefile
    olefile = None

from advancement_lib import (
    apply_media_residual_policy,
    apply_residual_self_policy,
    apply_run_hit_bands,
    build_screen_advancement,
    combat_all_self_slide_ids,
    resolve_explicit_noop,
    resolve_self_hyperlink,
    shape_text_map,
    terminal_kind_for_screen,
)


ACTION_NAMES = {
    0: "none",
    1: "macro",
    2: "run_program",
    3: "jump",
    4: "hyperlink",
    5: "ole",
    6: "media",
}

SOURCE_AUDIO_CUE_IDS = {
    "track1.mp3": "linked:track1",
    "track2.mp3": "linked:track2",
    "track3.mp3": "linked:track3",
    "track4.mp3": "linked:track4",
    "track5.mp3": "linked:track5",
}


def clamp(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, value))


def normalize_bounds(bounds: list[int], width: int, height: int) -> dict[str, object]:
    # OfficeArt client anchors in this file are top,left,right,bottom.
    top, left, right, bottom = bounds
    x1 = clamp(min(left, right), 0, width)
    x2 = clamp(max(left, right), 0, width)
    y1 = clamp(min(top, bottom), 0, height)
    y2 = clamp(max(top, bottom), 0, height)
    return {
        "raw": bounds,
        "x": x1 / width,
        "y": y1 / height,
        "width": (x2 - x1) / width,
        "height": (y2 - y1) / height,
        "clipped": [x1, y1, x2, y2],
    }


def build_screens(
    inventory: dict[str, object],
    screen_dir: str,
    layers_by_slide: dict[int, list[dict[str, object]]] | None = None,
    transitions_by_slide: dict[int, dict[str, object]] | None = None,
    media_bindings_by_shape: dict[tuple[int, int], dict[str, object]] | None = None,
    slide_meta_by_slide: dict[int, dict[str, object]] | None = None,
    animation_by_slide: dict[int, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    presentation = inventory["presentation"]
    width = int(presentation["width"])
    height = int(presentation["height"])
    total_slides = len(inventory["slides"])
    texts = shape_text_map(inventory, layers_by_slide)

    # Count binary hyperlinks per slide (pre-resolve) for sole-image policy.
    binary_hl_count: dict[int, int] = {}
    for action in inventory["interactive_actions"]:
        if int(action.get("action_code", 0)) == 4 and action.get("target_slide") is not None:
            binary_hl_count[int(action["slide"])] = binary_hl_count.get(int(action["slide"]), 0) + 1

    # Combat menus where every option is a binary self-link (e.g. s046 Ubergoblin).
    combat_all_self = combat_all_self_slide_ids(inventory, texts, total_slides)

    # Group raw actions by slide for sibling-aware noop resolve (pass 2).
    raw_by_slide: dict[int, list[dict[str, object]]] = {}
    for action in inventory["interactive_actions"]:
        raw_by_slide.setdefault(int(action["slide"]), []).append(action)

    actions_by_slide: dict[int, list[dict[str, object]]] = {}
    for slide, raw_actions in raw_by_slide.items():
        next_slide = slide + 1 if slide < total_slides else None
        has_non_self_sibling = any(
            int(a.get("action_code", 0)) == 4
            and a.get("target_slide") is not None
            and int(a["target_slide"]) != slide
            for a in raw_actions
        )
        # Pass 1: resolve hyperlinks (and media/other) so noops can mirror siblings.
        draft: list[dict[str, object]] = []
        for action in raw_actions:
            bounds = action.get("bounds")
            action_code = int(action.get("action_code", 0))
            raw_target = action.get("target_slide")
            shape_id = action.get("shape_id")
            shape_text = (
                texts.get((slide, int(shape_id))) if shape_id is not None else None
            )
            resolve: dict[str, object] = {}
            target_slide = raw_target
            action_name = ACTION_NAMES.get(action_code, f"unknown_{action_code}")

            if action_code == 4 and raw_target is not None:
                resolve = resolve_self_hyperlink(
                    slide=slide,
                    target_slide=int(raw_target) if raw_target is not None else None,
                    shape_text=shape_text,
                    sole_hyperlink_on_slide=binary_hl_count.get(slide, 0) == 1,
                    next_slide=next_slide,
                    combat_all_self_promote=slide in combat_all_self,
                    has_non_self_sibling=has_non_self_sibling,
                )
                target_slide = resolve.get("targetSlide")

            hotspot: dict[str, object] = {
                "id": f"s{slide:03d}-a{action['record_offset']}",
                "shapeId": shape_id,
                "actionCode": action_code,
                "action": action_name,
                "soundRef": action.get("sound_ref"),
                "hyperlinkId": action.get("hyperlink_id"),
                "targetSlide": target_slide,
                "targetLabel": action.get("target_label"),
                "flagsHex": action.get("flags_hex"),
                "label": action.get("target_label") or action_name,
                "enabled": bool(target_slide),
                "clickable": bool(target_slide),
                "behaviorStatus": "navigation" if target_slide else "no_runtime_action",
                "_rawActionCode": action_code,
            }
            if action_code == 4 and action.get("resolve_method") == "external_url":
                # The deck's one external hyperlink (slide 91, Mr. T GIF):
                # PowerPoint would open the URL; the port opens it in a new
                # tab and never navigates the game away.
                hotspot["externalUrl"] = action.get("target_label")
                hotspot["enabled"] = True
                hotspot["clickable"] = True
                hotspot["behaviorStatus"] = "external_url"
            if resolve.get("resolveMethod"):
                hotspot["resolveMethod"] = resolve["resolveMethod"]
            if resolve.get("originalTargetSlide") is not None:
                hotspot["originalTargetSlide"] = resolve["originalTargetSlide"]
            if resolve.get("binarySelfLink"):
                hotspot["binarySelfLink"] = True
            if resolve.get("resolveRationale"):
                hotspot["resolveRationale"] = resolve["resolveRationale"]
            if shape_text:
                hotspot["shapeText"] = shape_text
                if not hotspot.get("label") or hotspot["label"] in ACTION_NAMES.values():
                    hotspot["label"] = shape_text
            if bounds:
                hotspot["bounds"] = normalize_bounds(bounds, width, height)
            if action_code == 6 and action.get("shape_id") is not None and media_bindings_by_shape is not None:
                media_binding = media_bindings_by_shape.get((slide, int(action["shape_id"])))
                if media_binding:
                    hotspot["mediaBindingId"] = media_binding["id"]
                    hotspot["mediaStatus"] = media_binding["status"]
                    bounds_record = hotspot.get("bounds") or {}
                    positive_area = bounds_record.get("width", 0) > 0 and bounds_record.get("height", 0) > 0
                    hotspot["behaviorStatus"] = (
                        "clickable_media"
                        if media_binding.get("status") == "mapped" and positive_area
                        else "mapped_media_zero_area"
                        if media_binding.get("status") == "mapped"
                        else "unresolved_media"
                    )
                    hotspot["clickable"] = media_binding.get("status") == "mapped" and positive_area
                else:
                    hotspot["behaviorStatus"] = "missing_media_binding"
            elif action_code == 0:
                hotspot["behaviorStatus"] = "explicit_noop"
            draft.append(hotspot)

        # Document unresolved / zero-area media (non-clickable residuals).
        apply_media_residual_policy(draft)

        # Sibling hyperlinks after self-link promote (for noop mirror).
        sibling_hls = [
            {
                "targetSlide": h.get("targetSlide"),
                "shapeText": h.get("shapeText"),
                "label": h.get("label"),
                "shapeId": h.get("shapeId"),
            }
            for h in draft
            if h.get("action") == "hyperlink" and h.get("targetSlide") is not None
        ]

        # Pass 2: promote labeled explicit noops.
        for hotspot in draft:
            raw_code = hotspot.pop("_rawActionCode", None)
            if raw_code != 0:
                continue
            shape_text = hotspot.get("shapeText")
            noop_resolve = resolve_explicit_noop(
                slide=slide,
                shape_text=str(shape_text) if shape_text else None,
                next_slide=next_slide,
                sibling_hyperlinks=sibling_hls,
                shape_id=hotspot.get("shapeId"),
            )
            if noop_resolve.get("resolveMethod") and noop_resolve.get("targetSlide") is not None:
                hotspot["action"] = "hyperlink"
                hotspot["targetSlide"] = noop_resolve["targetSlide"]
                hotspot["enabled"] = True
                hotspot["clickable"] = True
                hotspot["behaviorStatus"] = "navigation"
                hotspot["resolveMethod"] = noop_resolve["resolveMethod"]
                hotspot["binaryActionCode"] = 0
                if noop_resolve.get("resolveRationale"):
                    hotspot["resolveRationale"] = noop_resolve["resolveRationale"]
                if shape_text:
                    hotspot["label"] = shape_text

        # Pass 3: document residual selfs; non-clickable when alternate leave exists.
        apply_residual_self_policy(draft, slide)

        # Pass 4: per-run hyperlink hit bands (see apply_run_hit_bands).
        apply_run_hit_bands(draft)
        actions_by_slide[slide] = draft

    screens: list[dict[str, object]] = []
    for index, _slide in enumerate(inventory["slides"], start=1):
        hotspots = actions_by_slide.get(index, [])
        transition = transitions_by_slide.get(index) if transitions_by_slide is not None else None
        animation_slide = animation_by_slide.get(index) if animation_by_slide else None
        layers = layers_by_slide.get(index, []) if layers_by_slide is not None else []
        layer_texts = [str(L["text"]) for L in layers if L.get("text")]
        # Also include shapeText from hotspots for death/continue detection.
        for h in hotspots:
            if h.get("shapeText"):
                layer_texts.append(str(h["shapeText"]))
        self_status = {
            f"{index}:{h.get('shapeId')}": str(h.get("resolveMethod") or "confirmed_self_label_match")
            for h in hotspots
            if h.get("action") == "hyperlink" and h.get("targetSlide") == index
        }
        advancement = build_screen_advancement(
            slide=index,
            total_slides=total_slides,
            transition=transition if isinstance(transition, dict) else None,
            hotspots=hotspots,
            animation_slide=animation_slide if isinstance(animation_slide, dict) else None,
            self_link_status=self_status,
            layer_texts=layer_texts,
        )
        # Runtime-facing subset (full analysis also in generated/advancement_model.json).
        death_terminal = bool(advancement.get("deathTerminal", False))
        terminal_kind = terminal_kind_for_screen(
            death_terminal=death_terminal,
            layer_texts=layer_texts,
            leave_paths=list(advancement.get("leavePaths") or []),
        )
        runtime_advancement = {
            "modes": advancement["modes"],
            "stageClickAdvancesSlide": advancement["stageClickAdvancesSlide"],
            "stageClickResolveMethod": advancement.get("stageClickResolveMethod"),
            "autoAdvance": advancement["autoAdvance"],
            "autoAdvanceDelayMs": advancement["autoAdvanceDelayMs"],
            "nextSequentialSlide": advancement["nextSequentialSlide"],
            "nextSequentialId": advancement["nextSequentialId"],
            "onNextConditionCount": advancement["onNextConditionCount"],
            "leavePaths": advancement["leavePaths"],
            "stuckReason": advancement["stuckReason"],
            "deathTerminal": death_terminal,
            "terminalKind": terminal_kind,
            "terminalNotes": (
                "Death screen: leave via Restart control (PPT Press esc). Optional media may play."
                if terminal_kind == "death"
                else "End card: hyperlink leave and/or Restart; PPT Press esc to exit."
                if terminal_kind == "end_card"
                else "Terminal slide: no further story leave under current decode."
                if terminal_kind
                else None
            ),
        }
        screen = {
            "id": f"slide-{index:03d}",
            "slide": index,
            "image": f"{screen_dir}/slide-{index:03d}.png",
            "hotspots": hotspots,
            "advancement": runtime_advancement,
        }
        if layers_by_slide is not None:
            screen["layers"] = layers_by_slide.get(index, [])
        if slide_meta_by_slide is not None and index in slide_meta_by_slide:
            screen.update(slide_meta_by_slide[index])
        if transition is not None:
            screen["transition"] = transition
        screens.append(screen)
    return screens


def parse_slide_filter(value: str | None) -> set[int] | None:
    if value is None or not str(value).strip() or str(value).strip().lower() == "all":
        return None
    selected: set[int] = set()
    for part in str(value).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start_i, end_i = int(start_s), int(end_s)
            if end_i < start_i:
                start_i, end_i = end_i, start_i
            selected.update(range(start_i, end_i + 1))
        else:
            selected.add(int(part))
    return selected


def copy_screens(
    screen_source: Path | None,
    output_dir: Path,
    screen_dir: str,
    slide_filter: set[int] | None = None,
) -> str:
    if screen_source is None or not screen_source.exists():
        return "pending_publishable_renders"
    screen_output = output_dir / screen_dir
    screen_output.mkdir(parents=True, exist_ok=True)
    copied = 0
    for source in sorted(screen_source.glob("slide-*.png")):
        # slide-012.png -> 12
        try:
            slide_number = int(source.stem.split("-")[1])
        except (IndexError, ValueError):
            slide_number = None
        if slide_filter is not None and slide_number not in slide_filter:
            continue
        shutil.copy2(source, screen_output / source.name)
        copied += 1
    if slide_filter is not None:
        # Partial publish still leaves a complete docs/screens tree if it already existed.
        total = len(list(screen_output.glob("slide-*.png")))
        return "custom_reconstruction" if total else "pending_publishable_renders"
    return "custom_reconstruction" if copied else "pending_publishable_renders"


def copy_audio(audio_manifest_path: Path, output_dir: Path) -> list[dict[str, object]]:
    if not audio_manifest_path.exists():
        return []
    audio_output = output_dir / "assets" / "audio"
    audio_output.mkdir(parents=True, exist_ok=True)
    result = []
    audio_manifest = json.loads(audio_manifest_path.read_text(encoding="utf-8"))
    for entry in audio_manifest:
        copied_outputs = []
        for output in entry.get("outputs", []):
            source_path = Path(output["path"])
            target_path = audio_output / source_path.name
            shutil.copy2(source_path, target_path)
            copied = dict(output)
            copied["path"] = f"assets/audio/{target_path.name}"
            copied_outputs.append(copied)
        copied_entry = dict(entry)
        copied_entry["outputs"] = copied_outputs
        copied_entry["cue"] = source_audio_cue(copied_entry)
        result.append(copied_entry)
    return result


def source_audio_cue(audio_entry: dict[str, object]) -> dict[str, object]:
    source = str(audio_entry.get("source", ""))
    embedded_id = audio_entry.get("embeddedSoundId")
    if embedded_id is not None:
        return {
            "id": f"embedded:{int(embedded_id)}",
            "kind": "embedded_powerpoint_sound",
            "embeddedSoundId": int(embedded_id),
            "trigger": "referenced_by_powerpoint_sound_or_media_atom",
            "loop": False,
            "stop": False,
            "replaceExisting": True,
            "status": "source_backed",
        }
    return {
        "id": SOURCE_AUDIO_CUE_IDS.get(Path(source).name, f"source:{Path(source).stem}"),
        "kind": audio_entry.get("sourceKind", "linked_audio"),
        "trigger": "linked_source_file_inventory",
        "loop": False,
        "stop": False,
        "replaceExisting": True,
        "status": "source_backed" if audio_entry.get("outputs") else "no_browser_outputs",
    }


def legacy_animation_cue_behavior(legacy: dict[str, object] | None, command: str, start_seconds: float) -> dict[str, object]:
    flag_names = set(legacy.get("flagNames", [])) if legacy else set()
    return {
        "trigger": "animation_command",
        "command": command,
        "startSeconds": start_seconds,
        "loop": "loopSound" in flag_names,
        "stop": "stopSound" in flag_names or command == "stop",
        "replaceExisting": "stopSound" not in flag_names,
        "requiresUserGesture": True,
        "source": "AnimationInfoAtom/TimeCommandBehavior",
    }


def build_audio_cues(
    inventory: dict[str, object],
    timing_manifest_path: Path,
    copied_audio: list[dict[str, object]],
    media_bindings: list[dict[str, object]],
) -> list[dict[str, object]]:
    timing = json.loads(timing_manifest_path.read_text(encoding="utf-8")) if timing_manifest_path.exists() else {}
    animations = timing.get("animations", [])
    bindings_by_source: dict[str, list[dict[str, object]]] = {}
    for binding in media_bindings:
        if binding.get("audioSource"):
            bindings_by_source.setdefault(str(binding["audioSource"]), []).append(
                {
                    "id": binding["id"],
                    "slide": binding["slide"],
                    "shapeId": binding["shapeId"],
                    "legacyCueId": binding.get("legacyCueId"),
                    "cueBehavior": binding.get("cueBehavior"),
                }
            )

    cues = []
    for index, entry in enumerate(copied_audio, start=1):
        cue = dict(entry.get("cue") or source_audio_cue(entry))
        cue.update(
            {
                "source": entry.get("source"),
                "sourceIndex": index,
                "outputs": entry.get("outputs", []),
                "status": cue.get("status", entry.get("status")),
                "mediaBindings": bindings_by_source.get(str(entry.get("source")), []),
            }
        )
        embedded_id = entry.get("embeddedSoundId")
        if embedded_id is not None:
            cue["legacySoundAnimations"] = [
                {
                    "slide": item["slide"],
                    "shapeId": item["shapeId"],
                    "recordOffset": item["recordOffset"],
                    "flagNames": item.get("flagNames", []),
                    "behavior": legacy_animation_cue_behavior(item, "play", 0.0),
                }
                for item in animations
                if item.get("soundRef") == embedded_id or item.get("orderId") == embedded_id
            ]
        else:
            cue["legacySoundAnimations"] = []
        cues.append(cue)

    unresolved = [
        {
            "id": f"legacy-unresolved:{binding.get('legacyCueId')}",
            "kind": "unresolved_legacy_media_cue",
            "legacyCueId": binding.get("legacyCueId"),
            "status": "unresolved_audio_id",
            "mediaBinding": {
                "id": binding["id"],
                "slide": binding["slide"],
                "shapeId": binding["shapeId"],
                "cueBehavior": binding.get("cueBehavior"),
            },
            "reason": "Legacy cue id is referenced by a media-shape animation command but is not present in the embedded PowerPoint sound collection or linked source-audio inventory with a recoverable identifier.",
        }
        for binding in media_bindings
        if binding.get("status") != "mapped"
    ]
    return cues + unresolved


def _decode_imso_array(buf: bytes, coff: int, val: int) -> tuple[bytes, int]:
    if val == 0:
        return b"", coff
    if coff + 6 <= len(buf):
        ne, _na, cb = struct.unpack_from("<HHH", buf, coff)
        elem_sz = 4 if cb == 0xFFF0 else (cb if cb < 0x8000 else 4)
        if val == ne * elem_sz and coff + 6 + val <= len(buf):
            return buf[coff : coff + 6 + val], coff + 6 + val
        if val == 6 + ne * elem_sz:
            return buf[coff : coff + val], coff + val
    return buf[coff : coff + val], coff + val


def _officeart_bgr_to_hex(raw: int | None, opacity: int = 65536) -> str | None:
    if raw is None:
        return None
    # Scheme/palette color references have high byte 0x08 (0x08000000..0x08000007).
    # For this deck's default white-bg/black-fg scheme: 0=white, 1=black.
    if (raw & 0xFF000000) == 0x08000000:
        idx = raw & 0xFF
        rgb_map = {0: (255, 255, 255), 1: (0, 0, 0)}
        if idx not in rgb_map:
            return None
        r, g, b = rgb_map[idx]
    elif (raw & 0xFF000000) != 0:
        return None
    else:
        r = raw & 0xFF
        g = (raw >> 8) & 0xFF
        b = (raw >> 16) & 0xFF
    alpha = max(0, min(255, round((opacity / 65536.0) * 255)))
    return f"#{r:02x}{g:02x}{b:02x}{alpha:02x}"


def extract_binary_shape_extras(
    ppt_path: Path,
) -> tuple[dict[int, dict[str, object]], dict[int, str], dict[int, dict[str, int]]]:
    """Extract binary OfficeArt freeforms, WordArt strokes, and callout adjustValues."""
    if olefile is None or not ppt_path.exists():
        return {}, {}, {}
    with olefile.OleFileIO(ppt_path) as ole:
        data = ole.openstream("PowerPoint Document").read()

    freeforms: dict[int, dict[str, object]] = {}
    wordart_strokes: dict[int, str] = {}
    callout_adjs: dict[int, dict[str, int]] = {}

    def walk(buf: bytes, start: int, end: int) -> None:
        pos = start
        while pos + 8 <= end:
            vi, rt, rl = struct.unpack_from("<HHI", buf, pos)
            bs, be = pos + 8, min(pos + 8 + rl, end)
            if rt == 0xF004:
                spid = None
                opts: dict[int, object] = {}
                cpos = bs
                while cpos + 8 <= be:
                    cvi, crt, crl = struct.unpack_from("<HHI", buf, cpos)
                    cb = buf[cpos + 8 : cpos + 8 + crl]
                    if crt == 0xF00A and len(cb) >= 8:
                        spid, _flags = struct.unpack_from("<II", cb, 0)
                    elif crt in (0xF00B, 0xF122):
                        nprops = cvi >> 4
                        coff = nprops * 6
                        for i in range(nprops):
                            if i * 6 + 6 > len(cb):
                                break
                            pf, val = struct.unpack_from("<HI", cb, i * 6)
                            pid = pf & 0x3FFF
                            if pf & 0x8000:
                                cdata, coff = _decode_imso_array(cb, coff, val)
                                opts[pid] = cdata
                            else:
                                opts[pid] = val
                    cpos += 8 + crl
                if spid is not None:
                    # WordArt lineColor: OfficeArt defaults to black (#000000) when fLine
                    # is enabled (0x080008) without an explicit 0x01C0 property.
                    if 192 in opts:
                        lbool = int(opts.get(511, 0)) if isinstance(opts.get(511), int) else 0
                        f_line = bool(lbool & 0x08) if (lbool & 0x080000) else True
                        if f_line:
                            if 448 in opts and isinstance(opts[448], int):
                                lhex = _officeart_bgr_to_hex(int(opts[448]))
                            else:
                                lhex = "#000000ff"
                            if lhex:
                                wordart_strokes[spid] = lhex
                    # Callout adjustValues (0x0147..0x014C = signed 32-bit coords in 21600 space)
                    adjs: dict[str, int] = {}
                    for idx, pid in enumerate((327, 328, 329, 330, 331, 332), start=1):
                        if pid in opts and isinstance(opts[pid], int):
                            adjs[f"adj{idx}"] = struct.unpack("<i", struct.pack("<I", int(opts[pid])))[0]
                    if adjs:
                        callout_adjs[spid] = adjs
                    # Freeform custom geometry (pVertices 0x0145)
                    if 325 in opts and isinstance(opts[325], bytes) and len(opts[325]) >= 6:
                        vraw = opts[325]
                        ne, _na, cb_elem = struct.unpack_from("<HHH", vraw, 0)
                        pts: list[tuple[int, int]] = []
                        if cb_elem in (0xFFF0, 4):
                            for i in range(ne):
                                if 6 + i * 4 + 4 <= len(vraw):
                                    pts.append(struct.unpack_from("<hh", vraw, 6 + i * 4))
                        elif cb_elem == 8:
                            for i in range(ne):
                                if 6 + i * 8 + 8 <= len(vraw):
                                    pts.append(struct.unpack_from("<ii", vraw, 6 + i * 8))
                        segs: list[int] = []
                        if 326 in opts and isinstance(opts[326], bytes) and len(opts[326]) >= 6:
                            sraw = opts[326]
                            sne, _sna, _scb = struct.unpack_from("<HHH", sraw, 0)
                            for i in range(sne):
                                if 6 + i * 2 + 2 <= len(sraw):
                                    segs.append(struct.unpack_from("<H", sraw, 6 + i * 2)[0])
                        else:
                            segs = [0x4000] + [0x0001] * max(len(pts) - 1, 0) + [0x8000]
                        cmds: list[str] = []
                        pi = 0
                        for seg in segs:
                            sg_type = (seg >> 13) & 0x7
                            count = seg & 0x1FFF
                            if seg == 0x4000:
                                if pi < len(pts):
                                    cmds.append(f"M {pts[pi][0]} {pts[pi][1]}")
                                    pi += 1
                            elif seg == 0x6001 or sg_type == 3:
                                cmds.append("Z")
                            elif seg == 0x8000 or sg_type == 4:
                                # End of subpath; continue for multi-stroke scribbles (e.g. "Yah")
                                continue
                            elif sg_type == 0:
                                for _ in range(max(count, 1)):
                                    if pi < len(pts):
                                        cmds.append(f"L {pts[pi][0]} {pts[pi][1]}")
                                        pi += 1
                            elif sg_type == 1:
                                for _ in range(max(count, 1)):
                                    if pi + 2 < len(pts):
                                        p1, p2, p3 = pts[pi], pts[pi + 1], pts[pi + 2]
                                        cmds.append(f"C {p1[0]} {p1[1]} {p2[0]} {p2[1]} {p3[0]} {p3[1]}")
                                        pi += 3
                            elif sg_type == 5:
                                esc = (seg >> 8) & 0x1F
                                cnt = seg & 0xFF
                                if esc == 0x0F and cnt > 0:
                                    for _ in range(cnt):
                                        if pi < len(pts):
                                            cmds.append(f"L {pts[pi][0]} {pts[pi][1]}")
                                            pi += 1
                        gl = int(opts.get(320, 0)) if isinstance(opts.get(320), int) else 0
                        gt = int(opts.get(321, 0)) if isinstance(opts.get(321), int) else 0
                        gr = int(opts.get(322, 21600)) if isinstance(opts.get(322), int) else 21600
                        gb = int(opts.get(323, 21600)) if isinstance(opts.get(323), int) else 21600
                        fbool = int(opts.get(447, 0)) if isinstance(opts.get(447), int) else 0
                        f_filled = bool(fbool & 0x10) if (fbool & 0x100000) else True
                        lbool = int(opts.get(511, 0)) if isinstance(opts.get(511), int) else 0
                        f_line = bool(lbool & 0x08) if (lbool & 0x080000) else True
                        f_op = int(opts.get(386, 65536)) if isinstance(opts.get(386), int) else 65536
                        l_op = int(opts.get(449, 65536)) if isinstance(opts.get(449), int) else 65536
                        fill_hex = _officeart_bgr_to_hex(
                            int(opts[385]) if isinstance(opts.get(385), int) else None, f_op
                        ) if f_filled else None
                        line_hex = _officeart_bgr_to_hex(
                            int(opts[448]) if isinstance(opts.get(448), int) else None, l_op
                        ) if f_line else None
                        if cmds:
                            freeforms[spid] = {
                                "viewBox": [gl, gt, max(gr - gl, 1), max(gb - gt, 1)],
                                "d": " ".join(cmds),
                                "fFilled": f_filled,
                                "fLine": f_line,
                                "fillColor": fill_hex,
                                "lineColor": line_hex,
                            }
            elif (vi & 0xF) == 0xF:
                walk(buf, bs, be)
            pos = be

    walk(data, 0, len(data))
    return freeforms, wordart_strokes, callout_adjs


def _media_stop_after_slides_by_slide(
    animation_by_slide: dict[int, dict[str, object]] | None,
) -> dict[int, int]:
    """Read TL_TPID_MediaStopAfterSlides (variant instance 15) from audio TimeNodes."""
    result: dict[int, int] = {}
    if not animation_by_slide:
        return result
    for slide, entry in animation_by_slide.items():
        stack = list(entry.get("rootTimeNodes") or [])
        while stack:
            node = stack.pop()
            parsed = (node.get("timeNode") or {}).get("parsed") or {}
            if parsed.get("nodeType") == 4:
                for variant in node.get("variants") or []:
                    vp = variant.get("parsed") or {}
                    if variant.get("instance") == 15 and isinstance(vp.get("intValue"), int) and vp["intValue"] > 0:
                        result[int(slide)] = int(vp["intValue"])
            stack.extend(node.get("children") or [])
            stack.extend(node.get("subEffects") or [])
    return result


def build_media_bindings(
    inventory: dict[str, object],
    timing_manifest_path: Path,
    copied_audio: list[dict[str, object]],
    animation_by_slide: dict[int, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    if not timing_manifest_path.exists():
        return []
    timing = json.loads(timing_manifest_path.read_text(encoding="utf-8"))
    legacy_animations = {
        (int(item["slide"]), int(item["shapeId"])): item
        for item in timing.get("animations", [])
        if item.get("shapeId") is not None
    }
    audio_by_embedded_id = {
        int(item["embeddedSoundId"]): item
        for item in copied_audio
        if item.get("embeddedSoundId") is not None and item.get("outputs")
    }
    audio_by_source_name = {
        Path(str(item.get("source", ""))).name: item
        for item in copied_audio
        if item.get("outputs")
    }
    # ProjectStar media resolution: the shape's OfficeArt client-data
    # record 3009 holds a refId into the Document external-media list
    # (extract_ppt media_references). Linked entries resolve to the repo
    # track MP3s; embedded entries resolve to embedded sound ids. This
    # replaces the Goblins-era orderId guess, which does not hold here.
    media_refs = {
        (int(ref["slide"]), int(ref["shape_id"])): ref
        for ref in inventory.get("media_references", [])
        if ref.get("slide") is not None and ref.get("shape_id") is not None
    }
    stop_after_by_slide = _media_stop_after_slides_by_slide(animation_by_slide)
    bindings = []
    for action in inventory.get("interactive_actions", []):
        if int(action.get("action_code", -1)) != 6 or action.get("shape_id") is None:
            continue
        slide = int(action["slide"])
        shape_id = int(action["shape_id"])
        legacy = legacy_animations.get((slide, shape_id))
        media_ref = media_refs.get((slide, shape_id))
        cue_id = None
        audio_entry = None
        if media_ref is not None:
            cue_id = int(media_ref["refId"])
            if media_ref.get("kind") == "linked_file":
                audio_entry = audio_by_source_name.get(str(media_ref.get("fileName")))
            elif media_ref.get("kind") == "embedded_sound":
                audio_entry = audio_by_embedded_id.get(int(media_ref["embeddedSoundId"]))
        binding = {
            "id": f"slide-{slide:03d}-shape-{shape_id}",
            "slide": slide,
            "shapeId": shape_id,
            "actionRecordOffset": action["record_offset"],
            "legacyCueId": cue_id,
            "mediaRef": media_ref,
            "command": "playFrom",
            "startSeconds": 0.0,
            "status": "mapped" if audio_entry else "unresolved_audio_id",
        }
        cue_behavior = legacy_animation_cue_behavior(legacy, "playFrom", 0.0)
        # Embedded SFX must not silence active BGM or sibling SFX (e.g. train pairs).
        if media_ref and media_ref.get("kind") == "embedded_sound":
            cue_behavior["replaceExisting"] = False
            cue_behavior["isSfx"] = True
        elif media_ref and media_ref.get("kind") == "linked_file":
            # Sound Test (slide 358) allows tracks to overlap until Clear/Back per slide note.
            if slide == 358:
                cue_behavior["replaceExisting"] = False
                cue_behavior["stopOnLeaveSlide"] = True
            elif slide in stop_after_by_slide:
                cue_behavior["stopAfterSlides"] = stop_after_by_slide[slide]
        binding["cueBehavior"] = cue_behavior
        if legacy:
            binding["legacyAnimation"] = {
                "recordOffset": legacy["recordOffset"],
                "flagNames": legacy["flagNames"],
                "rawHex": legacy["rawHex"],
            }
        if audio_entry:
            binding["audioSource"] = audio_entry["source"]
            binding["audioOutputs"] = audio_entry["outputs"]
            binding["audioCueId"] = (audio_entry.get("cue") or {}).get("id")
        else:
            binding["unresolvedReason"] = (
                "Shape has no OfficeArt media reference (record 3009) resolving "
                "to a converted audio output."
            )
        bindings.append(binding)
    return bindings


def copy_layers(
    layer_manifest_path: Path,
    output_dir: Path,
    ppt_path: Path | None = None,
) -> tuple[dict[int, list[dict[str, object]]] | None, dict[int, dict[str, object]], dict[str, object]]:
    if not layer_manifest_path.exists():
        return None, {}, {"status": "missing"}

    freeforms, wordart_strokes, callout_adjs = (
        extract_binary_shape_extras(ppt_path) if ppt_path else ({}, {}, {})
    )
    layer_manifest = json.loads(layer_manifest_path.read_text(encoding="utf-8"))
    copied_images = 0
    layers_by_slide: dict[int, list[dict[str, object]]] = {}
    slide_meta_by_slide: dict[int, dict[str, object]] = {}
    layer_output_root = output_dir / "assets" / "slide-assets"
    for slide in layer_manifest.get("slides", []):
        slide_number = int(slide["slide"])
        meta: dict[str, object] = {}
        if slide.get("backgroundColor"):
            meta["backgroundColor"] = slide["backgroundColor"]
        if slide.get("backgroundColorSource"):
            meta["backgroundColorSource"] = slide["backgroundColorSource"]
        if slide.get("background"):
            meta["background"] = slide["background"]
        if meta:
            slide_meta_by_slide[slide_number] = meta
        copied_layers = []
        for layer in slide.get("layers", []):
            copied_layer = dict(layer)
            sid = copied_layer.get("shapeId")
            if copied_layer.get("shapeType") == "NOT_PRIMITIVE" and sid in freeforms:
                ff = freeforms[int(sid)]
                copied_layer["customPath"] = {
                    "viewBox": ff["viewBox"],
                    "d": ff["d"],
                    "fFilled": ff["fFilled"],
                    "fLine": ff["fLine"],
                }
                style = dict(copied_layer.get("style") or {})
                if ff["fFilled"] and not style.get("fillColor") and ff.get("fillColor"):
                    style["fillColor"] = ff["fillColor"]
                if ff["fLine"] and not style.get("lineColor") and ff.get("lineColor"):
                    style["lineColor"] = ff["lineColor"]
                if not ff["fFilled"]:
                    style["fillColor"] = None
                if not ff["fLine"]:
                    style["lineColor"] = None
                copied_layer["style"] = style
            if copied_layer.get("wordArt") and sid in wordart_strokes:
                style = dict(copied_layer.get("style") or {})
                # Binary PPT lineColor (e.g. #000000 on white WordArt Back/Clear/Back) overrides POI #ffffffff echo
                if style.get("fillColor") == "#ffffffff" and style.get("lineColor") == "#ffffffff":
                    style["lineColor"] = wordart_strokes[int(sid)]
                    copied_layer["style"] = style
            if "CALLOUT" in str(copied_layer.get("shapeType") or "") and sid in callout_adjs:
                copied_layer["calloutAdjs"] = callout_adjs[int(sid)]
            if copied_layer.get("type") == "image":
                source_path = Path(str(copied_layer["instancePath"]))
                target_path = layer_output_root / f"slide-{slide_number:03d}" / source_path.name
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, target_path)
                copied_layer["instancePath"] = target_path.relative_to(output_dir).as_posix()
                copied_images += 1
                if copied_layer.get("animatedInstancePath"):
                    # Animated GIF sibling (msOG-extracted): copy alongside
                    # and rewrite to the docs-relative path like instancePath.
                    gif_source = Path(str(copied_layer["animatedInstancePath"]))
                    gif_target = layer_output_root / f"slide-{slide_number:03d}" / gif_source.name
                    gif_target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(gif_source, gif_target)
                    copied_layer["animatedInstancePath"] = gif_target.relative_to(output_dir).as_posix()
            copied_layers.append(copied_layer)
        layers_by_slide[slide_number] = copied_layers

    return layers_by_slide, slide_meta_by_slide, {
        "status": "available",
        "summary": layer_manifest.get("summary", {}),
        "copiedImageInstances": copied_images,
    }


def copy_animation_manifest(animation_manifest_path: Path, output_dir: Path) -> dict[str, object]:
    if not animation_manifest_path.exists():
        return {"status": "missing"}
    animation_manifest = json.loads(animation_manifest_path.read_text(encoding="utf-8"))
    target = output_dir / "animation-manifest.json"
    # Compact JSON cuts Pages payload from ~44 MB to ~11.9 MB (~73% smaller).
    target.write_text(json.dumps(animation_manifest, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    return {
        "status": "available",
        "path": target.relative_to(output_dir).as_posix(),
        "summary": animation_manifest.get("summary", {}),
    }


def load_transitions(timing_manifest_path: Path) -> tuple[dict[int, dict[str, object]], dict[str, object]]:
    if not timing_manifest_path.exists():
        return {}, {"status": "missing"}
    timing = json.loads(timing_manifest_path.read_text(encoding="utf-8"))
    transitions = {int(item["slide"]): item for item in timing.get("transitions", [])}
    return transitions, {"status": "available", "count": len(transitions)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, default=Path("generated/inventory.json"))
    parser.add_argument("--audio-manifest", type=Path, default=Path("generated/audio/audio_manifest.json"))
    parser.add_argument("--output", type=Path, default=Path("docs"))
    parser.add_argument("--screen-dir", default="screens")
    parser.add_argument("--screen-source", type=Path, default=Path("generated/reconstructed"))
    parser.add_argument("--layers", type=Path, default=Path("generated/layers.json"))
    parser.add_argument("--animations", type=Path, default=Path("generated/animations.json"))
    parser.add_argument("--timing", type=Path, default=Path("generated/timing_manifest.json"))
    parser.add_argument(
        "--slides",
        type=str,
        default=None,
        help="Optional subset of screen PNGs to refresh, e.g. 2,14-16. Full manifest is still rebuilt.",
    )
    args = parser.parse_args()

    inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    slide_filter = parse_slide_filter(args.slides)
    screen_status = copy_screens(args.screen_source, args.output, args.screen_dir, slide_filter)
    source_meta = inventory.get("source")
    source_name = (
        source_meta.get("file") or source_meta.get("path")
        if isinstance(source_meta, dict)
        else source_meta
    ) or "ProjectStar Part1 V1.1.ppt"
    ppt_source = Path(str(source_name))
    layers_by_slide, slide_meta_by_slide, layer_status = copy_layers(args.layers, args.output, ppt_source)
    animation_status = copy_animation_manifest(args.animations, args.output)
    transitions_by_slide, transition_status = load_transitions(args.timing)
    animation_by_slide: dict[int, dict[str, object]] = {}
    if args.animations.exists():
        animation_manifest = json.loads(args.animations.read_text(encoding="utf-8"))
        animation_by_slide = {
            int(slide["slide"]): slide for slide in animation_manifest.get("slides") or []
        }
    copied_audio = copy_audio(args.audio_manifest, args.output)
    media_bindings = build_media_bindings(inventory, args.timing, copied_audio, animation_by_slide)
    media_bindings_by_shape = {
        (int(binding["slide"]), int(binding["shapeId"])): binding for binding in media_bindings
    }
    audio_cues = build_audio_cues(inventory, args.timing, copied_audio, media_bindings)
    screens = build_screens(
        inventory,
        args.screen_dir,
        layers_by_slide,
        transitions_by_slide,
        media_bindings_by_shape,
        slide_meta_by_slide,
        animation_by_slide,
    )
    manifest = {
        "title": "Project Star",
        "source": inventory["source"],
        "presentation": inventory["presentation"],
        "startScreen": "slide-001",
        "screenImageStatus": screen_status,
        "layerStatus": layer_status,
        "animationStatus": animation_status,
        "transitionStatus": transition_status,
        "advancementPolicy": {
            "version": 4,
            "manualAdvance": "stage click advances to next sequential slide after OnNext queue is empty",
            "autoAdvance": "timer max(slideTimeMs, animation timeline)",
            "defaultWithoutFlags": "stage click does not change slides",
            "selfContinueToNext": (
                "binary self-hyperlinks (ExHyperlink label Slide N) with continue/start "
                "shape text promote to next sequential slide; provenance on hotspot "
                "(originalTargetSlide, resolveMethod=self_continue_to_next)"
            ),
            "soleImageSelfToNext": (
                "sole image self-hyperlink with no shape text promotes to next "
                "(resolveMethod=sole_image_self_to_next)"
            ),
            "combatAllSelfToNextOutcome": (
                "When EVERY hyperlink on a combat menu is a binary self-link "
                "(attack/LIMIT/flee/magic all target the same slide), promote all "
                "options to the next sequential slide (resolveMethod="
                "combat_all_self_to_next_outcome). Needed for s046 Ubergoblin: "
                "binary labels only 'Slide 46', no win/flee branches exist, entry is "
                "45 auto-advance, and s047 is the authored death cutscene "
                "(15 dmg / player dead) before story continues. Partial combat selfs "
                "on mixed slides (one option self, others leave) are NOT bulk-promoted. "
                "Inventory stays binary-faithful; provenance on each hotspot."
            ),
            "continueTextStageClick": (
                "slides with continue text but no leave path get stage-click-to-next"
            ),
            "interstitialStageClick": (
                "empty/noop-only non-death slides with no leave path get stage-click-to-next"
            ),
            "noopMirrorSibling": (
                "action=none hotspots whose shape text matches a sibling hyperlink "
                "mirror that target (resolveMethod=noop_mirror_sibling_hyperlink)"
            ),
            "noopContinueToNext": (
                "action=none with continue/start shape text promotes to next sequential "
                "(resolveMethod=noop_continue_to_next) when it is the labeled leave control"
            ),
            "residualSelfPolicy": (
                "Binary self-hyperlinks stay target=source (no invented remaps). "
                "Combat option selfs (e.g. s015 -flee) are clickable residual_self_reload "
                "(PPT self-hyperlink reloads the slide). Hub image selfs stay "
                "non-clickable when another leave path exists."
            ),
            "unresolvedMedia": (
                "Legacy audio cue ids missing from extract (known 3/4) stay "
                "documented_unresolved_media non-clickable; no invented sound assets"
            ),
            "zeroAreaMedia": (
                "Mapped media with zero-area bounds stay documented_zero_area_media "
                "non-clickable; automatic playFrom may still run from timing tree"
            ),
            "deathTerminal": (
                "DED/Press esc → terminalKind death, leavePaths restart_only; "
                "end cards may also hyperlink (terminalKind end_card). "
                "UI leave via Restart control (PPT Press esc)."
            ),
            "sourceUnchanged": True,
        },
        "audio": copied_audio,
        "audioCues": audio_cues,
        "mediaBindings": media_bindings,
        "screens": screens,
    }
    output_path = args.output / "game-manifest.json"
    output_path.write_text(json.dumps(manifest, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {output_path} with {len(manifest['screens'])} screens")


if __name__ == "__main__":
    main()
