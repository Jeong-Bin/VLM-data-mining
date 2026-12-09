# edge-case 마이닝 GUI - 클라이언트 접속 패키지

다른 PC에서 GUI 화면에 원격 접속하기 위한 원클릭 실행파일.
SSH 터널을 쓰므로 서버 포트를 사내망에 노출하지 않는다.

## 배포 방법

이 `client/` 폴더만 사용자 PC로 복사하면 된다. (USB, 사내 공유폴더, 메일 등)

### 버전

버전은 **`VERSION` 파일 한 곳에만** 적는다. 다른 곳에 버전을 적지 않는다.

- 실행 화면 첫 줄(`edge-case GUI client v1.0.2`)은 이 파일을 읽어 찍는다.
- 서버는 자기 `client/VERSION` 과 비교해, 라벨러의 접속 파일이 옛 버전이면
  "관리자에게 새 접속 파일을 받으세요" 라고 알린다. 접속은 그대로 된다.
- 폴더 이름은 항상 `client/` 로 둔다. 접속 파일이 서버의
  `<REMOTE_DIR>/client/gui-doctor.sh` 를 부르므로, 폴더 이름을 바꾸면 모든 PC 에서 접속이 끊긴다.

접속 파일을 고쳐 다시 나눠 줄 때 (서버에서):

```bash
cd /home/etri/workplace/VLM-data-mining
echo -n 1.0.2 > client/VERSION                                  # 1. 버전 올리기
python3 -m zipfile -c ~/client-$(cat client/VERSION).zip client/  # 2. 배포 파일 만들기
```

| 운영체제 | 실행파일 |
|---|---|
| Windows | `GUI-접속.bat` 더블클릭 (같은 폴더의 `gui-tunnel.ps1` 이 필요하다) |
| Linux / macOS | `./gui-connect.sh` 실행 |

## 사전 준비 (사용자 PC에서 최초 1회)

1. **SSH 클라이언트**
   - Windows 10 1809 이상: 설정 → 앱 → 선택적 기능 → **OpenSSH 클라이언트** 설치
                           또는 윈도우 검색창에 선택적 기능 검색
   - Linux / macOS: 이미 있음

2. **서버 접속 권한** — 아래 둘 중 하나
   - 비밀번호: 실행할 때마다 서버(`etri@10.254.82.152`) 비밀번호를 2번 입력 (기동 확인 1회 + 터널 1회)
   - SSH 키(권장, 비밀번호 없이 접속) — 아래 "SSH 키 등록" 참고

3. **사내망 / VPN** 연결 상태여야 한다.

## [필수!] SSH 키 등록 (PC마다 최초 1회)

키를 등록하면 GUI를 열 때마다 **서버**(`etri@10.254.82.152`, SSH 포트 **22**)의 비밀번호를
넣지 않아도 된다. 등록할 때 한 번만 서버 비밀번호를 입력한다.

- NAS 비밀번호나 GUI 로그인 계정과는 상관없다. GUI 로그인(아이디/비밀번호)은 키를 등록해도 그대로 한다.
- **108·103 서버에 키를 등록했던 PC도 152 서버에는 다시 등록해야 한다.** 등록 기록은 서버마다 따로 있다.
  이미 키가 있는 PC는 아래 1번(`ssh-keygen`)을 건너뛰고 2번(등록)만 하면 된다.

### Windows — PowerShell (권장)

```powershell
# 1. 키 만들기 - 질문 3개 전부 엔터
#    "id_ed25519 already exists" 가 나오면 이미 키가 있는 것이니 n 을 누르고 2번으로
ssh-keygen -t ed25519

# 2. 공개키를 서버에 등록 (서버 비밀번호 1회 입력)
Get-Content "$env:USERPROFILE\.ssh\id_ed25519.pub" | ssh -p 22 etri@10.254.82.152 "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
```

처음 접속하면 `Are you sure you want to continue connecting (yes/no)?` 가 나온다 — `yes` 를 입력한다.

### Windows — 명령 프롬프트(cmd)

```cmd
ssh-keygen -t ed25519

type %USERPROFILE%\.ssh\id_ed25519.pub | ssh -p 22 etri@10.254.82.152 "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
```

### Linux / macOS — 터미널

```bash
ssh-keygen -t ed25519                      # 질문 3개 전부 엔터
ssh-copy-id -p 22 etri@10.254.82.152       # 서버 비밀번호 1회 입력
```

### 확인

비밀번호를 묻지 않고 `key-ok` 가 나오면 성공이다.

```
ssh -p 22 etri@10.254.82.152 "echo key-ok"
```

비밀번호를 여전히 묻는다면 2번(등록)이 안 된 것이다. 2번을 다시 실행한다
(여러 번 실행해도 문제없다).

## 동작

실행하면 자동으로:

1. SSH 로 서버에 붙어 `client/gui-doctor.sh` 를 돌린다 — GUI 가 **HTTP 로
   응답하는지** 확인하고, 죽어 있으면 되살리며, 못 살리면 원인을 터미널에
   찍고 멈춘다. NAS 마운트 여부도 함께 알려준다
2. `로컬 8000` → `서버 127.0.0.1:8000` 터널을 연다
3. 브라우저로 `http://127.0.0.1:8000` 을 연다

1번이 실패하면 **브라우저를 열지 않는다** — 빈 페이지를 띄워 놓고 원인을
알 수 없던 예전 동작을 없앴다. 생사 판정에 프로세스 유무(`pgrep`)를 쓰지
않는 이유는 `gui-doctor.sh` 주석에 적어 두었다.

창은 하나만 뜬다. 아무 키를 누르든 X 로 닫든, 터널도 함께 끊긴다
(숨은 감시 프로세스가 창의 수명을 지켜본다). 서버의 GUI 프로세스는 계속
살아 있어서, 여러 사람이 각자 터널로 **같은 화면을 동시에** 볼 수 있다.

브라우저 창을 닫는 것만으로는 터널이 끊기지 않는다 - 터미널 창을 닫아야
한다. 반대로 터미널을 닫으면 브라우저의 페이지는 접속이 끊긴다.

로컬 8000 포트가 이미 쓰이는 중이면 8001, 8002... 로 자동으로 옮긴다.

## 설정 바꾸기

기본값은 스크립트 상단에 있다. 서버가 다른 곳으로 옮겨지면 관리자가 새 값으로 고친
`client/` 폴더를 다시 나눠 준다. 서버 쪽 절차는 `docs/서버 이전 가이드.md`의
"6. 라벨러 PC 접속 설정 바꾸기"에 있다.

| 항목 | 기본값 |
|---|---|
| 서버 | `etri@10.254.82.152` |
| 서버의 코드 위치 | `/home/etri/workplace/VLM-data-mining` (`REMOTE_DIR`) |
| SSH 포트 | `22` (92.108 서버는 1024) |
| GUI 포트 | `8000` |
| 영상 소스 | `nas` (NAS 청크 zip. `local` 로 바꾸면 서버의 pav_sample) |

인자로도 덮어쓸 수 있다:

```
GUI-접속.bat 10.254.82.152 8080 22      # 서버 로컬포트 ssh포트
GUI-접속.bat 10.254.82.152 8080 22 8001 # + 서버포트(서버 8000 이 막혔을 때)
./gui-connect.sh 10.254.82.152 8080
SERVER=other-host SSH_PORT=22 ./gui-connect.sh
RPORT=8001 ./gui-connect.sh               # 서버 포트만 바꾸기
```

## 문제 해결

**`[2/3] 터널 여는 중` 에서 멈추거나 "터널 확인 실패" 가 뜬다 (Windows)**
→ SSH 키 없이 비밀번호로 접속하는 PC 에서 예전 `GUI-접속.bat` 을 쓰면 생긴다.
터널이 숨은 창에서 떠서 비밀번호를 넣을 곳이 없었다. 새 `GUI-접속.bat` 으로
바꾸면 이 창에서 비밀번호를 한 번 더 묻는다. 가장 좋은 해결은 위
"SSH 키 등록" 을 한 번 해 두는 것이다.

**`Connection refused`**
→ SSH 포트 확인. 이 서버(10.254.82.152)의 sshd 는 **22** 를 쓴다 (예전 92.108 서버는 1024).

**`Permission denied (publickey,password)`**
→ 위 "사전 준비 2" 의 키 등록이 안 된 것. 또는 비밀번호 오타.

**브라우저는 열렸는데 화면이 안 뜬다**
→ 이제는 이 상황이 거의 생기지 않는다. 실행파일이 서버의
`client/gui-doctor.sh` 를 불러 **HTTP 응답으로** GUI 생사를 확인하고,
죽어 있으면 되살린 뒤 결과를 터미널에 찍는다. 되살리지 못하면
`gui.log` 마지막 20줄과 함께 원인을 보여주고 **브라우저를 열지 않는다**.

그래도 화면이 비면 터미널에 찍힌 내용을 먼저 읽는다. 직접 볼 때는:
```
ssh -p 22 etri@10.254.82.152 "tail -30 /home/etri/workplace/VLM-data-mining/gui.log"
```

**터미널에 "NAS 가 마운트되어 있지 않습니다" 가 뜬다**
→ GUI 는 정상이고 NAS 만 빠진 상태(서버 재부팅 후 흔함). NAS 탭이 비어 보인다.
터미널에 찍힌 `bash .../client/nas-mount.sh` 를 **서버에서** 실행한 뒤,
실행파일을 다시 돌려 GUI 를 재시작한다(시작 시점에 NAS 인덱스를 읽는다).

**터미널에 "포트 8000 를 다른 프로그램이 쓰고 있습니다" 가 뜬다**
→ 서버의 8000 을 GUI 아닌 다른 프로세스가 점유했다. 그 프로세스를 끄거나,
서버 포트를 바꿔 띄운다:
```
GUI-접속.bat 10.254.82.152 8000 22 8001     # 4번째 인자 = 서버 포트
RPORT=8001 ./gui-connect.sh
```

**서버 GUI 를 재시작하고 싶다**
```
ssh -p 22 etri@10.254.82.152 "pkill -f gui_server.py"
```
그다음 실행파일을 다시 돌리면 새로 뜬다.

**서버 재부팅 후에는 항상 NAS 마운트 새로 실행하기** (서버에서, `sudo` 없이)

이 서버는 SMB(445) 포트가 막혀 있어 `mount -t cifs` 는 안 된다. sshfs(NAS SSH 포트 2022)를 쓴다.

```bash
# 1. NAS 마운트 (비밀번호 입력 없음 - SSH 키 ~/.ssh/id_nas 로 로그인)
cd /home/etri/workplace/VLM-data-mining
bash client/nas-mount.sh

# 2. GUI 서버 실행
cd /home/etri/workplace/VLM-data-mining
PYBIN=~/miniforge3/envs/vlm/bin/python3
setsid nohup $PYBIN gui_server.py --port 8000 --data nas >> gui.log 2>&1 &
```

- 키로 로그인하고 `reconnect` 를 켜 두어, 연결이 끊겨도 다음 파일 접근 때 저절로 다시 붙는다.
  비밀번호 시도는 막아 두었다. 예전 비밀번호 마운트는 `reconnect` 가 비밀번호 없이 재접속하다
  실패를 쌓아 NAS 자동 차단에 걸렸다(2026-12-02, 12-07).
- `ls /mnt/nas` 가 `Input/output error` → 마운트가 끊긴 것. 1번을 다시 실행하면 풀고 다시 붙인다.
- `Connection reset by peer` → NAS 가 서버 IP 를 차단한 것.
  NAS 관리자 페이지 → 제어판 → 보안 → 자동 차단 / 방화벽에서 10.254.82.152 를 해제·허용한다.
- `Permission denied (publickey,password)` → NAS 쪽 키 등록이나 권한 문제.
  NAS 의 `/var/services/homes/E2E_DATA/.ssh` 는 700, `authorized_keys` 는 600, 소유자 E2E_DATA 여야 한다.

## 보안 메모

GUI 서버는 **인증이 없고**, `POST /api/job` 이 서버에서 학습/추론 셸 스크립트를
실행한다. 그래서 `gui_server.py` 는 기본값인 `127.0.0.1` 에만 바인딩하고,
접근은 SSH 터널로만 열어 둔다 — 접속 권한 = SSH 계정 권한.

`--host 0.0.0.0` 으로 직접 노출하면 포트에 닿는 누구나 GPU 작업을 띄우고
라벨을 수정할 수 있으므로 쓰지 않는다.


## 아이디 찾기, 비밀번호 재설정
**아이디 찾기**
cd /home/etri/workplace/VLM-data-mining
/home/etri/miniforge3/envs/vlm/bin/python3 nas_labeling.py users

**비밀번호 재설정**
/home/etri/miniforge3/envs/vlm/bin/python3 nas_labeling.py passwd hjb
