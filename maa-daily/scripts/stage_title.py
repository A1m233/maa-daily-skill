"""活动准备页复核。只在本次原生导航和资源都能证明目标时启用。"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

from resource_templates import manifest, read
from reward_check import OCR_ITEM
from stage_runtime import TITLE_ROI, VERIFY

# 只避开左下角的小字 OPERATION，保留原区域的右边界，避免截掉编号末位。
CODE_ROI = (923, 72, 142, 41)
EXACT = "VerifyStageExact"
WIDE = "StageTitleWide"
CODE = "StageTitleCode"
PREFIX = "MaaDailyCheck@"
TAIL = ["StagePage", "Sanity", "SanityConfirm"]


@dataclass
class TitleContext:
    stage: str
    device: str
    codes: frozenset[str]
    rechecks: int = 0


def probe_paths(title: TitleContext | None) -> list[list[str]]:
    if title is None:
        return [["VerifyStage", *TAIL]]
    return [["VerifyStage", EXACT, *TAIL], ["VerifyStage", WIDE, CODE, *TAIL]]


def navigation_device(events: list, stage: str) -> str | None:
    """在已通过导航隔离检查的链内，要求最后一次错误之后有选关动作。"""
    active = selected = complete = stopped = False
    chain = None
    for kind, value in events:
        if not kind.startswith(("TaskChain", "SubTask")):
            continue
        identity = (value.get("taskchain"), value.get("taskid"), value.get("uuid"))
        if kind == "TaskChainStart":
            chain = identity
        if (not chain or identity != chain or chain[0] != "Fight" or type(chain[1]) is not int
                or not isinstance(chain[2], str) or not chain[2].strip()):
            return None
        if value.get("subtask") == "StageNavigationTask":
            if kind == "SubTaskStart":
                if active or complete or stopped:
                    return None
                active, selected, complete = True, False, False
            elif kind == "SubTaskCompleted":
                complete, active = active and selected, False
        if kind == "SubTaskError":
            selected = complete = False
            if value.get("subtask") == "StageNavigationTask":
                active = False
        d = value.get("details", {})
        node = d.get("task", "").split("@")[-1]
        if active and kind == "SubTaskCompleted" and node in {"SideStoryStage", "LastBattleStageName"}:
            result = d.get("result", {})
            if (d.get("algorithm") != "OcrDetect" or d.get("action") != "ClickSelf"
                    or not isinstance(result, dict) or result.get("text") != stage):
                return None
            # 原生导航可能再次点击标题本身。标题里的包含匹配不能充当独立选关证据。
            rect = result.get("rect")
            if not isinstance(rect, list) or len(rect) != 4 or any(type(n) is not int for n in rect):
                return None
            x, y, w, h = rect
            if not (0 <= x < x+w <= 1280 and 0 <= y < y+h <= 720):
                return None
            left, top, width, height = TITLE_ROI
            if x+w <= left or y+h <= top or x >= left+width or y >= top+height:
                selected = True
        if kind == "SubTaskStart" and node == "FightBegin" and d.get("action") == "Stop":
            if not complete or stopped:
                return None
            stopped = True
        if kind == "TaskChainCompleted":
            return chain[2] if stopped and complete else None
    return None


def wide_items(ocr: list, first: dict) -> list:
    """回调只含首项，完整列表来自同一封存区间的具名 PipelineAnalyzer 行。"""
    rows = [row for row in ocr if row["node"] == PREFIX + WIDE]
    if len(rows) != 1 or rows[0].get("after") != VERIFY:
        raise ValueError("stage_title_observation_missing_or_repeated")
    raw = rows[0]["result"]
    matches = OCR_ITEM.findall(raw)
    if (not matches or len(matches) != raw.count("{ text: ")
            or not re.fullmatch(r"\[\s*#(?:\s*,\s*#)*\s*\]", OCR_ITEM.sub("#", raw))):
        raise ValueError("stage_title_observation_incomplete")
    items = []
    left, top, width, height = TITLE_ROI
    for text, x, y, w, h, score in matches:
        x, y, w, h = map(int, (x, y, w, h))
        if (not 0 <= float(score) <= 1 or not left <= x < x+w <= left+width
                or not top <= y < y+h <= top+height):
            raise ValueError("stage_title_invalid_observation")
        items.append((text, [x, y, w, h]))
    if (first.get("text"), first.get("rect")) != items[0]:
        raise ValueError("stage_title_callback_mismatch")
    return items


def title_context(config: Path, stage: str, device: str) -> TitleContext | None:
    """仅复用明确的活动关节点。各层代码取并集，低优先级同名/长号也参与否决。"""
    binding = manifest(config)
    if not binding:
        return None
    codes, indexed = set(), set()
    target = stage + "@SideStoryStage"
    activity = False
    user = config / "resource"
    for root in [*(Path(s) for s in binding["roots"]), user]:
        if not root.is_dir():
            return None
        path = root / "stages.json"
        if path.exists():
            rows = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                return None
            layer = {r["code"].upper() for r in rows if isinstance(r.get("code"), str)}
            codes.update(layer)
            if root != user:
                indexed.update(layer)
        found = False
        for path in (root / "tasks").rglob("*.json"):
            tasks = read(path)
            # 保留关卡代号和显式选关节点，避免把 GTToGT-5 一类导航动作当成长号。
            for key in tasks:
                name, _, node_type = key.partition("@")
                if "-" in name and (name == name.upper() or node_type == "SideStoryStage"):
                    codes.add(name.upper())
            if any(PREFIX + key in tasks for key in (EXACT, WIDE, CODE)):
                return None
            if target in tasks:
                node = tasks[target]
                if (found or root == user or not isinstance(node, dict) or node.get("text") != [stage]
                        or node.get("fullMatch") or "baseTask" in node
                        or node.get("algorithm", "OcrDetect") != "OcrDetect"):
                    return None
                found = activity = True
    if not activity or stage not in indexed:
        return None
    return TitleContext(stage, device, frozenset(codes))


def enable_recheck(snapshot: Path) -> None:
    """只修改本轮执行快照。入口名不变，关窗后的同链核验也经过相同分支。"""
    path = snapshot / "resource/tasks/tasks.json"
    nodes = read(path)
    exact = nodes[VERIFY]
    if any(PREFIX + key in nodes for key in (EXACT, WIDE, CODE)):
        raise ValueError("stage_title_resource_conflict")
    nodes[PREFIX + EXACT] = exact
    nodes[VERIFY] = {"algorithm": "JustReturn", "action": "DoNothing", "maxTimes": 1,
                     "next": [PREFIX + EXACT, PREFIX + WIDE]}
    # 原生包含匹配会将回调覆盖为目标值。这里需要无改写的完整候选，不能用它作原文。
    nodes[PREFIX + WIDE] = {"algorithm": "OcrDetect", "text": [], "ocrReplace": [],
                            "isAscii": True, "roi": list(TITLE_ROI), "action": "DoNothing",
                            "postDelay": 300, "next": [PREFIX + CODE], "maxTimes": 1}
    nodes[PREFIX + CODE] = {**exact, "roi": list(CODE_ROI)}
    path.write_text(json.dumps(nodes, ensure_ascii=False), encoding="utf-8")


def validate_wide(context: TitleContext, items: list, code_rect: list) -> None:
    """宽区只接受与相邻标题重叠的残片，窄区必须独立精确命中同一个代号。"""
    titles, labels = [], []
    for text, rect in items:
        token = text.strip(" '\"").upper()
        if "-" in token:
            titles.append((token, rect))
        elif re.fullmatch(r"OPERATIONI?", token.replace(" ", "")):
            labels.append(rect)
        else:
            raise ValueError("stage_title_candidates_ambiguous")
    if len(titles) != 1 or len(labels) > 1:
        raise ValueError("stage_title_candidates_ambiguous")
    token, (x, y, w, h) = titles[0]
    stage = context.stage
    cx, cy, cw, ch = code_rect
    if (not token.endswith(stage) or not x <= cx + cw / 2 < x+w
            or not y <= cy + ch / 2 < y+h or not cx <= x+w/2 < cx+cw):
        raise ValueError("stage_title_conflict")
    prefix = token.removesuffix(stage)
    if prefix:
        if len(labels) != 1 or not "OPERATION".endswith(prefix):
            raise ValueError("stage_title_prefix_unverified")
        lx, ly, lw, lh = labels[0]
        # 标题必须覆盖窄框裁掉的左段，且小字的纵向中心须在代号行内。
        # 仅边角相碰，不能解释代号前多出的字符。
        if not (lx < x < CODE_ROI[0] <= lx+lw < x+w/2 and y <= ly+lh/2 < y+h):
            raise ValueError("stage_title_overlap_unverified")
    # 两个区域都可能丢掉长号开头。用资源里的完整代号排歧，不能只查 OCR 留下的前缀。
    if any(code != stage and code.endswith(stage) for code in context.codes):
        raise ValueError("stage_title_known_code_conflict")
