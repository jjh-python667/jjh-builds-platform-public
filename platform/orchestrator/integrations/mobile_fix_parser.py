"""Validate visual decisions and translate numbered mobile feedback."""

import json
import re
from pathlib import Path

SCORES = ("hero_and_hierarchy", "mobile_layout", "alignment_and_spacing", "interactive_states")
FIELDS = ("target", "problem", "fix_hint")
ANCHOR = re.compile(r"#(\d+)")


def append_handoff(path, heading, lines):
    with Path(path).open("a", encoding="utf-8") as output:
        output.write(f"\n\n## {heading}\n\n" + "\n".join(lines) + "\n")


def visual_decision(raw, previous_minors=()):
    def reject_constant(value):
        raise ValueError(f"Invalid JSON constant {value}")

    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate key in visual response")
        return result

    result = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_object)
    if not isinstance(result, dict) or result.get("verdict") not in ("PASS", "FAIL"):
        raise ValueError("Visual response must contain a PASS or FAIL verdict")
    scores = result.get("scores")
    if not isinstance(scores, dict) or any(
        type(scores.get(key)) is not int or not 1 <= scores[key] <= 5 for key in SCORES
    ):
        raise ValueError("Visual response must contain four integer scores from 1 to 5")
    issues = result.get("issues")
    if not isinstance(issues, list):
        raise ValueError("Visual response must contain an issues array")
    for issue in issues:
        if (not isinstance(issue, dict) or issue.get("severity") not in ("blocker", "minor")
                or issue.get("viewport") not in ("desktop", "mobile")
                or any(not isinstance(issue.get(key), str) or not issue[key].strip() for key in FIELDS)):
            raise ValueError("Invalid visual issue")
    blockers = [issue for issue in issues if issue["severity"] == "blocker"]
    # Fix suggestions can be reworded without changing the affected component or defect.
    fingerprints = sorted({
        json.dumps([issue["viewport"], *(" ".join(issue[key].casefold().split())
                                        for key in ("target", "problem"))], ensure_ascii=False)
        for issue in issues
    }) if issues and not blockers else []
    verdict = result["verdict"]
    if blockers:
        verdict = "FAIL"
    elif fingerprints and set(fingerprints) <= set(previous_minors):
        verdict = "PASS_WITH_MINORS"
    return verdict, blockers, fingerprints


def region_map(regions):
    if not isinstance(regions, list):
        raise ValueError("Expected a list of diff regions")
    result = {}
    for region in regions:
        keys = ("id", "x", "y", "w", "h")
        if (not isinstance(region, dict) or any(type(region.get(key)) is not int for key in keys)
                or min(region["id"], region["w"], region["h"]) < 1
                or min(region["x"], region["y"]) < 0 or region["id"] in result):
            raise ValueError("Invalid diff region")
        result[region["id"]] = region
    return result


def apply_mobile_fix(command, regions_path, handoff_path):
    match = re.fullmatch(r"/fix\s+(\S[\s\S]*)", command.strip())
    if not match:
        raise ValueError("Expected /fix followed by feedback")
    feedback = match[1]
    try:
        regions = region_map(json.loads(Path(regions_path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        regions = {}
    matches = list(ANCHOR.finditer(feedback))
    # Strip leading selectors while preserving references within the user's own prose.
    opinion = re.sub(r"^(?:#\d+[\s,，]*)+", "", feedback).strip() or feedback
    lines = []
    regions = {str(number): region for number, region in regions.items()}
    for number in dict.fromkeys(item[1].lstrip("0") or "0" for item in matches):
        if number not in regions:
            lines.append(f"[定位锚点 #{number}: 无匹配框] 用户要求：{feedback}")
            continue
        region = regions[number]
        coords = ", ".join(f"{key}={region[key]}" for key in ("x", "y", "w", "h"))
        lines.append(f"[定位锚点 #{number}: {coords}] 用户要求：{opinion}")
    if not lines:
        lines.append(f"[无匹配框] 用户要求：{feedback}")
    append_handoff(handoff_path, "手机修改意见", lines)
    return lines
