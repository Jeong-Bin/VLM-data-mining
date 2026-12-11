#!/usr/bin/env python3
"""edge-case 마이닝 GUI 백엔드 - 표준 라이브러리만 쓰는 로컬 웹 서버.

왜 Flask/FastAPI 를 안 쓰나:
  이 서버의 base 환경은 pip 설치 한 번으로 torch 가 CUDA 13 판으로 갈려
  GPU 8장이 전부 먹통이 된 적이 있다(20260824). 추론 파이프라인이 얹혀
  있는 환경에 웹 프레임워크를 새로 넣을 이유가 없다 - http.server 로
  충분하고, 새 의존성이 0 이면 그 사고가 반복될 여지도 0 이다.

제공 기능(요청 3가지):
  1) 추론 실행 + 성능 리포트 + 클래스별 TP/FP/FN 목록 + 영상 다운로드
  2) 씬(클래스 정의)과 라벨 추가/수정
  3) 씬 검색 - uuid / 클래스 / 점수 필터

채점은 evaluate_labels.py 의 함수를 그대로 불러 쓴다. 지표 계산을 여기서
다시 구현하면 CLI 와 GUI 가 서로 다른 숫자를 내놓게 되고, 그건 이 프로젝트가
이미 한 번 겪은 사고다(집계는 D 기준, 채점은 C 기준으로 갈렸던 건).

실행:
  python3 gui_server.py                 # http://127.0.0.1:8000
  python3 gui_server.py --port 8080 --host 0.0.0.0
원격 서버면 SSH 터널을 권한다:
  ssh -L 8000:127.0.0.1:8000 etri@<server>
"""
from __future__ import annotations

import argparse
import glob
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections import Counter
from datetime import datetime
from functools import cache
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import config
import evaluate_labels as EV
from constrained_tier import TIER_VALUES, GROUP_RUBRICS
import prompt_registry as PR

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
GUI_DIR = ROOT / "gui"

# 프레임 소스. None 이면 pav_sample 의 mp4 파일을 직접 서빙한다.
# --data nas 로 켜면 NAS 청크 zip 안의 mp4 를 /clip/<uuid> 로 흘려보낸다.
CLIP_SOURCE = None

# 추론 작업은 몇 시간씩 걸린다(27B 기준 클립당 40초). 브라우저 요청 안에서
# 돌릴 수 없으므로 백그라운드 프로세스로 띄우고 상태만 폴링하게 한다.
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

# [라벨링&추론] 탭 (nas_labeling.LabelingService). main() 에서 만든다.
NL = None
NL_ERROR = ""


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------
def _safe_under(base: Path, target: Path) -> bool:
    """target 이 base 안에 있나. 미디어 서빙에서 ../ 탈출을 막는다."""
    try:
        Path(target).resolve().relative_to(Path(base).resolve())
        return True
    except (ValueError, OSError):
        return False


def list_label_files() -> list[str]:
    return sorted(p.name for p in ROOT.glob("test_label_*.json"))


def list_eval_label_files() -> list[str]:
    """기존 평가용 파일과 NAS 데이터셋의 현재 휴먼 라벨 식별자."""
    paths = set((ROOT / "nas_labels").glob("*/labels.json"))
    live = []
    if NL is not None:
        for ds in NL.datasets.values():
            if ds.clip_labels_dir is not None:
                paths.discard(ROOT / "nas_labels" / ds.id / "labels.json")
                live.append(_rel_root(dataset_gt_path(ds)))
    return list_label_files() + sorted(live + [_rel_root(p) for p in paths])


def inference_datasets() -> list[dict]:
    """추론 화면의 데이터 선택에 더할 데이터셋. 기본 NAS 데이터는 "nas" 가 이미 맡는다."""
    from clip_source import NAS_CAMERA_DIR, dataset_profiles
    out = []
    for d in dataset_profiles().values():
        if Path(d["camera_dir"]) == Path(NAS_CAMERA_DIR):
            continue
        ds = NL.datasets.get(d["id"]) if NL else None
        # 화면 이름. name 은 results/ 폴더 이름(clip_source.results_group)이라 그대로 둔다.
        out.append({"id": d["id"], "name": d.get("display_name") or d.get("name", d["id"]),
                    "egomotion": bool(d["egomotion"]),
                    "clips": len(ds.order) if ds and ds.order is not None else None})
    return out


def run_dataset(run_dir):
    """이 실행이 데이터셋 id 로 돌았으면 그 Dataset. 영상을 맞는 소스에서 열 때 쓴다."""
    if run_dir is None or NL is None:
        return None
    return scope_dataset(run_config_of(run_dir).get("argv", {}).get("data"))


def is_v2_scene(path: Path) -> bool:
    """2.0 스키마인가 - special.scenarios[].classes[] 에 templates 키가 있나.

    1.x 는 같은 자리에 synonyms/prompt_templates(_candidates) 를 쓴다. 그 파일을
    GUI 에서 열면 모든 값이 0/빈칸으로 보이고, 저장하면 2.0 필드로 덮어써
    원본을 망가뜨린다. 그래서 목록 단계에서 걸러낸다. 파일명(2.0/1.5)이 아니라
    내용을 보는 이유는, 이름 규칙이 바뀌어도(3.0, _E 등) 계속 맞기 때문이다.
    """
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        for scen in d.get("special", {}).get("scenarios", []):
            for cat in scen.get("classes", []):
                return "templates" in cat
    except (json.JSONDecodeError, OSError, AttributeError):
        pass
    return False


# 클래스 정의 파일 이름: 경로 구분자 없이 글자(한글 포함)/숫자/._- 만, .json 으로 끝난다.
# 예전에는 scene_category_ 로 시작해야 했지만 [새 파일로 저장]에서 아무 이름이나 쓸 수 있게 됐다.
SCENE_FILE_RE = re.compile(r"\w[\w.\-]*\.json")
_SCENE_CACHE: dict[str, tuple] = {}     # 이름 -> (mtime_ns, size, is_v2)


def _is_scene_cached(p: Path) -> bool:
    """is_v2_scene 을 파일이 안 바뀌었으면 다시 읽지 않는다 - 이제 이름이 아니라 내용으로
    고르느라 루트의 json(라벨 파일 등) 전부를 봐야 해서, 매번 다 읽으면 느리다."""
    try:
        st = p.stat()
    except OSError:
        return False
    hit = _SCENE_CACHE.get(p.name)
    if hit and hit[:2] == (st.st_mtime_ns, st.st_size):
        return hit[2]
    ok = is_v2_scene(p)
    _SCENE_CACHE[p.name] = (st.st_mtime_ns, st.st_size, ok)
    return ok


def list_scene_files() -> list[str]:
    """편집 가능한(2.0 스키마) 클래스 정의 파일만. 이름이 아니라 내용으로 고른다."""
    return sorted(p.name for p in ROOT.glob("*.json")
                  if SCENE_FILE_RE.fullmatch(p.name) and _is_scene_cached(p))


def default_scene_of(scenes: list[str]) -> str:
    """기본 클래스 정의 파일: scene_category_<버전> 중 가장 높은 버전.
    아무 이름이나 쓸 수 있게 되면서 이름순 max 로 고르면 'test.json' 같은 파일이
    기본값이 될 수 있어, 버전 규칙을 따르는 파일을 먼저 본다."""
    named = [n for n in scenes if n.startswith("scene_category_")]
    return newest_of(named or scenes, Path(config.SCENE_JSON).name)


def _version_key(name: str) -> list:
    """파일 이름의 버전 순서 키. 숫자는 정수로 비교한다(2.10 > 2.9).

    확장자를 떼고 비교해야 접미사가 붙은 쪽이 뒤로 간다:
    test_label_333 < test_label_333_diff < test_label_333_diff2 < ..._diff3.
    re.split 은 문자열/숫자가 번갈아 나오므로 같은 자리끼리는 타입이 같다.
    """
    parts = re.split(r"(\d+)", Path(name).stem)
    return [int(p) if i % 2 else p for i, p in enumerate(parts)]


def newest_of(names: list[str], fallback: str) -> str:
    """목록에서 버전이 가장 높은 파일. 목록이 비면 fallback.

    config.py 의 기본값은 손으로 고치는 값이라, 새 라벨/클래스 정의 파일을 만들어도
    거기 반영되지 않아 GUI 가 옛 파일을 계속 고른다(실측: 파일은 333/2.2 인데
    기본값은 230/2.0). 그래서 목록에서 직접 고른다.

    수정 시각(mtime)으로 고르지 않는다. git clone/checkout 으로 받은 서버에서는
    모든 파일의 mtime 이 받은 시각으로 같아져서, 이름순 첫 파일(가장 옛 버전:
    scene_category_2.4, test_label_333)이 기본값이 됐다(103 서버, 20261201).
    git 커밋 시각도 같은 커밋으로 들어온 파일끼리는 같아 쓸 수 없다.
    """
    return max(names, key=_version_key) if names else fallback


def taxonomy_classes(scene_path: Path) -> list[dict]:
    """[{scenario, name, templates, template_candidates}] - 프롬프트 메뉴와
    같은 순서. scenario 가 곧 그룹 점수(Dynamic object 등)의 이름이다."""
    scene = json.loads(Path(scene_path).read_text(encoding="utf-8"))
    out = []
    for scen in scene.get("special", {}).get("scenarios", []):
        for cat in scen.get("classes", []):
            out.append({
                "scenario": scen["name"],
                "name": cat["name"],
                "templates": cat.get("templates", []),
                "template_candidates": cat.get("template_candidates", []),
            })
    return out


RUN_NAME_RE = re.compile(r"^\d{8}")


# 난이도 4축 - aggregate_clip.log 의 WEATHER SUMMARY 와 같은 순서/이름.
# 종합 난이도(driving_difficulty)는 뺐다 - 요인과 따로 매기면 모델이 둘을
# 무관하게 찍어 모순된 값이 나왔다(prompts.py 의 WEATHER_AXES 주석).
DIFF_AXES = [
    ("illumination", "조도 (illumination)"),
    ("precipitation", "강수 (precipitation)"),
    ("road_surface", "노면 (road_surface)"),
    ("atmospheric_obscurants", "대기 가림 (atmospheric_obscurants)"),
]


def _dist(vals: list[int], lo: int, hi: int) -> dict:
    """점수 분포 + 요약 통계. aggregate_clip.log 의 표 하나에 해당한다."""
    counts = {k: 0 for k in range(lo, hi + 1)}
    for v in vals:
        if v in counts:
            counts[v] += 1
    n = len(vals)
    out = {"n": n, "counts": [{"score": k, "count": counts[k],
                               "pct": (counts[k] / n * 100) if n else 0.0}
                              for k in range(lo, hi + 1)]}
    if n:
        srt = sorted(vals)
        mean = sum(vals) / n
        out.update({
            "mean": mean,
            "var": sum((x - mean) ** 2 for x in vals) / n,
            "median": srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2,
            "min": srt[0], "max": srt[-1],
        })
    return out


def aggregate_run(run_dir: Path) -> dict:
    """NAS 마이닝 실행의 집계.

    aggregate_clip.log 를 파싱하지 않고 clip_results*.csv 에서 직접 센다.
    로그는 사람이 읽으라고 만든 고정폭 텍스트라 서식이 조금만 바뀌어도
    파서가 깨진다. 같은 수치를 원본에서 다시 계산하는 편이 안전하다.
    """
    files = sorted(glob.glob(str(run_dir / "clip_results*.csv")))
    if not files:
        return {"error": f"no clip_results*.csv in {run_dir.name}"}

    import csv as _csv
    rows, seen = [], set()
    for f in files:
        with open(f, encoding="utf-8", newline="") as fh:
            for r in map(config.new_names, _csv.DictReader(fh)):
                u = (r.get("uuid") or "").strip()
                if u and u not in seen:
                    seen.add(u)
                    rows.append(r)

    def as_int(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    total = len(rows)
    cat_of = []
    for r in rows:
        raw = (r.get("classes") or "").strip()
        cat_of.append([c for c in raw.split("|") if c.strip()] if raw else [])
    edge = sum(1 for c in cat_of if c)

    # 클래스 빈도 - 클래스 정의 파일 순서를 유지해 0건도 남긴다(있는데 0인 것과
    # 아예 정의에 없는 것은 다르다).
    # 실행에 기록된 클래스 정의 파일을 쓰되, 그 파일이 사라졌으면(이름이 바뀌거나
    # 지워진 옛 실행) 현재 기본값으로 대신한다. 없으면 시나리오 그룹이 전부
    # "(클래스 정의 밖)" 으로 빠져 표가 쓸모없어진다.
    scene_json = run_config_of(run_dir).get("key", {}).get("scene_json")
    sp = None
    if scene_json:
        sp = Path(scene_json)
        if not sp.is_absolute():
            sp = ROOT / sp
    if sp is None or not sp.exists():
        sp = Path(config.SCENE_JSON)
    tax = taxonomy_classes(sp) if sp.exists() else []
    order = [(c["scenario"], c["name"]) for c in tax]
    seen_names = {n for _, n in order}
    for cats in cat_of:
        for c in cats:
            if c not in seen_names:
                seen_names.add(c)
                order.append(("(클래스 정의 밖)", c))

    freq = []
    for scen, name in order:
        n = sum(1 for cats in cat_of if name in cats)
        freq.append({"scenario": scen, "name": name, "clips": n,
                     "pct_all": (n / total * 100) if total else 0.0,
                     "pct_edge": (n / edge * 100) if edge else 0.0})
    occurrences = sum(len(c) for c in cat_of)

    # 클립당 클래스 개수 분포
    per_clip = {}
    for cats in cat_of:
        if cats:
            per_clip[len(cats)] = per_clip.get(len(cats), 0) + 1

    # 그룹 점수 분포(Dynamic object / Driving environment, 클립당 0~4).
    per_group = {}
    for r in rows:
        for g, v in _parse_scores(r.get("group_scores")).items():
            per_group.setdefault(g, []).append(v)
    allv = [v for vs in per_group.values() for v in vs]
    tiers = {"score": {
        "all": _dist(allv, min(TIER_VALUES), max(TIER_VALUES)),
        "by_group": [
            dict(_dist(vs, min(TIER_VALUES), max(TIER_VALUES)),
                 group=g, n=len(vs))
            for g, vs in per_group.items()]}}

    diff = []
    for key, label in DIFF_AXES:
        vals = [v for v in (as_int(r.get(key)) for r in rows) if v is not None]
        d = _dist(vals, 0, 4)
        d.update({"key": key, "label": label})
        diff.append(d)

    parse_ok = sum(1 for r in rows
                   if str(r.get("parse_ok", "")).strip().lower() in ("true", "1", "yes"))
    cfg = run_config_of(run_dir).get("key", {})
    return {
        "run": rel_run_name(run_dir),
        "clips": {"total": total, "edge": edge, "normal": total - edge,
                  "edge_pct": (edge / total * 100) if total else 0.0},
        "classes": freq,
        "occurrences": occurrences,
        "avg_per_edge": (occurrences / edge) if edge else 0.0,
        "per_clip": [{"k": k, "n": per_clip[k]} for k in sorted(per_clip)],
        "tiers": tiers,
        "difficulty": diff,
        "parse_ok": parse_ok,
        "config": cfg,
        "has_log": (run_dir / "aggregate_clip.log").exists(),
    }


def run_dirs() -> list[Path]:
    """실행 폴더들. 데이터셋 폴더(옛 labeld/ · unlabeled/ 포함) 아래 한 겹과,
    분리 이전의 평면 폴더(results/<날짜_...>) 모두.

    반환값을 RESULTS 기준 상대경로로 쓰는 곳이 많아(=드롭다운 값) 경로는
    그대로 두고, 이름만 rel_run_name() 으로 만든다.
    """
    if not RESULTS.exists():
        return []
    out = []
    for d in RESULTS.iterdir():
        if not d.is_dir():
            continue
        if RUN_NAME_RE.match(d.name):
            out.append(d)
        else:
            out.extend(x for x in d.iterdir() if x.is_dir())
    # 폴더명이 아니라 실행 시각(폴더 이름 앞의 타임스탬프)으로 정렬한다.
    # 상대경로로 정렬하면 데이터셋 폴더별로 뭉쳐서, 최근
    # 실행이 목록 위에 오지 않는다.
    return sorted(out, key=lambda p: (p.name, rel_run_name(p)), reverse=True)


def rel_run_name(d: Path) -> str:
    """RESULTS 기준 상대경로 - 'Nvidia-PAV(local_pav_sample)/20261110_101500_메모' 처럼."""
    try:
        return d.relative_to(RESULTS).as_posix()
    except ValueError:
        return d.name


def run_config_of(d: Path) -> dict:
    p = d / "run_config.json"
    if p.exists():
        try:
            return config.read_run_config(p)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def labels_path_for_run(d: Path) -> Path:
    """이 실행을 채점할 때 쓸 라벨 파일.

    채점을 이미 했으면 evaluation.log 첫머리에 적힌 그 라벨, 아니면 run_config.json
    의 gt_labels, 둘 다 없으면 config.py 기본값. 실행마다 라벨이 다를 수 있으므로
    기본값으로 뭉뚱그리면 안 된다. evaluation.log 를 먼저 보는 이유: 실행이 끝난
    뒤 따로 채점한 경우 run_config 의 gt_labels 는 실행 당시 값(시각화 GT)이다.
    """
    missing = None
    try:
        with open(d / "evaluation.log", encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\[info\] labels\s*:\s*(.+?)\s+\(\d+ clips\)\s*$", line)
                if m:
                    p = Path(m.group(1))
                    p = p if p.is_absolute() else ROOT / p
                    if p.exists():
                        return p
                    missing = p
                    break
    except OSError:
        pass
    key = run_config_of(d).get("key", {})
    for k in ("gt_labels", "labels"):
        v = key.get(k)
        if v:
            p = Path(v)
            if not p.is_absolute():
                p = ROOT / p
            if p.exists():
                return p
            if missing is None:
                missing = p
    return missing or Path(config.LABELS_JSON)


def find_viz(run_dir: Path, uuid: str) -> dict:
    """이 실행이 남긴 uuid 의 시각화 파일들. 없으면 빈 dict."""
    out = {}
    for pat in (f"viz/**/{uuid}/clip.mp4", f"viz/{uuid}/clip.mp4"):
        hits = glob.glob(str(run_dir / pat), recursive=True)
        if hits:
            out["video"] = str(Path(hits[0]).relative_to(ROOT))
            rj = Path(hits[0]).with_name("result.json")
            if rj.exists():
                out["result_json"] = str(rj.relative_to(ROOT))
            break
    return out


# ---------------------------------------------------------------------------
# 채점 - evaluate_labels.py 의 함수를 그대로 쓴다
# ---------------------------------------------------------------------------
def _rel_root(p: Path) -> str:
    """ROOT 아래면 ROOT 기준 상대경로, 아니면 절대경로."""
    try:
        return Path(p).resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(Path(p).resolve())


def evaluation_score_row(name, pairs, values, *, nonzero=False, skipped=0):
    metrics = EV.score_metrics(pairs)
    matrix = EV.confusion_matrix(pairs, values) if pairs else None
    return dict(metrics, name=name, skipped=skipped,
                matrix=matrix, confusion=EV.format_confusion(matrix, within=nonzero) if matrix else "")


def evaluate_run(run_dir: Path, labels_path: Path | None = None) -> dict:
    """한 실행의 성능 리포트 + 클래스별 TP/FP/FN uuid 목록."""
    try:
        if labels_path is None:
            labels_path = labels_path_for_run(run_dir)
            truth, meta, skipped, _ = EV.load_labels(labels_path)
        else:
            labels_path = Path(labels_path)
            truth, meta, skipped, _ = EV.parse_label_doc(read_label_doc(str(labels_path)))
    except FileNotFoundError:
        return {"error": f"labels not found: {labels_path}"}
    pred = EV.load_results(run_dir)
    if not pred:
        return {"error": f"no clip_results*.csv in {run_dir.name}"}
    # 상위 클래스 하나만 다룬 실행(--group)은 GT 도 그 범위로 줄인다 -
    # CLI 채점(evaluate_labels.py)과 같은 숫자가 나와야 한다.
    _cfg = run_config_of(run_dir)
    _scene = Path((_cfg.get("key") or {}).get("scene_json") or config.SCENE_JSON)
    _scene = _scene if _scene.is_absolute() else ROOT / _scene
    EV.restrict_to_group(truth, _cfg, _scene)
    # Unknown 2종은 1)~3) 집계에서 뺀다 - CLI 와 같은 규칙(EV.drop_unknown).
    unknown = EV.drop_unknown(truth, pred, _scene)

    common = sorted(set(truth) & set(pred))
    if not common:
        return {"error": "라벨과 결과에 겹치는 uuid 가 없습니다"}
    missing = sorted(set(truth) - set(pred))

    # --- 1) Verdict: 클래스가 하나라도 있으면 Special ---
    v_tp = v_fp = v_fn = v_tn = 0
    for u in common:
        t, p = bool(truth[u]["classes"]), bool(pred[u]["classes"])
        if t and p:
            v_tp += 1
        elif p and not t:
            v_fp += 1
        elif t and not p:
            v_fn += 1
        else:
            v_tn += 1
    v_p, v_r, v_f = EV.prf(v_tp, v_fp, v_fn)
    n = len(common)

    # --- 2) 클래스별 (멀티라벨) ---
    # 클래스 정의 파일에 있는 이름은 GT/예측이 0건이어도 표에 남긴다 - 빠지면
    # "모델이 못 맞춘 것"과 "애초에 없는 클래스"가 구분되지 않는다.
    scenario_of = {c["name"]: c["scenario"] for c in taxonomy_classes(_scene)} if _scene.exists() else {}
    names = sorted((set(scenario_of)
                    | {c for u in common for c in truth[u]["classes"]}
                    | {c for u in common for c in pred[u]["classes"]})
                   - set(unknown))

    per_cat = []
    micro_tp = micro_fp = micro_fn = 0
    for name in names:
        tp = [u for u in common if name in truth[u]["classes"] and name in pred[u]["classes"]]
        fp = [u for u in common if name not in truth[u]["classes"] and name in pred[u]["classes"]]
        fn = [u for u in common if name in truth[u]["classes"] and name not in pred[u]["classes"]]
        p, r, f = EV.prf(len(tp), len(fp), len(fn))
        support = len(tp) + len(fn)
        micro_tp += len(tp); micro_fp += len(fp); micro_fn += len(fn)
        per_cat.append({
            "name": name, "support": support,
            "precision": p, "recall": r, "f1": f,
            "tp": tp, "fp": fp, "fn": fn,
            "n_tp": len(tp), "n_fp": len(fp), "n_fn": len(fn),
            # 지지수가 적으면 P/R/F1 이 한 건에 크게 흔들려 신뢰하기 어렵다
            "reliable": support >= 3,
        })
    micro_f1 = EV.prf(micro_tp, micro_fp, micro_fn)[2]
    solid = [c for c in per_cat if c["reliable"]]
    # Unknown 은 표에 n 만 싣는다(excluded). 클립 목록은 지우기 전 기준이라
    # 눌러서 어떤 클립에 붙었는지는 볼 수 있다.
    cset = set(common)
    for name, v in unknown.items():
        g, pr = v["gt"] & cset, v["pred"] & cset
        tp, fp, fn = sorted(g & pr), sorted(pr - g), sorted(g - pr)
        per_cat.append({
            "name": name, "support": len(g), "excluded": True,
            "n_pred": len(pr), "reliable": False,
            "tp": tp, "fp": fp, "fn": fn,
            "n_tp": len(tp), "n_fp": len(fp), "n_fn": len(fn),
        })
    macro_f1 = sum(c["f1"] for c in solid) / len(solid) if solid else 0.0
    per_clip = sum(EV.f1_set(truth[u]["classes"], pred[u]["classes"])
                   for u in common) / n

    # --- 3) 그룹 점수 ---
    # 그룹마다 GT 와 예측이 둘 다 점수를 가진 클립을 채점한다(evaluate_labels.py
    # 3) 절과 같은 규칙). 0 이 "그 그룹 없음"이라 Normal 클립도 들어간다.
    pairs, by_group = [], {}
    for u in common:
        g, pr_ = truth[u]["scores"], pred[u]["scores"]
        for grp, gv in g.items():
            if grp in pr_:
                pairs.append((gv, pr_[grp]))
                by_group.setdefault(grp, []).append((gv, pr_[grp]))
    group_scores = []
    for grp, values in by_group.items():
        own = [c for c, (group, _, _) in EV.CLASS_RUBRICS.items() if group == grp]
        name = f"{grp} (전체)" if own else grp
        group_scores.append(evaluation_score_row(name, values, TIER_VALUES, nonzero=True))
        if own:
            split = EV.split_group_pairs(grp, own, truth, pred, common, scenario_of, unknown)
            group_scores.extend(evaluation_score_row(f"{grp} ({key})", sub, TIER_VALUES,
                                                     nonzero=True, skipped=n_skip)
                                for key, (sub, n_skip) in split.items())
    if len(by_group) > 1:
        group_scores.append(evaluation_score_row("전체 그룹", pairs, TIER_VALUES, nonzero=True))
    score = EV.score_metrics(pairs)
    score["by_group"] = [dict(EV.score_metrics(values), group=grp) for grp, values in by_group.items()]
    weather_pairs = EV.weather_score_pairs(truth, pred, common)
    weather = [evaluation_score_row(key, weather_pairs[key], EV.WEATHER_VALUES)
               for key, _ in EV.WEATHER_AXES]
    verdict_groups = []
    for grp in dict.fromkeys(scenario_of.values()):
        counts = Counter()
        for u in common:
            t = any(scenario_of.get(c) == grp for c in truth[u]["classes"])
            p = any(scenario_of.get(c) == grp for c in pred[u]["classes"])
            counts[t, p] += 1
        tp, fp, fn, tn = (counts[pair] for pair in ((True, True), (False, True),
                                                   (True, False), (False, False)))
        if tp + fn + fp:
            p, r, f1 = EV.prf(tp, fp, fn)
            verdict_groups.append({"name": grp, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
                                   "accuracy": (tp + tn) / n, "precision": p, "recall": r, "f1": f1})

    return {
        "run": rel_run_name(run_dir),
        "labels": str(labels_path),
        # 화면이 클립 상세(/api/clip)에 이 값을 그대로 돌려준다 - ROOT 기준 경로여야
        # nas_labels/<데이터셋>/labels.json 이나 gui/scope/ 사본도 다시 찾는다
        # (이름만 쓰면 ROOT/labels.json 을 찾아 실패한다).
        "labels_name": _rel_root(labels_path),
        "n_labels": len(truth),
        "n_results": len(pred),
        "n_matched": n,
        "missing": missing[:50],
        "n_missing": len(missing),
        "skipped": skipped,
        "verdict": {
            "tp": v_tp, "fp": v_fp, "fn": v_fn, "tn": v_tn,
            "accuracy": (v_tp + v_tn) / n,
            "precision": v_p, "recall": v_r, "f1": v_f,
            "n_special_truth": sum(1 for u in common if truth[u]["classes"]),
            "n_normal_truth": sum(1 for u in common if not truth[u]["classes"]),
        },
        "classes": per_cat,
        "micro_f1": micro_f1, "macro_f1": macro_f1, "per_clip_f1": per_clip,
        "verdict_groups": verdict_groups,
        "tiers": {"score": score},
        "group_scores": group_scores,
        "weather_scores": weather,
        "weather_tags": EV.weather_tag_metrics(truth, pred, common),
        "hazard_timing": EV.hazard_metrics(truth, pred, common, _cfg.get("key", {}), ROOT),
        "config": _cfg.get("key", {}),
        "meta": meta,
    }


def clip_detail(uuid: str, run_dir: Path | None, labels_path: Path) -> dict:
    """클립 하나의 GT / 예측 / 시각화 경로."""
    out = {"uuid": uuid}
    doc = read_label_doc(str(labels_path))
    truth, _, _, _ = EV.parse_label_doc(doc)
    if uuid in truth:
        t = truth[uuid]
        out["truth"] = {"classes": sorted(t["classes"]),
                        "scores": t["scores"],
                        "note": t["note"],
                        # 날씨는 EV.load_labels 가 버리므로 따로 읽는다.
                        "weather": gt_weather(doc).get(uuid)}
        # 편집기가 다시 저장할 필드는 원래 값을 채워 보낸다 - 안 채우면
        # 입력칸의 기본값(false, 빈 칸)이 저장 때 기존 값을 덮어쓴다.
        raw = doc.get("clips", {}).get(uuid, {})
        for k in ("influenced_ego", "is_night", "rain_snow_fog"):
            out["truth"][k] = raw.get(k)
    if run_dir is not None:
        rows = EV.load_results(run_dir)
        if uuid in rows:
            r = rows[uuid]
            out["pred"] = {"classes": sorted(r["classes"]),
                           "scores": r["scores"]}
        # 난이도와 근거는 CSV 에서 가져온다. result.json 은 시각화를 만들
        # 때만 생기므로, --no-viz 로 돌린 실행에서는 서술이 통째로 빈다.
        pr = load_pred_rows(run_dir).get(uuid)
        if pr:
            out["pred_detail"] = {
                "difficulty": pr["difficulty"],
                "difficulty_reason": pr["difficulty_reason"],
                "observation": pr["observation"],
                "ego_behavior": pr["ego_behavior"],
                "unusual_elements": pr["unusual_elements"],
                "score_reason": pr["score_reason"],
            }
        out.update(find_viz(run_dir, uuid))
        rj = out.get("result_json")
        if rj:
            try:
                out["reasoning"] = json.loads((ROOT / rj).read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
    # 원본 클립(시각화가 없어도 영상은 볼 수 있어야 한다)
    view = "camera_front_wide_120fov"
    ds = run_dataset(run_dir)
    if ds is not None:
        # 서버의 기본 소스가 아니라 그 실행이 읽은 데이터셋에서 연다.
        if ds.source is not None and ds.source.exists(ds.view, uuid):
            out["source_video"] = f"clip/{uuid}?ds={ds.id}"
    elif CLIP_SOURCE is not None and (
        run_dir is None or run_config_of(run_dir).get("argv", {}).get("data") != "local"
    ):
        # NAS 청크 zip 은 mp4 가 파일로 없다. /clip/<uuid> 로 서빙한다.
        if CLIP_SOURCE.exists(view, uuid):
            out["source_video"] = f"clip/{uuid}"
    else:
        src = ROOT / "pav_sample/camera" / view / f"{uuid}.{view}.mp4"
        if src.exists():
            out["source_video"] = str(src.relative_to(ROOT))
    return out


# ---------------------------------------------------------------------------
# 라벨 편집
# ---------------------------------------------------------------------------
# "weather" 는 넣지 않는다 - 라벨 파일의 weather 는 날씨 4축 점수
# 딕셔너리인데, 편집기의 쉼표 구분 입력칸이 예전에 그 키에 리스트를 써서
# 저장 한 번에 날씨 점수를 지웠다. 그 입력칸은 rain_snow_fog(리스트)에 쓴다.
# 그룹 점수(GROUP_RUBRICS 의 이름: "Dynamic object" 등)는 라벨 최상위 키다.
LABEL_FIELDS = ("classes", "influenced_ego",
                "rain_snow_fog", "is_night", "note", *GROUP_RUBRICS)


def read_labels_file(name: str) -> dict:
    p = ROOT / name
    if not p.exists() or not p.name.startswith("test_label_"):
        raise FileNotFoundError(name)
    return json.loads(p.read_text(encoding="utf-8"))


def write_labels_file(name: str, data: dict):
    """원자적 저장 + 1회 백업.

    라벨 파일은 손으로 만든 정답이라 날리면 복구가 안 된다. 임시 파일에
    다 쓴 뒤 os.replace 로 갈아끼워, 쓰다 죽어도 반쪽짜리 파일이 남지 않게
    한다.
    """
    p = ROOT / name
    if not p.name.startswith("test_label_"):
        raise ValueError("허용되지 않은 파일: " + name)
    if p.exists():
        shutil.copy2(p, p.with_suffix(p.suffix + ".bak"))
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, p)


def upsert_label(file_name: str, uuid: str, patch: dict) -> dict:
    data = read_labels_file(file_name)
    clips = data.setdefault("clips", {})
    # classes 는 그 클립에 나온 클래스 이름 리스트이고, 점수는 그룹마다
    # 최상위 키("Dynamic object": 0~4)에 따로 둔다.
    cur = clips.get(uuid, {"classes": [], "influenced_ego": False,
                           "rain_snow_fog": [], "is_night": False, "note": ""})
    for k in LABEL_FIELDS:
        if k in patch:
            cur[k] = patch[k]
    clips[uuid] = cur
    write_labels_file(file_name, data)
    return cur


def delete_label(file_name: str, uuid: str) -> bool:
    data = read_labels_file(file_name)
    clips = data.get("clips", {})
    if uuid not in clips:
        return False
    del clips[uuid]
    write_labels_file(file_name, data)
    return True


# ---------------------------------------------------------------------------
# 클래스 정의 파일(씬) 편집
# ---------------------------------------------------------------------------
def write_scene_file(name: str, data: dict, *, create: bool = False):
    p = ROOT / name
    # 라벨 파일 같은 다른 json 을 덮어쓰지 않게: 이름 규칙 + (있는 파일이면) 클래스 정의 구조여야 한다.
    if not SCENE_FILE_RE.fullmatch(name) or (p.exists() and not is_v2_scene(p)):
        raise ValueError("허용되지 않은 파일: " + name)
    content = json.dumps(data, ensure_ascii=False, indent=2)
    if create:
        # 새 이름은 동시에 두 브라우저가 골라도 덮어쓰지 않는다.
        with tempfile.TemporaryDirectory(prefix=".scene-", dir=ROOT) as directory:
            pending = Path(directory) / name
            pending.write_text(content, encoding="utf-8")
            try:
                os.link(pending, p)
            except FileExistsError as e:
                raise ValueError("이미 있는 파일입니다: " + name) from e
        return
    if p.exists():
        shutil.copy2(p, p.with_suffix(p.suffix + ".bak"))
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, p)


def scene_mtime(name: str) -> int:
    """파일 수정 시각(ns). 불러온 뒤 다른 사람이 고쳤는지 저장할 때 비교한다."""
    return (ROOT / name).stat().st_mtime_ns


def new_scene_name(dst: str) -> str:
    """[새 파일로 저장]의 새 이름 검사. 있는 파일은 덮어쓰지 않는다."""
    dst = (dst or "").strip()
    if not dst.endswith(".json"):
        dst += ".json"
    if not SCENE_FILE_RE.fullmatch(dst):
        raise ValueError("파일 이름에는 글자, 숫자, 점(.), 밑줄(_), 하이픈(-)만 쓸 수 있습니다 "
                         "(공백·/ 불가, 첫 글자는 점/하이픈 불가): " + dst)
    if (ROOT / dst).exists():
        raise ValueError("이미 있는 파일입니다: " + dst)
    return dst


def save_scene_classes(src: str, classes: list, dst: str | None = None,
                       mtime: int | None = None) -> str:
    """클래스 정의 탭의 [수정 및 저장] / [새 파일로 저장].

    classes 는 화면의 클래스 목록 전체(화면 순서)다:
      [{scenario, name, orig, templates, template_candidates}, ...]
    목록에 없는 클래스는 지워지고, 시나리오/순서도 목록대로 다시 짠다.
    orig(불러올 때의 이름, 새 클래스면 없음)로 원래 항목을 찾아서 GUI 가 편집하지
    않는 필드(excludes, score_examples 등)는 그대로 살린다 - 이름을 바꿔도 따라간다.
    클래스 밖의 내용(시나리오의 다른 필드, special 밖)은 건드리지 않는다.
    dst 가 없으면 src 를 덮어쓰고(.bak 한 단계), 있으면 그 새 파일로 쓴다.
    src 없이 dst 를 주면 빈 클래스 정의에서 시작한다.
    """
    if src:
        if not SCENE_FILE_RE.fullmatch(src) or not is_v2_scene(ROOT / src):
            raise ValueError("클래스 정의 파일이 없습니다: " + src)
        if mtime and scene_mtime(src) != int(mtime):
            raise ValueError(f"불러온 뒤에 다른 곳에서 {src} 가 바뀌었습니다. "
                             "페이지를 새로고침해 파일을 다시 읽은 뒤 수정하세요.")
    else:
        if not dst:
            raise ValueError("새 클래스 정의 파일의 이름을 입력하세요")
        if not classes:
            raise ValueError("클래스를 하나 이상 추가하세요")
    seen, rows = set(), []
    for c in classes:
        name = str(c.get("name") or "").strip()
        scen = str(c.get("scenario") or "").strip()
        if not name:
            raise ValueError("이름이 빈 클래스가 있습니다")
        if not scen:
            raise ValueError(f"시나리오가 빈 클래스가 있습니다: {name}")
        if name in seen:
            raise ValueError(f"같은 이름의 클래스가 두 개 있습니다: {name}")
        seen.add(name)
        lines = lambda v: [str(x).strip() for x in (v or []) if str(x).strip()]
        rows.append((scen, c.get("orig"), {
            "name": name, "templates": lines(c.get("templates")),
            "template_candidates": lines(c.get("template_candidates"))}))
    if dst:
        dst = new_scene_name(dst)

    data = (json.loads((ROOT / src).read_text(encoding="utf-8")) if src
            else {"normal": {"scenarios": []}, "special": {"scenarios": []}})
    scenarios = data.setdefault("special", {}).setdefault("scenarios", [])
    old = {c["name"]: c for sc in scenarios for c in sc.get("classes", [])}
    by_scen: dict[str, list] = {}
    for scen, orig, entry in rows:
        by_scen.setdefault(scen, []).append({**old.get(orig or "", {}), **entry})
    for sc in scenarios:                       # 있던 시나리오는 순서와 다른 필드를 유지
        sc["classes"] = by_scen.pop(sc["name"], [])
    for scen, cl in by_scen.items():           # 새 시나리오는 뒤에 붙인다
        scenarios.append({"name": scen, "classes": cl})
    # 클래스가 하나도 안 남은 시나리오는 뺀다 - 남겨 두면 프롬프트에 빈 그룹이 생긴다.
    scenarios[:] = [sc for sc in scenarios if sc["classes"]]
    out = dst or src
    write_scene_file(out, data, create=bool(dst))
    return out


# ---------------------------------------------------------------------------
# 씬 검색
# ---------------------------------------------------------------------------
# 난이도 4축 - 검색 필터가 쓰는 키 목록. aggregate 쪽 DIFF_AXES 와 같은 순서.
DIFF_KEYS = [k for k, _ in DIFF_AXES]


def load_pred_rows(run_dir: Path) -> dict:
    """실행 CSV -> {uuid: {...}}. 난이도 4축과 근거 텍스트까지 들고 온다.

    EV.load_results 는 채점에 필요한 classes/scores 만 준다.
    씬 검색은 난이도로도 거르고 팝업에 근거를 보여줘야 해서 원본 행이
    통째로 필요하다.
    """
    files = sorted(glob.glob(str(run_dir / "clip_results*.csv")))
    if not files:
        return {}
    import csv as _csv
    out = {}
    for f in files:
        with open(f, encoding="utf-8", newline="") as fh:
            for r in map(config.new_names, _csv.DictReader(fh)):
                u = (r.get("uuid") or "").strip()
                if not u or u in out:
                    continue
                raw = (r.get("classes") or "").strip()
                out[u] = {
                    "uuid": u,
                    "classes": [c for c in raw.split("|") if c.strip()],
                    "scores": _parse_scores(r.get("group_scores")),
                    "score_max": None,   # 아래에서 채운다
                    "difficulty": {k: _as_int(r.get(k)) for k in DIFF_KEYS},
                    # 축마다 근거 문장이 따로 있다(<축>_reason). 점수만 보면
                    # 왜 그렇게 매겼는지 알 수 없어 검토가 안 된다.
                    "difficulty_reason": {
                        k: r.get(k + "_reason", "") for k in DIFF_KEYS},
                    "observation": r.get("observation", ""),
                    "ego_behavior": r.get("ego_behavior", ""),
                    "unusual_elements": r.get("unusual_elements", ""),
                    "score_reason": r.get("score_reason", ""),
                    "verdict": r.get("verdict", ""),
                }
                sc = out[u]["scores"]
                out[u]["score_max"] = max(sc.values()) if sc else None
    return out


def _parse_scores(raw) -> dict:
    """CSV 의 group_scores 칸 -> {그룹: 점수}.

    "Dynamic object=2|Driving environment=0" 형식이다. 이름에 '=' 가
    들어갈 일은 없지만 rpartition 으로 갈라 마지막 '=' 만 구분자로 본다.
    """
    out = {}
    if not isinstance(raw, str) or not raw.strip():
        return out
    for part in raw.split("|"):
        if "=" not in part:
            continue
        k, _, v = part.rpartition("=")
        n = _as_int(v)
        if k.strip() and n is not None:
            out[k.strip()] = n
    return out


def _max_or_none(scores):
    """{클래스: 점수} -> 최댓값. 비었으면 None(=필터에서 거르지 않음)."""
    vals = [v for v in (scores or {}).values() if isinstance(v, int)]
    return max(vals) if vals else None


def _as_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _diff_ok(d: dict, q: dict) -> bool:
    """난이도 4축 범위 필터.

    조건을 건 축에 값이 없는 클립은 뺀다. 통과시키면 "종합 난이도 3 이상"
    같은 조건에 값 없는 클립이 전부 딸려 나와(실측 163,084 중 136,060개가
    난이도 미기록) 필터가 고장난 것처럼 보인다. 조건을 걸지 않은 축은
    당연히 아무것도 거르지 않으므로, 옛 실행이라고 결과가 0건이 되지는
    않는다.
    """
    for k in DIFF_KEYS:
        lo, hi = q.get(k + "_min"), q.get(k + "_max")
        if lo is None and hi is None:
            continue
        v = (d or {}).get(k)
        if v is None:
            return False
        if lo is not None and v < int(lo):
            return False
        if hi is not None and v > int(hi):
            return False
    return True


def search_nas_clips(q: dict) -> dict:
    """NAS 마이닝 실행(kind=unlabeled)의 예측 자체를 검색한다.

    라벨 검색과 달리 대조할 정답이 없다. 그래서 모델이 낸 클래스·점수·
    난이도를 그대로 조건으로 쓴다.
    """
    run = (q.get("run") or "").strip()
    if not run:
        return {"error": "실행을 선택하세요", "total": 0, "rows": []}
    d = RESULTS / run
    if not d.exists():
        return {"error": f"no such run: {run}", "total": 0, "rows": []}
    preds = load_pred_rows(d)
    if not preds:
        return {"error": f"no clip_results*.csv in {run}", "total": 0, "rows": []}

    uuid_q = (q.get("uuid") or "").strip().lower()
    text_q = (q.get("text") or "").strip().lower()
    cats = [c for c in (q.get("classes") or "").split("|") if c]
    cat_mode = q.get("cat_mode", "any")
    # 점수 필터는 "이 클립에서 가장 높은 클래스 점수" 기준이다 - 검수
    # 우선순위가 그것이고, 클래스마다 따로 거르면 멀티라벨 클립에서
    # 어느 쪽을 따라야 할지 정해지지 않는다.
    smin = int(q.get("score_min", min(TIER_VALUES)))
    smax = int(q.get("score_max", max(TIER_VALUES)))
    special = q.get("special", "")

    rows = []
    for u, r in preds.items():
        if uuid_q and uuid_q not in u.lower():
            continue
        pc = set(r["classes"])
        if cats:
            hit = set(cats) & pc
            if cat_mode == "any" and not hit:
                continue
            if cat_mode == "all" and not set(cats) <= pc:
                continue
            if cat_mode == "none" and hit:
                continue
        if special == "special" and not pc:
            continue
        if special == "normal" and pc:
            continue
        # 점수가 없는 클립(파싱 실패 등)은 범위 조건을 좁혔을 때만 뺀다.
        if r["score_max"] is not None and not (smin <= r["score_max"] <= smax):
            continue
        if not _diff_ok(r["difficulty"], q):
            continue
        if text_q and text_q not in " ".join([
                r["observation"], r["ego_behavior"], r["unusual_elements"],
                r["score_reason"]]).lower():
            continue
        rows.append(r)

    rows.sort(key=lambda r: (-(r["score_max"] or 0), r["uuid"]))
    total = len(rows)
    limit = int(q.get("limit", 500))
    return {"total": total, "rows": rows[:limit], "run": run,
            "has_difficulty": any(
                v is not None for r in list(preds.values())[:50]
                for v in r["difficulty"].values())}


def gt_weather(data: dict) -> dict:
    """{uuid: {축: 점수}} - 정답 라벨의 난이도.

    EV.load_labels 는 채점에 쓰는 필드만 돌려주고 weather 는 버린다.
    그 함수는 CLI 채점도 같이 쓰므로 반환값을 늘리는 대신 여기서 따로 읽는다.
    라벨마다 축이 다 채워져 있지는 않다(실측 286개 중 208개).
    """
    clips = data.get("clips", data)
    out = {}
    for uuid, v in clips.items():
        if uuid.startswith("_") or not isinstance(v, dict):
            continue
        d = EV._weather_of(v)
        if d:
            out[uuid] = {k: _as_int(d.get(k)) for k in DIFF_KEYS}
    return out


def _range_ok(v, lo, hi) -> bool:
    """값이 [lo, hi] 안인가. 조건이 없으면 통과, 값이 없으면 탈락.

    조건을 건 항목에 값이 없는 클립을 통과시키면 "조도 3 이상" 같은 조건에
    미기록 클립이 전부 딸려 나와 필터가 고장난 것처럼 보인다(_diff_ok 와
    같은 규칙).
    """
    if lo is None and hi is None:
        return True
    if v is None:
        return False
    if lo is not None and v < int(lo):
        return False
    if hi is not None and v > int(hi):
        return False
    return True


def _diff_ok_prefixed(d: dict, q: dict, prefix: str) -> bool:
    """난이도 5축 범위 필터 - GT(gt_) / 예측(pred_) 를 접두사로 가른다."""
    for k in DIFF_KEYS:
        if not _range_ok((d or {}).get(k),
                         q.get(f"{prefix}{k}_min"), q.get(f"{prefix}{k}_max")):
            return False
    return True


def search_clips(q: dict) -> dict:
    """라벨 기준 검색. uuid / 클래스 / 점수 필터.

    run 을 주면 그 실행의 예측도 함께 붙여, 검색 결과에서 바로 맞았는지
    틀렸는지 볼 수 있게 한다.
    """
    labels_name = q.get("labels") or Path(config.LABELS_JSON).name
    doc = read_label_doc(labels_name)
    truth, _, _, _ = EV.parse_label_doc(doc)

    run = q.get("run")
    pred, pred_rows = {}, {}
    if run:
        d = RESULTS / run
        if d.exists():
            pred = EV.load_results(d)
            # 난이도는 정답 라벨에 없는 값이라 실행 CSV 에서 가져온다.
            pred_rows = load_pred_rows(d)

    uuid_q = (q.get("uuid") or "").strip().lower()
    cats = [c for c in (q.get("classes") or "").split("|") if c]
    cat_mode = q.get("cat_mode", "any")          # any | all | none
    special = q.get("special", "")               # "" | special | normal
    note_q = (q.get("note") or "").strip().lower()
    only = q.get("only", "")                     # "" | tp | fp | fn (run 필요)

    # 점수/난이도는 GT 와 예측을 따로 건다. 접두사 없는 키(score_min 등)는
    # GT 로 읽는다 - 이 이름으로 저장해 둔 북마크나 옛 링크가 계속 같은 뜻을
    # 갖게 하려는 것이다.
    #
    # 점수는 클래스마다 붙으므로 클립 하나에 여러 값이 있다. 필터는 그중
    # 최댓값으로 건다 - 검수 우선순위가 "이 클립에서 가장 심한 요소"이고,
    # 클래스마다 따로 걸면 멀티라벨 클립에서 어느 쪽을 따를지 정해지지
    # 않는다.
    gt_smin = q.get("score_min", q.get("gt_score_min"))
    gt_smax = q.get("score_max", q.get("gt_score_max"))
    gt_diff = gt_weather(doc)

    # 예측 기준 조건이 하나라도 걸렸나. 실행을 안 골랐으면 대조할 예측이
    # 없으므로 조용히 무시한다 - 조건을 걸었는데 전부 탈락하는 것보다 낫다.
    pred_keys = ["pred_score_min", "pred_score_max"]
    pred_keys += [f"pred_{k}_{b}" for k in DIFF_KEYS for b in ("min", "max")]
    want_pred = any(q.get(k) is not None for k in pred_keys)

    rows = []
    for u, t in truth.items():
        if uuid_q and uuid_q not in u.lower():
            continue
        tc = t["classes"]
        if cats:
            hit = set(cats) & tc
            if cat_mode == "any" and not hit:
                continue
            if cat_mode == "all" and not set(cats) <= tc:
                continue
            if cat_mode == "none" and hit:
                continue
        if not _range_ok(_max_or_none(t["scores"]), gt_smin, gt_smax):
            continue
        if not _diff_ok_prefixed(gt_diff.get(u), q, "gt_"):
            continue
        if special == "special" and not tc:
            continue
        if special == "normal" and tc:
            continue
        if note_q and note_q not in (t.get("note") or "").lower():
            continue

        if want_pred and pred_rows:
            pr = pred_rows.get(u) or {}
            if not _diff_ok_prefixed(pr.get("difficulty"), q, "pred_"):
                continue
            if not _range_ok(pr.get("score_max"),
                             q.get("pred_score_min"), q.get("pred_score_max")):
                continue

        row = {"uuid": u, "classes": sorted(tc), "scores": t["scores"],
               "score_max": _max_or_none(t["scores"]),
               "note": t.get("note", ""),
               "gt_weather": gt_diff.get(u)}
        if u in pred_rows:
            row["difficulty"] = pred_rows[u]["difficulty"]
        if u in pred:
            pc = pred[u]["classes"]
            row["pred_classes"] = sorted(pc)
            row["pred_scores"] = pred[u]["scores"]
            row["pred_score_max"] = _max_or_none(pred[u]["scores"])
            row["correct"] = (pc == tc)
            if only == "tp" and not (pc and tc):
                continue
            if only == "fp" and not (pc - tc):
                continue
            if only == "fn" and not (tc - pc):
                continue
        elif only:
            continue
        rows.append(row)

    rows.sort(key=lambda r: (-(r["score_max"] or 0), r["uuid"]))
    total = len(rows)
    limit = int(q.get("limit", 500))
    return {"total": total, "rows": rows[:limit], "labels": labels_name,
            "has_difficulty": any(
                v is not None for r in list(pred_rows.values())[:50]
                for v in r["difficulty"].values()),
            "has_gt_weather": bool(gt_diff)}


# ---------------------------------------------------------------------------
# 추론 작업 실행
# ---------------------------------------------------------------------------
# 모델마다 두 갈래 스크립트를 든다.
#   labeled : 로컬 pav_sample 의 라벨된 클립 -> 추론 + 채점
#   nas     : NAS 청크 zip 전체         -> 추론만 (대조할 정답이 없다)
# GUI 의 "로컬 샘플 추론&평가" / "NAS 추론" 탭이 각각을 고른다.
# NAS 마운트 명령. 서버가 대신 실행하지는 않는다 - 그러려면 NAS 비밀번호를
# 파일에 두거나 sudo 를 NOPASSWD 로 풀어야 하는데, 이 GUI 는 인증이 없어서
# 포트에 닿는 누구나 그 권한을 쓰게 된다. 명령만 보여주고 실행은 사람이 한다.
NAS_SHARE = "//10.254.92.171/OPEN_DATASET"
NAS_MOUNT = "/mnt/nas"
NAS_USER = "E2E_DATA"


def nas_mount_command() -> str:
    return (f"sudo mount -t cifs {NAS_SHARE} {NAS_MOUNT} "
            f"-o username={NAS_USER},vers=3.0,uid=$(id -u),gid=$(id -g),"
            "cache=loose,nounix,serverino,iocharset=utf8")


def nas_status() -> dict:
    """NAS 가 실제로 읽히는지. 마운트 여부만 보면 안 된다 - 마운트가 남아
    있는데 서버가 죽어 I/O 만 막히는 상태도 있다. 그래서 디렉터리를 한 번
    열어 본다.
    """
    from clip_source import NAS_CAMERA_DIR
    d = Path(NAS_CAMERA_DIR)
    ok, reason = False, ""
    try:
        ok = d.is_dir() and any(d.iterdir())
        if not ok:
            reason = "마운트되어 있지 않거나 비어 있습니다"
    except OSError as e:
        reason = f"{type(e).__name__}: {e}"
    return {
        "ok": ok,
        "reason": reason,
        "path": str(d),
        "command": nas_mount_command(),
        # 이 GUI 가 NAS 를 쓰도록 떠 있는가(--data nas). local 이면 NAS 가
        # 없어도 정상이므로 경고를 띄우지 않는다.
        "needed": CLIP_SOURCE is not None and getattr(CLIP_SOURCE, "kind", "") == "zip",
    }


def nas_clip_count():
    """NAS 청크에 든 고유 클립 수. 모르면 None.

    clip_source 가 만들어 둔 인덱스 캐시만 읽는다 - 여기서 인덱스를 새로
    만들면 GUI 부팅이 몇 분씩 멈춘다. 캐시가 없으면 화면에서 숫자를 빼고
    "전체"라고만 쓴다.
    """
    try:
        from clip_source import NAS_CAMERA_DIR
        cache = Path(NAS_CAMERA_DIR) / ".clip_index.json"
        if not cache.exists():
            return None
        blob = json.loads(cache.read_text())
        idx = blob.get("index") if isinstance(blob, dict) else blob
        return len(idx) if idx else None
    except (OSError, ValueError, ImportError):
        return None


MODELS = {
    "Qwen/Qwen3-VL-8B-Instruct": {
        "script": "run_labeled_8b.sh", "nas_script": "run_nas_nvidia_8b.sh",
        "label": "Qwen3-VL-8B (8샤드 병렬, 빠름)",
    },
    "Qwen/Qwen3.8-27B": {
        "script": "run_labeled_27b.sh", "nas_script": "run_nas_nvidia_27b.sh",
        "label": "Qwen3.8-27B (GPU 3장, 느림)",
    },
    "Qwen/Qwen3-VL-32B-Instruct": {
        "script": "run_labeled_8b.sh", "nas_script": "run_nas_nvidia_8b.sh",
        "label": "Qwen3-VL-32B",
    },
}


# 추론 스크립트를 어떤 파이썬으로 돌릴 것인가.
#   run_labeled_8b.sh 안의 python3 는 PATH 를 따라간다. 이 GUI 를 mmdet3d(3.8) 처럼
#   엉뚱한 conda 환경에서 띄우면 그 PATH 가 자식에게 그대로 상속되고, 샤드
#   8개가 전부 "'type' object is not subscriptable" 로 즉사한다
#   (실측 20260831_132629_eval - 3시간 뒤에야 결과 0건인 걸 알게 된다).
#   그래서 파이프라인 환경의 bin 을 PATH 맨 앞에 붙여 넘긴다.
#   27B 는 run_labeled_27b.sh 가 자기 PYBIN(qwen38)을 못박아 쓰므로 영향 없다.
PIPELINE_BIN = "/home/etri/miniconda3/bin"


def job_env() -> dict:
    env = dict(os.environ)
    env["PATH"] = PIPELINE_BIN + os.pathsep + env.get("PATH", "")
    # 활성화돼 있던 다른 환경의 흔적은 지운다. 남겨두면 파이썬이 남의
    # site-packages 를 먼저 집는다.
    for k in ("CONDA_PREFIX", "CONDA_DEFAULT_ENV", "PYTHONHOME", "PYTHONPATH"):
        env.pop(k, None)
    return env


# 단일 클립 조회로 만든 uuid 목록을 두는 곳. run 폴더가 생기기 전에 써야
# 하므로(스크립트가 만든다) gui/ 아래에 job id 로 남긴다.
SINGLE_DIR = GUI_DIR / "single"


def write_uuid_file(uuid: str, jid: str) -> Path:
    """--only-uuids 에 넘길 한 줄짜리 파일을 만든다."""
    SINGLE_DIR.mkdir(parents=True, exist_ok=True)
    p = SINGLE_DIR / f"{jid}.txt"
    p.write_text(uuid.strip() + "\n", encoding="utf-8")
    return p


# [라벨링&추론] 탭의 추론 범위. 라벨은 [라벨링&추론] 저장소에서 읽는다.
#   all     : 데이터셋 전체
#   labeled : 라벨을 저장한 클립
#   special : 그중 classes 가 하나라도 있는 클립
#   range   : 라벨링 목록의 클립 번호(#) 범위. "1-10, 15-20" (인쇄 페이지 지정처럼)
#   uuids   : 적은 uuid 의 클립만 (단일 클립 추론과 같은 방식, 여러 개 가능)
SCOPES = ("all", "labeled", "special", "range", "uuids")
SCOPE_DIR = GUI_DIR / "scope"
RANGE_MAX_PARTS = 200


def parse_clip_range(spec: str, n: int) -> list[int]:
    """"1-10, 15-20, 33" -> 0부터 센 클립 위치(오름차순, 중복 없음).

    번호는 라벨링 목록의 # 과 같다(1부터, 청크 순). n 은 데이터셋 클립 수."""
    spec = (spec or "").replace("~", "-").replace("–", "-")
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    if not parts:
        raise ValueError("클립 번호 범위를 적으세요 (예: 1-10, 15-20)")
    if len(parts) > RANGE_MAX_PARTS:
        raise ValueError(f"범위는 {RANGE_MAX_PARTS}개까지 적을 수 있습니다")
    out: set[int] = set()
    for p in parts:
        m = re.fullmatch(r"(\d+)\s*(?:-\s*(\d+))?", p)
        if not m:
            raise ValueError(f"범위를 읽을 수 없습니다: '{p}' (예: 1-10, 15-20)")
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if a < 1 or b < a:
            raise ValueError(f"잘못된 범위: '{p}' - 1 이상, 앞 번호 <= 뒤 번호")
        if b > n:
            raise ValueError(f"'{p}': 이 데이터셋의 클립은 {n:,}번까지입니다")
        out.update(range(a - 1, b))
    return sorted(out)


def parse_uuid_list(text: str) -> list[str]:
    """쉼표/공백/줄바꿈으로 나눈 uuid 목록(적은 순서, 중복 없음)."""
    seen, out = set(), []
    for u in re.split(r"[,\s]+", text or ""):
        if u and u not in seen:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{6,80}", u):
                raise ValueError(f"uuid 로 읽을 수 없습니다: '{u[:40]}'")
            seen.add(u)
            out.append(u)
    if not out:
        raise ValueError("추론할 uuid 를 적으세요")
    return out


def scope_dataset(data):
    """--data 값에 해당하는 [라벨링&추론] 데이터셋. 없으면 None.

    "nas" 는 기본 NAS(NVIDIA) 데이터라 등록 목록에서 카메라 폴더가 같은 것을
    찾는다. "local"(pav_sample)은 라벨 저장소가 따로 없어 범위를 쓰지 않는다.
    """
    if NL is None or not data or data == "local":
        return None
    if data in NL.datasets:
        return NL.datasets[data]
    if data == "nas":
        from clip_source import NAS_CAMERA_DIR
        for ds in NL.datasets.values():
            if Path(ds.camera_dir) == Path(NAS_CAMERA_DIR):
                return ds
    return None


def scope_lists(ds) -> dict:
    """{"labeled": [...], "special": [...]} - 데이터셋 클립 순서."""
    with ds.lock:
        ds._sync()      # 다른 프로세스(import CLI)가 쓴 것까지 반영
        labs = dict(ds.labels)
    pos = getattr(ds, "pos", None) or {}
    order = sorted(labs, key=lambda u: pos.get(u, len(pos)))
    return {"labeled": order,
            "special": [u for u in order if labs[u].get("classes")]}


def scope_info(data) -> dict:
    ds = scope_dataset(data)
    if ds is None:
        return {"supported": False,
                "reason": ("NAS 라벨링이 꺼져 있습니다" if NL is None
                           else "이 데이터에는 라벨 저장소가 없습니다")}
    lists = scope_lists(ds)
    # 범위 지정(#)은 클립 목록(인덱스)이 있어야 번호를 uuid 로 바꿀 수 있다.
    ds.start_index()
    return {"supported": True, "dataset": ds.id, "name": ds.name,
            "labeled": len(lists["labeled"]), "special": len(lists["special"]),
            "clips": len(ds.order) if ds.order is not None else None,
            "index_state": ds.index_state}


def write_scope_file(opts: dict, jid: str):
    """추론 범위가 전체가 아니면 그 uuid 목록 파일을 만든다. 전체면 None.

    작업을 시작하는 순간의 라벨로 고정한다 - 추론 도중에 라벨이 늘어도
    대상이 바뀌지 않는다. 클립 수 제한은 목록 앞에서 자른다(스크립트의
    --limit-clips 는 --only-uuids 와 함께 쓰면 무시되는 경로가 있다).
    """
    scope = opts.get("scope") or "all"
    if scope not in SCOPES:
        raise ValueError("모르는 추론 범위: " + scope)
    if scope == "all":
        return None
    ds = scope_dataset(opts.get("data"))
    if scope == "uuids":
        uuids = parse_uuid_list(opts.get("scope_uuids") or "")
        # 라벨 저장소가 있는 데이터면 없는 uuid 를 미리 알려 준다 - 스크립트는
        # 없는 uuid 를 조용히 건너뛰어, 다 틀리면 빈 결과 폴더만 남는다.
        if ds is not None and ds.order is not None:
            bad = [u for u in uuids if u not in ds.pos]
            if bad:
                raise ValueError(f"{ds.name} 에 없는 uuid {len(bad)}개: "
                                 + ", ".join(bad[:3]) + (" ..." if len(bad) > 3 else ""))
    elif ds is None:
        raise ValueError(scope_info(opts.get("data"))["reason"]
                         + " - 추론 범위를 '전체'나 'uuid 지정'으로 두세요")
    elif scope == "range":
        if ds.order is None:
            ds.start_index()
            raise ValueError(f"{ds.name} 의 클립 목록을 만드는 중입니다 "
                             f"({ds.index_state}) - 잠시 뒤 다시 실행하세요")
        uuids = [ds.order[i] for i in parse_clip_range(opts.get("scope_range") or "",
                                                       len(ds.order))]
    else:
        uuids = scope_lists(ds)[scope]
    if opts.get("limit_clips"):
        uuids = uuids[:int(opts["limit_clips"])]
    if not uuids:
        what = "라벨링 완료" if scope == "labeled" else "Special 라벨"
        raise ValueError(f"{ds.name} 에 {what} 클립이 없습니다")
    SCOPE_DIR.mkdir(parents=True, exist_ok=True)
    p = SCOPE_DIR / f"{jid}.{scope}.txt"
    p.write_text("".join(u + "\n" for u in uuids), encoding="utf-8")
    return p


def write_preset_snapshot(preset: dict, jid: str) -> Path:
    """추론에 쓸 프롬프트 파일의 사본(gui/scope/<작업ID>.prompt.json)."""
    SCOPE_DIR.mkdir(parents=True, exist_ok=True)
    p = SCOPE_DIR / f"{jid}.prompt.json"
    p.write_text(json.dumps(preset, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def write_gt_snapshot(opts: dict, jid: str, keep=None):
    """NAS 추론의 GT - 그 데이터셋의 [라벨링&추론] 라벨 사본. 없으면 None.

    안 넘기면 edge_case_mining 기본값(config.LABELS_JSON, NVIDIA 라벨)이 GT 라
    다른 데이터셋의 클립은 전부 GT:- 로 그려진다. 작업을 시작한 순간의 사본을
    쓴다 - 추론 도중 라벨이 바뀌어도 한 실행 안의 GT 가 섞이지 않고, 나중에
    rerender_clip_viz 로 다시 그리거나 다시 채점해도 같은 GT 가 나온다.

    keep(uuid 목록)을 주면 그 클립만 남긴다. 추론 범위를 좁힌 실행은 이 사본으로
    채점하는데(--eval-labels), 라벨 전체를 넘기면 evaluate_labels 가 추론하지
    않은 클립을 "결과에 없음"으로 경고하고 matched 가 13/30 처럼 찍힌다.
    """
    ds = scope_dataset(opts.get("data"))
    if ds is None:
        return None
    SCOPE_DIR.mkdir(parents=True, exist_ok=True)
    p = SCOPE_DIR / f"{jid}.gt_labels.json"
    with ds.lock:
        ds._sync()
        doc = ds.labels_doc(set(keep) if keep is not None else None)
    if keep is not None:
        doc.setdefault("_meta", {})["scope"] = (f"{opts.get('scope')} - 이 실행이 추론한 "
                                               f"{len(doc['clips'])}클립만 남긴 사본")
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def evaluation_clips(data: str) -> list[str]:
    if data == "local":
        from clip_source import make_source
        return make_source("local", root=ROOT).uuids("camera_front_wide_120fov")
    ds = scope_dataset(data)
    if ds is None or ds.kind != "nas":
        raise ValueError("모델 평가에 사용할 데이터셋을 선택하세요")
    if ds.order is None:
        ds.start_index()
        raise ValueError(f"{ds.name} 클립 목록 준비 중: {ds.index_error or ds.index_state}")
    return ds.order


def evaluation_gt(name: str) -> tuple[dict, dict]:
    if not name or name not in list_eval_label_files():
        raise ValueError("모델 평가에 사용할 GT 레이블을 선택하세요")
    doc = read_label_doc(name)
    truth, _, _, _ = EV.parse_label_doc(doc)
    return doc, truth


def evaluation_scope_info(data: str, gt: str) -> dict:
    order = evaluation_clips(data)
    _, truth = evaluation_gt(gt)
    matched = [truth[u] for u in order if u in truth]
    return {"supported": True, "clips": len(order), "labeled": len(matched),
            "special": sum(bool(lab["classes"]) for lab in matched)}


def write_model_evaluation_inputs(opts: dict, jid: str) -> tuple[Path, Path]:
    gt = opts.get("evaluation_gt")
    doc, truth = evaluation_gt(gt)
    order = evaluation_clips(opts.get("data") or "nas")
    scope = opts.get("scope") or "all"
    if scope not in SCOPES:
        raise ValueError("모르는 추론 범위: " + scope)
    if scope == "range":
        indices = parse_clip_range(opts.get("scope_range") or "", len(order))
        order = [order[i] for i in indices]
    elif scope == "uuids":
        requested = parse_uuid_list(opts.get("scope_uuids") or "")
        available = set(order)
        order = [u for u in requested if u in available]
    uuids = [u for u in order if u in truth and (scope != "special" or truth[u]["classes"])]
    if opts.get("limit_clips"):
        uuids = uuids[:int(opts["limit_clips"])]
    if not uuids:
        raise ValueError("선택한 데이터셋과 범위에 GT 레이블이 있는 클립이 없습니다")
    clips = doc.get("clips", doc)
    snapshot = {"_meta": dict(doc.get("_meta", {}), source=gt),
                "clips": {u: clips[u] for u in uuids}}
    SCOPE_DIR.mkdir(parents=True, exist_ok=True)
    scope_path = SCOPE_DIR / f"{jid}.eval_uuids.txt"
    gt_path = SCOPE_DIR / f"{jid}.gt_labels.json"
    scope_path.write_text("".join(u + "\n" for u in uuids), encoding="utf-8")
    gt_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    return scope_path, gt_path


# [단일 클립 추론]의 정답 라벨(평가 대상). 고른 라벨 파일에서 그 클립 하나만
# 남긴 사본으로 채점한다 - 라벨 전체를 넘기면 evaluate_labels 가 나머지를
# "결과에 없음"으로 경고하고 matched 가 1/333 처럼 찍힌다.
_LABEL_UUIDS: dict[str, tuple[float, frozenset]] = {}


def dataset_gt_path(ds) -> Path:
    """NAS의 현재 GT 식별자. 기존 labels.json 경로는 과거 실행이 참조할 수 있다."""
    if ds.clip_labels_dir is not None:
        return ROOT / "nas_labels" / ds.id / "current"
    return ds.labels_path


def _nl_dataset_of(path: Path):
    if NL is None:
        return None
    for ds in NL.datasets.values():
        if dataset_gt_path(ds).resolve() == path.resolve():
            return ds
    return None


def read_label_doc(name: str) -> dict:
    """라벨 파일 내용. [라벨링&추론] 결과면 이력에서 최신으로 맞춘 뒤 읽는다."""
    p = ROOT / name
    ds = _nl_dataset_of(p)
    if ds is not None:
        with ds.lock:
            ds._sync()
            return ds.labels_doc()
    return json.loads(p.read_text(encoding="utf-8"))


def label_uuids(name: str) -> frozenset:
    p = ROOT / name
    ds = _nl_dataset_of(p)
    if ds is not None:
        with ds.lock:
            ds._sync()
            return frozenset(ds.labels)
    try:
        m = p.stat().st_mtime
    except OSError:
        return frozenset()
    hit = _LABEL_UUIDS.get(name)
    if hit and hit[0] == m:
        return hit[1]
    doc = json.loads(p.read_text(encoding="utf-8"))
    uu = frozenset(doc.get("clips", doc))
    _LABEL_UUIDS[name] = (m, uu)
    return uu


def labels_with_uuid(uuid: str) -> list[str]:
    """이 클립이 들어 있는 채점용 라벨 파일들."""
    out = []
    for name in list_eval_label_files():
        try:
            if uuid in label_uuids(name):
                out.append(name)
        except (OSError, ValueError):
            pass
    return out


def single_auto_labels(opts: dict, hits: list[str]):
    """자동 선택: 데이터에 맞는 [라벨링&추론] 결과 > 기본 라벨 > 가장 최근 파일."""
    if not hits:
        return None
    pref = []
    ds = scope_dataset(opts.get("data")) if opts.get("mode") == "nas" else None
    if ds is not None:
        pref.append(_rel_root(dataset_gt_path(ds)))
    pref.append(newest_of(list_label_files(), Path(config.LABELS_JSON).name))
    for name in pref:
        if name in hits:
            return name
    return newest_of(hits, hits[0])


def write_single_labels(opts: dict, uuid: str, jid: str):
    """단일 클립 채점용 라벨 사본(그 클립 하나). 쓸 라벨이 없으면 None."""
    choice = (opts.get("labels") or "").strip()
    if choice:
        if choice not in list_eval_label_files():
            raise ValueError("모르는 라벨 파일: " + choice)
        if uuid not in label_uuids(choice):
            raise ValueError(f"정답 라벨 {choice} 에 이 클립이 없습니다 - "
                             "'(자동)' 이나 이 클립이 든 라벨을 고르세요")
        src = choice
    else:
        src = single_auto_labels(opts, labels_with_uuid(uuid))
        if src is None:
            return None
    doc = read_label_doc(src)
    clips = doc.get("clips", doc)
    out = {"_meta": dict(doc.get("_meta", {}), source=src,
                         scope=f"단일 클립 추론 - {src} 에서 이 클립만 남긴 사본"),
           "clips": {uuid: clips[uuid]}}
    # 파일 이름에 원본을 남긴다 - evaluation.log 의 labels 줄만 봐도 알 수 있게.
    path = Path(src)
    stem = path.parent.name if path.name in ("current", "labels.json") else path.stem
    SINGLE_DIR.mkdir(parents=True, exist_ok=True)
    p = SINGLE_DIR / f"{jid}.{stem}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def gpu_status() -> dict:
    """nvidia-smi 의 GPU 목록과 사용량. 번호는 nvidia-smi 번호(= PCI 버스 순서).

    GPU 가 버스에서 떨어지면(Xid 79) nvidia-smi 가 오래 걸리거나 실패한다 -
    시간 제한을 두고, 실패하면 이유만 돌려준다(화면은 번호 입력만 받는다).
    """
    def q(args):
        r = subprocess.run(["nvidia-smi", *args, "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:300])
        return [[x.strip() for x in ln.split(",")] for ln in r.stdout.strip().splitlines() if ln.strip()]
    try:
        gpus = q(["--query-gpu=index,uuid,name,memory.used,memory.total,utilization.gpu"])
        apps = q(["--query-compute-apps=gpu_uuid,pid,used_memory"])
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return {"ok": False, "error": f"nvidia-smi 실패: {e}", "gpus": []}
    procs: dict[str, int] = {}
    for a in apps:
        if a:
            procs[a[0]] = procs.get(a[0], 0) + 1
    out = []
    for g in gpus:
        try:
            out.append({"index": int(g[0]), "name": g[2], "mem_used": int(float(g[3])),
                        "mem_total": int(float(g[4])),
                        "util": int(float(g[5])) if g[5] not in ("[N/A]", "") else None,
                        "procs": procs.get(g[1], 0)})
        except (ValueError, IndexError):
            continue
    return {"ok": True, "gpus": out}


def parse_gpus(spec) -> list[int] | None:
    """"0,1, 3" -> [0, 1, 3]. 비었으면 None. 형식이 틀리거나 없는 번호면 ValueError."""
    if spec is None or str(spec).strip() == "":
        return None
    parts = [x for x in re.split(r"[,\s]+", str(spec).strip()) if x]
    if not all(x.isdigit() for x in parts):
        raise ValueError(f"GPU 번호는 숫자를 쉼표로 구분해 적습니다: {spec}")
    gpus = [int(x) for x in parts]
    if len(set(gpus)) != len(gpus):
        raise ValueError(f"GPU 번호가 겹칩니다: {spec}")
    st = gpu_status()
    if st["ok"] and st["gpus"]:
        have = {g["index"] for g in st["gpus"]}
        bad = [g for g in gpus if g not in have]
        if bad:
            raise ValueError(f"없는 GPU 번호: {', '.join(map(str, bad))} "
                             f"(있는 GPU: {', '.join(map(str, sorted(have)))})")
    return gpus


# 오토라벨: [추론 결과]의 실행 하나를 해당 데이터셋의 오토라벨로 저장한다.
# 대상 데이터셋은 그 실행의 --data 로 정한다(local = pav_sample 은 라벨 저장소가 없다).
def autolabel_target(name: str):
    """실행 이름 -> (실행 폴더, [라벨링&추론] 데이터셋, 모델 id). 안 되면 ValueError."""
    d = RESULTS / name
    if not name or not d.is_dir() or not _safe_under(RESULTS, d):
        raise ValueError("없는 실행: " + name)
    if NL is None:
        raise ValueError("NAS 라벨링이 꺼져 있습니다")
    argv = {}
    if (d / "run_config.json").exists():
        argv = config.read_run_config(d / "run_config.json").get("argv", {})
    # --data 를 기록하기 전 실행은 결과 폴더로 가린다(labeled 스크립트의 기본은 local).
    data = argv.get("data") or ("local" if name.startswith("Nvidia-PAV(local_pav_sample)/")
                                else "nas")
    ds = scope_dataset(data)
    if ds is None:
        raise ValueError(f"이 실행의 데이터({data})에는 [휴먼 레이블] 라벨 저장소가 없습니다")
    return d, ds, argv.get("model") or ""


def auto_result_order(name: str) -> tuple[int, str]:
    try:
        finished = (RESULTS / name / "clip_results_all.csv").stat().st_mtime_ns
    except OSError:
        finished = 0
    return finished, Path(name).name


def past_auto_runs(data: str) -> list[dict]:
    dataset = scope_dataset(data)
    if dataset is None or dataset.kind != "nas":
        return []
    runs = []
    for directory in run_dirs():
        name = rel_run_name(directory)
        order = auto_result_order(name)
        if not order[0]:
            continue
        try:
            _, target, _ = autolabel_target(name)
        except ValueError:
            continue
        if target is dataset:
            memo = run_config_of(directory).get("key", {}).get("memo", "")
            runs.append((order, {"name": name, "memo": memo}))
    return [run for _, run in sorted(runs, key=lambda item: item[0], reverse=True)]


def read_result_rows(run_dir: Path) -> list[dict]:
    """clip_results_all.csv(2차 확인까지 반영된 최종 결과)의 행. uuid 중복은 앞의 것."""
    import csv
    p = run_dir / "clip_results_all.csv"
    if not p.exists():
        raise ValueError("clip_results_all.csv 가 없습니다 - 추론이 끝나 샤드가 병합된 "
                         "실행만 보낼 수 있습니다")
    csv.field_size_limit(1 << 30)
    rows, seen = [], set()
    with open(p, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            # 카테고리 -> 클래스로 이름을 바꾸기 전 실행의 열 이름도 읽는다(채점기와 같은 표).
            r = {config.OLD_NAMES.get(k, k): v for k, v in r.items()}
            u = (r.get("uuid") or "").strip()
            if u and u not in seen:
                seen.add(u)
                rows.append(r)
    return rows


# ---------------------------------------------------------------------------
# [프롬프트] 탭: 문장은 prompt_registry 가 원본 .py 에서 읽고 고쳐 쓴다. 조립 검사와
# 미리보기는 edge_case_mining(cv2/av)을 import 해야 해서 추론용 파이썬으로 따로
# 돌린다(prompt_preview.py) - 이 서버는 표준 라이브러리만 쓴다.
# ---------------------------------------------------------------------------
_PROMPT_PY = None


def prompt_python() -> str:
    """추론 의존성(cv2, av)이 있는 파이썬. 스크립트(run_*.sh)가 고르는 것과 같은 순서."""
    global _PROMPT_PY
    if _PROMPT_PY:
        return _PROMPT_PY
    cands = [os.environ.get("PYBIN"), shutil.which("python3"),
             "/home/etri/miniconda3/bin/python3", os.sys.executable]
    for c in cands:
        if not c:
            continue
        try:
            r = subprocess.run([c, "-c", "import cv2, av, numpy, PIL"],
                               capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            _PROMPT_PY = c
            return c
    raise RuntimeError("cv2/av 가 있는 파이썬을 찾지 못했습니다 (PYBIN 으로 지정)")


def run_prompt_tool(*args: str, timeout: int = 120, stdin: str | None = None) -> dict:
    """prompt_preview.py 를 돌려 마지막 줄의 JSON 을 받는다. 인자 JSON 이 클 때는
    인자에 - 를 주고 stdin 으로 넘긴다(문장 전체를 담으면 명령줄 한도를 넘는다)."""
    r = subprocess.run([prompt_python(), str(ROOT / "prompt_preview.py"), *args],
                       capture_output=True, text=True, timeout=timeout, cwd=ROOT,
                       input=stdin)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "errors": [(r.stderr or r.stdout or "출력 없음")[-1500:]]}


def save_prompt(sid: str, text: str, base: str | None, user: str,
                scene: str = "") -> dict:
    """문장 하나를 원본 파일에 쓰고, 실제 조립을 검사한다. 실패하면 되돌린다.

    sid 가 "scene|..." 이면 .py 가 아니라 클래스 정의 파일(scene)의 문장이다.
    """
    if sid.startswith("scene|"):
        res = PR.write_scene(scene, sid, text, base, user)
        if res["src_before"] is None:
            return {"changed": False}
        chk = run_prompt_tool("--preview", json.dumps(
            {"scene": res["file"], "unknown": True, "weather": True,
             "time_spans": "inline"}))
        chk = ({"ok": True, "n": 1} if "text" in chk
               else {"ok": False, "errors": chk.get("errors") or ["?"]})
        sid = res["file"] + ":" + sid
    else:
        res = PR.write(sid, text, base, user)
        if res["src_before"] is None:                   # 바뀐 것 없음
            return {"changed": False}
        chk = run_prompt_tool("--check")
    if not chk.get("ok"):
        PR.restore_file(res["file"], res["src_before"])
        raise ValueError("프롬프트를 만들어 보는 검사에 실패해 되돌렸습니다: "
                         + "; ".join(chk.get("errors") or ["?"]))
    PR.log_history(sid, user, res["before"], res["after"],
                   datetime.now().isoformat(timespec="seconds"))
    print(f"[prompt] {user or 'local'}: {sid} 수정 ({res['file']})", flush=True)
    return {"changed": True, "file": res["file"], "check": chk}


# ---------------------------------------------------------------------------
# 프롬프트 파일 - [프롬프트] 탭에서 고친 프롬프트를 원본(.py)과 따로 저장한다.
# ---------------------------------------------------------------------------
# 파일 하나 = 설정(opts) + 모든 문장의 사본(texts) + 고친 클래스 정의 파일 문장
# (scene_texts). 문장을 모두 담아 두므로 나중에 prompts.py 가 바뀌어도 이
# 파일의 프롬프트는 그대로다. 추론 탭이 이 파일을 불러 추론하는 것은 따로 붙인다.
PRESET_DIR = ROOT / "prompt_presets"
PRESET_FORMAT = 1
# 파일 이름 - 글자(한글 포함)·숫자·_ - . 공백. 경로 문자는 받지 않는다.
_PRESET_NAME = re.compile(r"[\w\-. ]{1,80}")
# 화면이 보내는 설정 중 파일에 남기는 것.
PRESET_OPTS = ("scene", "ego", "weather", "weather_tags", "weather_only",
               "unknown", "timeline", "time_spans", "camera", "fps", "span", "video",
               "recheck")


def _preset_path(name: str) -> Path:
    name = (name or "").strip()
    if (not _PRESET_NAME.fullmatch(name) or name.startswith(".")
            or name.endswith(".json")):
        raise ValueError("파일 이름은 글자·숫자·_ - . 공백만, 80자까지 쓸 수 있습니다 "
                         "(.json 은 붙이지 않습니다)")
    return PRESET_DIR / f"{name}.json"


def list_presets() -> list[dict]:
    out = []
    for f in sorted(PRESET_DIR.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({"name": f.stem, "saved_at": d.get("saved_at", ""),
                    "user": d.get("user", ""), "memo": d.get("memo", "")})
    return sorted(out, key=lambda x: x["saved_at"], reverse=True)


def load_preset(name: str) -> dict:
    f = _preset_path(name)
    if not f.is_file():
        raise KeyError(f"프롬프트 파일이 없습니다: {name}")
    d = json.loads(f.read_text(encoding="utf-8"))
    d["name"] = f.stem
    return d


def preset_scene(preset: dict) -> str:
    scene = (preset.get("opts") or {}).get("scene")
    if not scene:
        if preset.get("scene_texts"):
            raise ValueError("[프롬프트] 탭에서 클래스 정의 파일을 연결하고 다시 저장하세요")
        scene = default_scene_of(list_scene_files())
    if not isinstance(scene, str) or not SCENE_FILE_RE.fullmatch(scene):
        raise ValueError("프롬프트에 저장된 클래스 정의 파일 이름이 올바르지 않습니다")
    if not _safe_under(ROOT, ROOT / scene) or not _is_scene_cached(ROOT / scene):
        raise ValueError(f"프롬프트에 연결된 클래스 정의 파일을 읽을 수 없습니다: {scene}")
    return scene


def save_preset(b: dict, user: str) -> dict:
    """프롬프트 파일을 쓴다. 자리표시자 검사와 조립 검사를 통과해야 쓴다."""
    f = _preset_path(b.get("name") or "")
    if f.exists() and not b.get("overwrite"):
        raise PR.ConflictError(f"같은 이름의 프롬프트 파일이 있습니다: {f.stem}")
    src = {s["id"]: s.get("text") for c in PR.listing()["categories"] for s in c["slots"]}
    given = b.get("texts") or {}
    texts, errs = {}, []
    for sid, cur in src.items():
        if cur is None:
            continue
        t = str(given.get(sid, cur)).replace("\r\n", "\n")
        if t != cur:
            errs += [f"{sid}: {e}" for e in PR.check_text(sid, t, cur)]
        texts[sid] = t
    scene_texts = {str(k): str(v).replace("\r\n", "\n")
                   for k, v in (b.get("scene_texts") or {}).items()
                   if str(k).startswith("scene|")}
    for k, v in scene_texts.items():
        if not v.strip():
            errs.append(f"{k}: 빈 문장은 저장할 수 없습니다")
        elif "\n" in v and not k.startswith("scene|menu_notes|"):
            errs.append(f"{k}: 이 문장은 한 줄이어야 합니다")
    if errs:
        raise ValueError("; ".join(errs[:5]))
    o = b.get("opts") or {}
    opts = {k: o[k] for k in PRESET_OPTS if k in o}
    doc = {"format": PRESET_FORMAT, "name": f.stem,
           "saved_at": datetime.now().isoformat(timespec="seconds"), "user": user,
           "memo": str(b.get("memo") or ""), "opts": opts,
           "texts": texts, "scene_texts": scene_texts}
    chk = run_prompt_tool("--check-preset", "-", stdin=json.dumps(doc, ensure_ascii=False))
    if not chk.get("ok"):
        raise ValueError("옵션 조합마다 프롬프트를 만들어 보는 검사에 실패해 저장하지 않았습니다: "
                         + "; ".join(chk.get("errors") or ["?"]))
    PRESET_DIR.mkdir(exist_ok=True)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, f)
    print(f"[prompt] {user or 'local'}: 프롬프트 파일 저장 {f.name}", flush=True)
    return {"name": f.stem, "saved_at": doc["saved_at"], "check": chk}


def prompt_cameras() -> list[dict]:
    """[프롬프트] 탭의 카메라 선택지 - 데이터셋마다 프롬프트가 말하는 카메라 이름."""
    out = {"front-wide": "NVIDIA"}
    try:
        d = json.loads((ROOT / "nas_datasets.json").read_text(encoding="utf-8"))
        for ds in d.get("datasets", []):
            cam = ds.get("camera_text") or "front-wide"
            if cam not in out:
                out[cam] = ds.get("display_name") or ds.get("name") or ds.get("id", "")
    except (OSError, ValueError):
        pass
    return [{"value": k, "label": v} for k, v in out.items()]


def prompt_runs(limit: int = 40) -> list[dict]:
    """[프롬프트] 탭의 "어느 실행의 설정으로 볼까" 목록 - 최근 실행의 run_config 에서
    프롬프트를 정하는 옵션만 뽑는다(prompt_preview.build 의 옵션 이름)."""
    out = []
    for d in run_dirs():
        f = d / "run_config.json"
        if not f.exists():
            continue
        try:
            cfg = config.read_run_config(f)
        except (OSError, ValueError):
            continue
        a, k = cfg.get("argv") or {}, cfg.get("key") or {}
        pick = lambda *names, default=None: next(
            (src[n] for n in names for src in (a, k) if n in src and src[n] is not None),
            default)
        scene = Path(str(pick("scene_json", default="") or "")).name
        ts = pick("time_spans")
        ts = "inline" if ts is True else (ts or "")
        weather_only = bool(pick("weather_only", "difficulty_only", default=False))
        opts = {
            "scene": scene if (ROOT / scene).is_file() and scene else "",
            "unknown": bool(pick("unknown_classes", default=False)),
            "group": pick("group", default="all") or "all",
            "timeline": bool(pick("timeline", default=False)),
            "score": bool(pick("score_classes", default=True)),
            "weather": bool(pick("weather", "difficulty", default=False)) or weather_only,
            "weather_only": weather_only,
            "weather_tags": bool(pick("weather_tags", default=False)),
            "time_spans": ts,
            "ego": bool(pick("use_egomotion", default=True)),
            "fps": pick("clip_fps", default=2.0),
            "frames": pick("clip_max_frames", default=80),
            "video": bool(pick("clip_video_input", "video_input", default=True)),
            "n_views": 1 if pick("single_view", default=True) else 3,
        }
        out.append({"name": rel_run_name(d), "ts": cfg.get("timestamp", ""),
                    "memo": pick("memo", default="") or "",
                    "prompt_sha": k.get("prompt_sha"), "scene_missing": not opts["scene"],
                    "recheck": (d / "evaluation_before_recheck.log").exists()
                    or any(d.glob("recheck*")),
                    "opts": opts})
        if len(out) >= limit:
            break
    return out


# 재확인(2차 확인) 단계가 있는 실행 스크립트.
RECHECK_SCRIPTS = ("run_labeled_8b.sh", "run_nas_nvidia_8b.sh")


def build_command(opts: dict, jid: str = "adhoc", *, preset: dict | None = None) -> list[str]:
    model = opts.get("model", "Qwen/Qwen3-VL-8B-Instruct")
    spec = MODELS.get(model)
    if spec is None:
        raise ValueError("모르는 모델: " + model)
    # mode: "labeled"(기본) 는 로컬 라벨 클립 추론+채점, "nas" 는 NAS 청크
    # 전체를 훑는 마이닝. 스크립트가 갈리고 받는 인자도 다르다.
    nas = opts.get("mode") == "nas"
    script = spec["nas_script"] if nas else spec["script"]
    cmd = ["bash", script]

    # 단일 클립 조회: uuid 하나만 돌려 시각화를 바로 본다.
    # 샤드를 8개로 두면 7개는 할 일이 없는데도 모델을 올리느라 GPU 를 물고
    # 몇 분을 버린다 - 1개로 못박는다. 시각화는 이 기능의 목적이므로 강제.
    single = (opts.get("single_uuid") or "").strip()

    # GPU 는 번호로 고른다(nvidia-smi 번호 - 스크립트가 CUDA_DEVICE_ORDER=PCI_BUS_ID 로
    # 맞춘다). 8B 는 GPU 한 장에 샤드 하나라 샤드 수 = 고른 GPU 수, 27B 는 고른
    # GPU 들에 모델 하나를 나눠 올린다. 단일 클립 8B 는 첫 번째 GPU 한 장만 쓴다.
    # gpus 없이 shards 만 오면(예전 화면/API) 예전처럼 0..N-1 이다.
    is27 = "27b" in script
    gpus = parse_gpus(opts.get("gpus"))
    if is27:
        if gpus:
            cmd += ["--gpus", ",".join(map(str, gpus))]
    elif gpus:
        cmd += ["--gpus", ",".join(map(str, gpus[:1] if single else gpus))]
    elif single:
        cmd += ["--num-shards", "1"]
    elif opts.get("shards"):
        cmd += ["--num-shards", str(opts["shards"])]
    # 네 스크립트 모두 --model 을 받는다. 안 넘기면 8B 기본값으로 조용히
    # 돌아버려서, 몇 시간 뒤 결과를 보고서야 다른 모델이었다는 걸 알게 된다.
    cmd += ["--model", model]

    # 라벨은 채점용이라 NAS 마이닝에는 없다(대조할 정답이 없다).
    if not nas and opts.get("labels") and not single:
        labels_path = ROOT / opts["labels"]
        ds = _nl_dataset_of(labels_path)
        if ds is not None and ds.clip_labels_dir is not None:
            labels_path = write_gt_snapshot({"data": ds.id}, jid)
        cmd += ["--labels", str(labels_path)]
    # 반대로 --limit-clips 는 마이닝 전용 - 라벨 클립은 uuid 로 흩어져 있어
    # 앞에서 N개를 자를 수 없다. 추론 범위를 좁혔으면 목록 파일에서 이미 잘랐다.
    evaluation = "evaluation_gt" in opts
    if evaluation and (not nas or single):
        raise ValueError("모델 평가는 데이터셋 추론에서 시작하세요")
    if evaluation:
        scope_file, evaluation_file = write_model_evaluation_inputs(opts, jid)
    else:
        scope_file = write_scope_file(opts, jid) if nas and not single else None
        evaluation_file = None
    if nas and opts.get("limit_clips") and not single and scope_file is None:
        cmd += ["--limit-clips", str(opts["limit_clips"])]
    if opts.get("scene_json"):
        cmd += ["--scene-json", str(ROOT / opts["scene_json"])]
    if opts.get("use_egomotion"):
        cmd += ["--use-egomotion"]
    # 궤적 오버레이(--traj / --explain-traj)는 기능째 지웠다(2026-12-02).
    # 옛 작업 기록의 opts 에 "traj" 가 남아 있어도 넘기지 않는다.
    # 시각화 기본값이 스크립트마다 반대다: labeled_* 는 off(--viz 로 켬),
    # nas_* 는 on(--no-viz 로 끔). 켤 때는 --viz-normal/--viz-special 로
    # 어느 쪽이든 명시적으로 켜지고, 끌 때는 nas_* 에만 --no-viz 가 필요하다.
    # 세 갈래다: 전부 생성 / 클래스별 N개만 / 생성 안 함.
    if single:
        cmd += ["--viz-normal", "--viz-special"]
    elif opts.get("viz_per_class"):
        cmd += ["--viz-per-class", str(opts["viz_per_class"])]
    elif opts.get("viz"):
        cmd += ["--viz-normal", "--viz-special"]
    elif nas:
        cmd += ["--no-viz"]
    # 시각화 배치. 기본(세로)이면 생략한다 - run.log 의 명령이 짧을수록 낫다.
    viz_on = single or opts.get("viz_per_class") or opts.get("viz")
    if viz_on and opts.get("viz_layout") == "horizontal":
        cmd += ["--viz-layout", "horizontal"]
    elif opts.get("viz_layout") not in (None, "", "vertical", "horizontal"):
        raise ValueError("모르는 시각화 배치: " + str(opts["viz_layout"]))
    # --weather-only 는 날씨 4축만 남기고 탐지/점수를 전부 끈다. 그 함의는
    # 스크립트(edge_case_mining.py)가 처리하므로 여기서 --weather 나
    # --no-*-tier 를 같이 붙이지 않는다 - run.log 에 남는 명령이 짧을수록
    # 나중에 무엇을 시험한 실행인지 읽기 쉽다.
    if opts.get("difficulty_only"):
        cmd += ["--weather-only"]
    # 날씨 4축은 점수와 별개 축이라 기본 off - 켤 때만 넘긴다.
    elif opts.get("difficulty"):
        cmd += ["--weather"]
    # 비/눈/안개 태그는 날씨 단계 끝에 붙으므로 날씨를 켠 실행에만 넘긴다
    # (날씨 없이 넘기면 edge_case_mining 이 멈춘다).
    if opts.get("weather_tags") and (opts.get("difficulty_only")
                                     or opts.get("difficulty")):
        cmd += ["--weather-tags"]
    # Unknown 클래스(예상 못한 새 종류)를 메뉴에 넣는다. 화면 기본값은 켜짐,
    # CLI 기본값은 꺼짐이다. 날씨만 추론하면 클래스를 다루지 않으므로 뺀다.
    if opts.get("unknown_classes") and not opts.get("difficulty_only"):
        cmd += ["--unknown-classes"]
    # 다룰 상위 클래스(all / dynamic_object / driving_environment).
    if opts.get("group") and opts["group"] != "all" and not opts.get("difficulty_only"):
        cmd += ["--group", opts["group"]]
    # 장르별 위험 구간(--time-spans). inline = 1차 답변 JSON 에 칸 추가(원본
    # 프롬프트가 바뀜), followup = 1차 답변 뒤 같은 대화에 이어 묻기(1차 결과
    # 그대로). 화면 기본값은 inline, CLI 기본값은 꺼짐이다. 날씨만 추론하면
    # 장르를 다루지 않으므로 뺀다.
    ts = opts.get("time_spans")
    if ts in ("inline", "followup") and not opts.get("difficulty_only"):
        cmd += ["--time-spans", ts]
    # 1단계를 시간순 서술로(--timeline). 프롬프트 파일의 "시간순 서술" 설정을
    # 불러오면 화면이 이 칸을 그 값으로 맞춘다.
    if opts.get("timeline") and not opts.get("difficulty_only"):
        cmd += ["--timeline"]
    # 저장된 프롬프트([프롬프트] 탭에서 저장한 파일)로 추론한다. 실행 순간의 사본을
    # 넘긴다 - 도중에 파일을 고쳐도 한 실행 안의 프롬프트가 섞이지 않고, 이름에
    # 공백이 있어도 스크립트 인자가 갈라지지 않는다.
    if opts.get("prompt_preset"):
        if preset is None:
            preset = load_preset(opts["prompt_preset"])
        cmd += ["--prompt-preset", str(write_preset_snapshot(preset, jid))]
    # 재확인(2차 확인)은 8B 스크립트 둘에만 있고 기본 켜짐이다. 프롬프트 파일에서 끈
    # 경우에만 넘긴다. 27B 스크립트에는 재확인 단계가 없어 이 인자를 모른다.
    if opts.get("recheck") is False and script in RECHECK_SCRIPTS:
        cmd += ["--no-recheck"]
    # 어텐션 기록(시각화의 공간/시간 히트맵). 프롬프트와 출력은 그대로다.
    if opts.get("attn_timeline"):
        cmd += ["--attn-timeline"]
    # 프레임 소스. 스크립트마다 기본값이 다르므로(labeled=local, nas=nas)
    # 기본과 같을 때만 생략한다 - run.log 에 남는 명령이 짧을수록 낫다.
    data = opts.get("data")
    if data and data != ("nas" if nas else "local"):
        cmd += ["--data", data]
    if opts.get("memo"):
        cmd += ["--memo", opts["memo"]]
    # 맨 뒤에 붙인다 - run.log 한 줄에서 "어느 클립이었나" 가 눈에 띄게.
    # 추론 범위를 좁혔으면(라벨링 완료 / Special만) 끝나고 그 라벨로 채점한다.
    # 채점 라벨은 시각화 GT 로도 쓰이므로 --gt-labels 는 따로 넘기지 않는다.
    keep = scope_file.read_text(encoding="utf-8").split() if scope_file and not evaluation else None
    # 범위 지정 / uuid 지정은 라벨이 없는 클립이 섞인다. 라벨이 있는 클립으로만
    # 채점하고(남은 클립은 채점에서 빠진다), 하나도 없으면 채점 없이 GT 만 넘긴다.
    if keep and opts.get("scope") in ("range", "uuids"):
        ds = scope_dataset(opts.get("data"))
        if ds is not None:
            with ds.lock:
                ds._sync()
                keep = [u for u in keep if u in ds.labels] or None
        else:
            keep = None
    gt_file = evaluation_file or (write_gt_snapshot(opts, jid, keep) if nas and not single else None)
    if gt_file is not None:
        cmd += ["--eval-labels" if evaluation or keep else "--gt-labels", str(gt_file)]
    if single:
        # 고른 정답 라벨에서 이 클립만 뽑아 채점한다. 시각화 GT 도 이 라벨이다
        # (labeled 스크립트는 --labels 를, nas 스크립트는 --eval-labels 를 GT 로도 쓴다).
        sl = write_single_labels(opts, single, jid)
        if sl is not None:
            cmd += ["--eval-labels" if nas else "--labels", str(sl)]
        cmd += ["--only-uuids", str(write_uuid_file(single, jid))]
    elif scope_file is not None:
        cmd += ["--only-uuids", str(scope_file)]
    return cmd


def preset_run_options(d: dict) -> dict:
    """프롬프트 파일의 설정 -> 작업 옵션. [라벨링&추론]의 추론은 이 옵션을 화면 칸 대신
    파일에서 읽는다(화면의 presetRunOpts 와 같은 규칙, 기본값은 prompt_preview.build 와 같다)."""
    o = d.get("opts") or {}
    only = bool(o.get("weather_only"))
    return {"use_egomotion": o.get("ego", True) is not False,
            "difficulty": bool(o.get("weather")) or only,
            "difficulty_only": only,
            "weather_tags": bool(o.get("weather_tags")),
            "unknown_classes": bool(o.get("unknown")),
            "time_spans": o.get("time_spans") or "",
            "timeline": bool(o.get("timeline")),
            # 재확인(2차 확인). 이 칸이 없던 예전 파일은 켜짐(스크립트 기본값과 같다).
            "recheck": o.get("recheck", True) is not False}


def autolabel_after(j: dict, proc) -> None:
    """[오토 레이블]에서 시작한 작업(opts.autolabel): 성공으로 끝나면 결과(clip_results_all.csv,
    재확인까지 반영)를 그 데이터셋의 오토라벨로 저장한다. 자동 저장 순서가 뒤바뀌어도
    더 최근에 완료된 결과를 유지한다. 결과는 작업 로그 끝과 서버 로그에 남는다.
    브라우저가 닫혀 있어도 보내도록 작업마다 스레드 하나가 끝나기를 기다린다."""
    rc = proc.wait()
    if rc != 0:
        return
    try:
        txt = Path(j["log"]).read_text(encoding="utf-8", errors="replace")
        mm = re.search(r"run dir\s*:\s*(\S+)", txt)
        if not mm:
            raise ValueError("작업 로그에서 결과 폴더를 찾지 못했습니다")
        rd = Path(mm.group(1))
        rd = (rd if rd.is_absolute() else ROOT / rd).resolve()
        name = rd.relative_to(RESULTS.resolve()).as_posix()
        d, ds, model = autolabel_target(name)
        rows = read_result_rows(d)
        completed = cache(auto_result_order)
        for _ in range(60):                    # 클립 목록을 만드는 중이면 잠시 기다린다
            try:
                res = ds.import_auto(rows, name, model, j.get("by") or "local",
                                     completed=completed)
                break
            except RuntimeError:
                time.sleep(30)
        else:
            raise RuntimeError("클립 목록 준비가 끝나지 않았습니다")
        j["autolabel"] = dict(res, dataset=ds.id)
        msg = (f"[autolabel] {name} -> [오토 레이블] {ds.name}: 새로 넣음 {res['send']} · "
               f"교체 {res['replace']} (등록·교체 중 휴먼 라벨 있음 {res['with_human']}) · 건너뜀(이미 보냄 "
               f"{res['same']}, 더 최신 결과 있음 {res['newer']}, 답을 못 읽음 {res['bad']}, "
               f"데이터셋에 없음 {res['missing']})")
    except Exception as e:                     # noqa: BLE001 - 작업 자체는 끝났다
        j["autolabel"] = {"error": f"{type(e).__name__}: {e}"}
        msg = f"[autolabel] 오토라벨로 보내지 못했습니다 - {type(e).__name__}: {e}"
    print(msg, flush=True)
    try:
        with open(j["log"], "a", encoding="utf-8") as fh:
            fh.write("\n" + msg + "\n")
    except OSError:
        pass


def start_job(opts: dict) -> dict:
    preset = None
    if opts.get("prompt_preset"):
        try:
            preset = load_preset(opts["prompt_preset"])
        except KeyError as e:
            raise ValueError(e.args[0]) from e
        scene = preset_scene(preset)
        preset = dict(preset, opts=dict(preset.get("opts") or {}, scene=scene))
        opts = dict(opts, scene_json=scene)
        if opts.get("options_from_preset"):
            opts.update(preset_run_options(preset))
    elif opts.get("options_from_preset"):
        raise ValueError("추론할 프롬프트를 고르세요")
    if "evaluation_gt" in opts:
        opts = dict(opts, autolabel=False)
    jid = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    cmd = build_command(opts, jid, preset=preset)
    log_path = ROOT / "gui" / "jobs" / f"{jid}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log_path, "w", encoding="utf-8")
    fh.write(f"$ {' '.join(cmd)}\n\n")
    fh.flush()
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=fh,
                            stderr=subprocess.STDOUT, env=job_env(),
                            start_new_session=True)
    job = {"id": jid, "cmd": cmd, "pid": proc.pid, "log": str(log_path),
           "started": time.time(), "status": "running", "opts": opts,
           "by": opts.get("by") or "local",
           # 단일 클립 조회면 프런트가 끝난 뒤 이 uuid 로 시각화를 찾는다.
           "single_uuid": (opts.get("single_uuid") or "").strip() or None}
    with JOBS_LOCK:
        JOBS[jid] = dict(job, _proc=proc)
    if opts.get("autolabel") and NL is not None:
        threading.Thread(target=autolabel_after, args=(JOBS[jid], proc), daemon=True).start()
    return job


def job_view(j: dict) -> dict:
    proc = j.get("_proc")
    if proc is not None and j["status"] == "running":
        rc = proc.poll()
        if rc is not None:
            j["status"] = "done" if rc == 0 else f"failed (exit {rc})"
            j["returncode"] = rc
    out = {k: v for k, v in j.items() if not k.startswith("_")}
    # 진행률: tqdm 이 \r 로 덮어쓰므로 마지막 조각만 꺼내 보여준다
    try:
        txt = Path(j["log"]).read_text(encoding="utf-8", errors="replace")
        tail = txt.replace("\r", "\n").strip().split("\n")
        out["tail"] = [l for l in tail if l.strip()][-25:]
        m = None
        for line in reversed(tail):
            m = re.search(r"(\d+)/(\d+)\s*\[", line) or re.search(
                r"\[progress\]\s*(\d+)/(\d+)", line)
            if m:
                break
        if m:
            out["progress"] = {"done": int(m.group(1)), "total": int(m.group(2))}
        # 이 작업이 만든 결과 폴더를 찾아 링크해준다
        mm = re.search(r"run dir\s*:\s*(\S+)", txt)
        if mm:
            # 로그의 "results/<데이터셋>/<ts>" 에서 RESULTS 아래 상대경로를
            # 그대로 남긴다. .name 만 쓰면 데이터셋 폴더가 떨어져 나가 프런트가
            # RESULTS/<이름> 으로 찾을 때 없는 경로가 된다.
            rd = Path(mm.group(1))
            try:
                out["run_dir"] = rd.resolve().relative_to(RESULTS.resolve()).as_posix()
            except ValueError:
                out["run_dir"] = rd.name
    except OSError:
        out["tail"] = []
    return out


def stop_job(jid: str) -> bool:
    with JOBS_LOCK:
        j = JOBS.get(jid)
    if not j or j["status"] != "running":
        return False
    proc = j.get("_proc")
    if proc is None:
        return False
    # start_new_session=True 로 띄웠으므로 프로세스 그룹째 정리한다.
    # 8샤드 실행은 자식이 8개라 부모만 죽이면 GPU 를 붙든 채 남는다.
    try:
        os.killpg(os.getpgid(proc.pid), 15)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    j["status"] = "stopped"
    return True


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "EdgeCaseGUI/1.0"

    def log_message(self, fmt, *args):        # 요청마다 찍히면 시끄럽다
        pass

    # --- 응답 헬퍼 ---
    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # 라벨링 데이터는 실시간으로 바뀐다 - 브라우저가 옛 응답을 쓰지 않게.
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _err(self, msg, code=400):
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _send_clip(self, uuid: str, view: str = "camera_front_wide_120fov",
                   ds: str | None = None):
        """NAS 청크 zip 안의 mp4 를 Range 지원해서 그대로 흘려보낸다.

        zip 이 무압축(store)이라 내부 mp4 는 연속 바이트 구간이다. 그래서
        구간만 열어주면(open_video) 일반 파일과 똑같이 seek 이 된다.
        """
        src = CLIP_SOURCE
        if ds:
            d = NL.datasets.get(ds) if NL else None
            if d is None:
                return self._err("no such dataset: " + ds, 404)
            src, view = d.source, d.view
        if src is None or not src.exists(view, uuid):
            return self._err("not found: " + uuid, 404)
        size = src.size_of(view, uuid)
        self._stream(lambda: src.open_video(view, uuid), size,
                     "video/mp4", f"{uuid}.{view}.mp4")

    def _send_file(self, path: Path, download=False):
        """정적 파일. mp4 는 Range 를 지원해야 브라우저에서 탐색이 된다."""
        # 경로 검사를 존재 확인보다 먼저 한다 - 순서가 반대면 404/403 차이로
        # 프로젝트 밖 파일의 존재 여부를 알아낼 수 있다.
        if not _safe_under(ROOT, path):
            return self._err("forbidden", 403)
        if not path.exists() or not path.is_file():
            return self._err("not found: " + str(path), 404)

        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        return self._stream(lambda: open(path, "rb"), size, ctype,
                            path.name if download else None)

    def _stream(self, opener, size: int, ctype: str, download_name=None):
        """Range 를 처리하며 opener() 가 준 file-like 을 흘려보낸다."""
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                code = 206

        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{download_name}"')
        self.end_headers()
        with opener() as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return            # 사용자가 영상 재생을 끊은 것뿐
                remaining -= len(chunk)

    # --- 접근 제한 ---
    # GUI 는 로그인해야 쓸 수 있다. 첫 화면이 로그인 / 계정 만들기이고(계정은
    # [라벨링&추론] 계정과 같다 - nas_labels/users.json), 로그인하지 않은 요청은
    # 페이지 껍데기와 로그인 API 말고는 막는다. 로그인한 뒤:
    #   이 서버 자신(127.0.0.1, ssh 터널 포함) -> 모든 탭
    #   사내망(--host 0.0.0.0) 직접 접속        -> NAS 라벨링 탭만(관리자면 전부)
    # 사내망 쪽을 막는 이유: 다른 탭은 GPU 작업 실행, 프로젝트 파일 열람(/media)
    # 까지 된다. NAS 라벨링이 꺼져 있으면(NL 없음) 계정이 없으므로 예전처럼
    # 로컬 접속만 전부 연다.
    def _is_local(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _me(self):
        return NL.me_of(self) if NL is not None else None

    def _full_access(self) -> bool:
        if NL is None:
            return self._is_local()
        me = self._me()
        return bool(me) and (self._is_local() or bool(me.get("admin")))

    @staticmethod
    def _open_path(p: str) -> bool:
        return (p in ("/", "/index.html", "/favicon.ico", "/api/access")
                or p.startswith("/static/") or p.startswith("/api/nl/"))

    def _deny(self):
        if NL is not None and self._me() is None:
            return self._json({"error": "로그인이 필요합니다", "login": True}, 401)
        return self._json({"error": "이 기능은 서버 관리자만 쓸 수 있습니다 "
                                    "([휴먼 레이블] 탭에서 관리자 계정으로 로그인)",
                           "restricted": True}, 403)

    # --- 라우팅 ---
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if p == "/api/access":
                return self._json({"local": self._is_local(), "full": self._full_access(),
                                   "login": NL is not None, "me": self._me()})
            if not self._open_path(p) and not self._full_access():
                return self._deny()
            return self._get(p, q)
        except Exception as e:                    # 서버가 죽으면 GUI 가 먹통
            return self._err(f"{type(e).__name__}: {e}", 500)

    def _get(self, p, q):
        if p in ("/", "/index.html"):
            return self._send_file(GUI_DIR / "index.html")

        if p.startswith("/static/"):
            f = GUI_DIR / "static" / p[len("/static/"):]
            if not _safe_under(GUI_DIR / "static", f):
                return self._err("forbidden", 403)
            return self._send_file(f)

        if p.startswith("/api/nl/"):
            if NL is None:
                return self._err("NAS 라벨링 비활성(서버 로그 확인): " + NL_ERROR, 503)
            return NL.handle(self, "GET", p, q, {})

        if p == "/api/nas_status":
            return self._json(nas_status())

        if p == "/api/bootstrap":
            _labels = list_label_files()
            _scenes = list_scene_files()
            return self._json({
                "labels": _labels,
                "eval_labels": list_eval_label_files(),
                "dataset_gt": {data: _rel_root(dataset_gt_path(ds))
                               for data in ["nas", *(NL.datasets if NL else ())]
                               if (ds := scope_dataset(data)) is not None and ds.kind == "nas"},
                "datasets": inference_datasets(),
                "scenes": _scenes,
                # 가장 최근에 손댄 파일을 기본으로 고른다. config.py 값은
                # 그 파일이 목록에 없을 때(지워졌거나 스키마가 걸러졌을 때)
                # 쓰는 최후 수단이다.
                "default_labels": newest_of(_labels, Path(config.LABELS_JSON).name),
                "default_scene": default_scene_of(_scenes),
                "class_groups": list(GROUP_RUBRICS),
                "models": [{"id": k, **v} for k, v in MODELS.items()],
                "nas_clips": nas_clip_count(),
                # 로컬 샘플(pav_sample)이 이 서버에 있는가. 없으면 화면이 local 을 막는다.
                "local_data": (ROOT / "pav_sample" / "camera").is_dir(),
                "runs": [{
                    "name": rel_run_name(d),
                    "has_evaluation": (d / "evaluation.log").is_file(),
                    "mtime": d.stat().st_mtime,
                    "has_results": bool(glob.glob(str(d / "clip_results*.csv"))),
                    "memo": run_config_of(d).get("key", {}).get("memo", ""),
                    "model": run_config_of(d).get("key", {}).get("model", ""),
                } for d in run_dirs()],
            })

        if p == "/api/aggregate":
            d = RESULTS / q.get("name", "")
            if not d.exists():
                return self._err("no such run", 404)
            return self._json(aggregate_run(d))

        if p == "/api/gpus":
            return self._json(gpu_status())

        if p == "/api/autolabel":
            if "data" in q:
                return self._json({"runs": past_auto_runs(q["data"])})
            try:
                d, ds, model = autolabel_target(q.get("name", ""))
            except ValueError as e:
                return self._json({"supported": False, "reason": str(e)})
            return self._json({"supported": True, "dataset": ds.id, "dataset_name": ds.name,
                               "model": model,
                               "summary": ds.auto_run_summary(q.get("name", ""))})

        if p == "/api/aggregate_log":
            d = RESULTS / q.get("name", "")
            lp = d / "aggregate_clip.log"
            if not lp.exists():
                return self._err("no aggregate_clip.log", 404)
            return self._json({"text": lp.read_text(encoding="utf-8",
                                                    errors="replace")})

        if p == "/api/run":
            d = RESULTS / q.get("name", "")
            if not d.exists():
                return self._err("no such run", 404)
            lp = ROOT / q["labels"] if q.get("labels") else None
            return self._json(evaluate_run(d, lp))

        if p == "/api/evaluation_clips":
            d = RESULTS / q.get("name", "")
            if not _safe_under(RESULTS, d) or not (d / "evaluation.log").is_file():
                return self._err("저장된 평가 결과가 없습니다", 404)
            try:
                uuids = parse_uuid_list(q.get("uuids", ""))
            except ValueError as e:
                return self._err(str(e), 400)
            if len(uuids) > 25:
                return self._err("한 번에 최대 25개 클립을 조회할 수 있습니다", 400)
            truth, _, _, _ = EV.load_labels(labels_path_for_run(d))
            pred = EV.load_results(d)
            return self._json({"clips": [{
                "uuid": u,
                "gt": {"classes": sorted(truth[u]["classes"]), "scores": truth[u]["scores"]},
                "pred": {"classes": sorted(pred[u]["classes"]), "scores": pred[u]["scores"]},
            } for u in uuids if u in truth and u in pred]})

        if p.startswith("/clip/"):
            return self._send_clip(p[len("/clip/"):], ds=q.get("ds"))

        if p == "/api/clip":
            uuid = q.get("uuid", "")
            d = RESULTS / q["run"] if q.get("run") else None
            lp = ROOT / (q.get("labels") or Path(config.LABELS_JSON).name)
            return self._json(clip_detail(uuid, d if d and d.exists() else None, lp))

        if p == "/api/search":
            return self._json(search_clips(q))

        if p == "/api/nas_search":
            res = search_nas_clips(q)
            # [이 클립 라벨 편집]이 [휴먼 레이블]의 어느 데이터셋을 열지.
            try:
                res["dataset"] = autolabel_target(q.get("run", ""))[1].id
            except Exception:
                res["dataset"] = None
            return self._json(res)

        if p == "/api/taxonomy":
            name = q.get("scene") or Path(config.SCENE_JSON).name
            return self._json({"scene": name, "mtime": str(scene_mtime(name)),
                               "classes": taxonomy_classes(ROOT / name)})

        if p == "/api/nas_scope":
            if "gt" in q:
                try:
                    return self._json(evaluation_scope_info(q.get("data") or "nas", q["gt"]))
                except (OSError, ValueError) as e:
                    return self._json({"supported": False, "reason": str(e)})
            return self._json(scope_info(q.get("data") or "nas"))

        if p == "/api/label_hits":
            u = (q.get("uuid") or "").strip()
            hits = labels_with_uuid(u) if u else []
            mode = "nas" if (q.get("data") or "nas") != "local" else "labeled"
            return self._json({"uuid": u, "files": hits,
                               "auto": single_auto_labels({"mode": mode, "data": q.get("data")}, hits)})

        if p == "/api/labels":
            name = q.get("labels") or Path(config.LABELS_JSON).name
            ds = _nl_dataset_of(ROOT / name)
            data = read_label_doc(name) if ds is not None else read_labels_file(name)
            clips = data.get("clips", {})
            return self._json({"labels": name, "meta": data.get("_meta", {}),
                               "count": len(clips)})

        if p == "/api/jobs":
            with JOBS_LOCK:
                js = list(JOBS.values())
            return self._json({"jobs": [job_view(j) for j in
                                        sorted(js, key=lambda x: x["started"],
                                               reverse=True)]})

        if p == "/media":
            from nas_labeling import STORE, clip_label_root
            rel = q.get("path", "")
            if any(_safe_under(base, ROOT / rel) for base in
                   (ROOT / "nas_labels", STORE, clip_label_root())):
                return self._err("forbidden", 403)
            return self._send_file(ROOT / rel, download=q.get("dl") == "1")

        if p == "/api/prompts":
            out = PR.listing()
            out["scenes"] = list_scene_files()
            out["can_edit"] = self._prompt_admin()
            out["ph"] = PR.PH
            out["presets"] = list_presets()
            out["preset_dir"] = str(PRESET_DIR)      # 화면에 저장 위치를 보여 준다
            out["cameras"] = prompt_cameras()
            return self._json(out)
        if p == "/api/prompts/presets":
            return self._json({"presets": list_presets()})
        if p == "/api/prompts/preset":
            try:
                preset = load_preset(q.get("name", ""))
                if q.get("inference") == "1":
                    preset["scene_json"] = preset_scene(preset)
                return self._json(preset)
            except KeyError as e:
                return self._err(e.args[0], 404)
            except ValueError as e:
                return self._err(str(e), 400)
        if p == "/api/prompts/history":
            return self._json({"history": PR.history(q.get("id") or None)})
        if p == "/api/prompts/runs":
            return self._json({"runs": prompt_runs()})

        if p == "/api/evaluation_log":
            d = RESULTS / q.get("name", "")
            f = d / "evaluation.log"
            if not f.exists():
                return self._err("no evaluation.log", 404)
            return self._json({"text": f.read_text(encoding="utf-8",
                                                   errors="replace")})

        return self._err("unknown endpoint: " + p, 404)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path.startswith("/api/nl/"):
                if NL is None:
                    return self._err("NAS 라벨링 비활성: " + NL_ERROR, 503)
                return NL.handle(self, "POST", u.path, {}, self._body())
            if not self._full_access():
                return self._deny()
            return self._post(u.path, self._body())
        except Exception as e:
            return self._err(f"{type(e).__name__}: {e}", 500)

    def _prompt_admin(self) -> bool:
        """프롬프트 원본을 고칠 수 있는가. SSH 터널로 들어온 요청은 모두 로컬이라
        _full_access 만으로는 라벨러도 통과하므로, 로그인 기능이 있으면 관리자만."""
        if NL is None:
            return self._is_local()
        me = self._me()
        return bool(me and me.get("admin"))

    def _post(self, p, b):
        if p == "/api/prompts":
            if not self._prompt_admin():
                return self._err("프롬프트 원본은 관리자 계정만 고칠 수 있습니다", 403)
            who = (self._me() or {}).get("user") or "local"
            try:
                res = save_prompt(b.get("id") or "", b.get("text") or "", b.get("base"), who,
                                  scene=b.get("scene") or "")
            except PR.ConflictError as e:
                return self._err(str(e), 409)
            except (ValueError, KeyError) as e:
                return self._err(str(e).strip("'\""), 400)
            return self._json(res)
        if p == "/api/prompts/preview":
            return self._json(run_prompt_tool("--preview", json.dumps(b.get("opts") or {})))
        if p == "/api/prompts/trace":
            o = dict(b.get("opts") or {})
            o["texts"] = b.get("texts") or {}
            o["scene_texts"] = b.get("scene_texts") or {}
            return self._json(run_prompt_tool("--trace", "-",
                                              stdin=json.dumps(o, ensure_ascii=False)))
        if p == "/api/prompts/presets":
            who = (self._me() or {}).get("user") or "local"
            try:
                return self._json(save_preset(b, who))
            except PR.ConflictError as e:
                return self._err(str(e), 409)
            except (ValueError, KeyError) as e:
                return self._err(str(e).strip("'\""), 400)
        if p == "/api/label":
            name = b.get("labels") or Path(config.LABELS_JSON).name
            uuid = (b.get("uuid") or "").strip()
            if not uuid:
                return self._err("uuid 가 비었습니다")
            if b.get("delete"):
                ok = delete_label(name, uuid)
                return self._json({"deleted": ok})
            return self._json({"saved": upsert_label(name, uuid, b.get("patch", {}))})

        if p == "/api/scene/delete":
            name = b.get("scene") or ""
            path = ROOT / name
            if not SCENE_FILE_RE.fullmatch(name) or not _safe_under(ROOT, path) or not is_v2_scene(path):
                return self._err("클래스 정의 파일이 없습니다: " + name)
            if str(scene_mtime(name)) != str(b.get("mtime")):
                return self._err("파일이 변경되었습니다. 다시 불러온 뒤 삭제하세요.", 409)
            path.unlink()
            _SCENE_CACHE.pop(name, None)
            return self._json({"scenes": list_scene_files()})

        if p == "/api/scene/save":
            try:
                name = save_scene_classes(b.get("scene") or "", b.get("classes") or [],
                                          b.get("new_file") or None, b.get("mtime"))
            except ValueError as e:
                return self._err(str(e))
            return self._json({"file": name, "mtime": str(scene_mtime(name)),
                               "scenes": list_scene_files()})

        if p == "/api/autolabel":
            # send: 오토라벨 저장 / withdraw: 이 실행의 검수 대기 오토라벨 회수.
            # dry 면 세기만 한다 - 화면이 수를 보여 주고 확인을 받은 뒤 다시 부른다.
            name = b.get("name") or ""
            try:
                d, ds, model = autolabel_target(name)
                who = (self._me() or {}).get("user") or "local"
                if b.get("action") == "withdraw":
                    res = ds.withdraw_auto(name, who, bool(b.get("dry")))
                else:
                    res = ds.import_auto(read_result_rows(d), name, model, who,
                                         bool(b.get("dry")))
            except ValueError as e:
                return self._err(str(e))
            except RuntimeError as e:          # 클립 목록 준비 중
                return self._err(str(e), 503)
            if not b.get("dry"):
                print(f"[autolabel] {who}: {b.get('action') or 'send'} {name} -> {ds.id} {res}",
                      flush=True)
            return self._json(dict(res, dataset=ds.id, summary=ds.auto_run_summary(name)))

        if p == "/api/job":
            if b.get("stop"):
                return self._json({"stopped": stop_job(b["id"])})
            try:
                return self._json(start_job(dict(b, by=(self._me() or {}).get("user") or "local")))
            except ValueError as e:
                return self._err(str(e), 400)

        return self._err("unknown endpoint: " + p, 404)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1",
                    help="기본 127.0.0.1 (외부 공개하려면 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data", default="local",
                    help="영상 소스. local(기본, pav_sample) | nas(NAS 청크 "
                         "zip) | 임의 경로.")
    args = ap.parse_args()

    if args.data not in (None, "local"):
        global CLIP_SOURCE
        from clip_source import make_source
        CLIP_SOURCE = make_source(args.data, root=ROOT)
        print(f"[gui] data={args.data} -> {CLIP_SOURCE.kind}", flush=True)

    # NAS 라벨링 탭. 실패해도 나머지 탭은 떠야 하므로 오류만 남긴다.
    global NL, NL_ERROR
    try:
        import nas_labeling
        NL = nas_labeling.LabelingService(shared_sources=[CLIP_SOURCE])
        print(f"[gui] NAS 라벨링: {', '.join(NL.datasets)} "
              f"(계정 {len(NL.auth.users())}개)", flush=True)
    except Exception as e:                     # noqa: BLE001
        NL_ERROR = f"{type(e).__name__}: {e}"
        print(f"[gui] NAS 라벨링 비활성 - {NL_ERROR}", flush=True)

    GUI_DIR.mkdir(exist_ok=True)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[gui] http://{args.host}:{args.port}")
    if args.host in ("127.0.0.1", "localhost", "::1"):
        print(f"[gui] 원격이면: ssh -L {args.port}:127.0.0.1:{args.port} <user>@<server>")
    else:
        print(f"[gui] 사내망 접속 허용 - 이 서버 밖에서 들어온 접속자는 NAS 라벨링 탭만 "
              f"쓸 수 있습니다(관리자 계정 로그인 시 전체).")
    print("[gui] Ctrl-C 로 종료")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[gui] 종료")


if __name__ == "__main__":
    main()
