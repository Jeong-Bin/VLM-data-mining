#!/usr/bin/env python3
"""GUI [프롬프트] 탭의 조립 검사와 미리보기. 추론과 같은 파이썬(base)으로 돌린다.

  python prompt_preview.py --check
      옵션 조합 여러 개로 실제 프롬프트를 만들어 본다. import 나 조립이 실패하거나
      채워지지 않은 자리표시자가 남으면 실패. GUI 가 문장을 고쳐 쓴 직후 부르고,
      실패하면 파일을 되돌린다.

  python prompt_preview.py --preview '{"weather": true, ...}'
      그 옵션으로 실제 모델에 들어갈 프롬프트 전문과 prompt_sha 를 JSON 으로 낸다.

  python prompt_preview.py --trace '{"weather": true, ...}'
      --preview 에 더해, 전문의 각 구간이 어느 문장 상수(또는 분류 체계 파일의
      어느 칸)에서 왔는지 트리로 낸다. GUI [프롬프트] 탭이 이것으로 그린다.

gui_server 는 표준 라이브러리만 쓰고 이 스크립트는 edge_case_mining(cv2/av)을
import 하므로 별도 프로세스로 부른다. 매번 새 프로세스라 방금 고친 파일을 읽는다.
"""
from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def default_scene() -> Path:
    """가장 최신 scene_category_*.json. config.SCENE_JSON(3.0)은 지금 기준표와
    눈금이 맞지 않아 조립이 실패하므로 기본값으로 쓰지 않는다."""
    def ver(p):
        return tuple(int(x) for x in re.findall(r"\d+", p.stem))
    return max(ROOT.glob("scene_category_*.json"), key=ver)


def _labels(E, scene: Path, unknown: bool, group: str):
    from constrained_tier import group_key
    labels = E.load_labels(scene)
    if not unknown:
        labels = [l for l in labels if not l.get("unknown")]
    if group and group != "all":
        labels = [l for l in labels if l["is_normal"] or group_key(l["scenario"]) == group]
    return labels


def build(o: dict, mark=None) -> dict:
    """옵션 -> {text, prompt_sha, chars}. kind: main | followup | recheck.

    mark 는 출처 추적(trace)용 - 분류 체계 파일에서 오는 문장(templates,
    NOT 줄, 공통 규칙, 점수 예시)과 예시 문장을 표식으로 감싸는 함수다.
    """
    import edge_case_mining as E
    from constrained_tier import score_groups
    scene = Path(o.get("scene") or default_scene())
    if not scene.is_absolute():
        scene = ROOT / scene
    E.SCENE_JSON = scene
    labels = _labels(E, scene, bool(o.get("unknown")), o.get("group") or "all")
    notes = E.load_menu_notes(scene)
    if mark:
        labels, notes = _mark_scene(labels, notes, mark)
    menu = E.build_class_menu(labels, notes=notes)
    weather_only = bool(o.get("weather_only"))
    score = bool(o.get("score", True)) and not weather_only
    weather = bool(o.get("weather")) or weather_only
    fps = float(o.get("fps") or 2.0)
    frames = int(o.get("frames") or 80)
    n_views = int(o.get("n_views") or 1)
    as_video = bool(o.get("video", True))
    ts = o.get("time_spans") or None
    intro = E.clip_intro(frames, n_views, fps=fps, as_video=as_video)
    behavior = ("Over these 20 seconds the ego-vehicle slowed from 32 km/h and came "
                "to a stop for about 4 seconds, then moved off again. "
                "(예시 문장 - 실제로는 클립마다 egomotion 이 만든다)"
                if o.get("ego", True) else "")
    if mark and behavior:
        behavior = mark("@behavior", behavior)
    kind = o.get("kind") or "main"
    if kind == "followup":
        text = E.followup_time_spans_question(bool(score and score_groups(labels)), labels)
    elif kind == "recheck":
        import recheck_missed as RM
        lab = next((l for l in labels if l["class"] == o.get("cls") and not l["is_normal"]),
                   next(l for l in labels if not l["is_normal"]))
        obs = "<1차 답변의 observation 이 여기 들어간다>"
        text = RM.build_question(intro, behavior, mark("@observation", obs) if mark else obs,
                                 lab)
    else:
        text = E.build_nureasoning_prompt(
            menu, labels, behavior_facts=behavior, intro=intro,
            timeline=bool(o.get("timeline")), score_classes=score,
            weather=weather, weather_only=weather_only,
            explain_traj=bool(o.get("explain_traj")),
            time_spans=(ts == "inline" and not weather_only),
            weather_tags=bool(o.get("weather_tags")) and weather)
    psha = None
    if not mark:
        # run_config.json 의 prompt_sha 와 같은 계산(옵션이 같다면 같은 값).
        ns = argparse.Namespace(
            use_egomotion=bool(o.get("ego", True)), clip_fps=fps, clip_max_frames=frames,
            clip_video_input=as_video, timeline=bool(o.get("timeline")),
            score_classes=score, weather=weather, weather_only=weather_only,
            explain_traj=bool(o.get("explain_traj")),
            time_spans=(None if weather_only else ts),
            weather_tags=bool(o.get("weather_tags")) and weather)
        psha = E._prompt_fingerprint(ns, labels, menu, n_views)
    return {"text": text, "prompt_sha": psha, "chars": len(text), "scene": scene.name,
            "labels": labels}


# ---------------------------------------------------------------------------
# 출처 추적 - 조립된 프롬프트의 글자마다 어느 문장(상수)에서 왔는지
# ---------------------------------------------------------------------------
# 각 문장 상수를 보이지 않는 표식으로 감싸고, fill() 이 채우는 값도 감싼 채
# 한 번 더 조립한다. 표식을 뺀 결과가 실제 프롬프트와 글자 하나까지 같을 때만
# 나눈 결과를 쓴다(코드가 문장을 잘라 쓰는 곳이 생기면 trace_ok=False).
OPEN, VOPEN, SEP, CLOSE = "\ue000", "\ue003", "\ue001", "\ue002"
_MARK_RE = re.compile("[\ue000\ue003]([^\ue001]*)\ue001|\ue002")


def _mk(tag: str, text) -> str:
    return OPEN + tag + SEP + str(text) + CLOSE


def strip_marks(s: str) -> str:
    return _MARK_RE.sub("", s)


def _mark_scene(labels, notes, mk):
    """분류 체계 파일에서 오는 문장에 표식. id = scene|칸|클래스|번호."""
    out = []
    for lab in labels:
        lab = dict(lab)
        if not lab["is_normal"]:
            c = lab["class"]
            fld = "templates" if lab["templates"] else "template_candidates"
            lab[fld] = [mk(f"scene|{fld}|{c}|{i}", t) for i, t in enumerate(lab[fld])]
            lab["excludes"] = [mk(f"scene|excludes|{c}|{i}", t) if str(t).strip() else t
                               for i, t in enumerate(lab["excludes"])]
            lab["score_examples"] = [[mk(f"scene|score_examples|{c}|{i}", ex[0]), ex[1]]
                                     for i, ex in enumerate(lab["score_examples"] or [])]
        out.append(lab)
    return out, [mk(f"scene|menu_notes||{i}", n) for i, n in enumerate(notes)]


def _install_marks() -> dict:
    """등록된 문장 상수를 모두 표식으로 감싸고 fill 이 값을 감싸게 바꾼다.
    이 프로세스 안에서만 바뀐다(파일은 그대로). 반환: {항목 id: 원래 문장}."""
    import prompts
    import constrained_tier
    import edge_case_mining     # noqa: F401  (from-import 한 이름까지 바꾸려고 먼저 올린다)
    import recheck_missed       # noqa: F401
    import prompt_registry as R
    mods = [m for m in list(sys.modules.values())
            if getattr(m, "__file__", None) and Path(m.__file__).resolve().parent == ROOT]

    def rebind(orig, new):
        for m in mods:
            for k, v in list(vars(m).items()):
                if v is orig:
                    setattr(m, k, new)

    files = {"prompts.py": prompts, "constrained_tier.py": constrained_tier}
    originals = {}
    for s in R.slots():
        mod, var, path = files[s["file"]], s["var"], s["path"]
        if not path:
            orig = getattr(mod, var)
            originals[s["id"]] = orig
            rebind(orig, _mk(s["id"], orig))
            continue
        cont, parent, pkey = getattr(mod, var), None, None
        for k in path[:-1]:
            parent, pkey, cont = cont, k, cont[k]
        last = path[-1]
        originals[s["id"]] = cont[last]
        if isinstance(cont, tuple):
            new = tuple(_mk(s["id"], v) if i == last else v for i, v in enumerate(cont))
            if parent is None:
                rebind(cont, new)
            else:
                parent[pkey] = new
        else:
            cont[last] = _mk(s["id"], cont[last])

    orig_fill = prompts.fill

    def traced_fill(template, **values):
        return orig_fill(template, **{k: VOPEN + k + SEP + str(v) + CLOSE
                                      for k, v in values.items()})
    rebind(orig_fill, traced_fill)
    return originals


def _parse(s: str) -> list:
    """표식이 든 글 -> 트리. 노드: 문자열 | {"k": "s"(문장) | "v"(채운 값), "id", "c"}."""
    root = {"c": []}
    stack = [root]
    pos = 0
    for m in _MARK_RE.finditer(s):
        if m.start() > pos:
            stack[-1]["c"].append(s[pos:m.start()])
        if m.group(0) == CLOSE:
            if len(stack) > 1:
                stack.pop()
        else:
            node = {"k": "s" if m.group(0)[0] == OPEN else "v", "id": m.group(1), "c": []}
            stack[-1]["c"].append(node)
            stack.append(node)
        pos = m.end()
    if pos < len(s):
        stack[-1]["c"].append(s[pos:])
    return root["c"]


def _walk(nodes, fn):
    for n in nodes:
        if isinstance(n, dict):
            fn(n)
            _walk(n["c"], fn)


def _scene_parts(scene: Path, labels, notes) -> dict:
    import prompt_registry as R
    parts = {}
    for lab in labels:
        if lab["is_normal"]:
            continue
        c = lab["class"]
        fld = "templates" if lab["templates"] else "template_candidates"
        for i, t in enumerate(lab[fld]):
            parts[f"scene|{fld}|{c}|{i}"] = {
                "title": f"{c} · 예시 {i + 1}" + (" (후보 문장)" if fld != "templates" else ""),
                "text": t}
        for i, t in enumerate(lab["excludes"]):
            parts[f"scene|excludes|{c}|{i}"] = {"title": f"{c} · NOT 줄 {i + 1}", "text": t}
        for i, ex in enumerate(lab["score_examples"] or []):
            parts[f"scene|score_examples|{c}|{i}"] = {
                "title": f"{c} · 점수 예시 {i + 1} (→ {ex[1]}점)", "text": ex[0]}
    for i, n in enumerate(notes):
        parts[f"scene|menu_notes||{i}"] = {"title": f"클래스 공통 규칙 {i + 1}", "text": n}
    for p in parts.values():
        p["sha"] = R.sha(p["text"])
        p["file"] = scene.name
    return parts


def trace(o: dict) -> dict:
    """실제 프롬프트(build 와 같은 글) + 글자마다의 출처 트리."""
    plain = build(o)
    out = {k: plain[k] for k in ("text", "prompt_sha", "chars", "scene")}
    originals = _install_marks()
    marked = build(o, mark=_mk)
    tree = _parse(marked["text"])
    out["trace_ok"] = strip_marks(marked["text"]) == plain["text"]
    if not out["trace_ok"]:
        out["tree"] = [plain["text"]]
        out["trace_error"] = "표식을 뺀 글이 실제 프롬프트와 달라 파트를 나누지 못했습니다"
        return out
    import edge_case_mining as E
    scene = ROOT / plain["scene"]
    out["scene_parts"] = _scene_parts(scene, plain["labels"], E.load_menu_notes(scene))
    # 문장 노드의 직속 글자를 다시 이으면 원래 문장이어야 한다 - 그래야 화면이
    # 편집 중인 문장으로 그 자리를 바로 다시 그릴 수 있다.
    texts = dict(originals)
    texts.update({k: v["text"] for k, v in out["scene_parts"].items()})
    used = set()

    def chk(n):
        if n["k"] != "s":
            return
        used.add(n["id"])
        rebuilt = "".join(x if isinstance(x, str) else "{" + x["id"] + "}"
                          for x in n["c"] if isinstance(x, str) or x["k"] == "v")
        if n["id"] in texts and rebuilt != str(texts[n["id"]]):
            n["live"] = False
    _walk(tree, chk)
    out["tree"] = tree
    out["used"] = sorted(used)
    return out


def check() -> dict:
    import prompt_registry as R
    known = set(R.PH)
    leftover = re.compile(r"\{(" + "|".join(sorted(known)) + r")\}")
    n = 0
    bad = []
    combos = itertools.product([0, 1], [0, 1], [0, 1], [None, "inline", "followup"],
                               [0, 1], [0, 1])
    for tl, sc, w, ts, wt, ego in combos:
        for kind in ("main", "followup"):
            o = dict(timeline=tl, score=sc, weather=w, time_spans=ts, weather_tags=wt,
                     ego=ego, unknown=1, kind=kind)
            t = build(o)["text"]
            n += 1
            m = leftover.search(t)
            if m:
                bad.append(f"{kind} {o}: 채워지지 않은 {m.group(0)}")
    for wt in (0, 1):
        t = build(dict(weather_only=1, weather_tags=wt))["text"]
        n += 1
        if leftover.search(t):
            bad.append(f"weather_only: 채워지지 않은 {leftover.search(t).group(0)}")
    import edge_case_mining as E
    labels = _labels(E, default_scene(), True, "all")
    for lab in labels:
        if lab["is_normal"]:
            continue
        t = build(dict(kind="recheck", cls=lab["class"], unknown=1))["text"]
        n += 1
        if leftover.search(t):
            bad.append(f"recheck {lab['class']}: 채워지지 않은 {leftover.search(t).group(0)}")
    for av, nv in itertools.product([True, False], [1, 3]):
        t = E.clip_intro(80, nv, fps=2.0, as_video=av)
        n += 1
        if leftover.search(t):
            bad.append(f"intro: 채워지지 않은 {leftover.search(t).group(0)}")
    return {"ok": not bad, "n": n, "errors": bad[:10]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--preview")
    ap.add_argument("--trace")
    a = ap.parse_args()
    try:
        if a.check:
            out = check()
        elif a.trace is not None:
            out = trace(json.loads(a.trace or "{}"))
        else:
            out = build(json.loads(a.preview or "{}"))
            out.pop("labels", None)
    except Exception as e:            # 화면에 그대로 보여 줄 메시지
        import traceback
        out = {"ok": False, "errors": [f"{type(e).__name__}: {e}"],
               "trace": traceback.format_exc()[-2000:]}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
