#!/usr/bin/env bash

backup_upload_validate() {
  : "${BACKUP_UPLOAD_HOST:?BACKUP_UPLOAD_HOST is required}"
  : "${BACKUP_UPLOAD_USER:?BACKUP_UPLOAD_USER is required}"
  : "${BACKUP_UPLOAD_KEY:?BACKUP_UPLOAD_KEY is required}"
  : "${BACKUP_UPLOAD_PORT:?BACKUP_UPLOAD_PORT is required}"
  [[ $BACKUP_UPLOAD_HOST =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ || $BACKUP_UPLOAD_HOST =~ ^[A-Fa-f0-9:]+$ || $BACKUP_UPLOAD_HOST =~ ^\[[A-Fa-f0-9:]+\]$ ]] || return 1
  [[ $BACKUP_UPLOAD_USER =~ ^[A-Za-z_][A-Za-z0-9_-]{0,31}$ ]] || return 1
  [[ $BACKUP_UPLOAD_KEY == /* && $BACKUP_UPLOAD_KEY != *$'\n'* && $BACKUP_UPLOAD_KEY != *$'\r'* ]] || return 1
  [[ $BACKUP_UPLOAD_PORT =~ ^[0-9]{1,5}$ ]] || return 1
  (( 10#$BACKUP_UPLOAD_PORT >= 1 && 10#$BACKUP_UPLOAD_PORT <= 65535 ))
}

backup_upload_budget() {
  [[ ${RELEASE_MINIMUM_FREE_BYTES:-} =~ ^[1-9][0-9]{0,17}$ ]] || return 1
  [[ ${RELEASE_NEXT_DAILY_BYTES:-} =~ ^[1-9][0-9]{0,17}$ ]] || return 1
  (( RELEASE_MINIMUM_FREE_BYTES >= 5905580032 && RELEASE_NEXT_DAILY_BYTES >= $1 ))
}

backup_upload_init() {
  backup_upload_validate || return 1
  # backup.sh calls this before creating a snapshot or encrypting anything.
  if [[ ${RELEASE_DIR+x} || ${BACKUP_ATTEMPT_ID+x} ]]; then
    [[ -n ${RELEASE_DIR:-} ]] || return 1
    local release=${RELEASE_DIR##*/}
    local helper_sha256=8a32becd90172d17b8911d518986600d9e49ed8f46b92f832076d09f3754b07e
    [[ $RELEASE_DIR == "/opt/sub2api/releases/$release" ]] || return 1
    [[ $release =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]{1,18}-[0-9a-f]{8}$ ]] || return 1
    [[ ${BACKUP_ATTEMPT_ID:-} == "$release"-[123] ]] || return 1
    backup_upload_budget 0 || return 1
    backup_upload_release_request "check release-v2 $release $RELEASE_MINIMUM_FREE_BYTES $RELEASE_NEXT_DAILY_BYTES" \
      "READY release-v2 $release $helper_sha256" </dev/null || return $?
  fi
}

backup_upload_release_request() (
  set -o pipefail
  # The caller recomputes this from one monotonic deadline, including retries.
  local seconds=${RELEASE_TRANSFER_TIMEOUT_SECONDS:-}
  local -a status
  [[ $seconds =~ ^[1-9][0-9]{0,3}$ ]] && (( seconds <= 2400 )) || return 1
  # Bound the local ssh process group, without extending the caller's budget.
  if timeout --signal=KILL "${seconds}s" ssh -T -i "$BACKUP_UPLOAD_KEY" -p "$BACKUP_UPLOAD_PORT" \
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o LogLevel=ERROR \
    -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    "${BACKUP_UPLOAD_USER}@${BACKUP_UPLOAD_HOST}" "$1" 2>/dev/null |
    cmp -s - <(printf '%s\n' "$2"); then
    return 0
  else
    # An absent or incomplete reply also fails cmp. Preserve the timer's status.
    status=("${PIPESTATUS[@]}")
    printf 'release-v2 request rejected\n' >&2
    case "${status[0]}" in
      124|137) return "${status[0]}" ;;
      *) return 1 ;;
    esac
  fi
)

backup_upload_send_release() {
  [[ $# == 4 ]] || return 1
  backup_upload_validate || return 1
  local name=$1 digest=$2 size=$3 release=$4
  [[ $name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ && $digest =~ ^[0-9a-f]{64}$ ]] || return 1
  [[ $size =~ ^[1-9][0-9]{0,17}$ && $release =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]{1,18}-[0-9a-f]{8}$ ]] || return 1
  [[ ${RELEASE_DIR:-} == "/opt/sub2api/releases/$release" ]] || return 1
  backup_upload_budget "$size" || return 1
  backup_upload_release_request "upload release-v2 $release $name $digest $size $RELEASE_MINIMUM_FREE_BYTES $RELEASE_NEXT_DAILY_BYTES" \
    "OK $name $digest" || return $?
  printf 'OK %s %s\n' "$name" "$digest"
}

backup_upload_send() {
  local artifact=${1:?artifact is required}
  local digest=${2:?digest is required}
  [[ $artifact =~ ^[A-Za-z0-9._-]{1,200}$ ]]
  [[ $digest =~ ^[0-9a-f]{64}$ ]]
  ssh -i "$BACKUP_UPLOAD_KEY" -p "$BACKUP_UPLOAD_PORT" \
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o LogLevel=ERROR \
    "${BACKUP_UPLOAD_USER}@${BACKUP_UPLOAD_HOST}" "upload daily $artifact $digest" 2>/dev/null
}
