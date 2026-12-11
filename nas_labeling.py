#!/usr/bin/env python3
"""NAS 원본 클립 라벨링 - gui_server.py 의 [라벨링&추론] 탭 백엔드.

NAS 데이터셋의 클립을 하나씩 보며 사람이 직접 라벨을 매기는 기능이다.
여러 라벨러가 동시에 쓰므로 계정(로그인), 작업 중 표시, 수정 충돌 검사,
수정 이력을 같이 둔다. gui_server 와 같은 이유로 표준 라이브러리만 쓴다.

저장 구조:
  Labels/<NAS>/<원본 경로>/<clip_id>/{human_labels,auto_labels}/
                              현재 <clip_id>.json 및 클립별 history.jsonl.
  nas_labels/ 아래의 운영 데이터:
  users.json                  계정. 비밀번호는 PBKDF2 해시만 둔다. git 제외.
  sessions.json               로그인 세션. 토큰의 sha256 만 둔다. git 제외.
  <dataset_id>/history.jsonl  모든 생성/수정/삭제 기록 - 정본(append-only)
  <dataset_id>/assignments.jsonl  청크 분배 기록 - 정본(append-only)
  <dataset_id>/assignments.json   라벨러별 현재 할당 청크(보기용 결과물)
  <dataset_id>/auto_history.jsonl 오토라벨(VLM 추론 결과를 라벨 양식으로 바꾼 것)
                              기록 - append-only. 사람이 검수해 저장하면 GT가 된다.

현재 휴먼 라벨 전체가 필요한 평가는 기존 {"_meta": ..., "clips": ...} 형식으로
GUI가 내보낸다. 기존 실행이 참조한 nas_labels/<dataset_id>/labels.json은 보관한다.

오토라벨 -> 검수: [추론 결과]에서 실행 하나를 오토라벨로 보내면 모델 답을 저장한다.
휴먼 라벨이 없는 클립은 [휴먼 레이블]에서 모델 값으로 양식을 채운다. 사람이 고치거나
그대로 저장하면 휴먼 라벨이 된다(이력에 from_auto: 실행 이름과 모델 값에서 바꾼 칸).
휴먼 라벨이 있는 클립도 새 오토라벨을 저장하며 GT는 기존 휴먼 라벨을 계속 사용한다.

여러 라벨러가 써도 파일은 데이터셋당 한 벌이다. 라벨러는 각자 PC 의
브라우저로 이 서버(gui_server.py --host 0.0.0.0)에 접속할 뿐이고, 쓰는 것은
이 서버 프로세스 하나다. 다른 PC 에서 gui_server.py 를 따로 띄우면 그
PC 에 별도 파일이 생기므로 그렇게 쓰지 않는다.

분배: 관리자가 청크(약 100클립) 단위로 라벨러에게 나눠 준다. 라벨러의
[다음 미라벨]은 자기 할당분 안에서만 움직인다. 강제는 아니라서 남의
클립도 열어 고칠 수 있다(경고만 보인다).

정본이 history.jsonl 인 이유:
  "누가 언제 어떻게 고쳤나"는 이력에만 있고, 라벨 파일과 이력을 따로 쓰면
  둘 사이에서 프로세스가 죽었을 때 서로 어긋난다. 이력을 먼저 쓰고(fsync)
  변경된 클립의 파일을 갱신한다. 갱신이 중단되면 이력에서 클립별 파일을 복구한다.
  기존 클립별 파일 생성은 python3 nas_labeling.py migrate-clips 로도 할 수 있다.

[로컬 라벨링] 탭: 이 서버의 pav_sample 클립을 같은 화면으로 라벨링한다. 라벨 파일
test_label_*.json 하나가 데이터셋 하나(id "local.<파일 이름>")이고, 그 파일을 직접
고친다(파일이 정본 - 손으로 고쳐도 다음 폴링 때 반영된다). GUI 로 고친 기록만
nas_labels/local_pav_sample/<파일 이름>/history.jsonl 에 따로 남겨 수정 이력과
충돌 검사(rev)에 쓴다. 저장 직전 원본은 <파일>.bak 으로 한 벌 남긴다.

계정 관리(CLI, 첫 관리자 계정은 이걸로 만든다):
  python3 nas_labeling.py useradd <id> [--name 표시이름] [--admin]
  python3 nas_labeling.py passwd <id>
  python3 nas_labeling.py userdel <id>
  python3 nas_labeling.py users
기존 라벨 파일 가져오기(가져온 사람/시각이 이력에 남는다):
  python3 nas_labeling.py import <dataset_id> <label.json> --user <id>
"""
from __future__ import annotations

import argparse
import bisect
import csv
import fcntl
import getpass
import hashlib
import hmac
import http.cookies
import json
import math
import os
import re
import secrets
import shutil
from functools import lru_cache
import sys
import threading
import time
from datetime import datetime
from contextlib import contextmanager, ExitStack
from pathlib import Path, PurePosixPath

import hazard_timing as HT

ROOT = Path(__file__).resolve().parent
DATASETS_JSON = Path(os.environ.get("NAS_DATASETS_JSON") or ROOT / "nas_datasets.json")
# 저장 위치. 테스트 때는 환경변수로 다른 곳을 가리켜 실제 라벨을 건드리지 않는다.
STORE = Path(os.environ.get("NAS_LABEL_STORE") or ROOT / "nas_labels")
# [로컬 라벨링]이 고치는 test_label_*.json 이 있는 곳. 테스트 때는 사본 폴더를 가리킨다.
LOCAL_LABEL_DIR = Path(os.environ.get("NAS_LOCAL_LABEL_DIR") or ROOT)

LOCAL_ADDRS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
COOKIE = "nl_session"
SESSION_DAYS = 14
PBKDF2_ITER = 200_000
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")
NAME_MAX = 32          # 표시 이름 길이 - 화면 머리줄과 labels.json 의 labeler.name

# "작업 중" 표시 유지 시간. 브라우저가 30초마다 갱신하므로 창을 닫거나
# 네트워크가 끊기면 이 시간 뒤에 저절로 풀린다.
CLAIM_TTL = 90

WEATHER_AXES = ("illumination", "precipitation", "road_surface",
                "atmospheric_obscurants")
RSF = ("rain", "snow", "fog")
NOTE_MAX = 4000


def clip_label_root(store: Path = STORE) -> Path:
    default = ROOT / "Labels" if store == ROOT / "nas_labels" else store / "Labels"
    return Path(os.environ.get("NAS_CLIP_LABEL_ROOT") or default).resolve()


def dataset_label_dir(cfg: dict, store: Path) -> Path:
    nas = cfg.get("nas", "E2E_NAS")
    path = PurePosixPath(cfg["nas_path"])
    parts = path.parts[1:]
    if parts and re.fullmatch(r"volume\d+", parts[0]):
        parts = parts[1:]
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", nas) or not path.is_absolute()
            or not parts or ".." in parts):
        raise ValueError(f"라벨 저장 경로를 만들 수 없습니다: {cfg['id']}")
    return clip_label_root(store).joinpath(nas, *parts)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _chunk_no(path) -> int:
    m = re.search(r"chunk_(\d+)", Path(path).name)
    return int(m.group(1)) if m else -1


def _atomic_write(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _file_stamp(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return 0, 0, 0


@contextmanager
def _append_journal(path: Path):
    with path.open("ab+") as f:
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
                f.flush()
        yield f
        f.flush()
        os.fsync(f.fileno())


class Conflict(Exception):
    """다른 사람이 먼저 고쳐서 기준 rev 가 맞지 않는다."""

    def __init__(self, info: dict):
        super().__init__("conflict")
        self.info = info


class AuthError(Exception):
    pass


class AssignConflict(Exception):
    """이미 다른 라벨러에게 할당된 청크를 덮어쓰려 했다."""

    def __init__(self, info: dict):
        super().__init__("assign conflict")
        self.info = info


def parse_chunks(spec) -> list[int]:
    """'0-9, 15, 20-29' -> [0..9, 15, 20..29]. 리스트를 받으면 그대로 정수화."""
    if isinstance(spec, (list, tuple)):
        return sorted({int(x) for x in spec})
    out = set()
    for part in re.split(r"[,\s]+", str(spec or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValueError(f"청크 범위를 읽을 수 없습니다: {part!r} (예: 0-9, 15, 20-29)")
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if b < a:
            a, b = b, a
        if b - a > 100_000:
            raise ValueError(f"범위가 너무 넓습니다: {part}")
        out.update(range(a, b + 1))
    if not out:
        raise ValueError("청크를 하나 이상 지정하세요")
    return sorted(out)


def fmt_chunks(chunks) -> str:
    """[0,1,2,5,7,8] -> '0-2, 5, 7-8'"""
    cs = sorted(chunks)
    out, i = [], 0
    while i < len(cs):
        j = i
        while j + 1 < len(cs) and cs[j + 1] == cs[j] + 1:
            j += 1
        out.append(str(cs[i]) if i == j else f"{cs[i]}-{cs[j]}")
        i = j + 1
    return ", ".join(out)


# ---------------------------------------------------------------------------
# 계정 / 세션
# ---------------------------------------------------------------------------
class Auth:
    """계정은 파일에서 매번 읽는다 - CLI 로 추가/삭제한 것이 재시작 없이 반영된다."""

    def __init__(self, store: Path):
        self.users_path = store / "users.json"
        self.sessions_path = store / "sessions.json"
        self.lock = threading.Lock()
        store.mkdir(parents=True, exist_ok=True)

    # --- 계정 ---
    # 삭제한 계정도 users.json 에 남긴다("deleted": 삭제 시각). 비밀번호 해시는
    # 지워 로그인은 못 하게 하고, 표시 이름은 남겨 그 계정이 저장한 라벨의
    # labeler {"id", "name"} 가 그대로 이어지게 한다. 같은 아이디를 다른 사람이
    # 다시 쓰면 이력에서 두 사람의 라벨이 섞이므로 재사용도 막는다.
    def users(self) -> dict:
        """삭제한 계정까지 모두. 이름 조회용 - 목록/권한 판단에는 active_users."""
        try:
            return json.loads(self.users_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def active_users(self) -> dict:
        return {k: v for k, v in self.users().items() if not v.get("deleted")}

    def _save_users(self, users: dict):
        _atomic_write(self.users_path, json.dumps(users, ensure_ascii=False, indent=2))
        os.chmod(self.users_path, 0o600)

    @staticmethod
    def _hash(pw: str, salt: bytes) -> str:
        return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt,
                                   PBKDF2_ITER).hex()

    def set_user(self, uid: str, pw: str, name: str | None = None,
                 admin: bool | None = None, create: bool = False):
        if not USER_RE.match(uid or ""):
            raise ValueError("아이디는 영문/숫자/_.- 2~32자입니다")
        if len(pw or "") < 4:
            raise ValueError("비밀번호는 4자 이상이어야 합니다")
        with self.lock:
            users = self.users()
            if (users.get(uid) or {}).get("deleted"):
                raise ValueError(f"삭제된 계정의 아이디라 다시 쓸 수 없습니다: {uid}")
            if create and uid in users:
                raise ValueError(f"이미 있는 아이디: {uid}")
            if not create and uid not in users:
                raise ValueError(f"없는 아이디: {uid}")
            u = users.get(uid, {"created": now_iso()})
            salt = secrets.token_bytes(16)
            u.update(salt=salt.hex(), iter=PBKDF2_ITER, hash=self._hash(pw, salt))
            if name is not None:
                u["name"] = name
            u.setdefault("name", uid)
            if admin is not None:
                u["admin"] = bool(admin)
            u.setdefault("admin", False)
            users[uid] = u
            self._save_users(users)

    def del_user(self, uid: str, by: str | None = None):
        """계정 삭제 = 로그인 불가 + 목록에서 숨김. 이름과 라벨 이력은 남긴다."""
        if by and uid == by:
            raise ValueError("자기 계정은 삭제할 수 없습니다")
        with self.lock:
            users = self.users()
            u = users.get(uid)
            if not u or u.get("deleted"):
                raise ValueError(f"없는 아이디: {uid}")
            if u.get("admin") and not any(
                    v.get("admin") and not v.get("deleted")
                    for k, v in users.items() if k != uid):
                raise ValueError("마지막 관리자는 삭제할 수 없습니다")
            for k in ("salt", "hash", "iter"):
                u.pop(k, None)
            u.update(admin=False, deleted=now_iso(), deleted_by=by or "")
            self._save_users(users)

    def set_name(self, uid: str, name: str):
        name = (name or "").strip()
        if not name:
            raise ValueError("이름을 입력하세요")
        if len(name) > NAME_MAX:
            raise ValueError(f"이름은 {NAME_MAX}자 이내로 입력하세요")
        with self.lock:
            users = self.users()
            u = users.get(uid)
            if not u or u.get("deleted"):
                raise ValueError(f"없는 아이디: {uid}")
            u["name"] = name
            self._save_users(users)

    def set_admin(self, uid: str, admin: bool):
        with self.lock:
            users = self.users()
            u = users.get(uid)
            if not u or u.get("deleted"):
                raise ValueError(f"없는 아이디: {uid}")
            if u.get("admin") and not admin and not any(
                    v.get("admin") and not v.get("deleted")
                    for k, v in users.items() if k != uid):
                raise ValueError("마지막 관리자의 권한은 내릴 수 없습니다")
            u["admin"] = bool(admin)
            self._save_users(users)

    def check(self, uid: str, pw: str) -> bool:
        u = self.users().get(uid)
        if not u or u.get("deleted") or "hash" not in u:
            # 없는 아이디(삭제한 계정 포함)도 같은 시간이 걸리게 - 응답 시간으로 아이디 유무를 못 알게.
            self._hash(pw or "", b"x" * 16)
            return False
        got = hashlib.pbkdf2_hmac("sha256", (pw or "").encode("utf-8"),
                                  bytes.fromhex(u["salt"]), u.get("iter", PBKDF2_ITER)).hex()
        return hmac.compare_digest(got, u["hash"])

    @staticmethod
    def public(uid: str, u: dict) -> dict:
        return {"user": uid, "name": u.get("name", uid), "admin": bool(u.get("admin"))}

    # --- 세션 ---
    def _sessions(self) -> dict:
        try:
            return json.loads(self.sessions_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_sessions(self, s: dict):
        now = time.time()
        s = {k: v for k, v in s.items() if v.get("exp", 0) > now}
        _atomic_write(self.sessions_path, json.dumps(s))
        os.chmod(self.sessions_path, 0o600)

    @staticmethod
    def _tk(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def login(self, uid: str, pw: str) -> str | None:
        if not self.check(uid, pw):
            time.sleep(0.5)          # 비밀번호 대입을 느리게
            return None
        token = secrets.token_urlsafe(32)
        with self.lock:
            s = self._sessions()
            s[self._tk(token)] = {"user": uid, "created": now_iso(),
                                  "exp": time.time() + SESSION_DAYS * 86400}
            self._save_sessions(s)
        return token

    def logout(self, token: str):
        with self.lock:
            s = self._sessions()
            if s.pop(self._tk(token), None) is not None:
                self._save_sessions(s)

    def user_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        sess = self._sessions().get(self._tk(token))
        if not sess or sess.get("exp", 0) < time.time():
            return None
        u = self.users().get(sess["user"])
        if not u or u.get("deleted"):
            return None                                       # 삭제된 계정은 무효
        return self.public(sess["user"], u)


# ---------------------------------------------------------------------------
# 라벨 양식
# ---------------------------------------------------------------------------
class Schema:
    """test_label_333_diff3.json 의 클립 한 건 양식.

    {"classes": {이름: 1~4}, "<그룹>": 0~4 ..., "rain_snow_fog": [...],
     "weather": {4축: 0~4}, "note": str}
    그룹 점수는 보통 그 그룹 클래스 점수의 최댓값이지만 기존 라벨에도
    다르게 매긴 건이 있어(333건 중 15건) 강제하지 않는다 - 화면이 최댓값을
    채워 주고, 사람이 바꿀 수 있다.

    매길 수 있는 점수는 constrained_tier 의 기준표 눈금이다(Driving environment
    는 0, 1, 3). 눈금이 바뀌기 전에 저장한 값은 그 클립에서 그대로 둘 때만
    통과시킨다 - 그래야 note 만 고치는 저장이 옛 값 때문에 막히지 않는다.
    """

    def __init__(self, taxonomy_path: Path):
        import constrained_tier as CT
        scene = json.loads(taxonomy_path.read_text(encoding="utf-8"))
        self.file = taxonomy_path.name
        self.groups: dict[str, list[str]] = {}
        for scen in scene.get("special", {}).get("scenarios", []):
            # 클래스가 하나도 없는 시나리오는 점수 칸을 만들지 않는다 - 만들면 라벨마다
            # 의미 없는 그룹 점수(0)가 저장된다(2026-12, 빈 "test" 시나리오).
            if not scen.get("classes"):
                continue
            self.groups[scen["name"]] = [c["name"] for c in scen.get("classes", [])]
        self.cat_group = {c: g for g, cs in self.groups.items() for c in cs}
        self.group_values = {g: list(CT.group_values(g)) if g in CT.GROUP_RUBRICS
                             else [0, 1, 2, 3, 4] for g in self.groups}
        # 클래스는 붙어 있으면 1 이상이다. 눈금의 0 은 "없음" 칸이 대신한다.
        self.cat_values = {
            c: (sorted(v for v in CT.rubric_of(c if c in CT.CLASS_RUBRICS else g)[1] if v)
                if c in CT.CLASS_RUBRICS or g in CT.GROUP_RUBRICS else [1, 2, 3, 4])
            for c, g in self.cat_group.items()}

    def normalize(self, raw: dict, prev: dict | None, *, duration: float | None = None) -> dict:
        if not isinstance(raw, dict):
            raise ValueError("라벨 형식이 아닙니다")

        def iv(v, lo, hi, what):
            try:
                x = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{what}: 정수가 아닙니다 ({v!r})")
            if x != v and not (isinstance(v, str) and v.strip() == str(x)):
                raise ValueError(f"{what}: 정수가 아닙니다 ({v!r})")
            if not lo <= x <= hi:
                raise ValueError(f"{what}: {lo}~{hi} 범위 밖 ({x})")
            return x

        def score(v, lo, allowed, old, what):
            x = iv(v, lo, 4, what)
            if x not in allowed and x != old:
                raise ValueError(f"{what}: {x}점은 기준표에 없습니다 "
                                 f"(가능: {', '.join(map(str, allowed))})")
            return x

        cr = raw.get("classes") or {}
        if not isinstance(cr, dict):
            raise ValueError("classes 는 {이름: 점수} 여야 합니다")
        # 클래스 정의 파일에서 빠진 옛 클래스는 원래 붙어 있던 클립에서만 유지를 허용한다.
        known = set(self.cat_group) | set((prev or {}).get("classes", {}))
        bad = [k for k in cr if k not in known]
        if bad:
            raise ValueError("알 수 없는 클래스: " + ", ".join(bad))
        order = [c for cs in self.groups.values() for c in cs]
        order += [c for c in cr if c not in order]
        was = prev or {}
        cats = {c: score(cr[c], 1, self.cat_values.get(c, (1, 2, 3, 4)),
                         was.get("classes", {}).get(c), f"classes.{c}")
                for c in order if c in cr}

        out = {"classes": cats}
        for g in self.groups:
            out[g] = score(raw.get(g, 0), 0, self.group_values[g], was.get(g), g)

        rsf = raw.get("rain_snow_fog") or []
        if not isinstance(rsf, list) or any(x not in RSF for x in rsf):
            raise ValueError("rain_snow_fog 는 rain/snow/fog 중에서 고릅니다")
        out["rain_snow_fog"] = [x for x in RSF if x in rsf]

        w = raw.get("weather") or {}
        if not isinstance(w, dict):
            raise ValueError("weather 형식이 아닙니다")
        out["weather"] = {k: iv(w.get(k, 0), 0, 4, f"weather.{k}") for k in WEATHER_AXES}

        note = raw.get("note") or ""
        if not isinstance(note, str):
            raise ValueError("note 는 문자열입니다")
        if len(note) > NOTE_MAX:
            raise ValueError(f"note 가 너무 깁니다({len(note)}자, 최대 {NOTE_MAX})")
        # 공백도 손대지 않는다 - 가져온 라벨이 원본과 한 글자라도 달라지면 안 된다.
        out["note"] = note
        spans = raw.get("time_spans", was.get("time_spans"))
        if spans is not None:
            if "time_spans" not in raw and isinstance(spans, dict):
                spans = {c: intervals for c, intervals in spans.items() if c in cats}
                if spans != was["time_spans"]:
                    # 클래스가 제거되면 다시 확인하기 전에는 타이밍 GT로 쓰지 않는다.
                    spans = None
            if spans is not None:
                if duration is None:
                    duration = was.get("time_spans_duration")
                if not HT.finite_number(duration) or duration <= 0:
                    duration = None
                out["time_spans"] = HT.normalize_gt(spans, cats, duration)
                if duration is not None:
                    out["time_spans_duration"] = duration
        return out

    @staticmethod
    def flat(lab: dict | None) -> dict:
        """비교용 평탄화. 없는 클래스는 키가 없다(= 해제)."""
        if not lab:
            return {}
        f = {}
        for k, v in lab.items():
            if k == "classes":
                f.update({f"classes.{c}": s for c, s in v.items()})
            elif k == "weather":
                f.update({f"weather.{a}": s for a, s in v.items()})
            elif k == "rain_snow_fog":
                f[k] = ", ".join(v)
            elif k == "time_spans_duration":
                continue
            else:
                f[k] = v
        return f

    @classmethod
    def diff(cls, before: dict | None, after: dict | None) -> list[dict]:
        a, b = cls.flat(before), cls.flat(after)
        keys = list(a) + [k for k in b if k not in a]
        return [{"field": k, "from": a.get(k), "to": b.get(k)}
                for k in keys if a.get(k) != b.get(k)]


# ---------------------------------------------------------------------------
# 오토라벨: 추론 결과(clip_results_all.csv 한 행) -> 라벨 양식
# ---------------------------------------------------------------------------
def _parse_eq(raw) -> dict:
    """"Dynamic object=2|Driving environment=0" -> {이름: 정수}."""
    out = {}
    for part in str(raw or "").split("|"):
        k, sep, v = part.rpartition("=")
        if sep and k.strip():
            try:
                out[k.strip()] = int(float(v))
            except ValueError:
                pass
    return out


def _int_or_none(v):
    try:
        s = str(v).strip()
        return int(float(s)) if s not in ("", "nan", "None") else None
    except ValueError:
        return None


def _snap(v: int, allowed) -> int:
    """기준표 눈금에서 v 에 가장 가까운 값. 같은 거리면 큰 쪽(놓치는 것보다 낫다)."""
    allowed = sorted(allowed)
    return min(allowed, key=lambda a: (abs(a - v), -a))


def auto_label_from_row(row: dict, schema: "Schema") -> tuple[dict, list[str]]:
    """모델 답 한 행 -> (라벨, 알림 목록). 채점기(evaluate_labels)와 같은 규칙으로 읽는다.

    - 클래스 점수: 모델은 클래스마다 점수를 따로 내지 않는다. 따로 재는 클래스
      (Unpaved road)는 그 칸 점수, 나머지는 그 그룹의 칸 점수(field_scores, 없으면
      그룹 점수)를 준다. 기준표 눈금 밖이면 가장 가까운 눈금으로 맞춘다(최소 1).
    - 그룹 점수: 모델 그룹 점수와 클래스 점수 최댓값 중 큰 값.
    - 날씨 4축: 모델 값. --weather 를 끈 실행이면 0 으로 두고 알린다.
    - 비/눈/안개와 note: 모델이 내지 않으므로 비워 둔다.
    """
    import constrained_tier as CT
    notes = []
    raw = row.get("classes") if "classes" in row else row.get("categories")   # 옛 열 이름
    named = [c.strip() for c in str(raw or "").split("|") if c.strip()]
    gs = _parse_eq(row.get("group_scores"))
    fs = _parse_eq(row.get("field_scores"))
    if fs:
        # 따로 재는 클래스 칸은 그 클래스를 이름 댔을 때만 센다(CT.counted_score).
        fs = {k: CT.counted_score(k, v, named) for k, v in fs.items()}
        for c, (g, _t, _r) in CT.CLASS_RUBRICS.items():
            if c in fs and g in gs:
                gs[g] = max(fs.get(g, 0), fs[c])
    if not gs and named:
        notes.append("모델 점수 없음 - 클래스 점수는 최솟값")
    cats = {}
    for c in named:
        g = schema.cat_group.get(c)
        if g is None:
            notes.append(f"클래스 정의 파일에 없는 클래스 제외: {c}")
            continue
        if c in CT.CLASS_RUBRICS and c in fs:
            v = fs[c]
        elif g in fs:
            v = fs[g]
        else:
            v = gs.get(g, 0)
        allowed = schema.cat_values.get(c) or [1, 2, 3, 4]
        s = _snap(v, allowed)
        if s != v and v:
            notes.append(f"{c}: 모델 점수 {v} -> 기준표 눈금 {s}")
        cats[c] = s
    lab = {"classes": cats}
    for g in schema.groups:
        top = max((s for c, s in cats.items() if schema.cat_group.get(c) == g), default=0)
        v = max(gs.get(g, 0), top)
        s = _snap(v, schema.group_values[g])
        if s != v:
            notes.append(f"{g}: 모델 점수 {v} -> 기준표 눈금 {s}")
        lab[g] = s
    w, miss = {}, []
    for a in WEATHER_AXES:
        x = _int_or_none(row.get(a))
        if x is None:
            miss.append(a)
            x = 0
        w[a] = max(0, min(4, x))
    if miss:
        notes.append("모델 날씨 없음(0 으로 둠): " + ", ".join(miss))
    # --weather-tags 실행이면 모델의 비/눈/안개 태그("rain|fog")로 채운다.
    # 그 열이 없는 실행은 빈 리스트 - 예전처럼 사람이 직접 고른다.
    tags = str(row.get("rain_snow_fog") or "").split("|")
    lab.update(rain_snow_fog=[t for t in RSF if t in tags], weather=w, note="")
    return schema.normalize(lab, None), notes


def auto_info_from_row(row: dict) -> dict:
    """검수 화면에 보여 줄 모델 답(근거 문장)."""
    keep = ("verdict", "classes", "observation", "ego_behavior", "unusual_elements",
            "group_scores", "field_scores", "score_reason", "time_spans")
    info = {k: str(row.get(k) or "") for k in keep}
    if not info["classes"]:
        info["classes"] = str(row.get("categories") or "")
    info["weather_reason"] = {a: str(row.get(f"{a}_reason") or "") for a in WEATHER_AXES}
    return info


@lru_cache(maxsize=4)
def run_hazard_times(path: Path, stamp: tuple) -> dict:
    """기존 오토라벨에 없는 시간 구간을 실행 CSV에서 읽는다."""
    with path.open(encoding="utf-8", newline="") as f:
        return {row["uuid"]: row.get("time_spans") or ""
                for row in csv.DictReader(f) if row.get("uuid")}


# ---------------------------------------------------------------------------
# 데이터셋 하나 = 클립 목록 + 라벨 저장소
# ---------------------------------------------------------------------------
class Dataset:
    def __init__(self, cfg: dict, mounts: dict, schema: Schema, store: Path,
                 shared_sources=()):
        self.id = cfg["id"]
        if self.id in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", self.id):
            raise ValueError(f"데이터셋 id 에 쓸 수 없는 문자: {self.id}")
        # 화면 이름. name 은 결과 폴더 이름으로도 쓰이므로 화면용 display_name 을 따로 둔다.
        self.name = cfg.get("display_name") or cfg.get("name", self.id)
        self.nas_path = cfg["nas_path"]
        self.view = cfg.get("view", "camera_front_wide_120fov")
        # mp4 프레임 속도. [라벨링&추론]의 ←/→ 한 프레임 이동이 쓴다.
        self.fps = float(cfg.get("source_fps") or 30.0)
        # kind: "nas" = NAS 원본(이력이 정본, 클립별 JSON은 현재 라벨),
        #       "local" = pav_sample + test_label_*.json 을 직접 고친다(파일이 정본).
        self.kind = cfg.get("kind", "nas")
        self.file_backed = bool(cfg.get("labels_file"))
        self.local = (Path(self.nas_path) if self.kind == "local"
                      else self._resolve(self.nas_path, mounts))
        self.camera_dir = self.local / "camera"
        self.schema = schema
        self.dir = Path(cfg["dir"]) if cfg.get("dir") else store / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.hist_path = self.dir / "history.jsonl"
        self.labels_path = (Path(cfg["labels_file"]) if self.file_backed
                            else self.dir / "labels.json")
        self.clip_labels_dir = dataset_label_dir(cfg, store) if self.kind == "nas" else None
        self._file_stamp = None
        self.users_path = store / "users.json"
        # 청크 단위 분배. 이력과 같은 이유로 append-only 로그가 정본이고
        # assignments.json 은 사람이 보기 위한 결과물이다.
        self.assign_log_path = self.dir / "assignments.jsonl"
        self.assign_path = self.dir / "assignments.json"
        self.assign: dict[int, str] = {}           # chunk -> user
        self.assign_events: list[dict] = []
        self.assign_ver = 0
        # 오토라벨. 본문(라벨 + 모델 근거)은 auto_history.jsonl 에만 두고, 메모리에는
        # uuid -> (실행, 시각, 파일 위치)만 둔다 - NAS 전체(30만 클립)를 보내도
        # 서버 메모리가 버티게. 본문은 클립을 열 때 그 위치에서 읽는다.
        self.auto_path = self.dir / "auto_history.jsonl"
        self.auto: dict[str, tuple[str, str, int]] = {}
        self.auto_offsets: dict[str, list[int]] = {}
        self.auto_ver = 0
        self._auto_pending = (None, 0)          # ((seq, auto_ver), 개수) 캐시

        self.lock = threading.RLock()
        self.labels: dict[str, dict] = {}
        self.audit: dict[str, dict] = {}
        self.hist: dict[str, list] = {}
        self.events: list[tuple[int, str]] = []    # (seq, uuid) - 폴링용
        self.seq = 0
        self.claims: dict[str, dict] = {}

        # 클립 목록(인덱스)은 NAS 를 훑어야 해서 느릴 수 있다 - 백그라운드로 만든다.
        self._shared = [s for s in shared_sources if s is not None]
        self.source = None
        self.order: list[str] | None = None
        self.chunk: dict[str, int] = {}
        self.chunk_clips: dict[int, list[str]] = {}
        self.pos: dict[str, int] = {}
        self.index_state = "idle"          # idle | building | ready | error
        self.index_error = ""
        self._index_lock = threading.Lock()
        # egomotion 라벨이 있는 클립. 목록/[다음] 의 "egomotion 있는 클립만" 필터가 쓴다.
        self.ego: frozenset = frozenset()
        self._ego_sig = None
        self._ego_checked = 0.0
        with self._journal_lock():
            self._load_history()
            self._load_assign()
            self._load_auto()
            self._repair_clip_files()

    @contextmanager
    def _journal_lock(self):
        with self.lock, (self.dir / ".labels.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @contextmanager
    def label_write(self):
        with self._journal_lock():
            self._sync()
            self._repair_clip_files()
            yield

    @staticmethod
    def _resolve(nas_path: str, mounts: dict) -> Path:
        from clip_source import resolve_nas_path
        return resolve_nas_path(nas_path, mounts)

    # --- 클립 목록 ---
    def start_index(self):
        with self._index_lock:
            if self.index_state in ("building", "ready"):
                return
            self.index_state = "building"
        threading.Thread(target=self._build_index, daemon=True,
                         name=f"nl-index-{self.id}").start()

    def _build_index(self):
        try:
            if not self.camera_dir.is_dir():
                raise FileNotFoundError(
                    f"{self.camera_dir} 가 없습니다 (NAS 마운트 확인: {self.nas_path})")
            from clip_source import ZipSource, LocalSource
            src = None
            for s in self._shared:
                if Path(getattr(s, "camera_dir", "")).resolve() == self.camera_dir.resolve():
                    src = s
            if src is None:
                src = (LocalSource(self.camera_dir) if self.kind == "local"
                       else ZipSource(self.camera_dir))
            if isinstance(src, LocalSource):
                uu = src.uuids(self.view)
                chunk = {u: -1 for u in uu}
            else:
                pre = self.view + "/"
                chunk = {k[len(pre):]: _chunk_no(v[0])
                         for k, v in src.index.items() if k.startswith(pre)}
            order = sorted(chunk, key=lambda u: (chunk[u], u))
            cc: dict[int, list[str]] = {}
            for u in order:
                cc.setdefault(chunk[u], []).append(u)
            with self.lock:
                self.source, self.chunk, self.order = src, chunk, order
                self.chunk_clips = cc
                self.pos = {u: i for i, u in enumerate(order)}
                self.index_state = "ready"
            print(f"[nas_label] {self.id}: 클립 {len(order):,}개", flush=True)
            self.refresh_ego(force=True)
            if self.ego:
                print(f"[nas_label] {self.id}: egomotion 있는 클립 "
                      f"{sum(u in self.pos for u in self.ego):,}개", flush=True)
        except Exception as e:                       # noqa: BLE001
            self.index_state, self.index_error = "error", f"{type(e).__name__}: {e}"
            print(f"[nas_label] {self.id}: 인덱스 실패 - {self.index_error}", flush=True)

    # --- egomotion 유무 ---
    def _ego_dirs(self) -> list[Path]:
        """egomotion 라벨을 찾는 곳 - 추론(egomotion.py)이 읽는 곳과 같게 둔다.

        데이터셋 폴더의 labels/egomotion (NAS 원본, 로컬이면 pav_sample/labels),
        그리고 NVIDIA NAS 데이터셋이면 이 서버의 pav_sample/labels/egomotion 도 본다.
        NavSim 처럼 2Hz 시계열(ego_file)을 쓰는 데이터셋은 이 필터를 쓰지 않는다.
        """
        dirs = [self.local / "labels" / "egomotion"]
        try:
            from clip_source import NAS_CAMERA_DIR
            if self.kind == "nas" and self.camera_dir.resolve() == Path(NAS_CAMERA_DIR).resolve():
                dirs.append(ROOT / "pav_sample" / "labels" / "egomotion")
        except (ImportError, OSError):
            pass
        return dirs

    def refresh_ego(self, force: bool = False):
        """egomotion 목록을 다시 읽는다. 폴더가 바뀌었을 때만(최대 1분에 한 번 확인).

        파일 이름만 본다(<uuid>.egomotion.parquet, egomotion.chunk_NNNN.zip 의 목록).
        나중에 NAS 에 청크를 더 넣어도 서버를 다시 띄우지 않고 반영된다.
        """
        now = time.time()
        if not force and now - self._ego_checked < 60:
            return
        self._ego_checked = now
        import zipfile
        sig, found = [], []
        for d in self._ego_dirs():
            try:
                if not d.is_dir():
                    continue
                st = d.stat()
                sig.append((str(d), st.st_mtime))
                found.append(d)
            except OSError:
                continue
        if not force and sig == self._ego_sig:
            return
        ego = set()
        for d in found:
            try:
                for p in d.iterdir():
                    n = p.name
                    if n.endswith(".egomotion.parquet"):
                        ego.add(n.split(".")[0])
                    elif n.startswith("egomotion.chunk_") and n.endswith(".zip"):
                        try:
                            with zipfile.ZipFile(p) as z:
                                ego.update(m.split(".")[0] for m in z.namelist())
                        except (zipfile.BadZipFile, OSError):
                            pass
            except OSError:
                continue
        self.ego, self._ego_sig = frozenset(ego), sig

    def require_index(self):
        if self.index_state != "ready":
            self.start_index()
            raise RuntimeError(
                "클립 목록 준비 중입니다" if self.index_state == "building"
                else f"클립 목록을 만들지 못했습니다: {self.index_error}")

    # --- 이력 ---
    def _apply(self, ev: dict):
        u = ev["uuid"]
        a = self.audit.setdefault(u, {"rev": 0, "users": []})
        a["rev"] = ev["rev"]
        if ev["action"] == "delete":
            self.labels.pop(u, None)
        else:
            self.labels[u] = ev["after"]
            if "created_at" not in a or a.get("deleted"):
                a["created_by"], a["created_at"] = ev["user"], ev["ts"]
        a["deleted"] = ev["action"] == "delete"
        a["updated_by"], a["updated_at"] = ev["user"], ev["ts"]
        if ev["user"] not in a["users"]:
            a["users"].append(ev["user"])
        self.hist.setdefault(u, []).append(ev)
        self.seq = ev["seq"]
        self.events.append((ev["seq"], u))

    def _hist_stamp(self):
        if self.file_backed:
            # 라벨 파일을 손으로(또는 다른 도구가) 고쳐도 다음 폴링 때 다시 읽는다.
            return _file_stamp(self.hist_path) + _file_stamp(self.labels_path)
        return _file_stamp(self.hist_path)

    def _sync(self):
        """다른 프로세스(import CLI 등)가 이력에 쓴 것을 따라잡는다.

        메모리 상태로 seq/rev 를 매기므로, 파일이 바뀐 줄 모르고 쓰면 번호가
        겹친다. 쓰기 직전과 폴링 때 크기/mtime 을 보고 바뀌었으면 다시 읽는다.
        """
        if self._hist_stamp() != self._stamp:
            self.labels, self.audit, self.hist, self.events, self.seq = {}, {}, {}, [], 0
            self._load_history()
        if _file_stamp(self.auto_path) != self._auto_stamp:
            self._load_auto()

    def _load_history(self):
        stamp = self._hist_stamp()
        if self.hist_path.exists():
            with open(self.hist_path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        # 이름을 class 로 바꾸기 전에 쌓인 기록도 같은 키로 읽는다.
                        self._apply(json.loads(line.replace('"categories', '"classes')))
                    except (json.JSONDecodeError, KeyError) as e:
                        # 마지막 줄이 쓰다 끊긴 경우 - 그 건은 저장되지 않은 것으로 본다.
                        print(f"[nas_label] {self.hist_path}:{n} 읽기 실패({e}) - 건너뜀",
                              flush=True)
        if self.file_backed:
            self._load_file_labels()
        self._stamp = stamp

    # --- 파일 정본(로컬 라벨링) ---
    def _managed(self) -> set:
        """화면이 다루는 칸. 그 밖의 칸(influenced_ego 등 옛 칸)은 파일에 그대로 둔다."""
        return {"classes", "rain_snow_fog", "weather", "note",
                "time_spans", "time_spans_duration", *self.schema.groups}

    def _load_file_labels(self):
        """라벨은 파일에서, 이력(rev, 누가 언제)은 GUI 수정 기록에서 가져온다."""
        try:
            doc = json.loads(self.labels_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as e:
            print(f"[nas_label] {self.labels_path} 읽기 실패({e})", flush=True)
            doc = {}
        clips = doc.get("clips", {}) if isinstance(doc, dict) else {}
        meta = doc.get("_meta", {}) if isinstance(doc, dict) else {}
        keep = self._managed()
        self.labels = {u: {k: v for k, v in (lab or {}).items() if k in keep}
                       for u, lab in clips.items()}
        who = str(meta.get("labeled_by") or "파일")
        when = str(meta.get("date") or "")
        for u in self.labels:
            a = self.audit.setdefault(u, {"rev": 0, "users": []})
            a["deleted"] = False
            # GUI 로 고친 적 없는 클립은 파일을 만든 사람/날짜로 둔다.
            a.setdefault("created_by", who)
            a.setdefault("created_at", when)
            a.setdefault("updated_by", who)
            a.setdefault("updated_at", when)
            if not a["users"]:
                a["users"].append(who)

    def _write_file_labels(self):
        """test_label 파일에 쓴다. 다른 칸과 _meta 는 그대로, 저장 전 원본은 .bak."""
        try:
            doc = json.loads(self.labels_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            doc = {}
        old = doc.get("clips", {})
        keep = self._managed()
        try:
            users = json.loads(self.users_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            users = {}
        clips = {}
        for u, lab in self.labels.items():
            extra = {k: v for k, v in (old.get(u) or {}).items()
                     if k not in keep and k != "labeler"}
            rec = {**lab, **extra}
            if self.hist.get(u):
                # GUI 로 저장한 클립에는 마지막 저장자를 남긴다(NAS 라벨링과 같은 칸).
                uid = self.audit[u]["updated_by"]
                rec = {"labeler": {"id": uid, "name": (users.get(uid) or {}).get("name") or uid},
                       **rec}
            elif "labeler" in (old.get(u) or {}):
                rec = {"labeler": old[u]["labeler"], **rec}
            clips[u] = rec
        doc["clips"] = clips
        if self.labels_path.exists():
            shutil.copy2(self.labels_path, self.labels_path.with_suffix(
                self.labels_path.suffix + ".bak"))
        _atomic_write(self.labels_path, json.dumps(doc, ensure_ascii=False, indent=2))

    def _labeler_names(self) -> dict:
        try:
            return json.loads(self.users_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _labeler(self, uuid: str, users: dict) -> dict:
        uid = self.audit[uuid]["updated_by"]
        return {"id": uid, "name": (users.get(uid) or {}).get("name") or uid}

    def labels_doc(self, keep=None) -> dict:
        """채점 도구가 읽는 형식으로 현재 휴먼 라벨을 내보낸다."""
        if self.file_backed:
            doc = json.loads(self.labels_path.read_text(encoding="utf-8"))
            if keep is not None:
                doc["clips"] = {u: v for u, v in doc["clips"].items() if u in keep}
            return doc
        users = self._labeler_names()
        who = sorted({a["updated_by"] for u, a in self.audit.items() if u in self.labels})
        last = max((a["updated_at"] for a in self.audit.values()), default="")
        return {"_meta": {"labeled_by": ", ".join(who), "date": last[:10],
                          "source_run": "", "guide": "",
                          "dataset": self.nas_path, "view": self.view,
                          "taxonomy": self.schema.file,
                          "generated_from": "NAS human labels (nas_labeling.py)"},
                "clips": {u: {"labeler": self._labeler(u, users), **lab}
                          for u, lab in self.labels.items() if keep is None or u in keep}}

    def _write_clip_files(self, kind: str, uuid: str, current, history):
        directory = self._clip_dir(uuid) / kind
        directory.mkdir(parents=True, exist_ok=True)
        _atomic_write(directory / "history.jsonl", "".join(
            json.dumps(event, ensure_ascii=False) + "\n" for event in history))
        path = directory / f"{uuid}.json"
        if current is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, json.dumps(current, ensure_ascii=False, indent=2) + "\n")

    def _clip_dir(self, uuid: str) -> Path:
        if uuid in ("", ".", "..") or "/" in uuid or "\\" in uuid or "\0" in uuid:
            raise ValueError(f"클립 ID를 경로에 쓸 수 없습니다: {uuid!r}")
        return self.clip_labels_dir / uuid

    def _projection_state(self, kind: str) -> Path:
        return self.clip_labels_dir / f".{kind}.state"

    def _repair_clip_files(self):
        """이전 저장소에서 이전하거나 중단된 저장을 정본 이력으로 복구한다."""
        if self.clip_labels_dir is None:
            return
        for kind, stamp in (("human_labels", self._stamp), ("auto_labels", self._auto_stamp)):
            try:
                done = self._projection_state(kind).read_text(encoding="utf-8")
            except FileNotFoundError:
                done = ""
            if done != json.dumps(stamp):
                if kind == "human_labels":
                    self._write_labels(self.hist)
                else:
                    self._write_auto_clips(self.auto_offsets)

    def _write_labels(self, uuids):
        if self.file_backed:
            self._write_file_labels()
            self._stamp = self._hist_stamp()
            return
        self.clip_labels_dir.mkdir(parents=True, exist_ok=True)
        users = self._labeler_names()
        for u in uuids:
            label = self.labels.get(u)
            audit = self.audit[u]
            current = None if label is None else {
                "uuid": u, "rev": audit["rev"], "ts": audit["updated_at"],
                "labeler": self._labeler(u, users), "label": label,
            }
            self._write_clip_files("human_labels", u, current, self.hist[u])
        _atomic_write(self._projection_state("human_labels"), json.dumps(self._stamp))

    def _record(self, uuid: str, user: str, action: str, before, after,
                ts: str | None = None, extra: dict | None = None) -> dict:
        if self.clip_labels_dir is not None:
            self._clip_dir(uuid)
        ev = {"seq": self.seq + 1, "ts": ts or now_iso(), "user": user,
              "uuid": uuid, "action": action,
              "rev": self.audit.get(uuid, {}).get("rev", 0) + 1,
              "before": before, "after": after,
              "changes": Schema.diff(before, after)}
        if extra:
            ev.update(extra)
        line = json.dumps(ev, ensure_ascii=False) + "\n"
        with _append_journal(self.hist_path) as f:
            f.write(line.encode("utf-8"))
        self._apply(ev)
        self._stamp = self._hist_stamp()
        return ev

    # --- 오토라벨 ---
    def _load_auto(self):
        self.auto = {}
        self.auto_offsets = {}
        self._auto_stamp = _file_stamp(self.auto_path)
        if self.auto_path.exists():
            off = 0
            with open(self.auto_path, "rb") as f:
                for n, raw in enumerate(f, 1):
                    line = raw.strip()
                    if line:
                        try:
                            self._apply_auto(json.loads(line), off)
                        except (json.JSONDecodeError, KeyError) as e:
                            print(f"[nas_label] {self.auto_path}:{n} 읽기 실패({e}) - 건너뜀",
                                  flush=True)
                    off += len(raw)
        self.auto_ver += 1

    def _apply_auto(self, ev: dict, off: int):
        if ev["action"] == "auto":
            uuid = ev["uuid"]
            self.auto[uuid] = (ev["run"], ev["ts"], off)
            self.auto_offsets.setdefault(uuid, []).append(off)
        elif ev["action"] == "withdraw":
            for u in ev["uuids"]:
                if self.auto.get(u, ("",))[0] == ev["run"]:
                    del self.auto[u]
                    self.auto_offsets.setdefault(u, []).append(off)

    def _write_auto_clips(self, uuids):
        self.clip_labels_dir.mkdir(parents=True, exist_ok=True)
        if uuids:
            with self.auto_path.open("rb") as f:
                for u in uuids:
                    history = []
                    for offset in self.auto_offsets[u]:
                        f.seek(offset)
                        event = json.loads(f.readline())
                        if event["action"] == "withdraw":
                            event.pop("uuids")
                            event["uuid"] = u
                        history.append(event)
                    self._write_clip_files("auto_labels", u,
                                           history[-1] if u in self.auto else None, history)
        _atomic_write(self._projection_state("auto_labels"), json.dumps(self._auto_stamp))

    def _write_auto(self, events: list[dict]):
        offsets = []
        with _append_journal(self.auto_path) as f:
            for ev in events:
                offsets.append(f.tell())
                f.write((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
        changed = set()
        for ev, off in zip(events, offsets):
            self._apply_auto(ev, off)
            changed.update(ev["uuids"] if ev["action"] == "withdraw" else [ev["uuid"]])
        self._auto_stamp = _file_stamp(self.auto_path)
        self.auto_ver += 1
        if self.clip_labels_dir is not None:
            self._write_auto_clips(changed)

    def auto_record(self, uuid: str) -> dict | None:
        """이 클립의 오토라벨 본문(실행, 모델, 라벨, 근거). 없으면 None."""
        hit = self.auto.get(uuid)
        if hit is None:
            return None
        with open(self.auto_path, "rb") as f:
            f.seek(hit[2])
            record = json.loads(f.readline())
        info = record.setdefault("info", {})
        if "time_spans" not in info:
            results = (ROOT / "results").resolve()
            path = (results / record["run"] / "clip_results_all.csv").resolve()
            if path.is_relative_to(results):
                try:
                    info["time_spans"] = run_hazard_times(path, _file_stamp(path)).get(uuid, "")
                except (OSError, csv.Error):
                    info["time_spans"] = ""
        return record

    def auto_pending(self) -> int:
        key = (self.seq, self.auto_ver)
        if self._auto_pending[0] != key:
            self._auto_pending = (key, sum(1 for u in self.auto if u not in self.labels))
        return self._auto_pending[1]

    def import_auto(self, rows: list[dict], run: str, model: str, by: str,
                    dry: bool = False, completed=None) -> dict:
        """추론 결과를 클립의 오토라벨로 저장한다.

        수동 저장은 선택한 실행으로 바꾼다. 자동 저장은 더 최신 결과가 있으면 건너뛴다.
        dry 면 세기만 한다(화면이 보내기 전에 확인을 받는다).
        """
        self.require_index()
        res = {"rows": len(rows), "send": 0, "replace": 0, "same": 0, "with_human": 0,
               "newer": 0, "missing": 0, "bad": 0, "notes": {}}
        order = completed(run) if completed is not None else None
        ts = now_iso()
        events = []
        with self.label_write():
            for r in rows:
                u = str(r.get("uuid") or "").strip()
                if u not in self.pos:
                    res["missing"] += 1
                    continue
                if self.clip_labels_dir is not None:
                    self._clip_dir(u)
                if (str(r.get("parse_ok", "1")).strip() in ("0", "False", "false")
                        or _int_or_none(r.get("n_frames")) == 0):
                    res["bad"] += 1         # 답을 못 읽었거나 영상을 못 읽은 클립
                    continue
                try:
                    lab, notes = auto_label_from_row(r, self.schema)
                except ValueError:
                    res["bad"] += 1
                    continue
                cur = self.auto.get(u)
                if cur and cur[0] == run:
                    res["same"] += 1
                    continue
                if cur and order is not None and completed(cur[0]) > order:
                    res["newer"] += 1
                    continue
                res["replace" if cur else "send"] += 1
                if u in self.labels:
                    res["with_human"] += 1
                for nt in notes:
                    k = nt.split(":")[0] if "->" not in nt else "기준표 눈금으로 맞춤"
                    res["notes"][k] = res["notes"].get(k, 0) + 1
                if not dry:
                    events.append({"action": "auto", "ts": ts, "by": by, "run": run,
                                   "model": model, "uuid": u, "label": lab,
                                   "notes": notes, "info": auto_info_from_row(r)})
            if events:
                self._write_auto(events)
        return res

    def withdraw_auto(self, run: str, by: str, dry: bool = False) -> dict:
        """그 실행이 보낸 미검수 오토라벨을 거둔다. 이미 검수한 클립은 그대로."""
        with self.label_write():
            uu = [u for u, a in self.auto.items() if a[0] == run and u not in self.labels]
            if uu and not dry:
                self._write_auto([{"action": "withdraw", "ts": now_iso(), "by": by,
                                   "run": run, "uuids": uu}])
        return {"withdrawn": len(uu)}

    def auto_run_summary(self, run: str) -> dict:
        """실행 하나의 오토라벨 현황: 미검수, 검수(그대로 / 고침), 많이 고친 칸."""
        with self.lock:
            self._sync()
            stored = pending = 0
            for u, a in self.auto.items():
                if a[0] == run:
                    stored += 1
                    pending += u not in self.labels
            kept = fixed = 0
            fields: dict[str, int] = {}
            for evs in self.hist.values():
                for ev in evs:
                    fa = ev.get("from_auto")
                    if not fa or fa.get("run") != run:
                        continue
                    if fa.get("changes"):
                        fixed += 1
                        for c in fa["changes"]:
                            f = c["field"]
                            fields[f] = fields.get(f, 0) + 1
                    else:
                        kept += 1
        top = sorted(fields.items(), key=lambda x: -x[1])[:8]
        return {"stored": stored, "pending": pending, "reviewed": kept + fixed, "kept": kept,
                "fixed": fixed, "top_fields": top}

    # --- 작업 중 표시 ---
    def active_claims(self) -> dict[str, str]:
        now = time.time()
        with self.lock:
            for u in [u for u, c in self.claims.items() if c["until"] < now]:
                del self.claims[u]
            return {u: c["user"] for u, c in self.claims.items()}

    def claim(self, uuid: str, user: str):
        with self.lock:
            # 한 사람은 한 번에 한 클립만 잡는다 - 다른 클립으로 넘어가면 앞 것은 푼다.
            for u in [u for u, c in self.claims.items() if c["user"] == user and u != uuid]:
                del self.claims[u]
            self.claims[uuid] = {"user": user, "until": time.time() + CLAIM_TTL}

    def release(self, uuid: str, user: str):
        with self.lock:
            if self.claims.get(uuid, {}).get("user") == user:
                del self.claims[uuid]

    # --- 분배 (청크 -> 라벨러) ---
    def _load_assign(self):
        if not self.assign_log_path.exists():
            return
        with open(self.assign_log_path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    self._apply_assign(json.loads(line))
                except (json.JSONDecodeError, KeyError, ValueError) as e:
                    print(f"[nas_label] {self.assign_log_path}:{n} 읽기 실패({e}) - 건너뜀",
                          flush=True)

    def _apply_assign(self, ev: dict):
        chunks = parse_chunks(ev["chunks"]) if ev.get("chunks") else []
        if ev.get("replace") and ev.get("user"):
            # 이 라벨러의 할당 전체를 chunks 로 바꾼다(기존 것은 해제).
            for c in [c for c, x in self.assign.items() if x == ev["user"]]:
                del self.assign[c]
        for c in chunks:
            if ev.get("user"):
                self.assign[c] = ev["user"]
            else:
                self.assign.pop(c, None)
        self.assign_events.append(ev)
        self.assign_ver += 1

    def _record_assign(self, by: str, user: str | None, chunks: list[int],
                       replaced: dict | None = None, mode: str = "manual",
                       replace: bool = False, removed: list[int] | None = None):
        ev = {"ts": now_iso(), "by": by, "user": user or None,
              "action": "assign" if user else "unassign", "mode": mode,
              "chunks": fmt_chunks(chunks), "n": len(chunks)}
        if replace:
            ev["replace"] = True
        if removed:
            ev["removed"] = fmt_chunks(removed)
        if replaced:
            ev["replaced"] = replaced
        with open(self.assign_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self._apply_assign(ev)
        by_user: dict[str, list[int]] = {}
        for c, x in self.assign.items():
            by_user.setdefault(x, []).append(c)
        _atomic_write(self.assign_path, json.dumps(
            {"_meta": {"generated_from": self.assign_log_path.name, "updated_at": ev["ts"]},
             "by_user": {x: fmt_chunks(cs) for x, cs in sorted(by_user.items())}},
            ensure_ascii=False, indent=2))
        return ev

    def assignee(self, u: str) -> str | None:
        return self.assign.get(self.chunk.get(u, -2))

    def assign_chunks(self, spec, user: str | None, by: str, force: bool = False) -> dict:
        """user 의 할당을 spec 청크로 바꾼다(기존 할당 중 spec 에 없는 것은 해제).

        user 가 없으면 spec 청크를 할당 해제한다. 남에게 할당된 청크를 가져오는
        것은 force 일 때만 한다.
        """
        self.require_index()
        chunks = parse_chunks(spec)
        bad = [c for c in chunks if c not in self.chunk_clips]
        if bad:
            raise ValueError(f"데이터셋에 없는 청크 {len(bad)}개: {fmt_chunks(bad)} "
                             f"(있는 범위: {min(self.chunk_clips)}-{max(self.chunk_clips)})")
        with self.lock:
            if not user:
                change = [c for c in chunks if c in self.assign]
                if not change:
                    return {"changed": 0, "added": 0, "removed": 0}
                was: dict[str, int] = {}
                for c in change:
                    was[self.assign[c]] = was.get(self.assign[c], 0) + 1
                self._record_assign(by, None, change, was)
                return {"changed": len(change), "added": 0, "removed": len(change)}
            taken: dict[str, list[int]] = {}
            for c in chunks:
                x = self.assign.get(c)
                if x and x != user:
                    taken.setdefault(x, []).append(c)
            if taken and not force:
                raise AssignConflict({x: fmt_chunks(cs) for x, cs in taken.items()})
            old = {c for c, x in self.assign.items() if x == user}
            new = set(chunks)
            if old == new:
                return {"changed": 0, "added": 0, "removed": 0}
            added, removed = sorted(new - old), sorted(old - new)
            self._record_assign(by, user, chunks,
                                {x: len(cs) for x, cs in taken.items()} or None,
                                replace=True, removed=removed)
            return {"changed": len(added) + len(removed), "added": len(added),
                    "removed": len(removed), "n_chunks": len(chunks)}

    def auto_assign(self, users: list[str], per_user: int, by: str) -> dict:
        """선택한 라벨러들의 할당을 각각 새 청크 per_user 개로 바꾼다.

        후보는 미라벨 클립이 남은 청크 중 아무에게도 할당되지 않았거나 이번에
        고른 라벨러들이 갖고 있던 것(바뀌면서 풀리므로)을 앞 번호부터.
        """
        self.require_index()
        users = list(dict.fromkeys(users))
        if not users:
            raise ValueError("분배할 라벨러를 고르세요")
        if not 1 <= per_user <= 10_000:
            raise ValueError("1인당 청크 수는 1 이상이어야 합니다")
        with self.lock:
            sel = set(users)
            free = [c for c in sorted(self.chunk_clips)
                    if self.assign.get(c) in (None, *sel)
                    and any(u not in self.labels for u in self.chunk_clips[c])]
            got, i = {}, 0
            for user in users:
                take = free[i:i + per_user]
                i += len(take)
                old = {c for c, x in self.assign.items() if x == user}
                if set(take) != old:
                    self._record_assign(by, user, take, mode="auto", replace=True,
                                        removed=sorted(old - set(take)))
                got[user] = fmt_chunks(take)
            return {"assigned": got, "left": max(0, len(free) - i)}

    def assign_summary(self) -> dict:
        self.require_index()
        with self.lock:
            per: dict[str, list[int]] = {}
            for c, x in self.assign.items():
                per.setdefault(x, []).append(c)
            out = {}
            for x, cs in per.items():
                clips = sum(len(self.chunk_clips.get(c, [])) for c in cs)
                done = sum(1 for c in cs for u in self.chunk_clips.get(c, []) if u in self.labels)
                out[x] = {"chunks": fmt_chunks(cs), "n_chunks": len(cs),
                          "clips": clips, "labeled": done}
            free = [c for c in self.chunk_clips if c not in self.assign]
            return {"by_user": out, "n_chunks": len(self.chunk_clips),
                    "clips": len(self.order),
                    "unassigned": {"n_chunks": len(free),
                                   "clips": sum(len(self.chunk_clips[c]) for c in free)},
                    "log": list(reversed(self.assign_events[-30:])),
                    "assign_ver": self.assign_ver}

    def _mine(self, user: str) -> tuple[int, int]:
        cs = [c for c, x in self.assign.items() if x == user]
        total = sum(len(self.chunk_clips.get(c, [])) for c in cs)
        done = sum(1 for c in cs for u in self.chunk_clips.get(c, []) if u in self.labels)
        return total, done

    # --- 조회 ---
    def row(self, u: str, claims: dict) -> dict:
        lab = self.labels.get(u)
        a = self.audit.get(u, {})
        r = {"uuid": u, "chunk": self.chunk.get(u), "labeled": lab is not None,
             "rev": a.get("rev", 0), "claimed_by": claims.get(u),
             "assignee": self.assignee(u), "ego": u in self.ego}
        if u in self.auto:
            # 오토라벨을 보낸 실행. 휴먼 라벨도 있으면 목록에 두 상태를 함께 보여 준다.
            r["auto"] = self.auto[u][0]
        if lab is not None:
            r.update(created_by=a.get("created_by"), created_at=a.get("created_at"),
                     updated_by=a.get("updated_by"), updated_at=a.get("updated_at"),
                     users=a.get("users", []), classes=lab.get("classes", {}),
                     groups={g: lab.get(g) for g in self.schema.groups})
        return r

    def counts(self, user: str, claims: dict) -> dict:
        total = len(self.order or [])
        labeled = sum(1 for u in self.labels if u in self.pos)
        by = {}
        for u in self.labels:
            for x in self.audit[u].get("users", []):
                by[x] = by.get(x, 0) + 1
        at, ad = self._mine(user)
        ego = [u for u in self.ego if u in self.pos]
        return {"ego": len(ego), "ego_labeled": sum(1 for u in ego if u in self.labels),
                "total": total, "labeled": labeled, "unlabeled": total - labeled,
                "claimed": len(claims),
                "mine": by.get(user, 0), "labelers": by,
                "auto_pending": self.auto_pending(),
                "assigned": at, "assigned_labeled": ad}

    def list(self, q: dict, user: str) -> dict:
        self.require_index()
        self.refresh_ego()
        claims = self.active_claims()
        status = q.get("status", "all")
        needle = (q.get("q") or "").strip().lower()
        labeler = q.get("labeler") or ""
        sort = q.get("sort", "order")
        with self.lock:
            if status == "unlabeled":
                cand = [u for u in self.order if u not in self.labels and u not in self.auto]
            elif status == "claimed":
                cand = [u for u in self.order if u in claims]
            elif status == "auto":
                cand = [u for u in self.order if u in self.auto]
            elif status == "auto_or_human":
                cand = [u for u in self.order if u in self.auto or u in self.labels]
            elif status == "auto_and_human":
                cand = [u for u in self.order if u in self.auto and u in self.labels]
            elif status in ("labeled", "mine"):
                who = user if status == "mine" else labeler
                cand = [u for u in self.order if u in self.labels
                        and (not who or who in self.audit[u].get("users", []))]
            else:
                cand = self.order
            who = q.get("assignee") or ""
            if who:
                want = None if who == "@none" else (user if who == "@me" else who)
                cand = [u for u in cand if self.assign.get(self.chunk.get(u, -2)) == want]
            if q.get("ego") == "1":
                cand = [u for u in cand if u in self.ego]
            if needle:
                cand = [u for u in cand if needle in u]
            if q.get("chunk", "") != "":
                try:
                    c = int(q["chunk"])
                    cand = [u for u in cand if self.chunk.get(u) == c]
                except ValueError:
                    pass
            if sort == "recent":
                cand = sorted(cand, key=lambda u: self.audit.get(u, {}).get("updated_at", ""),
                              reverse=True)
            total = len(cand)
            off = max(0, int(q.get("offset", 0) or 0))
            lim = min(500, max(1, int(q.get("limit", 100) or 100)))
            rows = [dict(self.row(u, claims), idx=self.pos[u]) for u in cand[off:off + lim]]
            return {"total": total, "offset": off, "rows": rows, "seq": self.seq,
                    "counts": self.counts(user, claims)}

    @lru_cache(maxsize=256)
    def video_duration(self, uuid: str) -> float:
        """디코딩 없이 MP4 메타데이터에서 길이를 읽는다(브라우저 코덱과 무관)."""
        self.require_index()
        if uuid not in self.pos:
            raise KeyError(uuid)
        import av
        with ExitStack() as stack:
            source = self.source.open_video(self.view, uuid)
            if hasattr(source, "close"):
                stack.callback(source.close)
            container = stack.enter_context(av.open(source))
            stream = next(iter(container.streams.video), None)
            duration = (float(stream.duration * stream.time_base)
                        if stream is not None and stream.duration is not None and stream.time_base
                        else float(container.duration or 0) / av.time_base)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("영상 길이를 읽을 수 없습니다")
        return duration

    def detail(self, uuid: str) -> dict:
        self.require_index()
        if uuid not in self.pos:
            raise KeyError(uuid)
        claims = self.active_claims()
        with self.lock:
            label, auto = self.labels.get(uuid), self.auto_record(uuid)
            result = {"row": self.row(uuid, claims), "label": label, "auto": auto,
                      "idx": self.pos[uuid], "history": list(reversed(self.hist.get(uuid, [])))}
        if auto:
            import config
            results = (ROOT / "results").resolve()
            path = (results / auto["run"] / "run_config.json").resolve()
            key = {}
            if path.is_relative_to(results):
                try:
                    key = config.read_run_config(path).get("key") or {}
                except (OSError, ValueError):
                    pass
            enabled, classes = HT.run_settings(key, ROOT)
            pred = auto["info"].get("time_spans")
            available = HT.prediction_available(enabled, pred)
            result["auto_timing_available"] = available
            if available and label is not None and isinstance(label.get("time_spans"), dict):
                names = (set(label["classes"]) | set(auto["label"]["classes"]))
                if classes is not None:
                    names &= classes
                result["hazard_metrics"] = HT.compare(
                    label["time_spans"], pred, duration=label.get("time_spans_duration"),
                    classes=names)
        return result

    def next_clip(self, after: str | None, user: str, step: int = 1,
                  only_unlabeled: bool = True, scope: str = "any",
                  kind: str = "", ego_only: bool = False) -> str | None:
        """after 다음(이전)의 미라벨 클립. 남이 작업 중인 클립은 건너뛴다.

        scope: mine = 내게 할당된 청크만, free = 내 것 + 미할당 청크(남의 할당은
        건너뜀), any = 전부. ego_only 면 egomotion 라벨이 있는 클립만 고른다
        (only_unlabeled 가 아니어도 - 이전/다음 이동도 그 클립들 사이에서만).
        """
        self.require_index()
        claims = self.active_claims()
        if scope == "mine":
            cs = sorted(c for c, x in self.assign.items() if x == user)
            seq = [u for c in cs for u in self.chunk_clips.get(c, [])]
        else:
            seq = self.order
        if ego_only:
            self.refresh_ego()
            # 30만 클립을 다 돌지 않게 미리 좁힌다. 순서(order)는 그대로다.
            ego = self.ego
            seq = [u for u in seq if u in ego]
        n = len(seq)
        if not n:
            return None
        if seq is not self.order:
            # 좁힌 목록: order 상 after 다음에 오는 것부터. after 가 목록 밖
            # (예: egomotion 없는 클립을 보던 중)이어도 그 자리의 다음/이전이 된다.
            p = self.pos.get(after, -1)
            ps = [self.pos[u] for u in seq]
            i = (bisect.bisect_right(ps, p) - 1) if step > 0 else bisect.bisect_left(ps, p)
        else:
            i = self.pos.get(after, -1 if step > 0 else 0)
        for k in range(1, n + 1):
            u = seq[(i + step * k) % n]
            if not only_unlabeled:
                return u
            if u in self.labels:
                continue
            if kind == "auto" and u not in self.auto:     # 미검수 오토라벨만
                continue
            if claims.get(u) not in (None, user):
                continue
            if scope == "free" and self.assign.get(self.chunk.get(u, -2)) not in (None, user):
                continue
            return u
        return None

    def poll(self, since: int, user: str) -> dict:
        claims = self.active_claims()
        with self.lock:
            self._sync()
            changed, seen = [], set()
            for s, u in reversed(self.events):
                if s <= since:
                    break
                if u not in seen:
                    seen.add(u)
                    changed.append(self.row(u, claims))
            return {"seq": self.seq, "changed": changed, "claims": claims,
                    "counts": self.counts(user, claims) if self.order is not None else None,
                    "index_state": self.index_state, "assign_ver": self.assign_ver,
                    "auto_ver": self.auto_ver}

    # --- 쓰기 ---
    def save(self, uuid: str, raw: dict, user: str, base_rev) -> dict:
        self.require_index()
        if uuid not in self.pos:
            raise KeyError(uuid)
        duration = None
        if isinstance(raw, dict) and isinstance(raw.get("time_spans"), dict):
            try:
                duration = self.video_duration(uuid)
            except (OSError, ImportError):
                raise ValueError("영상 길이를 읽지 못해 위험 시간 구간을 저장할 수 없습니다") from None
        with self.label_write():
            prev = self.labels.get(uuid)
            rev = self.audit.get(uuid, {}).get("rev", 0)
            if base_rev is not None and int(base_rev) != rev:
                a = self.audit.get(uuid, {})
                raise Conflict({"rev": rev, "by": a.get("updated_by"),
                                "at": a.get("updated_at")})
            new = self.schema.normalize(raw, prev, duration=duration)
            for name, spans in new.get("time_spans", {}).items():
                maximum = max(score for _, _, score in spans)
                score = new["classes"][name]
                if maximum != score:
                    raise ValueError(f"{name}: 위험 구간 최대 {maximum}점과 점수표 {score}점이 일치해야 합니다")
            if prev is not None and not Schema.diff(prev, new):
                return {"unchanged": True, "rev": rev, "label": prev}
            extra = None
            if prev is None and uuid in self.auto:
                # 오토라벨 검수 - 모델 값에서 무엇을 바꿨는지 남긴다(그대로면 빈 목록).
                a = self.auto_record(uuid)
                extra = {"from_auto": {"run": a["run"], "ts": a["ts"],
                                       "changes": Schema.diff(a["label"], new)}}
            ev = self._record(uuid, user, "create" if prev is None else "update", prev, new,
                              extra=extra)
            self._write_labels([uuid])
            return {"saved": True, "rev": ev["rev"], "label": new, "event": ev}

    def delete(self, uuid: str, user: str, base_rev) -> dict:
        with self.label_write():
            prev = self.labels.get(uuid)
            if prev is None:
                raise KeyError(uuid)
            rev = self.audit.get(uuid, {}).get("rev", 0)
            if base_rev is not None and int(base_rev) != rev:
                a = self.audit.get(uuid, {})
                raise Conflict({"rev": rev, "by": a.get("updated_by"),
                                "at": a.get("updated_at")})
            ev = self._record(uuid, user, "delete", prev, None)
            self._write_labels([uuid])
            return {"deleted": True, "rev": ev["rev"]}

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "nas_path": self.nas_path,
                "kind": self.kind,
                "local_path": str(self.local), "view": self.view, "fps": self.fps,
                "label_location": str(self.clip_labels_dir or self.labels_path),
                "index_state": self.index_state, "index_error": self.index_error,
                "clips": len(self.order) if self.order is not None else None}


# ---------------------------------------------------------------------------
# 서비스 (gui_server 가 쓰는 입구)
# ---------------------------------------------------------------------------
def load_config() -> dict:
    return json.loads(DATASETS_JSON.read_text(encoding="utf-8"))


class LabelingService:
    def __init__(self, shared_sources=(), store: Path = STORE, warm: bool = True,
                 include_local: bool = True):
        cfg = load_config()
        self.schema = Schema(ROOT / cfg.get("taxonomy", "scene_category_3.2.json"))
        self.auth = Auth(store)
        self.datasets: dict[str, Dataset] = {}
        entries = cfg.get("datasets", [])
        if len({d["id"] for d in entries}) != len(entries):
            raise ValueError("같은 데이터셋 ID가 두 번 등록되었습니다")
        directories = [dataset_label_dir(d, store).resolve() for d in entries]
        if (len(set(directories)) != len(directories)
                or any(d in other.parents for d in directories for other in directories)):
            raise ValueError("둘 이상의 데이터셋이 같은 라벨 경로를 사용합니다")
        for d in entries:
            ds = Dataset(d, cfg.get("mounts", {}), self.schema, store, shared_sources)
            self.datasets[ds.id] = ds
            if warm:
                ds.start_index()
        # [로컬 라벨링]: pav_sample + 라벨 파일마다 데이터셋 하나. 라벨 파일을 새로
        # 만들면 서버를 다시 띄워야 목록에 나온다.
        local = ROOT / "pav_sample"
        if include_local and (local / "camera").is_dir():
            for f in sorted(LOCAL_LABEL_DIR.glob("test_label_*.json")):
                # 클래스를 점수 없이 이름 목록으로 적은 옛 양식(test_label_333.json)은
                # 지금 양식(클래스별 1~4점)으로 저장하면 파일 양식이 바뀌므로 다루지 않는다.
                try:
                    clips = json.loads(f.read_text(encoding="utf-8")).get("clips", {})
                except (OSError, json.JSONDecodeError):
                    continue
                if any(isinstance((v or {}).get("classes"), list) for v in clips.values()):
                    print(f"[nas_label] 로컬 라벨링 제외(옛 양식 - classes 가 목록): {f.name}",
                          flush=True)
                    continue
                ds = Dataset({"id": "local." + f.stem, "name": f.name, "kind": "local",
                              "nas_path": str(local), "labels_file": str(f),
                              "dir": str(store / "local_pav_sample" / f.stem),
                              "view": "camera_front_wide_120fov", "source_fps": 30},
                             {}, self.schema, store, ())
                self.datasets[ds.id] = ds
                if warm:
                    ds.start_index()

    def schema_info(self) -> dict:
        import constrained_tier as CT
        try:
            from prompts import WEATHER_SCALES, WEATHER_SCALES_KOR
        except ImportError:
            WEATHER_SCALES, WEATHER_SCALES_KOR = {}, {}
        rub = {g: {"title": GR[0], "scale": GR[1]} for g, GR in CT.GROUP_RUBRICS.items()}
        cat_rub = {c: {"group": v[0], "title": v[1], "scale": v[2]}
                   for c, v in CT.CLASS_RUBRICS.items()}
        # [평가 기준] 블록. 영어 표는 모델 프롬프트에 들어가는 것과 같은 표이고,
        # 한국어 표는 사람이 읽을 번역이다.
        kor = {"Dynamic object": CT.DIFFICULTY_RUBRIC_FOR_DYNAMIC_OBJECT_KOR,
               "Driving environment": CT.DIFFICULTY_RUBRIC_FOR_DRIVING_ENVIRONMENT_KOR,
               "Unpaved road": CT.UNPAVED_RUBRIC_KOR}
        rubrics = [{"name": n, "title": v["title"], "en": v["scale"], "ko": kor[n]}
                   for n, v in (*rub.items(), *cat_rub.items())]
        return {"taxonomy": self.schema.file, "groups": self.schema.groups,
                "group_rubrics": rub, "class_rubrics": cat_rub, "rubrics": rubrics,
                "group_values": self.schema.group_values,
                "class_values": self.schema.cat_values,
                "weather_axes": list(WEATHER_AXES), "weather_scales": WEATHER_SCALES,
                "weather_scales_ko": WEATHER_SCALES_KOR,
                "rain_snow_fog": list(RSF), "tiers": CT.TIER_LABELS}

    # --- HTTP 입구. h 는 gui_server.Handler ---
    @staticmethod
    def _token(h) -> str | None:
        c = http.cookies.SimpleCookie()
        try:
            c.load(h.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return None
        m = c.get(COOKIE)
        return m.value if m else None

    @staticmethod
    def _is_local(h) -> bool:
        return h.client_address[0] in LOCAL_ADDRS

    def is_admin_request(self, h) -> bool:
        """사내망 접속자에게 다른 탭(추론 실행 등)을 열어 줄지 - 관리자 로그인만."""
        me = self.auth.user_for(self._token(h))
        return bool(me and me.get("admin"))

    def _ds(self, q) -> Dataset:
        ds = self.datasets.get(q.get("ds") or "")
        if ds is None:
            raise KeyError("데이터셋 없음: " + str(q.get("ds")))
        return ds

    def me_of(self, h) -> dict | None:
        """이 요청의 로그인 계정. 없으면 None."""
        return self.auth.user_for(self._token(h))

    @staticmethod
    def _session_cookie(token: str) -> str:
        return (f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                f"Max-Age={SESSION_DAYS * 86400}")

    def handle(self, h, method: str, p: str, q: dict, b: dict):
        ep = p[len("/api/nl/"):]
        if ep == "login" and method == "POST":
            token = self.auth.login((b.get("user") or "").strip(), b.get("password") or "")
            if not token:
                return h._err("아이디 또는 비밀번호가 맞지 않습니다", 401)
            me = self.auth.user_for(token)
            return h._json({"me": me}, headers={"Set-Cookie": self._session_cookie(token)})
        if ep == "signup" and method == "POST":
            # 라벨러가 GUI 첫 화면에서 직접 계정을 만든다. 일반 계정만 만들 수
            # 있다 - 관리자 권한은 관리자가 [계정] 창이나 CLI 로 준다.
            uid = (b.get("user") or "").strip()
            name = (b.get("name") or "").strip()
            pw = b.get("password") or ""
            if not name:
                return h._err("이름을 입력하세요", 400)
            if len(name) > NAME_MAX:
                return h._err(f"이름은 {NAME_MAX}자 이내로 입력하세요", 400)
            try:
                self.auth.set_user(uid, pw, name=name, admin=False, create=True)
            except ValueError as e:
                return h._err(str(e), 400)
            token = self.auth.login(uid, pw)
            print(f"[nas_label] 계정 생성(직접 가입): {uid} ({name})", flush=True)
            return h._json({"me": self.auth.user_for(token)},
                           headers={"Set-Cookie": self._session_cookie(token)})
        token = self._token(h)
        me = self.auth.user_for(token)
        if ep == "me":
            return h._json({"me": me, "local": self._is_local(h)})
        if me is None:
            return h._err("로그인이 필요합니다", 401)
        if ep == "logout":
            self.auth.logout(token)
            return h._json({"ok": True}, headers={
                "Set-Cookie": f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
        uid = me["user"]
        try:
            return self._route(h, method, ep, q, b, me, uid)
        except Conflict as e:
            return h._json({"error": "다른 사용자가 먼저 수정했습니다", "conflict": e.info}, 409)
        except AssignConflict as e:
            who = ", ".join(f"{x}: {cs}" for x, cs in e.info.items())
            return h._json({"error": f"이미 다른 라벨러에게 할당된 청크가 있습니다 ({who})",
                            "assign_conflict": e.info}, 409)
        except KeyError as e:
            return h._err(f"찾을 수 없음: {e.args[0] if e.args else ''}", 404)
        except RuntimeError as e:
            return h._json({"error": str(e), "indexing": True}, 503)
        except (ValueError, AuthError) as e:
            return h._err(str(e), 400)

    def _route(self, h, method, ep, q, b, me, uid):
        if method == "GET":
            if ep == "bootstrap":
                return h._json({"me": me, "schema": self.schema_info(),
                                "human_hazard_timing": True,
                                "datasets": [d.info() for d in self.datasets.values()]})
            if ep == "clips":
                return h._json(self._ds(q).list(q, uid))
            if ep == "clip":
                return h._json(self._ds(q).detail(q.get("uuid", "")))
            if ep == "next":
                ds = self._ds(q)
                scope = q.get("scope") if q.get("scope") in ("mine", "free") else "any"
                u = ds.next_clip(q.get("after") or None, uid, -1 if q.get("dir") == "prev" else 1,
                                 q.get("any") != "1", scope,
                                 "auto" if q.get("kind") == "auto" else "",
                                 ego_only=q.get("ego") == "1")
                return h._json({"uuid": u, "idx": ds.pos.get(u) if u else None})
            if ep == "assignments":
                ds = self._ds(q)
                return h._json(dict(ds.assign_summary(), users=[
                    {"user": k, "name": v.get("name", k), "admin": bool(v.get("admin"))}
                    for k, v in sorted(self.auth.active_users().items())]))
            if ep == "poll":
                return h._json(self._ds(q).poll(int(q.get("since") or 0), uid))
            if ep == "video-info":
                try:
                    duration = self._ds(q).video_duration(q.get("uuid", ""))
                except OSError:
                    return h._err("영상 메타데이터를 읽을 수 없습니다", 422)
                return h._json({"duration": duration})
            if ep == "video":
                ds = self._ds(q)
                ds.require_index()
                u = q.get("uuid", "")
                if u not in ds.pos:
                    return h._err("not found", 404)
                src = ds.source
                if not hasattr(src, "size_of"):          # 로컬 mp4
                    return h._send_file(Path(src.open_video(ds.view, u)))
                return h._stream(lambda: src.open_video(ds.view, u),
                                 src.size_of(ds.view, u), "video/mp4", None)
            if ep == "users" and me["admin"]:
                return h._json({"users": [self.auth.public(k, v)
                                          for k, v in sorted(self.auth.active_users().items())]})
            return h._err("unknown endpoint: " + ep, 404)

        if ep == "save":
            ds = self._ds(b)
            return h._json(ds.save(b.get("uuid", ""), b.get("label") or {}, uid, b.get("base_rev")))
        if ep == "delete":
            return h._json(self._ds(b).delete(b.get("uuid", ""), uid, b.get("base_rev")))
        if ep == "claim":
            ds = self._ds(b)
            if b.get("release"):
                ds.release(b.get("uuid", ""), uid)
            else:
                ds.claim(b.get("uuid", ""), uid)
            return h._json({"claims": ds.active_claims()})
        if ep in ("assign", "assign_auto"):
            if not me["admin"]:
                return h._err("관리자만 분배할 수 있습니다", 403)
            ds, known = self._ds(b), self.auth.active_users()
            if ep == "assign":
                target = (b.get("user") or "").strip() or None
                if target and target not in known:
                    raise ValueError(f"없는 계정: {target}")
                return h._json(ds.assign_chunks(b.get("chunks"), target, uid,
                                                bool(b.get("force"))))
            users = [x for x in (b.get("users") or []) if x]
            unknown = [x for x in users if x not in known]
            if unknown:
                raise ValueError("없는 계정: " + ", ".join(unknown))
            return h._json(ds.auto_assign(users, int(b.get("per_user") or 0), uid))
        if ep == "passwd":
            if not self.auth.check(uid, b.get("old") or ""):
                return h._err("현재 비밀번호가 맞지 않습니다", 400)
            self.auth.set_user(uid, b.get("new") or "")
            return h._json({"ok": True})
        # 계정 관리(관리자): 추가는 라벨러로 만들고, 권한/비밀번호/삭제는 계정
        # 목록의 행마다 따로 부른다.
        if ep in ("useradd", "userpw", "username", "userrole", "userdel"):
            if not me["admin"]:
                return h._err("관리자만 할 수 있습니다", 403)
            target = (b.get("user") or "").strip()
            try:
                if ep == "useradd":
                    self.auth.set_user(target, b.get("password") or "",
                                       name=(b.get("name") or "").strip() or None,
                                       admin=False, create=True)
                elif ep == "userpw":
                    self.auth.set_user(target, b.get("password") or "")
                elif ep == "username":
                    self.auth.set_name(target, b.get("name") or "")
                elif ep == "userrole":
                    self.auth.set_admin(target, bool(b.get("admin")))
                else:
                    self.auth.del_user(target, by=uid)
            except ValueError as e:
                return h._err(str(e), 400)
            print(f"[nas_label] {ep}: {target} by {uid}", flush=True)
            return h._json({"ok": True})
        return h._err("unknown endpoint: " + ep, 404)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _ask_pw() -> str:
    a = getpass.getpass("비밀번호: ")
    if a != getpass.getpass("비밀번호 확인: "):
        sys.exit("비밀번호가 서로 다릅니다")
    return a


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("useradd")
    a.add_argument("user")
    a.add_argument("--name")
    a.add_argument("--admin", action="store_true")
    sub.add_parser("passwd").add_argument("user")
    sub.add_parser("userdel").add_argument("user")
    sub.add_parser("users")
    sub.add_parser("migrate-clips", help="NAS 라벨 이력에서 서버의 클립별 JSON을 생성한다")
    export = sub.add_parser("export-gt", help="현재 NAS 휴먼 라벨을 채점용 JSON으로 내보낸다")
    export.add_argument("dataset")
    export.add_argument("output", type=Path)
    i = sub.add_parser("import")
    i.add_argument("dataset")
    i.add_argument("file")
    i.add_argument("--user", required=True, help="이력에 '가져온 사람'으로 남을 계정")
    i.add_argument("--overwrite", action="store_true",
                   help="이미 라벨된 클립도 덮어쓴다(기본은 건너뜀)")
    args = ap.parse_args()

    if args.cmd in ("migrate-clips", "export-gt"):
        svc = LabelingService(warm=False, include_local=False)
        if args.cmd == "migrate-clips":
            for ds in svc.datasets.values():
                print(f"{ds.id}: 휴먼 {len(ds.labels)}개 · 오토 {len(ds.auto)}개 "
                      f"(미검수 {ds.auto_pending()}개) → {ds.clip_labels_dir}")
        else:
            ds = svc.datasets.get(args.dataset) or sys.exit(f"없는 데이터셋: {args.dataset}")
            if args.output.resolve() == ds.labels_path.resolve():
                sys.exit("과거 실행이 참조하는 labels.json 대신 다른 출력 경로를 지정하세요")
            doc = ds.labels_doc()
            _atomic_write(args.output, json.dumps(doc, ensure_ascii=False, indent=2))
            print(f"{ds.id}: 휴먼 {len(doc['clips'])}개 → {args.output}")
        return

    auth = Auth(STORE)
    try:
        if args.cmd == "useradd":
            auth.set_user(args.user, _ask_pw(), name=args.name, admin=args.admin, create=True)
            print(f"추가: {args.user}{' (관리자)' if args.admin else ''}")
        elif args.cmd == "passwd":
            auth.set_user(args.user, _ask_pw())
            print(f"변경: {args.user}")
        elif args.cmd == "userdel":
            auth.del_user(args.user)
            print(f"삭제: {args.user} (로그인 불가, 이름과 라벨 이력은 남김)")
        elif args.cmd == "users":
            for k, v in sorted(auth.users().items()):
                tag = (f"deleted {v['deleted'][:10]}" if v.get("deleted")
                       else "admin" if v.get("admin") else "")
                print(f"{k:20s} {v.get('name', ''):16s} {tag}")
        elif args.cmd == "import":
            if args.user not in auth.active_users():
                sys.exit(f"없는 계정: {args.user}")
            svc = LabelingService(warm=False)
            ds = svc.datasets.get(args.dataset) or sys.exit(f"없는 데이터셋: {args.dataset}")
            ds._build_index()
            if ds.index_state != "ready":
                sys.exit(ds.index_error)
            data = json.loads(Path(args.file).read_text(encoding="utf-8"))
            clips = data.get("clips", data)
            n = skip = miss = 0
            changed = []
            with ds.label_write():
                for u, lab in clips.items():
                    if u not in ds.pos:
                        miss += 1
                        continue
                    prev = ds.labels.get(u)
                    if prev is not None and not args.overwrite:
                        skip += 1
                        continue
                    new = ds.schema.normalize(lab, lab)
                    if prev is not None and not Schema.diff(prev, new):
                        skip += 1
                        continue
                    ds._record(u, args.user, "create" if prev is None else "update",
                               prev, new, extra={"import": Path(args.file).name})
                    changed.append(u)
                    n += 1
                ds._write_labels(changed)
            print(f"가져옴 {n}건, 건너뜀 {skip}건, 데이터셋에 없음 {miss}건 -> "
                  f"{ds.clip_labels_dir or ds.labels_path}")
            print("떠 있는 GUI 서버는 다음 폴링(수 초) 때 이력을 다시 읽어 반영합니다.")
    except ValueError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
