"""Storage and time-weighted comparison of class-specific hazard intervals."""

import json
import math
from pathlib import Path


def spans_dict(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def finite_number(value):
    return type(value) in (int, float) and abs(value) < math.inf


def run_settings(key, root):
    """Whether timing was requested and which classes the run could predict."""
    from constrained_tier import group_key

    enabled = bool(key["time_spans"]) if "time_spans" in key else None
    if key.get("difficulty_only"):
        return False, set()
    if not key.get("scene_json"):
        return enabled, None
    try:
        scene = json.loads((Path(root) / key["scene_json"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return enabled, None
    group = key.get("group") or "all"
    classes = {c["name"] for s in scene.get("special", {}).get("scenarios", [])
               if group == "all" or group_key(s["name"]) == group
               for c in s["classes"]
               if key.get("unknown_classes") is not False or not c.get("unknown")}
    return enabled, classes


def prediction_available(enabled, spans):
    return enabled is True or (enabled is None and bool(spans_dict(spans)))


def normalize_gt(value, classes, duration=None):
    """Validate a completed human annotation. An empty object is valid GT."""
    if not isinstance(value, dict):
        raise ValueError("위험 시간 구간은 클래스별 구간 목록이어야 합니다")
    out = {}
    for name, intervals in value.items():
        if name not in classes or not isinstance(intervals, list):
            raise ValueError(f"{name}: 점수를 입력한 클래스에만 시간 구간을 추가할 수 있습니다")
        checked = []
        for interval in intervals:
            if not isinstance(interval, list) or len(interval) != 3:
                raise ValueError(f"{name}: 시작·종료 시각과 구간 위험도를 입력하세요")
            start, end, score = interval
            if not (finite_number(start) and finite_number(end) and 0 <= start < end):
                raise ValueError(f"{name}: 0 이상이고 종료보다 앞선 시작 시각을 입력하세요")
            if duration is not None and end > duration:
                raise ValueError(f"{name}: 구간이 영상 길이({duration:.3f}초)를 벗어났습니다")
            if type(score) is not int or not 0 <= score <= 4:
                raise ValueError(f"{name}: 구간 위험도는 0~4 정수여야 합니다")
            checked.append([start, end, score])
        checked.sort()
        if any(a[1] > b[0] for a, b in zip(checked, checked[1:])):
            raise ValueError(f"{name}: 같은 클래스의 구간은 겹칠 수 없습니다")
        if checked:
            out[name] = checked
    return out


def intervals_for(value, duration=None):
    """Read valid intervals and clip them to the video. Unknown scores remain null."""
    intervals = []
    for interval in value if isinstance(value, list) else []:
        if not isinstance(interval, list) or len(interval) < 2:
            continue
        start, end = interval[:2]
        if not (finite_number(start) and finite_number(end)):
            continue
        start = max(start, 0)
        if duration is not None:
            end = min(end, duration)
        if end <= start:
            continue
        score = interval[2] if len(interval) > 2 else None
        if type(score) is not int or not 0 <= score <= 4:
            score = None
        intervals.append((start, end, score))
    return intervals


def summarize(parts):
    totals = {k: 0.0 for k in ("tp", "fp", "fn", "scored_seconds", "score_error")}
    for part in parts:
        for k in totals:
            totals[k] += part[k]
    tp, fp, fn = (totals[k] for k in ("tp", "fp", "fn"))
    totals.update(iou=tp / (tp + fp + fn) if tp + fp + fn else None,
                  precision=tp / (tp + fp) if tp + fp else None,
                  recall=tp / (tp + fn) if tp + fn else None,
                  score_mae=(totals["score_error"] / totals["scored_seconds"]
                             if totals["scored_seconds"] else None))
    return totals


def compare(gt, pred, *, duration=None, classes=None):
    """Compare coverage per class; overlapping model spans use their highest score."""
    if not finite_number(duration) or duration <= 0:
        duration = None
    gt, pred = spans_dict(gt), spans_dict(pred)
    names = set(gt) | set(pred)
    if classes is not None:
        names.intersection_update(classes)
    rows = []
    for name in sorted(names):
        g, p = intervals_for(gt.get(name), duration), intervals_for(pred.get(name), duration)
        edges = sorted({t for start, end, _ in g + p for t in (start, end)})
        if len(edges) < 2:
            continue
        parts = []
        for start, end in zip(edges, edges[1:]):
            gs = [score for a, b, score in g if a <= start < b]
            ps = [score for a, b, score in p if a <= start < b]
            seconds = end - start
            g_score = max((s for s in gs if s is not None), default=None)
            p_score = max((s for s in ps if s is not None), default=None)
            both_scored = g_score is not None and p_score is not None
            parts.append(dict(tp=seconds if gs and ps else 0,
                              fp=seconds if ps and not gs else 0,
                              fn=seconds if gs and not ps else 0,
                              scored_seconds=seconds if both_scored else 0,
                              score_error=seconds * abs(g_score - p_score) if both_scored else 0))
        rows.append(dict(summarize(parts), name=name))
    return dict(summarize(rows), rows=rows)
