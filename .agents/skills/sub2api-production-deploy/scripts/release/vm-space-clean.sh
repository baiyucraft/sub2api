#!/usr/bin/env bash
set -Eeuo pipefail

mode=${1:?cleanup mode is required}
required_commands=(awk cut df docker flock git grep mktemp ps rm sort stat timeout tr wc)
if [[ $mode == full-dr-cache ]]; then
  action=${2:?cache cleanup action is required}
  required_bytes=${3:?Full DR required bytes are required}
  required_device=${4:?Full DR filesystem device is required}
  expected_plan=${5:-}
  [[ $required_bytes =~ ^[1-9][0-9]{0,14}$ && $required_device =~ ^[1-9][0-9]{0,18}$ ]]
  (( required_bytes >= 8 * 1024 ** 3 ))
  if [[ $action == dry-run ]]; then
    [[ $# == 4 ]]
  else
    [[ $action == apply && $# == 5 && $expected_plan =~ ^[0-9a-f]{64}$ ]]
  fi
  required_commands+=(curl env python3 readlink sha256sum)
else
  target_commit=${2:?target commit is required}
  compat_version=${3:-}
  explicit_compat_commit=${4:-}
  explicit_compat_image_id=${5:-}
  [[ $mode == dry-run || $mode == apply ]]
  [[ $target_commit =~ ^[0-9a-f]{40}$ ]]
  if [[ -n $compat_version || -n $explicit_compat_commit || -n $explicit_compat_image_id ]]; then
    [[ -n $compat_version && $explicit_compat_commit =~ ^[0-9a-f]{40}$ && $explicit_compat_image_id =~ ^sha256:[0-9a-f]{64}$ ]]
  fi
fi

for command_name in "${required_commands[@]}"; do
  command -v "$command_name" >/dev/null 2>&1 || exit 127
done
gate_root=/opt/sub2api-deploy/release-gates
[[ -d $gate_root && ! -L $gate_root ]]
if [[ $mode == full-dr-cache ]]; then
  lock_path="$gate_root/release.lock"
  canonical_gate_root=$(readlink -e -- "$gate_root")
  [[ $canonical_gate_root == "$gate_root" && -f $lock_path && ! -L $lock_path ]]
  lock_identity=$(stat -Lc '%d:%i' -- "$lock_path")
  exec 9<>"$lock_path"
  flock -n 9
  held_identity=$(stat -Lc '%d:%i' -- /proc/self/fd/9)
  lock_path_identity=$(stat -Lc '%d:%i' -- "$lock_path")
  [[ ! -L $lock_path && $lock_identity == "$held_identity" && $lock_identity == "$lock_path_identity" ]]
else
  exec 9>"$gate_root/release.lock"
  flock -n 9
fi

assert_no_active_build() {
  local processes count
  processes=$(ps -eo comm=,args=) || return 1
  count=$(awk '$1 != "awk" && /docker (build|buildx)|buildctl/ {count++} END {print count+0}' <<<"$processes") || return 1
  [[ $count == 0 ]]
}

build_cache_max_used_space=1gb
build_cache_reserved_space=1gb

if [[ $mode == full-dr-cache ]]; then
  export LC_ALL=C
  socket=/var/run/docker.sock
  [[ -S $socket ]]
  cache_engine() {
    env -u DOCKER_HOST -u DOCKER_CONTEXT -u BUILDX_BUILDER docker --context default "$@"
  }
  endpoint=$(cache_engine context inspect default --format '{{.Endpoints.docker.Host}}')
  [[ $endpoint == "unix://$socket" ]]
  docker_root=$(cache_engine info --format '{{.DockerRootDir}}')
  [[ $docker_root == /var/lib/docker ]]
  cache_paths=(/opt /opt/sub2api-full-recovery-input /var/lib/sub2api-full-recovery-drills "$docker_root"
               "$docker_root/buildkit" /var/lib/containerd "$gate_root")
  cache_filter='private=""'

  cache_filesystem() {
    local path canonical device rows total available size= free= identity=
    for path in "${cache_paths[@]}"; do
      [[ -d $path && ! -L $path ]] || return 1
      canonical=$(readlink -e -- "$path") || return 1
      [[ $canonical == "$path" ]] || return 1
      device=$(stat -Lc '%d' -- "$path") || return 1
      [[ $device == "$required_device" ]] || return 1
      rows=$(df -PB1 -- "$path" | awk 'NR==2 {print $2, $4} END {if (NR != 2) exit 1}') || return 1
      read -r total available <<<"$rows" || return 1
      [[ $total =~ ^[1-9][0-9]{0,14}$ && $available =~ ^(0|[1-9][0-9]{0,14})$ ]] || return 1
      [[ -z $size || $size == "$total" ]] || return 1
      (( available <= total && required_bytes <= total )) || return 1
      size=$total
      if [[ -z $free ]] || (( available < free )); then free=$available; fi
      identity+=$(stat -Lc '%d:%i' -- "$path") || return 1
      identity+=:
    done
    printf '%s %s %s\n' "$size" "$free" "$identity"
  }

  cache_snapshot() {
    local api selected processes
    assert_no_active_build || return 1
    processes=$(ps -eo comm=,args=) || return 1
    awk '$1 ~ /^(docker-buildx|buildctl)(\.exe)?$/ ||
         ($1 == "docker" && /[[:space:]](build|bake)[[:space:]]/) {active=1}
         END {exit active}' <<<"$processes" || return 1
    api=$(curl --disable --noproxy '*' --unix-socket "$socket" --fail --silent --show-error \
      --max-time 90 --max-filesize 8388608 'http://localhost/system/df?type=build-cache') || return 1
    selected=$(cache_engine buildx du --builder default --filter "$cache_filter" --format '{{json .}}') || return 1
    # Buildx formats sizes for display. Use the local engine's exact bytes and
    # verify that the filter matches precisely the same private record IDs.
    printf '%s\0%s' "$api" "$selected" | python3 -I -B -c '
import hashlib
import json
import re
import sys

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

try:
    api, du = sys.stdin.buffer.read().split(b"\0")
    records = json.loads(api)["BuildCache"]
    if isinstance(records, dict):
        records = records["Items"]
    if type(records) is not list:
        raise ValueError()
    seen = set()
    for record in records:
        identifier = record["ID"]
        if (not re.fullmatch(r"[a-z0-9]{1,128}", identifier) or identifier in seen
                or type(record["Shared"]) is not bool or record["InUse"] is not False
                or type(record["Size"]) is not int or not 0 <= record["Size"] < 10**14):
            raise ValueError()
        seen.add(identifier)
    records.sort(key=lambda record: record["ID"])
    private = [record for record in records if not record["Shared"]]
    protected = [record for record in records if record["Shared"]]
    selected = [json.loads(line) for line in du.splitlines()]
    if (any(item["Shared"] is not False or item["Reclaimable"] is not True for item in selected)
            or sorted(item["ID"] for item in selected) != [record["ID"] for record in private]):
        raise ValueError()
    private_bytes = sum(record["Size"] for record in private)
    if private_bytes >= 10**15:
        raise ValueError()
    print(len(records), private_bytes, digest(records), digest(protected))
except (KeyError, ValueError, TypeError, AttributeError):
    sys.exit("unproven Full DR BuildKit cache snapshot")
'
  }

  cache_protected_objects() {
    cache_engine ps --all --quiet --no-trunc | sort -u || return 1
    cache_engine image ls --all --no-trunc --format '{{.ID}} {{.Repository}}:{{.Tag}}' | sort -u || return 1
    cache_engine volume ls --format '{{.Name}}' | sort -u || return 1
  }

  builder=$(cache_engine buildx inspect default | awk -F ': *' '
    /^Name:/ { if ($2 != "default") invalid=1; names++ }
    /^Driver:/ { if ($2 != "docker") invalid=1; drivers++ }
    /^Endpoint:/ { if ($2 != "default") invalid=1; endpoints++ }
    /^Status:/ { if ($2 != "running") invalid=1; statuses++ }
    /^BuildKit version:/ { if ($2 !~ /^v[0-9][0-9.]*$/) invalid=1; version=$2; versions++ }
    END {
      if (invalid || names != 2 || drivers != 1 || endpoints != 1 || statuses != 1 || versions != 1) exit 1
      print version
    }')
  daemon=$(cache_engine info --format '{{.ID}}')
  [[ $daemon =~ ^[A-Za-z0-9:-]{12,128}$ ]]
  socket_identity=$(stat -Lc '%d:%i' -- "$socket")
  cache_before=$(cache_snapshot)
  read -r records_before private_before inventory_before shared_before <<<"$cache_before"
  protected_before=$(cache_protected_objects | sha256sum | cut -d ' ' -f1)
  filesystem_before=$(cache_filesystem)
  read -r filesystem_bytes free_before filesystem_identity <<<"$filesystem_before"
  plan_sha256=$(printf '%s\n' full-dr-cache-v1 "$daemon" "$socket_identity" "$builder" "$required_device" \
    "$required_bytes" "$filesystem_bytes" "$filesystem_identity" "$lock_identity" "$cache_before" \
    "$protected_before" "$cache_filter" \
    "$build_cache_max_used_space" "$build_cache_reserved_space" | sha256sum | cut -d ' ' -f1)

  gc_ready=false
  if (( free_before < required_bytes && private_before > 1000000000 &&
        required_bytes - free_before <= private_before )); then
    gc_ready=true
  fi
  gc_attempted=false
  cache_after=$cache_before
  free_bytes=$free_before
  if [[ $action == apply ]]; then
    [[ $gc_ready == true && $plan_sha256 == "$expected_plan" ]]
    cache_now=$(cache_snapshot)
    socket_now=$(stat -Lc '%d:%i' -- "$socket")
    lock_now=$(stat -Lc '%d:%i' -- "$lock_path")
    filesystem_now=$(cache_filesystem)
    read -r total_now free_before identity_now <<<"$filesystem_now"
    [[ ! -L $lock_path && $lock_now == "$lock_identity" && $socket_now == "$socket_identity" &&
       $total_now == "$filesystem_bytes" && $identity_now == "$filesystem_identity" && $cache_now == "$cache_before" ]]
    (( free_before < required_bytes && required_bytes - free_before <= private_before ))
    # Keep a one-time attempt marker even when the prune result is unknown.
    attempt="$gate_root/.full-dr-cache-$plan_sha256.attempt"
    (umask 077; set -o noclobber; printf '%s\n' "$plan_sha256" > "$attempt")
    timeout --kill-after=10s 300s env -u DOCKER_HOST -u DOCKER_CONTEXT -u BUILDX_BUILDER \
      docker --context default buildx prune --builder default --all --force --filter "$cache_filter" \
      --max-used-space "$build_cache_max_used_space" --reserved-space "$build_cache_reserved_space" >/dev/null
    gc_attempted=true
    socket_now=$(stat -Lc '%d:%i' -- "$socket")
    [[ $socket_now == "$socket_identity" ]]
    cache_after=$(cache_snapshot)
    filesystem_after=$(cache_filesystem)
    read -r total_after free_bytes identity_after <<<"$filesystem_after"
    [[ $total_after == "$filesystem_bytes" && $identity_after == "$filesystem_identity" ]]
    protected_after=$(cache_protected_objects | sha256sum | cut -d ' ' -f1)
    [[ $protected_after == "$protected_before" ]]
  fi
  read -r records_after private_after inventory_after shared_after <<<"$cache_after"
  [[ $shared_after == "$shared_before" ]]
  space_status=insufficient
  if (( free_bytes >= required_bytes )); then space_status=sufficient; fi
  printf 'cleanup_mode=%s\nspace_status=%s\nplan_sha256=%s\n' "$action" "$space_status" "$plan_sha256"
  printf 'filesystem_device=%s\nfilesystem_bytes=%s\nrequired_bytes=%s\nfree_before_bytes=%s\nfree_bytes=%s\n' \
    "$required_device" "$filesystem_bytes" "$required_bytes" "$free_before" "$free_bytes"
  printf 'build_cache_policy=private_lru_maxused_1gb_reserved_1gb\nbuild_cache_gc_ready=%s\nbuild_cache_gc_attempted=%s\n' \
    "$gc_ready" "$gc_attempted"
  printf 'build_cache_records_before=%s\nbuild_cache_records_after=%s\nprivate_logical_before_bytes=%s\nprivate_logical_after_bytes=%s\n' \
    "$records_before" "$records_after" "$private_before" "$private_after"
  printf 'build_cache_snapshot_before_sha256=%s\nbuild_cache_snapshot_after_sha256=%s\n' "$inventory_before" "$inventory_after"
  exit 0
fi

docker info >/dev/null 2>&1

work_dir=$(mktemp -d)
cleanup() {
  rm -rf -- "$work_dir"
}
trap cleanup EXIT

source_dir=/opt/sub2api-src
[[ -d $source_dir && ! -L $source_dir ]]
# Compatibility image protection requires a provable target commit. Bound the
# source synchronization below the caller's 600-second observation budget.
if ! git -C "$source_dir" cat-file -e "$target_commit^{commit}" 2>/dev/null; then
  GIT_TERMINAL_PROMPT=0 timeout --kill-after=10s 300s \
    git -C "$source_dir" fetch origin main >/dev/null 2>&1
fi
git -C "$source_dir" cat-file -e "$target_commit^{commit}" 2>/dev/null
compat_commit=
if [[ -n $explicit_compat_commit ]]; then
  compat_tag="sub2api:baiyu-$compat_version-$explicit_compat_commit"
  compat_image_id=$(docker image inspect -f '{{.Id}}' "$compat_tag")
  [[ $compat_image_id == "$explicit_compat_image_id" ]]
  compat_commit=$explicit_compat_commit
fi
if [[ -z $explicit_compat_commit ]]; then
  compat_merge_commit=$(git -C "$source_dir" rev-list --first-parent --merges -n 1 "$target_commit" 2>/dev/null || true)
  if [[ $compat_merge_commit =~ ^[0-9a-f]{40}$ ]]; then
    candidate_compat_commit=$(git -C "$source_dir" rev-parse "$compat_merge_commit^1" 2>/dev/null || true)
    compat_tag="sub2api:baiyu-0.1.171-baiyu-$candidate_compat_commit"
    if [[ $candidate_compat_commit =~ ^[0-9a-f]{40}$ ]] && docker image inspect "$compat_tag" >/dev/null 2>&1; then
      compat_commit=$candidate_compat_commit
    fi
  fi
fi

is_protected_commit() {
  local commit=$1
  [[ $commit == "$target_commit" || ( -n $compat_commit && $commit == "$compat_commit" ) ]]
}

assert_no_active_build

docker_free_bytes() {
  df -PB1 /var/lib/docker 2>/dev/null | awk 'NR==2{print $4}' || df -PB1 / | awk 'NR==2{print $4}'
}

database_size=$(docker exec sub2api-postgres sh -lc \
  'psql -X -A -t -U "${POSTGRES_USER:-postgres}" -d postgres -c "SELECT pg_database_size('\''sub2api_dev'\'')"' \
  | tr -d '\r')
[[ $database_size =~ ^[0-9]+$ ]]
current_image_id=$(docker inspect -f '{{.Image}}' sub2api-dev)
[[ $current_image_id =~ ^sha256:[0-9a-f]{64}$ ]]
current_image_size=$(docker image inspect -f '{{.Size}}' "$current_image_id" 2>/dev/null || true)
if [[ ! $current_image_size =~ ^[0-9]+$ ]]; then
  current_image_size=$(docker inspect --size -f '{{.SizeRootFs}}' sub2api-dev 2>/dev/null || true)
fi
[[ $current_image_size =~ ^[0-9]+$ && $current_image_size -gt 0 ]]
required_bytes=$((database_size * 2 + current_image_size * 2 + 1073741824))
minimum_free_bytes=$((8 * 1024 * 1024 * 1024))
if (( required_bytes < minimum_free_bytes )); then
  required_bytes=$minimum_free_bytes
fi

list_container_candidates() {
  docker ps -a --no-trunc --filter status=exited --format '{{.ID}}\t{{.Names}}' \
    | awk -F '\t' '$2 ~ /^sub2api-dev-pre/ {print $1}' \
    | LC_ALL=C sort -u
}

container_candidate_logical_bytes() {
  local container_id size total=0
  while IFS= read -r container_id; do
    [[ -n $container_id ]] || continue
    size=$(docker inspect --size -f '{{.SizeRw}}' "$container_id" 2>/dev/null || true)
    [[ $size =~ ^[0-9]+$ ]] || size=0
    total=$((total + size))
  done
  printf '%s\n' "$total"
}

write_referenced_images() {
  local container_ids
  container_ids=$(docker ps -aq --no-trunc) || return 1
  if [[ -n $container_ids ]]; then
    docker inspect -f '{{.Image}}' $container_ids | LC_ALL=C sort -u || return 1
  fi
}

list_image_candidates() {
  local image_id image_size tag valid has_tag tag_text protected_match
  write_referenced_images > "$work_dir/referenced-images" || return 1
  docker image ls --no-trunc --format '{{.ID}}' | LC_ALL=C sort -u > "$work_dir/image-ids" || return 1
  : > "$work_dir/image-candidates" || return 1
  while IFS= read -r image_id; do
    [[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || continue
    protected_match=0
    grep -Fxq "$image_id" "$work_dir/referenced-images" || protected_match=$?
    case $protected_match in
      0) continue ;;
      1) ;;
      *) return "$protected_match" ;;
    esac
    tag_text=$(docker image inspect -f '{{range .RepoTags}}{{println .}}{{end}}' "$image_id" 2>/dev/null) || return 1
    mapfile -t tags <<<"$tag_text" || return 1
    valid=true
    has_tag=false
    for tag in "${tags[@]}"; do
      [[ -n $tag ]] || continue
      has_tag=true
      if [[ ! $tag =~ ^sub2api:.+-([0-9a-f]{40})$ ]] || is_protected_commit "${BASH_REMATCH[1]}"; then
        valid=false
        break
      fi
    done
    [[ $valid == true && $has_tag == true ]] || continue
    image_size=$(docker image inspect -f '{{.Size}}' "$image_id" 2>/dev/null) || return 1
    [[ $image_size =~ ^[0-9]+$ ]] || continue
    printf '%s\t%s\n' "$image_id" "$image_size" >> "$work_dir/image-candidates" || return 1
  done < "$work_dir/image-ids"
  cut -f1 "$work_dir/image-candidates"
}

remove_container_candidates() {
  local container_id name status remaining_ids removed=0 remaining_match
  while IFS= read -r container_id; do
    [[ -n $container_id ]] || continue
    name=$(docker inspect -f '{{.Name}}' "$container_id" 2>/dev/null) || return 1
    status=$(docker inspect -f '{{.State.Status}}' "$container_id" 2>/dev/null) || return 1
    [[ $name =~ ^/sub2api-dev-pre && $status == exited ]] || continue
    docker rm "$container_id" >/dev/null 2>&1 || return 1
    remaining_ids=$(docker ps -aq --no-trunc) || return 1
    remaining_match=0
    grep -Fxq -- "$container_id" <<<"$remaining_ids" || remaining_match=$?
    [[ $remaining_match == 1 ]] || return 1
    removed=$((removed + 1))
  done < "$work_dir/container-candidates"
  printf '%s\n' "$removed"
}

remove_image_candidates() {
  local image_id removed=0 tag valid has_tag tag_text remaining_ids protected_match remaining_match
  list_image_candidates > "$work_dir/apply-image-ids" || return 1
  while IFS= read -r image_id; do
    [[ -n $image_id ]] || continue
    assert_no_active_build || return 1
    tag_text=$(docker image inspect -f '{{range .RepoTags}}{{println .}}{{end}}' "$image_id" 2>/dev/null) || return 1
    mapfile -t tags <<<"$tag_text" || return 1
    valid=true
    has_tag=false
    for tag in "${tags[@]}"; do
      [[ -n $tag ]] || continue
      has_tag=true
      if [[ ! $tag =~ ^sub2api:.+-([0-9a-f]{40})$ ]] || is_protected_commit "${BASH_REMATCH[1]}"; then
        valid=false
        break
      fi
    done
    [[ $valid == true && $has_tag == true ]] || continue
    write_referenced_images > "$work_dir/referenced-images-now" || return 1
    protected_match=0
    grep -Fxq "$image_id" "$work_dir/referenced-images-now" || protected_match=$?
    case $protected_match in
      0) continue ;;
      1) ;;
      *) return "$protected_match" ;;
    esac
    docker image rm "${tags[@]}" >/dev/null 2>&1 || return 1
    remaining_ids=$(docker image ls -a --no-trunc --format '{{.ID}}') || return 1
    remaining_match=0
    grep -Fxq -- "$image_id" <<<"$remaining_ids" || remaining_match=$?
    [[ $remaining_match == 1 ]] || return 1
    removed=$((removed + 1))
  done < "$work_dir/apply-image-ids"
  printf '%s\n' "$removed"
}

list_container_candidates > "$work_dir/container-candidates"
container_candidates=$(awk 'NF {count++} END {print count+0}' "$work_dir/container-candidates")
container_bytes=$(container_candidate_logical_bytes < "$work_dir/container-candidates")
list_image_candidates > "$work_dir/image-candidate-ids"
image_candidates=$(awk 'NF {count++} END {print count+0}' "$work_dir/image-candidate-ids")
image_bytes=$(awk -F '\t' '{total += $2} END {printf "%.0f\n", total+0}' "$work_dir/image-candidates")
removed_containers=0
removed_images=0
build_cache_records=$(docker buildx du --format '{{json .}}' 2>/dev/null | wc -l | tr -d ' ')
[[ $build_cache_records =~ ^[0-9]+$ ]]
build_cache_gc_attempted=false

if [[ $mode == apply ]]; then
  removed_containers=$(remove_container_candidates)
  removed_images=$(remove_image_candidates)
  free_after_images=$(docker_free_bytes)
  if (( free_after_images <= required_bytes )) && (( build_cache_records > 0 )); then
    assert_no_active_build
    docker buildx prune --all --force \
      --max-used-space "$build_cache_max_used_space" \
      --reserved-space "$build_cache_reserved_space" >/dev/null 2>&1
    build_cache_gc_attempted=true
  fi
fi

free_bytes=$(docker_free_bytes)
[[ $free_bytes =~ ^[0-9]+$ ]]
if (( free_bytes > required_bytes )); then
  space_status=sufficient
else
  space_status=insufficient
fi

printf 'cleanup_mode=%s\n' "$mode"
printf 'space_status=%s\n' "$space_status"
printf 'free_bytes=%s\n' "$free_bytes"
printf 'required_bytes=%s\n' "$required_bytes"
printf 'container_candidates=%s\n' "$container_candidates"
printf 'container_candidate_logical_bytes=%s\n' "$container_bytes"
printf 'image_candidates=%s\n' "$image_candidates"
printf 'image_candidate_logical_bytes=%s\n' "$image_bytes"
printf 'removed_containers=%s\n' "$removed_containers"
printf 'removed_images=%s\n' "$removed_images"
printf 'build_cache_policy=%s\n' "all_lru_maxused_${build_cache_max_used_space}_reserved_${build_cache_reserved_space}"
printf 'build_cache_records=%s\n' "$build_cache_records"
printf 'build_cache_gc_attempted=%s\n' "$build_cache_gc_attempted"
