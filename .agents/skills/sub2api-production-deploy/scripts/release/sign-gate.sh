#!/usr/bin/env bash
set -Eeuo pipefail

gate=${1:?gate path is required}
signature=${2:?signature path is required}
private_key=/opt/sub2api-release-signer/vm-gate-ed25519.pem
# Legacy Gate v1 profile allowlist retained for audit/recovery assets:
# (182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255)
{
  required_query_1=$(id -u)
  [[ ${required_query_1} == 0 ]]
}
unit_lock=${SUB2API_UNIT_LOCK_PATH:-/usr/local/libexec/.sub2api-release-unit.lock}
if [[ ${SUB2API_HELPER_TEST_MODE:-false} == true ]]; then
  lock_parent=${unit_lock%/*}
  [[ $lock_parent =~ ^/opt/sub2api-deploy/release-input/[A-Za-z0-9]+([.-][A-Za-z0-9]+)*/libexec$ ]]
  {
    required_query_2=$(realpath -e -- "$lock_parent") || exit $?
    required_query_3=$(stat -c '%U:%G:%a' "$lock_parent") || exit $?
    [[ -d $lock_parent && ! -L $lock_parent && ${required_query_2} == "$lock_parent" && ${required_query_3} == root:root:700 ]]
  }
else
  [[ $unit_lock == /usr/local/libexec/.sub2api-release-unit.lock ]]
fi
{
  required_query_4=$(stat -c '%U:%G:%a:%h' "$unit_lock")
  [[ -f $unit_lock && ! -L $unit_lock && ${required_query_4} == root:root:600:1 ]]
}
exec 8<>"$unit_lock"
{
  required_query_5=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8)
  [[ ${required_query_5} == root:root:600:1 ]]
}
flock -s 8
configured_profile=false
if [[ $gate =~ ^/opt/sub2api-deploy/release-gates/(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286)-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}/output/gate\.json$ ]]; then
  :
elif [[ $gate =~ ^/opt/sub2api-deploy/release-gates/([1-9][0-9]{2,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}/output/gate\.json$ ]] && (( BASH_REMATCH[1] > 286 )); then
  configured_profile=true
else
  exit 1
fi
gate_release_dir=${gate%/output/gate.json}
gate_release_id=${gate_release_dir##*/}
gate_profile=${gate_release_id%%-*}
if [[ $configured_profile == true ]]; then
  gate_output_dir=${gate%/gate.json}
  # The validator writes this receipt after checking the committed contract and
  # completing its Gate. Only root may write either input to the signing step.
  authorization="$gate_release_dir/gate-contract-authorization"
  for directory in "$gate_release_dir" "$gate_output_dir"; do
    [[ -d $directory && ! -L $directory ]]
    directory_identity=$(stat -c '%u:%g:%a' "$directory")
    [[ $directory_identity == 0:0:700 ]]
  done
  for path in "$gate" "$authorization"; do
    [[ -f $path && ! -L $path ]]
    canonical_path=$(realpath -e -- "$path")
    file_identity=$(stat -c '%u:%g:%a:%h' "$path")
    [[ $canonical_path == "$path" && $file_identity == 0:0:400:1 ]]
  done
  gate_digest=$(sha256sum "$gate")
  authorization_digest=$(cat "$authorization")
  [[ $authorization_digest =~ ^[0-9a-f]{64}$ && ${gate_digest%% *} == "$authorization_digest" ]]
  jq -es --arg release_id "$gate_release_id" --arg profile "$gate_profile" '
    length == 1 and (.[0] |
      .gate_version == 2 and .profile_id == ($profile | tonumber) and
      .manifest.schema == 2 and .manifest.profile == $profile and .manifest.release_id == $release_id and
      (.manifest.profile_contract_sha256 | type == "string" and test("\\A[0-9a-f]{64}\\z")) and
      (.manifest.commit_sha | type == "string" and test("\\A[0-9a-f]{40}\\z")) and
      (.manifest.commit_sha[0:12] as $prefix | $release_id | startswith($profile + "-" + $prefix + "-")))
  ' "$gate" >/dev/null
  if (( gate_profile >= 297 )); then
    jq -e '
      def vm_uint: type == "number" and . >= 0 and . < 9007199254740992 and floor == . and (tostring | test("\\A[0-9]+\\z"));
      def docker_time: [(.[0:19]+"Z" | fromdateiso8601), ((.[20:-1]+"000000000")[0:9] | tonumber)];
      .manifest as $manifest | .evidence as $proof |
      if $manifest.deployment_mode == "downtime" then
        ($manifest | has("online_migration") | not) and
        ($proof | (has("online_migration") or has("dual_instance_peak") or has("bluegreen_drill")) | not)
      else
        $proof.bluegreen_drill as $drill | $drill.binding as $bind |
        $drill.measurements as $metrics | $proof.dual_instance_peak as $peak |
        def wall($ms): ($ms - $metrics.activated_ms) as $elapsed |
          [$metrics.activated_epoch + ($elapsed/1000 | floor), ($elapsed%1000)*1000000];
        ($drill.ledger | map({key:.phase,value:.}) | from_entries) as $phases |
        ($proof.migration_evidence.pending != []) as $pending |
        ([$manifest.created_at,$manifest.expires_at,$manifest.online_migration.schema] | all(vm_uint and . > 0)) and
        $manifest.online_migration.schema == 1 and
        (all(($drill,$peak) | .. | scalars; type == "string" or vm_uint)) and
        ($bind | keys == (["schema","deployment_mode","release_id","commit_sha","old_image_id","candidate_image_id",
          "runner_sha256","assets_sha256","migration_sha256","manifest_sha256","completed_prefix"] | sort)) and
        ($drill | keys == ["binding","images","ledger","lifecycle","measurements","scenarios"]) and
        ($metrics | keys == (["sse_seconds","ws_seconds","http2_seconds","http2_requests","requests","usage_rows","dedup_rows",
          "actual_cost_e8","balance_delta_e8","concurrent_writes","midnight_epoch","activated_epoch","completed_ms","completed_epoch",
          "apply_start_ms","apply_end_ms","launch_ms","switch_ms","switched_ms","interrupted_ms","drained_ms","activated_ms",
          "launch_epoch","old_exit_epoch","expiry_epoch","expiry_updates","restarted_ms","rollover_epoch","rollover_updates"] +
          (if $pending then ["write_start_ms","write_end_ms"] else [] end) | sort)) and
        ($drill.lifecycle | keys == (["boot_before","boot_after","old_restarts","replay","promoted_stop",
          "candidate_container_id","postgres_container_id","redis_container_id"] +
          (if $bind.completed_prefix != [] and $pending then ["successor"] else [] end) | sort)) and
        (has("isolated_only") or has("isolated_snapshot") or has("isolated_fixture") | not) and
        $manifest.deployment_mode == "blue-green" and $bind.deployment_mode == "blue-green" and
        ($manifest.recovery_gate.mode == "specialized" or $manifest.recovery_gate.mode == "full") and
        $bind.schema == 1 and $bind.commit_sha == $manifest.commit_sha and $bind.release_id == $manifest.release_id and
        $bind.runner_sha256 == $manifest.runner_sha256 and
        ([$bind.assets_sha256, $bind.runner_sha256, $bind.migration_sha256, $bind.manifest_sha256] |
          all(.[]; type == "string" and test("\\A[0-9a-f]{64}\\z"))) and
        $bind.old_image_id == $manifest.production_current_image_id and $bind.old_image_id == $proof.production_current_image_id and
        $bind.candidate_image_id == $proof.candidate_image_id and $bind.candidate_image_id != $bind.old_image_id and
        ($proof.online_migration | del(.completed_prefix)) == {old_image_id:$bind.old_image_id,candidate_image_id:$bind.candidate_image_id,
          old_read_write_verified:true,candidate_read_write_verified:true,rollback_read_write_verified:true,concurrent_writes_verified:true} and
        $proof.migration_evidence.existing_checksums_verified == true and
        ($bind.completed_prefix | type == "array") and ($proof.migration_evidence.pending | type == "array") and
        (if ($proof.online_migration | has("completed_prefix")) then
           ($proof.online_migration.completed_prefix | type == "array" and length > 0 and . == $bind.completed_prefix)
         else $bind.completed_prefix == [] end) and
        ($manifest.online_migration.steps | map({filename,checksum})) == ($bind.completed_prefix + $proof.migration_evidence.pending) and
        $drill.scenarios == ["online_failure_recovery","old_read_write","concurrent_writes","online_apply",
          "no_migration_replay","candidate_read_write","http2","sse","websocket","timeout_resume",
          "rollback_read_write","midnight_handoff","container_restart","reverse_release","blue_green_to_downtime",
          "downtime_to_blue_green","billing"] and
        ($drill.images | keys == ["nginx","postgres","python","redis"] and ([.[]] | unique | length == 4) and
          all(.[]; type == "string" and test("\\Asha256:[0-9a-f]{64}\\z"))) and
        ($drill.ledger | type == "array" and (map(.request_id) | unique | length) == length and
          (map(select(.phase != "concurrent") | .phase) | sort) == (["old","armed","lock","sse","ws","http2","before_h2",
            "candidate","after_h2","hot","rollback","rollback_restart","handoff","activated","replay","restarted","reverse","reverse_active",
            "downtime","forward","forward_active"] + (if $bind.completed_prefix==[] then [] else ["prefix"] end) | sort) and
          all(.[]; keys == ["cost_e8","deltas","end_ms","max_gap_ms","phase","request_id","seen_ms","start_ms"] and
            .start_ms > 0 and .start_ms <= .end_ms and .end_ms <= .seen_ms and .seen_ms <= $metrics.completed_ms and
            .cost_e8 == 1750000 and .deltas > 0 and .max_gap_ms >= 0 and .max_gap_ms <= 35000 and
            ([.cost_e8,.start_ms,.end_ms,.seen_ms,.max_gap_ms,.deltas] | all(type=="number" and floor==.)) and
            (if .phase == "ws" then .request_id | test("\\Aresp_[a-f0-9]{32}\\z") else
              .request_id | test("\\Aclient:[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}\\z") end)) and
          all(.[] | select(.phase == "ws" or .phase == "http2" or .phase == "sse");
            .start_ms >= $peak.first_sample_ms and .start_ms < $metrics.switch_ms and .end_ms > $metrics.interrupted_ms and
            .end_ms <= $metrics.drained_ms and .seen_ms <= $phases.rollback.start_ms and
            .deltas >= 360 and (.deltas+1)*.max_gap_ms >= .end_ms-.start_ms and
            ((.end_ms-.start_ms)/1000 | floor) == $metrics[.phase+"_seconds"])) and
        ($drill.lifecycle.promoted_stop | .interrupted_exit==75 and .stale_exit==73 and .instance==($manifest.release_id+"-candidate") and
          keys==["container_id","exit","instance","intent","interrupted_exit","stale_exit","stale_generation"] and
          (.container_id | type=="string" and test("\\A[a-f0-9]{64}\\z")) and
          ([.stale_generation,.intent,.exit] | all(type=="string")) and
          ((.stale_generation | split(" ")) as $stale | (.intent | split(" ")) as $generation | (.exit | split(" ")) as $observed |
            $stale==[.container_id,$bind.old_image_id,$stale[2]] and $stale[2]!=$generation[2] and
            $generation==[.container_id,$bind.old_image_id,$observed[1]] and
            $observed==[.container_id,$generation[2],$observed[2],"exited","0"] and
            ([$stale[2],$observed[1],$observed[2]] | all(type=="string" and test("\\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]{1,9})?Z\\z"))))) and
        (try ([$drill.lifecycle.promoted_stop | (.stale_generation | split(" ")[2]), (.exit | split(" ")[1:3][])] |
          map(docker_time) |
          .[0] >= wall($phases.restarted.seen_ms) and .[0] < wall($phases.reverse.start_ms + 1000) and
          .[1] >= wall($phases.reverse_active.seen_ms) and .[2] < wall($phases.downtime.start_ms + 1000) and
          .[0] < .[1] and .[1] < .[2] and .[2] < [$metrics.completed_epoch+1,0]) catch false) and
        (if $bind.completed_prefix != [] and $proof.migration_evidence.pending != [] then
          ($drill.lifecycle.successor | type=="object" and .previous_release_id==$manifest.release_id and
            .release_id!=.previous_release_id and .expires_at > $manifest.created_at and .expires_at <= .created_at and
            .created_at <= $metrics.launch_epoch and (.release_id | type=="string") and
            (.release_id | startswith($manifest.profile+"-"+$manifest.commit_sha[0:12]+"-"+($drill.lifecycle.successor.created_at|tostring)+"-")) and
            keys==(["previous_release_id","release_id","gate_sha256","previous_gate_sha256","created_at","expires_at","interruptions",
              "rejections","history_sha256","final_history_sha256","committed","instance","successor_sha256","accepted_sha256",
              "eligible_boot","resumed_boot","claim_sha256"] | sort) and
            .gate_sha256!=.previous_gate_sha256 and .interruptions==[75,75] and .rejections==["expired","stale_boot","unrelated","digest"] and
            .eligible_boot==.resumed_boot and .eligible_boot==$drill.lifecycle.old_restarts[0].after and
            .resumed_boot==$drill.lifecycle.old_restarts[1].before and
            $metrics.apply_end_ms <= $phases.prefix.start_ms and $phases.prefix.seen_ms <= $metrics.launch_ms and
            .committed==$proof.migration_evidence.pending and .history_sha256!=$drill.lifecycle.old_restarts[0].history_sha256 and
            .history_sha256!=.final_history_sha256 and .final_history_sha256==$drill.lifecycle.old_restarts[1].history_sha256 and
            .final_history_sha256==$drill.lifecycle.old_restarts[-1].history_sha256 and
            ([.gate_sha256,.previous_gate_sha256,.accepted_sha256,.successor_sha256,.history_sha256,.claim_sha256] |
              all(type=="string" and test("\\A[a-f0-9]{64}\\z"))))
         else ($drill.lifecycle | has("successor") | not) end) and
        ($drill.lifecycle.replay | .unknown_pending==1 and .replayed_rows==1 and .missing_exit==1 and .damaged_exit==1 and
          keys==["damaged_exit","job_sha256","missing_exit","receipt_sha256","replayed_rows","request_id","unknown_pending"] and
          .job_sha256 != .receipt_sha256 and
          .request_id==($drill.ledger[] | select(.phase=="replay") | .request_id) and
          ([.job_sha256,.receipt_sha256] | all(type=="string" and test("\\A[a-f0-9]{64}\\z")))) and
        ($drill.lifecycle.old_restarts | type=="array" and
          map(.phase)==(if $bind.completed_prefix==[] then ["armed","rollback_restart"] else ["armed","prefix","rollback_restart"] end) and
          .[0].pending==($bind.completed_prefix+$proof.migration_evidence.pending) and .[-1].pending==[] and
          (length==2 or .[1].pending==[]) and
          (map(.container_id) | unique | length==1) and
          all(.[]; keys==["after","before","container_id","history_sha256","pending","phase"] and
            (.container_id | test("\\A[a-f0-9]{64}\\z")) and (.history_sha256 | test("\\A[a-f0-9]{64}\\z")) and
            .before!=.after and ([.before,.after] | all(test("\\A[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}\\z"))))) and
        ($drill.lifecycle | ([.boot_before,.boot_after,.old_restarts[0].before,.old_restarts[].after] | unique | length)
          == (.old_restarts | length)+3 and ([.boot_before,.boot_after] |
          all(type=="string" and test("\\A[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}\\z")))) and
        ($metrics | .sse_seconds >= 1800 and .ws_seconds >= 1800 and .http2_seconds >= 1800 and .http2_requests == 3 and
          .apply_start_ms < .apply_end_ms and .apply_end_ms <= .launch_ms and .launch_ms < .switch_ms and
          .switch_ms < .switched_ms and .switched_ms < .interrupted_ms and .interrupted_ms < .drained_ms and
          .drained_ms < .activated_ms and $peak.finished_ms < .restarted_ms and
          .restarted_ms <= .completed_ms and .activated_epoch <= .completed_epoch and .completed_epoch < $manifest.expires_at and
          .completed_epoch-.activated_epoch <= 3600 and
          (((.completed_epoch-.activated_epoch)*1000-(.completed_ms-.activated_ms)) | . >= -3000 and . <= 3000) and
          .requests == ($drill.ledger | length) and .requests == .usage_rows and .requests == .dedup_rows and
          .actual_cost_e8 == .balance_delta_e8 and .actual_cost_e8 == ([$drill.ledger[].cost_e8] | add) and
          (if $proof.migration_evidence.pending != [] then
            .apply_start_ms < .write_start_ms and .write_start_ms < .write_end_ms and .write_end_ms < .apply_end_ms and
            ([$drill.ledger[] | select(.phase=="concurrent" and .start_ms >= $metrics.write_start_ms and .seen_ms < $metrics.write_end_ms)] |
              length >= 2 and .[-1].seen_ms-.[0].start_ms >= 3000)
           else (has("write_start_ms") or has("write_end_ms") | not) end) and
          .concurrent_writes == ([$drill.ledger[] | select(.phase=="concurrent")] | length) and
          .concurrent_writes == ([$drill.ledger[] | select(.phase=="concurrent" and .start_ms >= $metrics.apply_start_ms
            and .seen_ms < $metrics.apply_end_ms)] | length) and .midnight_epoch > $manifest.created_at and
          .launch_epoch >= $manifest.created_at and .old_exit_epoch > .launch_epoch and .old_exit_epoch < .midnight_epoch and
          .midnight_epoch % 60 == 0 and .expiry_updates == 1 and .expiry_epoch >= .midnight_epoch and
          .rollover_updates == 1 and .rollover_epoch >= .midnight_epoch and .rollover_epoch <= .activated_epoch and
          .activated_epoch >= .expiry_epoch and .activated_epoch < $manifest.expires_at and .activated_epoch - .midnight_epoch <= 120 and
          (((.activated_epoch-.launch_epoch)*1000-(.activated_ms-.launch_ms)) | . >= -3000 and . <= 3000) and
          all(.[]; type == "number" and floor == . and . > 0 and . < 9007199254740992)) and
        ($peak | .image_ids == {candidate:$bind.candidate_image_id,postgres:$drill.images.postgres,redis:$drill.images.redis} and
          (.container_ids | keys == ["candidate","postgres","redis"] and ([.[]] | unique | length==3) and
            all(.[]; type=="string" and test("\\A[0-9a-f]{64}\\z"))) and
          (del(.image_ids,.container_ids) | keys == (["cpu_millicores","memory_bytes","docker_bytes","data_bytes",
            "database_bytes","docker_inodes","data_inodes","database_inodes","started_ms","first_sample_ms","last_sample_ms",
            "finished_ms","max_gap_ms","pg_connections","redis_connections","file_descriptors","samples","duration_seconds"] | sort)
            and all(.[]; type=="number" and floor==. and .>0)) and
          .container_ids == {candidate:$drill.lifecycle.candidate_container_id,
            postgres:$drill.lifecycle.postgres_container_id,redis:$drill.lifecycle.redis_container_id} and
          .started_ms <= $metrics.launch_ms and $metrics.launch_ms <= .first_sample_ms and
          .first_sample_ms <= $metrics.activated_ms and $metrics.activated_ms <= .last_sample_ms and
          .last_sample_ms <= .finished_ms and .max_gap_ms <= 10000 and
          .first_sample_ms-.started_ms <= .max_gap_ms and .finished_ms-.last_sample_ms <= .max_gap_ms and
          (.samples-1)*.max_gap_ms >= .last_sample_ms-.first_sample_ms and .samples-1 <= .last_sample_ms-.first_sample_ms and
          .duration_seconds == ((.last_sample_ms-.first_sample_ms)/1000 | floor) and .duration_seconds >= 1800) and
        $manifest.expires_at > now
      end
    ' "$gate" >/dev/null
    if [[ $(jq -r '.manifest.deployment_mode' "$gate") == blue-green ]]; then
      python3 -ISB - "$gate" <<'PY'
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def valid_vm_values(drill, peak):
    def counts(record, keys, minimum=1):
        return all(type(record.get(key)) is int and minimum <= record[key] < 2**53 for key in keys)

    if not isinstance(drill, dict) or not isinstance(peak, dict):
        return False
    metrics, lifecycle, binding = drill.get("measurements"), drill.get("lifecycle"), drill.get("binding")
    if not all(isinstance(group, dict) for group in (metrics, lifecycle, binding)):
        return False
    stop, replay, successor = lifecycle.get("promoted_stop"), lifecycle.get("replay"), lifecycle.get("successor")
    if "successor" in lifecycle and not (isinstance(successor, dict) and counts(successor, ("created_at", "expires_at"))
            and isinstance(successor.get("interruptions"), list) and all(type(code) is int and code == 75 for code in successor["interruptions"])):
        return False
    fields = {"start_ms", "end_ms", "seen_ms", "deltas", "cost_e8", "max_gap_ms"}
    return (counts(binding, ("schema",)) and counts(metrics, metrics) and counts(peak, set(peak) - {"image_ids", "container_ids"})
            and isinstance(stop, dict) and counts(stop, ("stale_exit", "interrupted_exit"))
            and isinstance(replay, dict) and counts(replay, ("unknown_pending", "replayed_rows", "missing_exit", "damaged_exit"))
            and isinstance(drill.get("ledger"), list) and all(isinstance(row, dict) and set(row) == fields | {"phase", "request_id"}
                and counts(row, fields, 0) for row in drill["ledger"]))


def valid_slot_window(stop, metrics, phases, expires_at):
    def timestamp_ns(stamp):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", stamp):
            raise ValueError
        seconds = int(datetime.fromisoformat(stamp[:19] + "+00:00").timestamp())
        return seconds * 10**9 + int(stamp[20:-1].ljust(9, "0"))

    def wall_ns(phase, field):
        return metrics["activated_epoch"] * 10**9 + (phases[phase][field] - metrics["activated_ms"]) * 10**6

    try:
        prior, start, finish = map(timestamp_ns, [stop["stale_generation"].split(" ")[2], *stop["exit"].split(" ")[1:3]])
    except (IndexError, ValueError, OverflowError, OSError):
        return False
    return (wall_ns("restarted", "seen_ms") <= prior < wall_ns("reverse", "start_ms") + 10**9
            and prior < start < finish < (metrics["completed_epoch"] + 1) * 10**9 <= expires_at * 10**9
            and wall_ns("reverse_active", "seen_ms") <= start and finish < wall_ns("downtime", "start_ms") + 10**9)


path = Path(sys.argv[1])
gate = json.loads(path.read_bytes())
manifest = gate["manifest"]
evidence = gate["evidence"]
binding = evidence["bluegreen_drill"]["binding"]
if (not valid_vm_values(evidence["bluegreen_drill"], evidence["dual_instance_peak"])
        or any(type(manifest.get(key)) is not int or not 0 < manifest[key] < 2**53 for key in ("created_at", "expires_at"))
        or type(manifest["online_migration"]["schema"]) is not int or manifest["online_migration"]["schema"] != 1
        or set(binding) != {"schema", "deployment_mode", "release_id", "commit_sha", "old_image_id", "candidate_image_id",
                            "runner_sha256", "assets_sha256", "migration_sha256", "manifest_sha256", "completed_prefix"}):
    raise SystemExit(1)
snapshot_path = path.parent.parent / "production-snapshot.json"
if snapshot_path.resolve(strict=True) != snapshot_path:
    raise SystemExit(1)
snapshot = json.loads(snapshot_path.read_bytes())
history = snapshot["schema_migrations"]
applied = {row["filename"]: row["checksum"] for row in history}
if (len(applied) != len(history) or snapshot["current_image_id"] != binding["old_image_id"]
        or not re.fullmatch(r"[0-9a-f]{40}", snapshot["production_current_commit_sha"])
        or digest({key: snapshot[key] for key in ("current_image_id", "production_current_commit_sha", "schema_migrations")})
           != manifest["production_snapshot_sha256"] or digest(manifest) != binding["manifest_sha256"]
        or digest(manifest["release_asset_sha256"]) != binding["assets_sha256"]
        or digest([manifest["online_migration"], evidence["migration_evidence"]]) != binding["migration_sha256"]
        or any(evidence[key] != manifest[key] for key in ("production_snapshot_sha256", "catalog_sha256", "checksum_policy_sha256"))):
    raise SystemExit(1)
for index, step in enumerate(manifest["online_migration"]["steps"]):
    expected = step["checksum"] if index < len(binding["completed_prefix"]) else None
    if applied.get(step["filename"]) != expected:
        raise SystemExit(1)
drill = evidence["bluegreen_drill"]
metrics = drill["measurements"]
phases = {row["phase"]: row for row in drill["ledger"]}
restarts = drill["lifecycle"]["old_restarts"]
stop = drill["lifecycle"]["promoted_stop"]
prefix = binding["completed_prefix"]
suffix = evidence["migration_evidence"]["pending"]
lifecycle = drill["lifecycle"]
replay = lifecycle["replay"]
if (set(drill) != {"binding", "images", "ledger", "lifecycle", "measurements", "scenarios"}
        or set(metrics) != {"sse_seconds", "ws_seconds", "http2_seconds", "http2_requests", "requests", "usage_rows", "dedup_rows",
            "actual_cost_e8", "balance_delta_e8", "concurrent_writes", "midnight_epoch", "activated_epoch", "completed_ms", "completed_epoch",
            "apply_start_ms", "apply_end_ms", "launch_ms", "switch_ms", "switched_ms", "interrupted_ms", "drained_ms", "activated_ms",
            "launch_epoch", "old_exit_epoch", "expiry_epoch", "expiry_updates", "restarted_ms", "rollover_epoch", "rollover_updates",
            *(["write_start_ms", "write_end_ms"] if suffix else [])}
        or set(lifecycle) != {"boot_before", "boot_after", "old_restarts", "replay", "promoted_stop", "candidate_container_id",
            "postgres_container_id", "redis_container_id", *(["successor"] if prefix and suffix else [])}
        or set(stop) != {"instance", "container_id", "stale_generation", "stale_exit", "intent", "interrupted_exit", "exit"}
        or any(set(row) != {"phase", "pending", "history_sha256", "container_id", "before", "after"} for row in restarts)
        or set(replay) != {"request_id", "job_sha256", "receipt_sha256", "unknown_pending", "replayed_rows", "missing_exit", "damaged_exit"}
        or replay["job_sha256"] == replay["receipt_sha256"]
        or not 0 <= metrics["completed_epoch"] - metrics["activated_epoch"] <= 3600
        or abs((metrics["completed_epoch"] - metrics["activated_epoch"])*1000 - (metrics["completed_ms"] - metrics["activated_ms"])) > 3000
        or not valid_slot_window(stop, metrics, phases, manifest["expires_at"])
        or any(not 0 < row["start_ms"] <= row["end_ms"] <= row["seen_ms"] <= metrics["completed_ms"] for row in drill["ledger"])
        or any(phases[key]["seen_ms"] > phases["rollback"]["start_ms"] for key in ("sse", "ws", "http2"))):
    raise SystemExit(1)
writes = [row for row in drill["ledger"] if row["phase"] == "concurrent"]
if suffix and any(left["seen_ms"] > right["start_ms"] for left, right in zip(writes, writes[1:])):
    raise SystemExit(1)
if prefix and suffix:
    successor = drill["lifecycle"]["successor"]
    current = successor["release_id"]
    if (set(successor) != {"previous_release_id", "release_id", "gate_sha256", "previous_gate_sha256", "created_at",
            "expires_at", "interruptions", "rejections", "history_sha256", "final_history_sha256", "committed", "instance",
            "successor_sha256", "accepted_sha256", "claim_sha256", "eligible_boot", "resumed_boot"}
            or not successor["eligible_boot"] == successor["resumed_boot"] == restarts[0]["after"] == restarts[1]["before"]
            or not metrics["apply_end_ms"] <= phases["prefix"]["start_ms"] <= phases["prefix"]["seen_ms"] <= metrics["launch_ms"]
            or successor["history_sha256"] in [row["history_sha256"] for row in restarts] or restarts[1]["pending"] != []
            or not successor["final_history_sha256"] == restarts[1]["history_sha256"] == restarts[-1]["history_sha256"]
            or successor["interruptions"] != [75, 75]
            or successor["rejections"] != ["expired", "stale_boot", "unrelated", "digest"]
            or type(successor["created_at"]) is not int or type(successor["expires_at"]) is not int
            or not re.fullmatch(r"bg-[a-f0-9]{20}-blue", successor["instance"])
            or not re.fullmatch(r"[0-9]+-[a-f0-9]{12}-[0-9]+-[a-f0-9]{8}", current)):
        raise SystemExit(1)
    for key, lines in (("successor_sha256", [manifest["release_id"], current, successor["previous_gate_sha256"], str(len(prefix)),
            successor["instance"], binding["old_image_id"], binding["candidate_image_id"]]),
            ("claim_sha256", [manifest["release_id"], current, successor["previous_gate_sha256"], str(len(prefix))]),
            ("accepted_sha256", [current, successor["gate_sha256"]])):
        if hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest() != successor[key]:
            raise SystemExit(1)
if (len({lifecycle["boot_before"], lifecycle["boot_after"], restarts[0]["before"], *(row["after"] for row in restarts)}) != len(restarts) + 3
        or drill["lifecycle"]["promoted_stop"]["container_id"] in (*evidence["dual_instance_peak"]["container_ids"].values(), restarts[0]["container_id"])
        or restarts[0]["container_id"] in evidence["dual_instance_peak"]["container_ids"].values()
        or any(left["after"] != right["before"] or (left["pending"] == right["pending"]) !=
               (left["history_sha256"] == right["history_sha256"]) for left, right in zip(restarts, restarts[1:]))):
    raise SystemExit(1)
order = ("old", "armed", *(["prefix"] if prefix and not suffix else []), "lock", *(["prefix"] if prefix and suffix else []), "before_h2",
         "candidate", "after_h2", "hot", "rollback", "rollback_restart", "handoff", "activated", "replay", "restarted",
         "reverse", "reverse_active", "downtime", "forward", "forward_active")
if (any(phases[left]["seen_ms"] > phases[right]["start_ms"] for left, right in zip(order, order[1:]))
        or phases["lock"]["seen_ms"] >= metrics["apply_start_ms"]
        or phases["before_h2"]["start_ms"] < metrics["launch_ms"] or phases["before_h2"]["seen_ms"] > metrics["switch_ms"]
        or phases["candidate"]["start_ms"] < metrics["switched_ms"] or phases["hot"]["seen_ms"] > metrics["interrupted_ms"]
        or phases["rollback"]["start_ms"] < metrics["drained_ms"] or phases["handoff"]["seen_ms"] >= metrics["activated_ms"]
        or phases["activated"]["start_ms"] < metrics["activated_ms"]
        or phases["activated"]["seen_ms"] > evidence["dual_instance_peak"]["last_sample_ms"]
        or phases["replay"]["start_ms"] < evidence["dual_instance_peak"]["finished_ms"]
        or phases["replay"]["seen_ms"] >= metrics["restarted_ms"]
        or phases["restarted"]["start_ms"] < metrics["restarted_ms"]):
    raise SystemExit(1)
PY
    fi
  fi
fi
{
  required_query_6=$(jq -er '.manifest.release_id' "$gate")
  [[ ${required_query_6} == "$gate_release_id" ]]
}
{
  required_query_7=$(jq -er '.manifest.profile' "$gate")
  [[ ${required_query_7} == "$gate_profile" ]]
}
gate_schema=$(jq -er '.manifest.schema' "$gate")
has_capacity=$(jq -r '.evidence | has("migration_capacity")' "$gate")
if [[ $has_capacity == true ]]; then
  [[ $configured_profile == true && $gate_profile == 301 && $gate_schema == 2 ]]
  # The signing unit pins the validator independently of the candidate.
  # Read once and execute only the checked bytes, with no checkout on sys.path.
  python3 -ISB - "$gate" <<'CAPACITY_PY'
import hashlib
import json
from pathlib import Path
import sys

pin = "48398fd673542b59fc15643afee1677508ab9d15bc11654a90e3f7e980f87e67"
relative = ".agents/skills/sub2api-production-deploy/scripts/release/migration_capacity_evidence.py"
source = Path("/opt/sub2api-src") / relative
gate = json.loads(Path(sys.argv[1]).read_bytes())
if (source.resolve(strict=True) != source or not source.is_file()
        or gate["manifest"]["release_asset_sha256"].get(relative) != pin):
    raise SystemExit(1)
with source.open("rb") as stream:
    code = stream.read(65537)
if len(code) > 65536 or hashlib.sha256(code).hexdigest() != pin:
    raise SystemExit(1)
scope = {"__name__": "migration_capacity_evidence"}
exec(compile(code, relative, "exec"), scope)
scope["verify_migration_capacity_evidence"](gate["manifest"], gate["evidence"])
CAPACITY_PY
fi
jq -e '
  .manifest as $m | .evidence as $e |
  if $m | has("billing_database_baseline_sha256") then
    $m.schema == 2 and $m.profile == "298" and $m.deployment_mode == "downtime" and
    $m.launch_mode == "worker" and $m.new_migrations == [] and ($m | has("online_migration") | not) and
    ($m.billing_database_baseline_sha256 | type == "string" and test("\\A[a-f0-9]{64}\\z")) and
    ($m.recovery_gate.base_commit | type == "string" and test("\\A[a-f0-9]{40}\\z")) and
    $m.recovery_gate.target_commit == $m.commit_sha and $m.recovery_gate.base_commit != $m.commit_sha and
    $e.migration_evidence.pending == [] and $e.migration_evidence.existing_checksums_verified == true and
    $e.production_current_image_id == $m.production_current_image_id and $e.candidate_image_id != $e.production_current_image_id and
    ([$e.production_current_image_id, $e.candidate_image_id] | all(type == "string" and test("\\Asha256:[a-f0-9]{64}\\z")))
  else true end
' "$gate" >/dev/null
if [[ $gate_profile == 242 || $gate_profile == 243 || $gate_profile == 244 || $gate_profile == 245 || $gate_profile == 246 || $gate_profile == 247 || $gate_profile == 248 || $gate_profile == 249 || $gate_profile == 250 || $gate_profile == 251 || $gate_profile == 252 || $gate_profile == 253 || $gate_profile == 254 || $gate_profile == 255 || $gate_profile == 256 || $gate_profile == 257 || $gate_profile == 258 || $gate_profile == 259 || $gate_profile == 260 || $gate_profile == 261 || $gate_profile == 262 || $gate_profile == 263 || $gate_profile == 264 || $gate_profile == 265 || $gate_profile == 266 || $gate_profile == 267 || $gate_profile == 268 || $gate_profile == 269 || $gate_profile == 270 || $gate_profile == 271 || $gate_profile == 272 || $gate_profile == 273 || $gate_profile == 274 || $gate_profile == 275 || $gate_profile == 276 || $gate_profile == 277 || $gate_profile == 278 || $gate_profile == 279 || $gate_profile == 280 || $gate_profile == 281 || $gate_profile == 282 || $gate_profile == 283 || $gate_profile == 284 || $gate_profile == 285 || $gate_profile == 286 ]]; then
  [[ $gate_schema == 2 ]]
  {
    required_query_8=$(jq -er '.gate_version' "$gate") || exit $?
    [[ ${required_query_8} == 2 ]]
  }
  {
    required_query_9=$(jq -er '.profile_id' "$gate") || exit $?
    [[ ${required_query_9} == "$gate_profile" ]]
  }
elif [[ $configured_profile == false ]]; then
  [[ $gate_schema == 1 ]]
fi
expected_signature=${gate%/gate.json}/gate.sig
[[ $signature == "$expected_signature" ]]
{
  required_query_10=$(stat -c '%U:%G:%a' "$gate")
  [[ -f $gate && ! -L $gate && ${required_query_10} == root:root:400 ]]
}
{
  required_query_11=$(stat -c '%U:%G:%a' "$private_key")
  [[ -f $private_key && ! -L $private_key && ${required_query_11} == root:root:600 ]]
}
[[ ! -e $signature && ! -L $signature ]]
signature_tmp="$signature.tmp.$$"
trap 'rm -f -- "$signature_tmp"' EXIT
openssl pkeyutl -sign -inkey "$private_key" -rawin -in "$gate" -out "$signature_tmp"
chmod 400 "$signature_tmp"
chown root:root "$signature_tmp"
mv -T -- "$signature_tmp" "$signature"
trap - EXIT
