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

  python prompt_preview.py --check-preset -
      저장할 프롬프트 파일(stdin 의 JSON: opts, texts, scene_texts)로 여러 옵션
      조합과 모든 클래스의 2차 확인 질문을 조립해 본다.

인자 자리에 - 를 주면 JSON 을 stdin 에서 읽는다(문장 전체를 담으면 명령줄 한도를
넘을 수 있다). JSON 의 texts({항목 id: 문장})와 scene_texts({scene|칸|클래스|번호:
문장})는 원본 파일 대신 쓸 문장이다 - GUI 에서 고치는 중이거나 프롬프트 파일에
저장된 문장. 파일은 건드리지 않고 이 프로세스 안에서만 바꿔 조립한다.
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


def build(o: dict, mark=None, clip_ph: bool = False) -> dict:
    """옵션 -> {text, prompt_sha, chars}. kind: main | followup | recheck.

    mark 는 출처 추적(trace)용 - 분류 체계 파일에서 오는 문장(templates,
    NOT 줄, 공통 규칙, 점수 예시)과 예시 문장을 표식으로 감싸는 함수다.
    clip_ph 면 클립마다 코드가 채우는 값(자차 주행 요약, 1차 답변의 observation)을
    예시 문장 대신 자리표시자 글자({behavior_facts} 등) 그대로 둔다 - GUI 가
    보여 주는 "진짜 프롬프트". 조립 검사(check)는 남은 자리표시자를 찾으므로 끈다.
    """
    import edge_case_mining as E
    from constrained_tier import score_groups
    scene = Path(o.get("scene") or default_scene())
    if not scene.is_absolute():
        scene = ROOT / scene
    E.SCENE_JSON = scene
    E.CAMERA_TEXT = str(o.get("camera") or E.DEFAULT_CAMERA_TEXT)
    labels = _labels(E, scene, bool(o.get("unknown")), o.get("group") or "all")
    notes = E.load_menu_notes(scene)
    labels, notes = _scene_overrides(labels, notes, o.get("scene_texts") or {})
    if mark:
        labels, notes = _mark_scene(labels, notes, mark)
    menu = E.build_class_menu(labels, notes=notes)
    weather_only = bool(o.get("weather_only"))
    # 점수 단계는 항상 켜져 있다(추론에 끄는 플래그가 없다). 날씨만 추론할 때만 빠진다.
    # 옛 프롬프트 파일의 "score" 설정은 무시한다.
    score = not weather_only
    weather = bool(o.get("weather")) or weather_only
    fps = float(o.get("fps") or 2.0)
    n_views = int(o.get("n_views") or 1)
    # 영상 길이(초)를 주면 그 길이가 되는 장수로 바꾼다 - 실제 추론의 도입부는
    # 클립에서 뽑은 장수로 길이를 계산한다(clip_intro).
    if o.get("span"):
        frames = max(1, round(float(o["span"]) * fps)) * n_views
    else:
        frames = int(o.get("frames") or 80)
    as_video = bool(o.get("video", True))
    ts = o.get("time_spans") or None
    intro = E.clip_intro(frames, n_views, fps=fps, as_video=as_video)
    if not o.get("ego", True):
        behavior = ""
    elif clip_ph:
        behavior = "{behavior_facts}"
    else:
        behavior = ("Over these 20 seconds the ego-vehicle slowed from 32 km/h and came "
                    "to a stop for about 4 seconds, then moved off again.")
    kind = o.get("kind") or "main"
    if kind == "followup":
        text = E.followup_time_spans_question(bool(score and score_groups(labels)), labels)
    elif kind == "recheck":
        import recheck_missed as RM
        lab = next((l for l in labels if l["class"] == o.get("cls") and not l["is_normal"]),
                   next(l for l in labels if not l["is_normal"]))
        if behavior and clip_ph:
            behavior = "{behavior}"
        obs = "{observation}" if clip_ph else "<1차 답변의 observation 이 여기 들어간다>"
        text = RM.build_question(intro, behavior, obs, lab,
                                 time_spans=bool(ts), scored=score)
    else:
        text = E.build_nureasoning_prompt(
            menu, labels, behavior_facts=behavior, intro=intro,
            timeline=bool(o.get("timeline")), score_classes=score,
            weather=weather, weather_only=weather_only,
            time_spans=(ts == "inline" and not weather_only),
            weather_tags=bool(o.get("weather_tags")) and weather)
    psha = None
    if not mark:
        # run_config.json 의 prompt_sha 와 같은 계산(옵션이 같다면 같은 값).
        ns = argparse.Namespace(
            use_egomotion=bool(o.get("ego", True)), clip_fps=fps, clip_max_frames=frames,
            clip_video_input=as_video, timeline=bool(o.get("timeline")),
            score_classes=score, weather=weather, weather_only=weather_only,
            time_spans=(None if weather_only else ts),
            weather_tags=bool(o.get("weather_tags")) and weather)
        psha = E._prompt_fingerprint(ns, labels, menu, n_views)
    return {"text": text, "prompt_sha": psha, "chars": len(text), "scene": scene.name,
            "labels": labels, "cls": lab["class"] if kind == "recheck" else None}


def _scene_overrides(labels, notes, texts: dict):
    """분류 체계 파일의 문장을 texts({scene|칸|클래스|번호: 문장})로 바꾼다.
    파일이 그 사이에 바뀌어 없는 자리는 건너뛴다."""
    if not texts:
        return labels, notes
    out = []
    for lab in labels:
        lab = dict(lab)
        c = lab["class"]
        for fld in ("templates", "template_candidates", "excludes"):
            lab[fld] = [texts.get(f"scene|{fld}|{c}|{i}", t)
                        for i, t in enumerate(lab.get(fld) or [])]
        lab["score_examples"] = [[texts.get(f"scene|score_examples|{c}|{i}", ex[0]), ex[1]]
                                 for i, ex in enumerate(lab.get("score_examples") or [])]
        out.append(lab)
    return out, [texts.get(f"scene|menu_notes||{i}", n) for i, n in enumerate(notes)]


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


def _patch_slots(fn) -> dict:
    """등록된 문장 상수마다 fn(항목 id, 지금 문장) 으로 바꿔 끼운다. 이 프로세스
    안에서만 바뀐다(파일은 그대로). 반환: {항목 id: 바꾸기 전 문장}."""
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
            rebind(orig, fn(s["id"], orig))
            continue
        cont, parent, pkey = getattr(mod, var), None, None
        for k in path[:-1]:
            parent, pkey, cont = cont, k, cont[k]
        last = path[-1]
        originals[s["id"]] = cont[last]
        if isinstance(cont, tuple):
            new = tuple(fn(s["id"], v) if i == last else v for i, v in enumerate(cont))
            if parent is None:
                rebind(cont, new)
            else:
                parent[pkey] = new
        else:
            cont[last] = fn(s["id"], cont[last])
    return originals


def apply_texts(texts: dict) -> None:
    """원본 문장 대신 texts({항목 id: 문장})를 쓰게 한다. 없는 id 는 원본 그대로.
    같은 문자열 객체를 여러 이름이 가리켜도 모두 바뀌도록 _patch_slots 를 쓴다."""
    if texts:
        _patch_slots(lambda sid, cur: texts.get(sid, cur))


def _install_marks() -> dict:
    """등록된 문장 상수를 모두 표식으로 감싸고 fill 이 값을 감싸게 바꾼다.
    반환: {항목 id: 감싸기 전 문장}."""
    import prompts
    import edge_case_mining     # noqa: F401
    import recheck_missed       # noqa: F401
    mods = [m for m in list(sys.modules.values())
            if getattr(m, "__file__", None) and Path(m.__file__).resolve().parent == ROOT]

    def rebind(orig, new):
        for m in mods:
            for k, v in list(vars(m).items()):
                if v is orig:
                    setattr(m, k, new)

    originals = _patch_slots(_mk)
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
    """실제 프롬프트(build 와 같은 글) + 글자마다의 출처 트리.

    o["texts"] / o["scene_texts"] 가 있으면 원본 대신 그 문장으로 조립한다(GUI 에서
    고치는 중이거나 프롬프트 파일에 저장된 문장). 클립마다 달라지는 값은
    자리표시자 글자 그대로 둔다(clip_ph).
    """
    import edge_case_mining as E
    apply_texts(o.get("texts") or {})
    plain = build(o, clip_ph=True)
    out = {k: plain[k] for k in ("text", "prompt_sha", "chars", "scene", "cls")}
    scene = ROOT / plain["scene"]
    # 클래스 목록(2차 확인 목록과 Unknown 클래스 표시용) - Unknown 을 꺼도 다 낸다.
    all_labels = _labels(E, scene, True, "all")
    out["classes"] = [{"name": l["class"], "group": l["scenario"],
                       "unknown": bool(l.get("unknown"))}
                      for l in all_labels if not l["is_normal"]]
    # 분류 체계 파일의 문장(원본) - 꺼 둔 Unknown 클래스의 문장도 고칠 수 있게 전부.
    out["scene_parts"] = _scene_parts(scene, all_labels, E.load_menu_notes(scene))
    originals = _install_marks()
    marked = build(o, mark=_mk, clip_ph=True)
    tree = _parse(marked["text"])
    out["depths"] = _depths(o)
    out["trace_ok"] = strip_marks(marked["text"]) == plain["text"]
    if not out["trace_ok"]:
        out["tree"] = [plain["text"]]
        out["trace_error"] = "표식을 뺀 글이 실제 프롬프트와 달라 파트를 나누지 못했습니다"
        return out
    # 문장 노드의 직속 글자를 다시 이으면 그 문장이어야 한다 - 그래야 화면이
    # 편집 중인 문장으로 그 자리를 바로 다시 그릴 수 있다.
    st = o.get("scene_texts") or {}
    texts = dict(originals)
    texts.update({k: st.get(k, v["text"]) for k, v in out["scene_parts"].items()})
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
    out["texts"] = {k: str(texts[k]) for k in used if k in texts}
    return out


# 목록의 들여쓰기(위계)를 정할 때 함께 조립해 보는 설정. 지금 설정에서 빠진 문장도
# 어디에 들어가는 문장인지 알 수 있게 옵션을 하나씩 켜 본다.
_DEPTH_VARIANTS = {
    "main": [{}, {"timeline": 1}, {"video": 0}, {"ego": 1}, {"weather": 1, "weather_tags": 1},
             {"time_spans": "inline"}, {"unknown": 1}, {"weather_only": 1, "weather_tags": 1}],
    "recheck": [{}, {"ego": 1}, {"unknown": 1}],
}


def _depths(o: dict) -> dict:
    """문장 id -> 몇 겹의 문장 안에 들어가는가(0 = 맨 바깥 틀). 자리표시자로 채운 값은
    "{이름}" 키로 함께 낸다. 여러 설정으로 조립해 가장 얕은 값을 쓴다. 표식을
    설치한(_install_marks) 뒤에 부른다."""
    dep: dict[str, int] = {}

    def walk(ns, d):
        for n in ns:
            if isinstance(n, dict):
                key = n["id"] if n["k"] == "s" else "{" + n["id"] + "}"
                dep[key] = min(dep.get(key, d), d)
                walk(n["c"], d + (n["k"] == "s"))

    for v in _DEPTH_VARIANTS.get(o.get("kind") or "main", [{}]):
        try:
            walk(_parse(build(dict(o, **v), mark=_mk, clip_ph=True)["text"]), 0)
        except Exception:        # noqa: BLE001  (들여쓰기용이라 실패해도 목록은 그린다)
            pass
    return dep


def check_preset(p: dict) -> dict:
    """프롬프트 파일(opts, texts, scene_texts)로 조립해 본다. 저장 전에 GUI 가 부른다.

    파일의 설정 하나만이 아니라 옵션 조합 전체를 만들어 본다 - 추론 탭에서 이
    파일을 불러 옵션을 바꿔 돌릴 수 있기 때문이다."""
    import prompt_registry as R
    apply_texts(p.get("texts") or {})
    leftover = re.compile(r"\{(" + "|".join(sorted(R.PH)) + r")\}")
    base = dict(p.get("opts") or {})
    base["scene_texts"] = p.get("scene_texts") or {}
    base.pop("kind", None)
    n, bad = 0, []

    def run(o, what):
        nonlocal n
        t = build(o)["text"]
        n += 1
        m = leftover.search(t)
        if m:
            bad.append(f"{what}: 채워지지 않은 {m.group(0)}")

    run(dict(base), "저장할 설정")
    for tl, w, ts, wt, ego in itertools.product([0, 1], [0, 1], [None, "inline"],
                                                [0, 1], [0, 1]):
        run(dict(base, timeline=tl, weather=w, time_spans=ts, weather_tags=wt,
                 ego=ego, weather_only=0, unknown=1),
            f"timeline={tl} weather={w} time_spans={ts} tags={wt} ego={ego}")
    for wt in (0, 1):
        run(dict(base, weather_only=1, weather_tags=wt), f"날씨만 추론 tags={wt}")
    import edge_case_mining as E
    scene = Path(base.get("scene") or default_scene())
    for lab in _labels(E, scene if scene.is_absolute() else ROOT / scene, True, "all"):
        if not lab["is_normal"]:
            run(dict(base, kind="recheck", cls=lab["class"], unknown=1),
                f"2차 확인 {lab['class']}")
    return {"ok": not bad, "n": n, "errors": bad[:10]}


def check() -> dict:
    import prompt_registry as R
    known = set(R.PH)
    leftover = re.compile(r"\{(" + "|".join(sorted(known)) + r")\}")
    n = 0
    bad = []
    combos = itertools.product([0, 1], [0, 1], [None, "inline", "followup"],
                               [0, 1], [0, 1])
    for tl, w, ts, wt, ego in combos:
        for kind in ("main", "followup"):
            o = dict(timeline=tl, weather=w, time_spans=ts, weather_tags=wt,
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


def _arg_json(v: str) -> dict:
    """인자 JSON. - 면 stdin 에서 읽는다."""
    return json.loads((sys.stdin.read() if v == "-" else v) or "{}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--check-preset")
    ap.add_argument("--preview")
    ap.add_argument("--trace")
    a = ap.parse_args()
    try:
        if a.check:
            out = check()
        elif a.check_preset is not None:
            out = check_preset(_arg_json(a.check_preset))
        elif a.trace is not None:
            out = trace(_arg_json(a.trace))
        else:
            o = _arg_json(a.preview or "")
            apply_texts(o.get("texts") or {})
            out = build(o)
            out.pop("labels", None)
    except Exception as e:            # 화면에 그대로 보여 줄 메시지
        import traceback
        out = {"ok": False, "errors": [f"{type(e).__name__}: {e}"],
               "trace": traceback.format_exc()[-2000:]}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
