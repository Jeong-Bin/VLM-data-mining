#!/usr/bin/env bash
# NAS(OPEN_DATASET)를 /mnt/nas 에 sshfs 로 마운트한다. 서버에서 sudo 없이 실행.
#
#   bash client/nas-mount.sh
#
# - 비밀번호 대신 SSH 키(~/.ssh/id_nas)로 로그인한다. 공개키는 NAS 의 E2E_DATA 홈
#   (.ssh/authorized_keys)에 등록되어 있다(2026-12-07).
# - reconnect: 연결이 끊겨도 다음 파일 접근 때 키로 다시 붙는다.
# - 비밀번호 시도는 막는다(PasswordAuthentication=no, BatchMode=yes). 예전에는 비밀번호
#   마운트의 reconnect 가 비밀번호 없이 재접속하다 실패를 쌓아 NAS 자동 차단에
#   걸렸다. 키가 안 되면 실패 1번으로 끝난다.
# - 이미 붙어 있으면 아무것도 하지 않고, 끊긴 마운트(Input/output error)는 풀고 다시 붙인다.
# - 마운트한 뒤 GUI 를 재시작해야 NAS 탭 데이터가 보인다(시작 시점에 인덱스를 읽는다).
set -u

MNT=/mnt/nas
REMOTE="E2E_DATA@10.254.92.171:OPEN_DATASET"
KEY="$HOME/.ssh/id_nas"
CHECK="$MNT/NVIDIA_DATASET/20260901/camera"

if mount | grep -q " on $MNT type fuse.sshfs"; then
  if timeout 20 ls "$CHECK" >/dev/null 2>&1; then
    echo "[nas] 이미 마운트되어 있음: $MNT"
    exit 0
  fi
  echo "[nas] 끊긴 마운트를 해제합니다."
  fusermount -uz "$MNT"
fi

[ -f "$KEY" ] || { echo "[nas] 키가 없습니다: $KEY"; exit 1; }

sshfs -p 2022 "$REMOTE" "$MNT" -o "IdentityFile=$KEY,IdentitiesOnly=yes,\
PasswordAuthentication=no,KbdInteractiveAuthentication=no,BatchMode=yes,\
reconnect,ServerAliveInterval=15,ServerAliveCountMax=3,cache=yes,kernel_cache" || {
  echo "[nas] 마운트 실패."
  echo "  - 'Connection reset by peer': NAS 가 이 서버 IP 를 차단함"
  echo "    (NAS 제어판 > 보안 > 자동 차단에서 해제, 허용 목록 확인)"
  echo "  - 'Permission denied (publickey...)': NAS 의 키 등록/권한 문제"
  echo "    (E2E_DATA 홈 .ssh 700, authorized_keys 600 인지)"
  exit 1
}

if timeout 20 ls "$CHECK" >/dev/null 2>&1; then
  echo "[nas] 마운트됨: $MNT"
  echo "[nas] GUI 가 떠 있었다면 재시작해야 NAS 데이터가 보입니다."
else
  echo "[nas] 마운트는 됐지만 $CHECK 가 보이지 않습니다."
  exit 1
fi
