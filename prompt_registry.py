#!/usr/bin/env python3
"""GUI [프롬프트] 탭의 백엔드 - VLM 에 들어가는 문장을 원본 .py 에서 읽고 고쳐 쓴다.

프롬프트 문장은 세 파일의 모듈 상수에 있다.
  prompts.py          P_* 템플릿(단계 지시, 과제 설명, JSON 양식, 이어 묻기 ...)과
                      날씨 눈금(WEATHER_SCALES / WEATHER_ONLY)
  constrained_tier.py 주행 난이도 기준표(묶음/클래스별 0~4 칸 문장과 제목)
문장을 어느 조건에서 어떤 순서로 잇는지는 edge_case_mining.py 등의 코드가 정하고,
여기서는 문장만 다룬다.

고쳐 쓰는 방법: 파일을 ast 로 읽어 그 상수(또는 dict/tuple 안의 한 값)의 문자열
리터럴 위치를 찾고, 그 범위만 새 리터럴로 바꾼다. 주석과 나머지 코드는 한 글자도
건드리지 않는다. 쓰기 전에
  - 자리표시자({name})가 원래와 같은지 (빠지거나 새로 생기면 조립이 깨진다)
  - 새 파일을 다시 읽었을 때 그 값이 새 문장과 같고, 같은 파일의 다른 항목은
    그대로인지
를 확인한다. 저장 뒤의 조립 검사(실제 추론 환경에서 프롬프트를 만들어 보기)와
실패 시 원복은 호출하는 쪽(gui_server)이 prompt_preview.py 로 한다.

gui_server 와 같은 이유로 표준 라이브러리만 쓴다(프로젝트 모듈도 import 하지
않는다 - 서버 프로세스에 올라간 옛 모듈이 아니라 지금 파일을 읽어야 한다).
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import subprocess
import threading
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / "gui" / "prompt_history.jsonl"
PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")   # prompts._PLACEHOLDER 와 같게
_lock = threading.Lock()

# 자리표시자 설명 - 화면에 칩으로 보인다.
PH = {
    "intro": "도입부 전체 (영상/이미지 도입 문장)",
    "traj_note": "궤적 설명 문장 (--explain-traj 일 때만, 아니면 빈 값)",
    "fact_block": "자차 주행 정보 블록 (--use-egomotion 일 때만)",
    "job_note": "과제 보충 문장 (점수 단계 유무에 따라 둘 중 하나)",
    "class_menu": "클래스 메뉴 ([클래스 정의]의 templates / NOT this class)",
    "influence_ref": "'5단계에서 따로 채점' 문구 (점수 단계가 있을 때만)",
    "steps": "1~7단계 지시 전체",
    "answer": "JSON 응답 양식 전체",
    "behavior_use": "자차 정보의 쓰임 (점수 단계 유무에 따라 둘 중 하나)",
    "behavior_facts": "egomotion 이 만든 자차 주행 요약 문장",
    "horizon": "궤적 길이(초)",
    "step_no": "이 단계의 번호 (켠 옵션에 따라 달라짐)",
    "prev_step": "바로 앞 단계 번호",
    "who": "채점할 묶음 이름 ('each group - A and B -' / 'the group A')",
    "rubric_body": "묶음별 기준표 (기준표 항목 + score_examples)",
    "behavior_hint": "자차 감속 해석 주의 문장 (egomotion 일 때만)",
    "own_scale": "따로 재는 클래스(Unpaved road)의 구간 채점 문장",
    "name": "이름 (클래스 / 날씨 축)",
    "scale": "눈금 (예: 0, 1 or 3 / 기준표 칸 목록)",
    "group": "묶음 이름 (Dynamic object / Driving environment)",
    "wmin": "날씨 최솟값 (0)",
    "wmax": "날씨 최댓값 (4)",
    "factors": "날씨 4축 (축 문장 + 눈금) 전체",
    "key": "날씨 축의 JSON 키",
    "only": "그 축에서 볼 것 (날씨 축 한정 문장)",
    "observation_field": "observation 칸 안내 (--timeline 여부에 따라)",
    "elements_field": "unusual_elements 칸 안내",
    "fields": "점수·구간·날씨·태그 칸들",
    "weather_block": "날씨 단계 본문 전체",
    "tags_block": "비/눈/안개 태그 지시 (--weather-tags 일 때만)",
    "span": "영상 길이(초)",
    "camera": "카메라 이름 (front-wide 등)",
    "fps": "초당 프레임 수",
    "what": "무엇을 보여주는지 (이미지 장수/뷰 설명)",
    "n_frames": "이미지 장수",
    "n_views": "카메라 뷰 수",
    "gap": "이미지 간격(초)",
    "facts": "자차 주행 정보 블록 (있을 때만)",
    "observation": "1차 답변의 observation",
    "entry": "그 클래스 하나의 메뉴 줄",
    "title": "기준표 제목",
    "present": "있을 때 줄 수 있는 점수 (예: 1, 2, 3 or 4)",
    "behavior": "자차 주행 요약 문장",
}

P = "prompts.py"
CT = "constrained_tier.py"

# 분류 -> 항목. (파일, 변수, 키 경로, 제목, 설명, 쓰이는 조건)
CATEGORIES = [
    ("도입부", "영상(또는 이미지)을 소개하는 첫 문단. 모든 프롬프트의 맨 앞.", [
        (P, "P_INTRO_VIDEO", (), "영상 입력 도입부", "영상 한 편으로 넣을 때(기본).", "기본"),
        (P, "P_INTRO_IMAGES", (), "이미지 입력 도입부", "프레임을 낱장 이미지로 넣을 때.", "--clip-no-video-input"),
        (P, "P_INTRO_WHAT_ONE_VIEW", (), "이미지 설명 (뷰 1개)", "이미지 입력 도입부의 {what}.", "--clip-no-video-input, 단일 뷰"),
        (P, "P_INTRO_WHAT_VIEWS", (), "이미지 설명 (뷰 여러 개)", "이미지 입력 도입부의 {what}.", "--clip-no-video-input, 3뷰"),
    ]),
    ("과제 설명", "무엇을 찾는지와 클래스 메뉴를 감싸는 본문. 메뉴의 클래스 문장은 [클래스 정의] 탭에서 고친다.", [
        (P, "P_TASK", (), "본문 틀", "도입부 다음부터 JSON 양식까지 전체의 뼈대.", "기본(날씨만 추론 제외)"),
        (P, "P_JOB_NOTE_SCORED", (), "과제 보충 (점수 단계 있음)", "탐지는 난이도와 무관하다는 문장.", "점수 단계 on(기본)"),
        (P, "P_JOB_NOTE_UNSCORED", (), "과제 보충 (점수 단계 없음)", "", "점수 단계 off"),
        (P, "P_INFLUENCE_REF", (), "'5단계에서 채점' 문구", "메뉴 아래 문단 중간에 들어간다.", "점수 단계 on(기본)"),
    ]),
    ("자차 주행 정보", "egomotion 수치로 만든 자차 주행 요약을 감싸는 문장. 요약 문장 자체는 egomotion.py 가 만든다.", [
        (P, "P_FACT_BLOCK", (), "자차 정보 블록", "", "--use-egomotion"),
        (P, "P_FACT_USE_SCORED", (), "쓰임 (점수 단계 있음)", "자차 정보 블록의 {behavior_use}.", "--use-egomotion, 점수 on"),
        (P, "P_FACT_USE_UNSCORED", (), "쓰임 (점수 단계 없음)", "자차 정보 블록의 {behavior_use}.", "--use-egomotion, 점수 off"),
        (P, "P_BEHAVIOR_HINT", (), "감속 해석 주의", "5단계 기준표 바로 뒤.", "--use-egomotion, 점수 on"),
        (P, "P_TRAJ_NOTE", (), "궤적 설명", "GUI 에서는 끌 수 없는 CLI 전용 옵션.", "--explain-traj (CLI)"),
    ]),
    ("추론 단계", "모델이 순서대로 밟는 단계 지시. 단계 번호는 켠 옵션에 따라 자동으로 매겨진다.", [
        (P, "P_STEP1", (), "Step 1 · Scene Description", "", "기본"),
        (P, "P_STEP1_TIMELINE", (), "Step 1 · Scene Description (시간순)", "", "--timeline"),
        (P, "P_STEP2", (), "Step 2 · Ego Behaviour Summary", "", "항상"),
        (P, "P_STEP3", (), "Step 3 · Unusual Elements", "", "기본"),
        (P, "P_STEP3_TIMELINE", (), "Step 3 · Unusual Elements (시간순)", "", "--timeline"),
        (P, "P_STEP3_ROAD", (), "Step 3 · 노면 문장", "Step 3 끝에 항상 붙는다.", "항상"),
        (P, "P_STEP4", (), "Step 4 · Scenario Types", "", "항상"),
        (P, "P_STEP5", (), "Step 5 · Difficulty Scores", "기준표 본문은 [주행 난이도 기준표] 분류에서 고친다.", "점수 on(기본)"),
        (P, "P_STEP6_SCORED", (), "Step 6 · Hazard Timing (점수 구간)", "", "--time-spans inline, 점수 on"),
        (P, "P_STEP6_UNSCORED", (), "Step 6 · Hazard Timing (구간만)", "", "--time-spans inline, 점수 off"),
        (P, "P_OWN_SCALE_SPAN", (), "Step 6 · 따로 재는 클래스 문장", "Unpaved road 처럼 자기 기준표가 있는 클래스.", "--time-spans, 점수 on"),
        (P, "P_STEP7", (), "Step 7 · Weather (머리)", "본문은 [날씨] 분류.", "--weather"),
    ]),
    ("주행 난이도 기준표", "Step 5 와 2차 확인이 쓰는 0~4 칸 문장. constrained_tier.py 에 있다. 한국어판(_KOR)은 라벨링 화면용이라 따로 고쳐야 한다.", [
        (CT, "GROUP_RUBRICS", ("Dynamic object", 0), "Dynamic object · 제목", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT", (0,), "Dynamic object · 0", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT", (1,), "Dynamic object · 1", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT", (2,), "Dynamic object · 2", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT", (3,), "Dynamic object · 3", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT", (4,), "Dynamic object · 4", "", "점수 on"),
        (CT, "GROUP_RUBRICS", ("Driving environment", 0), "Driving environment · 제목", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DRIVING_ENVIRONMENT", (0,), "Driving environment · 0", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DRIVING_ENVIRONMENT", (1,), "Driving environment · 1", "", "점수 on"),
        (CT, "DIFFICULTY_RUBRIC_FOR_DRIVING_ENVIRONMENT", (3,), "Driving environment · 3", "", "점수 on"),
        (CT, "CLASS_RUBRICS", ("Unpaved road", 1), "Unpaved road · 제목", "", "점수 on"),
        (CT, "UNPAVED_RUBRIC", (0,), "Unpaved road · 0", "", "점수 on"),
        (CT, "UNPAVED_RUBRIC", (1,), "Unpaved road · 1", "", "점수 on"),
        (CT, "UNPAVED_RUBRIC", (3,), "Unpaved road · 3", "", "점수 on"),
        (P, "P_OWN_RUBRIC_NOTE", (), "따로 재는 클래스 안내", "Unpaved road 기준표 아래 문장.", "점수 on"),
    ]),
    ("날씨", "Step 7 본문과 날씨 4축 눈금, 비/눈/안개 태그. 한국어 눈금(WEATHER_SCALES_KOR)은 라벨링 화면용이라 따로 고쳐야 한다.", [
        (P, "P_WEATHER_BLOCK", (), "날씨 단계 본문", "", "--weather"),
        (P, "P_WEATHER_FACTOR", (), "축 한 줄 틀", "축마다 이 틀로 {factors} 를 만든다.", "--weather"),
        (P, "WEATHER_ONLY", ("illumination",), "Illumination · 볼 것", "", "--weather"),
        (P, "WEATHER_SCALES", ("illumination",), "Illumination · 눈금", "", "--weather"),
        (P, "WEATHER_ONLY", ("precipitation",), "Precipitation · 볼 것", "", "--weather"),
        (P, "WEATHER_SCALES", ("precipitation",), "Precipitation · 눈금", "", "--weather"),
        (P, "WEATHER_ONLY", ("road_surface",), "Road surface · 볼 것", "", "--weather"),
        (P, "WEATHER_SCALES", ("road_surface",), "Road surface · 눈금", "", "--weather"),
        (P, "WEATHER_ONLY", ("atmospheric_obscurants",), "Atmospheric obscurants · 볼 것", "", "--weather"),
        (P, "WEATHER_SCALES", ("atmospheric_obscurants",), "Atmospheric obscurants · 눈금", "", "--weather"),
        (P, "P_WEATHER_TAGS", (), "비/눈/안개 태그", "", "--weather-tags"),
    ]),
    ("JSON 응답 양식", "답을 받는 JSON 틀. 칸 이름(키)은 파서가 읽으므로 바꾸지 않는다 - <...> 안내문만 고친다.", [
        (P, "P_ANSWER", (), "응답 양식 틀", "", "기본"),
        (P, "P_OBSERVATION_FIELD", (), "observation 안내", "", "기본"),
        (P, "P_OBSERVATION_FIELD_TIMELINE", (), "observation 안내 (시간순)", "", "--timeline"),
        (P, "P_ELEMENTS_FIELD", (), "unusual_elements 안내", "", "항상"),
        (P, "P_GROUP_REASON", (), "묶음 점수 근거 안내", "", "점수 on"),
        (P, "P_CLASS_REASON", (), "클래스 점수 근거 안내", "Unpaved road 칸.", "점수 on"),
        (P, "P_WEATHER_REASON", (), "날씨 근거 안내", "", "--weather"),
    ]),
    ("날씨만 추론", "--weather-only 실행의 프롬프트. 탐지·점수 단계 없이 날씨만 묻는다.", [
        (P, "P_WEATHER_ONLY_TASK", (), "날씨만 추론 본문", "", "--weather-only"),
    ]),
    ("이어 묻기 · 2차 확인", "1차 답변 뒤에 따로 묻는 질문.", [
        (P, "P_FOLLOWUP_SCORED", (), "위험 구간 이어 묻기 (점수 구간)", "", "--time-spans followup, 점수 on"),
        (P, "P_FOLLOWUP_UNSCORED", (), "위험 구간 이어 묻기 (구간만)", "", "--time-spans followup, 점수 off"),
        (P, "P_RECHECK", (), "2차 확인 질문", "1차에서 Normal 인데 서술에 키워드가 나온 클립에 그 클래스 하나만 다시 묻는다.", "recheck"),
        (P, "P_RECHECK_FACTS", (), "2차 확인 · 자차 정보", "", "recheck, --use-egomotion"),
    ]),
]


def slot_id(var: str, path: tuple) -> str:
    return var + "".join(f"[{k!r}]" for k in path)


def slots() -> list[dict]:
    out = []
    for cat, _desc, items in CATEGORIES:
        for f, var, path, title, desc, when in items:
            out.append({"id": slot_id(var, path), "category": cat, "file": f,
                        "var": var, "path": path, "title": title, "desc": desc,
                        "when": when})
    return out


def _slot(sid: str) -> dict:
    for s in slots():
        if s["id"] == sid:
            return s
    raise KeyError(f"없는 항목: {sid}")


# ---------------------------------------------------------------------------
# 소스에서 찾기 / 읽기
# ---------------------------------------------------------------------------
def _find_node(tree: ast.Module, var: str, path: tuple) -> ast.AST:
    node = None
    for st in tree.body:
        tgt = (st.targets[0] if isinstance(st, ast.Assign) and len(st.targets) == 1
               else st.target if isinstance(st, ast.AnnAssign) else None)
        if isinstance(tgt, ast.Name) and tgt.id == var:
            node = st.value
    if node is None:
        raise KeyError(f"{var} 를 찾을 수 없습니다")
    for k in path:
        if isinstance(node, ast.Dict):
            for kn, vn in zip(node.keys, node.values):
                if kn is not None and ast.literal_eval(kn) == k:
                    node = vn
                    break
            else:
                raise KeyError(f"{var} 에 키 {k!r} 가 없습니다")
        elif isinstance(node, ast.Tuple) and isinstance(k, int):
            node = node.elts[k]
        elif isinstance(node, ast.Name):
            # GROUP_RUBRICS 처럼 다른 상수를 가리키는 경우는 여기 오지 않게 등록한다.
            raise KeyError(f"{var}{path} 는 문자열이 아니라 이름({node.id})입니다")
        else:
            raise KeyError(f"{var}{path} 를 따라갈 수 없습니다")
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        raise KeyError(f"{slot_id(var, path)} 는 문자열 상수가 아닙니다")
    return node


def _read_file(f: str) -> str:
    return (ROOT / f).read_text(encoding="utf-8")


def _value(src: str, var: str, path: tuple) -> tuple[str, ast.AST]:
    node = _find_node(ast.parse(src), var, path)
    return node.value, node


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _git_head(f: str) -> str | None:
    try:
        r = subprocess.run(["git", "show", f"HEAD:{f}"], cwd=ROOT, capture_output=True,
                           text=True, timeout=10)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def listing() -> dict:
    """화면에 보낼 전체 목록. 파일마다 한 번만 읽는다."""
    srcs, trees, heads = {}, {}, {}
    cats = []
    for cat, cdesc, _items in CATEGORIES:
        cats.append({"name": cat, "desc": cdesc, "slots": []})
    by_cat = {c["name"]: c for c in cats}
    for s in slots():
        f = s["file"]
        if f not in srcs:
            srcs[f] = _read_file(f)
            trees[f] = ast.parse(srcs[f])
            head = _git_head(f)
            try:
                heads[f] = ast.parse(head) if head else None
            except SyntaxError:
                heads[f] = None
        item = {k: s[k] for k in ("id", "title", "desc", "when", "file")}
        try:
            node = _find_node(trees[f], s["var"], s["path"])
            text = node.value
            item.update(text=text, sha=sha(text), line=node.lineno,
                        ph=[{"name": n, "desc": PH.get(n, "")} for n in _phs(text)])
            hn = None
            if heads[f] is not None:
                try:
                    hn = _find_node(heads[f], s["var"], s["path"]).value
                except KeyError:
                    hn = None
            item["git"] = ("same" if hn == text else "new" if hn is None else "changed")
            item["head_text"] = hn if hn is not None and hn != text else None
        except KeyError as e:
            item.update(error=str(e))
        by_cat[s["category"]]["slots"].append(item)
    return {"categories": cats}


def _phs(text: str) -> list[str]:
    return list(dict.fromkeys(PLACEHOLDER.findall(text)))


# ---------------------------------------------------------------------------
# 고쳐 쓰기
# ---------------------------------------------------------------------------
def _dq(s: str) -> str:
    """큰따옴표 문자열 리터럴."""
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32 or ch == "\x7f":
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _chunks(text: str, width: int) -> list[str]:
    """줄바꿈 뒤와 width 근처의 공백 뒤에서 자른다(이어 붙이면 원문 그대로)."""
    pieces = []
    for line in text.splitlines(keepends=True) or [""]:
        while len(line) > width:
            cut = line.rfind(" ", 0, width)
            if cut <= 0:
                cut = line.find(" ", width)
                if cut < 0:
                    break
            pieces.append(line[:cut + 1])
            line = line[cut + 1:]
        pieces.append(line)
    return [p for p in pieces if p] or [""]


def _render(text: str, old_src: str, col: int, bracketed: bool) -> str:
    """원래 모양(삼중 따옴표 / 이어 붙인 짧은 리터럴)을 따라 새 리터럴을 만든다."""
    triple = old_src.lstrip("rRuU").startswith(('"""', "'''"))
    if (triple and "\\" not in text and '"""' not in text and not text.endswith('"')
            and "\r" not in text):
        return '"""' + text + '"""'
    width = max(40, 79 - col - 2)
    parts = [_dq(c) for c in _chunks(text, width)]
    if len(parts) == 1:
        return parts[0]
    if bracketed:
        return ("\n" + " " * col).join(parts)
    return "(" + ("\n" + " " * (col + 1)).join(parts) + ")"


def _offsets(src: str):
    """(줄, utf-8 바이트 열) -> 문자열 인덱스."""
    lines = src.splitlines(keepends=True)
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln))

    def at(lineno: int, col_bytes: int) -> int:
        line = lines[lineno - 1]
        return starts[lineno - 1] + len(line.encode("utf-8")[:col_bytes].decode("utf-8"))
    return at


def _has_comment(seg: str) -> bool:
    try:
        return any(t.type == tokenize.COMMENT
                   for t in tokenize.generate_tokens(io.StringIO(seg).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return "#" in re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", seg)


def check_text(sid: str, text: str, cur: str) -> list[str]:
    """저장해도 되는 문장인가. 문제 목록(비면 통과)."""
    errs = []
    if not text.strip():
        errs.append("빈 문장은 저장할 수 없습니다")
    want, got = set(_phs(cur)), set(_phs(text))
    if want - got:
        errs.append("빠진 자리표시자: " + ", ".join("{" + x + "}" for x in sorted(want - got)))
    if got - want:
        errs.append("모르는 자리표시자: " + ", ".join("{" + x + "}" for x in sorted(got - want))
                    + " - 코드가 채우지 않아 글자 그대로 모델에 들어갑니다")
    return errs


def write(sid: str, text: str, base_sha: str | None, user: str = "") -> dict:
    """항목 하나를 원본 파일에 고쳐 쓴다. 반환: {file, before, after, src_before}.

    src_before 는 호출부가 조립 검사에 실패했을 때 되돌릴 원래 파일 내용이다.
    """
    s = _slot(sid)
    path = ROOT / s["file"]
    text = text.replace("\r\n", "\n")
    with _lock:
        src = path.read_text(encoding="utf-8")
        cur, node = _value(src, s["var"], s["path"])
        if base_sha and base_sha != sha(cur):
            raise ConflictError("이 항목이 그 사이에 다른 곳에서 바뀌었습니다 - "
                                "새로 불러온 뒤 다시 고치세요")
        if text == cur:
            return {"file": s["file"], "before": cur, "after": text, "src_before": None}
        errs = check_text(sid, text, cur)
        if errs:
            raise ValueError("; ".join(errs))
        at = _offsets(src)
        a, b = at(node.lineno, node.col_offset), at(node.end_lineno, node.end_col_offset)
        old_seg = src[a:b]
        if _has_comment(old_seg):
            raise ValueError(f"{s['file']} 의 이 문자열 사이에 주석이 있어 GUI 로 고칠 수 "
                             f"없습니다 - 파일에서 직접 고치세요")
        line_start = src.rfind("\n", 0, a) + 1
        col = a - line_start
        before = src[:a].rstrip()
        bracketed = bool(s["path"]) or before.endswith("(")
        new_src = src[:a] + _render(text, old_seg, col, bracketed) + src[b:]
        # 다시 읽어 확인: 그 항목은 새 문장, 같은 파일의 다른 항목은 그대로.
        try:
            got, _ = _value(new_src, s["var"], s["path"])
        except SyntaxError as e:
            raise ValueError(f"고친 파일이 파이썬 문법에 맞지 않습니다: {e}")
        if got != text:
            raise ValueError("고친 파일을 다시 읽은 값이 입력과 다릅니다(쓰지 않음)")
        for o in slots():
            if o["file"] == s["file"] and o["id"] != sid:
                if _value(src, o["var"], o["path"])[0] != _value(new_src, o["var"], o["path"])[0]:
                    raise ValueError(f"다른 항목({o['id']})이 함께 바뀌어 쓰지 않았습니다")
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(new_src, encoding="utf-8")
        os.chmod(tmp, path.stat().st_mode)
        os.replace(tmp, path)
    return {"file": s["file"], "before": cur, "after": text, "src_before": src}


# ---------------------------------------------------------------------------
# 분류 체계 파일(scene_category_*.json)의 문장 - 클래스 메뉴와 점수 예시
# ---------------------------------------------------------------------------
# 프롬프트의 클래스 메뉴(예시 문장, NOT 줄, 공통 규칙)와 5단계 기준표 아래의
# 점수 예시는 .py 가 아니라 분류 체계 파일에서 온다. 항목 id 는 prompt_preview
# 의 표식과 같은 "scene|칸|클래스|번호" 다(공통 규칙은 클래스 자리가 빈다).
SCENE_FIELDS = ("templates", "template_candidates", "excludes", "score_examples",
                "menu_notes")


def _scene_path(name: str) -> Path:
    p = (ROOT / Path(name).name)
    if not re.fullmatch(r"scene_category_[\w.\-]+\.json", p.name) or not p.exists():
        raise KeyError(f"분류 체계 파일이 아닙니다: {name}")
    return p


def _scene_ref(data: dict, pid: str):
    """(담은 리스트, 위치) - 점수 예시는 [상황, 점수] 의 상황 칸."""
    try:
        _, fld, cls, i = pid.split("|", 3)
        i = int(i)
    except ValueError:
        raise KeyError(f"잘못된 항목: {pid}")
    if fld not in SCENE_FIELDS:
        raise KeyError(f"고칠 수 없는 칸: {fld}")
    if fld == "menu_notes":
        arr = data.get("special", {}).get("menu_notes") or []
    else:
        arr = None
        for sec in ("special", "normal"):
            for scen in data.get(sec, {}).get("scenarios", []):
                for c in scen.get("classes", []):
                    if c.get("name") == cls:
                        arr = c.get(fld) or []
        if arr is None:
            raise KeyError(f"클래스 {cls!r} 가 없습니다")
    if not 0 <= i < len(arr):
        raise KeyError(f"{pid} 가 없습니다 - 파일이 그 사이에 바뀌었을 수 있습니다")
    if fld == "score_examples":
        return arr[i], 0
    return arr, i


def write_scene(scene: str, pid: str, text: str, base_sha: str | None,
                user: str = "") -> dict:
    """분류 체계 파일의 문장 하나를 고쳐 쓴다. 반환은 write() 와 같은 모양."""
    path = _scene_path(scene)
    text = text.replace("\r\n", "\n")
    with _lock:
        src = path.read_text(encoding="utf-8")
        data = json.loads(src)
        arr, i = _scene_ref(data, pid)
        cur = str(arr[i])
        if base_sha and base_sha != sha(cur):
            raise ConflictError("이 문장이 그 사이에 다른 곳에서 바뀌었습니다 - "
                                "새로 불러온 뒤 다시 고치세요")
        if text == cur:
            return {"file": path.name, "before": cur, "after": text, "src_before": None}
        if not text.strip():
            raise ValueError("빈 문장은 저장할 수 없습니다 - 지우려면 [클래스 정의] 탭이나 "
                             "파일에서 지웁니다")
        if "\n" in text and not pid.startswith("scene|menu_notes|"):
            raise ValueError("이 문장은 한 줄이어야 합니다 (메뉴 한 줄로 들어갑니다)")
        arr[i] = text
        # [클래스 정의] 탭(gui_server.write_scene_file)과 같은 모양으로 쓴다.
        new_src = json.dumps(data, ensure_ascii=False, indent=2)
        if src.endswith("\n"):
            new_src += "\n"
        (path.with_suffix(path.suffix + ".bak")).write_text(src, encoding="utf-8")
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(new_src, encoding="utf-8")
        os.replace(tmp, path)
    return {"file": path.name, "before": cur, "after": text, "src_before": src}


def restore_file(f: str, src: str):
    """조립 검사에 실패했을 때 파일을 원래 내용으로 되돌린다."""
    path = ROOT / f
    with _lock:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(src, encoding="utf-8")
        os.chmod(tmp, path.stat().st_mode)
        os.replace(tmp, path)


def log_history(sid: str, user: str, before: str, after: str, ts: str, note: str = ""):
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "user": user, "id": sid, "before": before,
                            "after": after, "note": note}, ensure_ascii=False) + "\n")


def history(sid: str | None = None, limit: int = 50) -> list[dict]:
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if sid is None or ev.get("id") == sid:
            out.append(ev)
    return out[::-1][:limit]


class ConflictError(Exception):
    pass
