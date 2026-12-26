from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import Any

from .atomic import atomic_write, canonical_json, read_replaceable_text
from .capacity_policy import FIXED_FREE_BYTES, UPLOAD_RESERVE_BYTES
from .environment import DeploymentEnvironment
from .paths import RELEASE_PACKAGE_ROOT
from .ssh import SSHRunner


RELEASE_ID = re.compile(r"[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}")
PLAN_FIELDS = frozenset({
    "cleanup_mode", "cleanup_status", "plan_sha256", "candidate_count", "candidate_bytes",
    "candidate_release_ids", "free_before", "keep_recent", "keep_latest_profile_only",
    "latest_profile", "retention_days",
})
APPLY_FIELDS = frozenset({
    "cleanup_mode", "cleanup_status", "plan_sha256", "deleted_count", "deleted_bytes",
    "free_before", "free_after",
})
SPACE_FIELDS = {'backup_free_bytes', 'daily_free_bytes', 'root_free_bytes', 'daily_device', 'release_device', 'root_device'}
ACTIVE_FIELDS = {"active_release_id", "billing_baseline_references"}
SPACE_PROBE = r"""set -Eeuo pipefail
root=/srv/sub2api-backups
test -d "$root"; test ! -L "$root"; test -w "$root"
observed=$(realpath -e -- "$root")
test "$observed" = "$root"
daily="$root/daily"
releases="$root/releases"
if [[ ! -e $releases && ! -L $releases ]]; then releases=$root; fi
for path in "$daily" "$releases"; do [[ -d $path && ! -L $path && -w $path ]]; done
root_free=$(df -PB1 "$root" | awk 'NR==2 {print $4}')
daily_free=$(df -PB1 "$daily" | awk 'NR==2 {print $4}')
free_bytes=$(df -PB1 "$releases" | awk 'NR==2 {print $4}')
root_device=$(stat -Lc %d -- "$root")
daily_device=$(stat -Lc %d -- "$daily")
release_device=$(stat -Lc %d -- "$releases")
printf 'backup_free_bytes=%s\ndaily_free_bytes=%s\nroot_free_bytes=%s\n' "$free_bytes" "$daily_free" "$root_free"
printf 'daily_device=%s\nrelease_device=%s\nroot_device=%s\n' "$daily_device" "$release_device" "$root_device"
"""
# An uploaded bundle from a recovered release can outrank the serving one.
# The backup host cannot infer the serving identity from its inventory.
ACTIVE_RELEASE_PROBE = r"""set -Eeuo pipefail
slot=/opt/sub2api/active-app
trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
root=/opt/sub2api/releases
release_pattern='^[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$'
[[ -f $slot && ! -L $slot && -f $trust && ! -L $trust ]]
[[ -d $root && ! -L $root && -r $root && -x $root ]]
root_identity=$(stat -Lc '%d:%i:%y:%z' -- "$root")
trust_identity=$(stat -Lc '%d:%i:%s:%y:%z' -- "$trust")
release=$(sed -n 's/^release_id=//p' "$slot")
image=$(sed -n 's/^image_id=//p' "$slot")
port=$(sed -n 's/^port=//p' "$slot")
container=$(sed -n 's/^container=//p' "$slot")
[[ $release =~ $release_pattern && $image =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $port == 18080 || $port == 18081 ]]
parent=$root/$release
claim=$parent/.consumed
[[ -d $parent && ! -L $parent && -d $claim && ! -L $claim && ! -e $parent/.recovered && ! -L $parent/.recovered ]]

# Expired original Gates still attest to historical billing dependencies.
# Include a live claim during legacy backup promotion as well as terminal claims.
present() { [[ -e $1 || -L $1 ]]; }
signed_reference() {
  local directory=$1 rid=$2 terminal=$3 signed_image file
  [[ -d $directory && ! -L $directory ]] || return 1
  for file in gate.json gate.sig; do
    [[ -f $directory/$file && ! -L $directory/$file && -s $directory/$file ]] || return 1
  done
  openssl pkeyutl -verify -pubin -inkey "$trust" -rawin \
    -in "$directory/gate.json" -sigfile "$directory/gate.sig" >/dev/null 2>&1 || return 1
  if [[ $terminal ]]; then
    [[ -f $directory/marker && ! -L $directory/marker ]] || return 1
    [[ $(sed -n 's/^release_id=//p' "$directory/marker") == "$rid" ]] || return 1
    [[ $(sed -n "s/^${terminal}_at=//p" "$directory/marker") =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
    if [[ $terminal == consumed ]]; then
      signed_image=$(jq -er '.evidence.candidate_image_id | select(test("^sha256:[0-9a-f]{64}$"))' "$directory/gate.json" 2>/dev/null) || return 1
      [[ $(sed -n 's/^candidate_image_id=//p' "$directory/marker") == "$signed_image" ]] || return 1
    fi
  fi
  jq -ser --arg rid "$rid" '
    if length != 1 then error("invalid Gate document") else .[0].manifest end |
    select((.schema == 1 or .schema == 2) and .release_id == $rid and
      .profile == ($rid | split("-")[0])) |
    if has("billing_database_baseline_sha256") then
      .commit_sha as $commit | .recovery_gate.base_commit as $source | .billing_database_baseline_sha256 as $report |
      select(.schema == 2 and ($commit | test("^[0-9a-f]{40}$")) and
        ($commit[0:12] == ($rid | split("-")[1])) and
        .recovery_gate.target_commit == $commit and ($source | test("^[0-9a-f]{40}$")) and
        $source != $commit and ($report | test("^[0-9a-f]{64}$"))) |
      [$rid, $source, $report] | join(":")
    else "" end
  ' "$directory/gate.json" 2>/dev/null
}
references=()
pending=
verified_active=false
if present "$root/.active-release"; then
  pending_claim=$root/.active-release
  [[ -d $pending_claim && ! -L $pending_claim && -f $pending_claim/release_id && ! -L $pending_claim/release_id ]]
  pending=$(sed -n 's/^release_id=//p' "$pending_claim/release_id")
  [[ $pending =~ $release_pattern && -d $root/$pending && ! -L $root/$pending ]]
  entry=$(signed_reference "$pending_claim" "$pending" '')
  if [[ $entry ]]; then references+=("$entry"); fi
fi
for directory in "$root"/*; do
  rid=${directory##*/}
  [[ $rid =~ $release_pattern ]] || continue
  [[ -d $directory && ! -L $directory && -r $directory && -x $directory ]]
  terminal=
  for kind in consumed recovered; do
    if present "$directory/.$kind"; then
      [[ -z $terminal && $rid != "$pending" ]]
      terminal=$kind
    fi
  done
  if present "$directory/.prepared"; then
    [[ -f $directory/.prepared && ! -L $directory/.prepared && ( $terminal || $rid == "$pending" ) ]]
  fi
  [[ $terminal ]] || continue
  entry=$(signed_reference "$directory/.$terminal" "$rid" "$terminal")
  if [[ $entry ]]; then references+=("$entry"); fi
  if [[ $rid == "$release" && $terminal == consumed ]]; then verified_active=true; fi
done
[[ $verified_active == true ]]
jq -e --arg release "$release" --arg image "$image" --arg container "$container" '
  .manifest.schema == 2 and .manifest.release_id == $release and
  .manifest.profile == ($release | split("-")[0]) and .evidence.candidate_image_id == $image and
  (if .manifest.deployment_mode == "blue-green" then
     (.manifest.profile | tonumber) >= 297 and $container == ("sub2api-candidate-" + $release)
   else $container == "sub2api" and (.manifest.deployment_mode == "downtime" or
     ((.manifest.profile | tonumber) < 297 and (.manifest | has("deployment_mode") | not))) end)
' "$claim/gate.json" >/dev/null
expected=$release-active
if [[ $container != sub2api ]]; then expected=$release-candidate; fi
runtime=$(docker inspect -f '{{.Image}} {{.State.Status}} {{.State.Health.Status}}' "$container")
[[ $runtime == "$image running healthy" ]]
instance=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$container" | sed -n 's/^SUB2API_INSTANCE_ID=//p')
[[ $instance == "$expected" && -f $slot && ! -L $slot ]]
printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$container" "$port" "$image" "$release" "$instance" | cmp -s - "$slot"
[[ ! -L $root && ! -L $trust && -d $claim && ! -L $claim ]]
[[ $(stat -Lc '%d:%i:%y:%z' -- "$root") == "$root_identity" ]]
[[ $(stat -Lc '%d:%i:%s:%y:%z' -- "$trust") == "$trust_identity" ]]
printf 'active_release_id=%s\n' "$release"
(IFS=,; printf 'billing_baseline_references=%s\n' "${references[*]}")
"""


def _number(values: dict[str, str], field: str) -> int:
    value = values.get(field)
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]*", value):
        raise RuntimeError(f"backup maintenance returned invalid {field}")
    return int(value)


def _plan(values: dict[str, str], release_id: str) -> list[str]:
    if set(values) != PLAN_FIELDS or values["cleanup_mode"] != "dry-run" or values["cleanup_status"] != "ready":
        raise RuntimeError("backup retention plan protocol is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", values["plan_sha256"]):
        raise RuntimeError("backup retention plan digest is invalid")
    if values["keep_recent"] != "1" or values["keep_latest_profile_only"] != "true":
        raise RuntimeError("backup retention policy changed")
    if _number(values, "retention_days") != 30:
        raise RuntimeError("backup retention policy changed")
    count, size = _number(values, "candidate_count"), _number(values, "candidate_bytes")
    _number(values, "free_before")
    ids = values["candidate_release_ids"].split(",") if values["candidate_release_ids"] else []
    if len(ids) != count or len(set(ids)) != count or count > 1024:
        raise RuntimeError("backup retention candidate count is invalid")
    if not ids:
        if size:
            raise RuntimeError("empty backup retention plan has nonzero bytes")
        raise RuntimeError("backup capacity is insufficient and no eligible release bundle exists")
    latest = _number(values, "latest_profile")
    if not size or not latest or any(not RELEASE_ID.fullmatch(value) for value in ids):
        raise RuntimeError("backup retention candidates are invalid")
    if release_id in ids or any(int(value.split("-", 1)[0]) > latest for value in ids):
        raise RuntimeError("backup retention plan contains a protected or inconsistent release")
    return ids


def _verified_apply(applied: dict[str, str], plan: dict[str, str], ids: list[str]) -> None:
    if (set(applied) != APPLY_FIELDS or applied["cleanup_mode"] != "apply"
            or applied["cleanup_status"] != "completed" or applied["plan_sha256"] != plan["plan_sha256"]
            or _number(applied, "deleted_count") != len(ids)
            or _number(applied, "deleted_bytes") != _number(plan, "candidate_bytes")):
        raise RuntimeError("backup cleanup receipt differs from the approved plan")
    _number(applied, "free_before")
    _number(applied, "free_after")


def _billing_references(value: str) -> dict[str, dict[str, str]]:
    if not isinstance(value, str) or len(value) > 192 * 1024:
        raise RuntimeError("backup maintenance cannot prove billing baseline references")
    references = {}
    for entry in value.split(",") if value else []:
        match = re.fullmatch(rf"({RELEASE_ID.pattern}):([0-9a-f]{{40}}):([0-9a-f]{{64}})", entry)
        if not match or match[1] in references:
            raise RuntimeError("backup maintenance cannot prove billing baseline references")
        references[match[1]] = {"source_commit": match[2], "report_sha256": match[3]}
    return references


def ensure_backup_capacity(
    runner: SSHRunner,
    environment: DeploymentEnvironment,
    minimum_free_bytes: int,
    run_dir: Path,
    release_id: str,
    *,
    pending_write_bytes: int = 0,
    next_daily_bytes: int = 0,
    fixed_reserve: bool = False,
) -> dict[str, Any]:
    """Perform one bounded, receipt-backed release-bundle cleanup if needed.

    Only release entrypoints call this function, while holding their release
    lock. Doctor remains read-only. A failed or uncertain apply is never retried.
    """
    if not RELEASE_ID.fullmatch(release_id) or type(minimum_free_bytes) is not int or minimum_free_bytes <= 0:
        raise ValueError("backup maintenance context is invalid")
    base_required = FIXED_FREE_BYTES if fixed_reserve else minimum_free_bytes + UPLOAD_RESERVE_BYTES
    if (type(pending_write_bytes) is not int or pending_write_bytes < 0
            or type(next_daily_bytes) is not int or next_daily_bytes < 0
            or base_required + pending_write_bytes + next_daily_bytes >= 2 ** 63):
        raise ValueError("backup pending write size is invalid")
    if run_dir.is_symlink():
        raise RuntimeError("backup maintenance receipt directory is unsafe")
    run_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = run_dir / "backup-maintenance.json"
    required = base_required + pending_write_bytes
    # Keep the schema-1 identity stable across the early check and promotion.
    # The latter knows the exact size of the additional encrypted copy.
    receipt: dict[str, Any] = {"schema": 1, "release_id": release_id, "required_free_bytes": base_required}
    if receipt_path.exists() or receipt_path.is_symlink():
        prior = json.loads(read_replaceable_text(receipt_path))
        if (not isinstance(prior, dict) or type(prior.get("schema")) is not int or prior.get("schema") != 1
                or prior.get("release_id") != release_id or prior.get("required_free_bytes") != base_required
                or prior.get("status") not in {"not_needed", "verified", "planned", "applying", "blocked"}):
            raise RuntimeError("existing backup maintenance receipt is invalid")
        if prior["status"] in {"planned", "applying", "blocked"}:
            raise RuntimeError("backup maintenance requires reconciliation; cleanup will not be repeated")
        if prior["status"] == "verified":
            if not isinstance(prior.get("plan"), dict) or not isinstance(prior.get("apply"), dict):
                raise RuntimeError("verified backup maintenance receipt is incomplete")
            _verified_apply(prior["apply"], prior["plan"], _plan(prior["plan"], release_id))
            if _number(prior["apply"], "free_after") < base_required:
                raise RuntimeError("verified backup maintenance receipt has insufficient capacity")
        receipt = prior
    receipt["pending_write_bytes"] = pending_write_bytes
    receipt["next_daily_bytes"] = next_daily_bytes
    receipt["last_required_free_bytes"] = required

    def save(status: str) -> None:
        receipt["status"] = status
        atomic_write(receipt_path, canonical_json(receipt) + b"\n", mode=0o600)

    def current() -> None:
        environment.assert_current()
        runner.assert_configuration_current()

    node = environment.deployment["backup_upload"]["node"]

    def free_space() -> int:
        nonlocal required
        current()
        values = runner.run(node, SPACE_PROBE, SPACE_FIELDS, timeout=30).values
        if set(values) != SPACE_FIELDS:
            raise RuntimeError("backup capacity protocol is invalid")
        space = {name: _number(values, name) for name in SPACE_FIELDS}
        receipt['storage'] = space
        available = space['backup_free_bytes']
        required = base_required + pending_write_bytes
        if space['root_device'] == space['release_device']:
            available = min(available, space['root_free_bytes'])
        elif space['root_free_bytes'] < base_required:
            raise RuntimeError('insufficient separate backup root storage')
        if space['daily_device'] == space['release_device']:
            available = min(available, space['daily_free_bytes'])
            required += next_daily_bytes
        elif space['daily_free_bytes'] < base_required + next_daily_bytes:
            raise RuntimeError('insufficient separate daily storage')
        receipt['last_required_free_bytes'] = required
        return available

    try:
        observed_free = free_space()
        if receipt.get("status") == "verified":
            receipt["last_observed_free_bytes"] = observed_free
            if observed_free < required:
                raise RuntimeError("backup capacity drifted after verified cleanup")
            save("verified")
            return receipt
        receipt["free_before"] = observed_free
        if observed_free >= required:
            save("not_needed")
            return receipt
        source = (RELEASE_PACKAGE_ROOT / "backup-release-retention-clean.sh").read_bytes()
        receipt["cleaner_sha256"] = hashlib.sha256(source).hexdigest()
        current()
        plan = runner.run_with_input(node, "bash -s -- dry-run", PLAN_FIELDS, source, timeout=600).values
        ids = _plan(plan, release_id)
        receipt["plan"] = plan
        save("planned")
        if _number(plan, "free_before") + _number(plan, "candidate_bytes") < required:
            raise RuntimeError("eligible backup bundles cannot provide the required upload reserve")
        current()
        active = runner.run(environment.direct_route["target_node"], ACTIVE_RELEASE_PROBE,
                            ACTIVE_FIELDS, timeout=30).values
        if (not isinstance(active, dict) or set(active) != ACTIVE_FIELDS or not isinstance(active["active_release_id"], str)
                or not RELEASE_ID.fullmatch(active["active_release_id"])):
            raise RuntimeError("backup maintenance cannot prove the active release")
        receipt["active_release_id"] = active["active_release_id"]
        if receipt["active_release_id"] in ids:
            raise RuntimeError("backup retention plan includes the active release")
        references = _billing_references(active["billing_baseline_references"])
        receipt["billing_baseline_references"] = references
        source_prefixes = {reference["source_commit"][:12] for reference in references.values()}
        protected = [candidate for candidate in ids if candidate in references or candidate.split("-")[1] in source_prefixes]
        if protected:
            receipt["protected_billing_release_ids"] = protected
            raise RuntimeError("backup retention plan includes a signed billing baseline release")
        current()
        # Persist intent before any deletion; never re-plan after a partial or
        # uncertain result. The cleaner revalidates the same plan under locks.
        save("applying")
        command = "bash -s -- apply " + " ".join(shlex.quote(value) for value in [plan["plan_sha256"], *ids])
        applied = runner.run_with_input(node, command, APPLY_FIELDS, source, timeout=600).values
        receipt["apply"] = applied
        _verified_apply(applied, plan, ids)
        if _number(applied, "free_after") < required:
            raise RuntimeError("backup cleanup did not provide the required upload reserve")
        receipt["free_after"] = free_space()
        if receipt["free_after"] < required:
            raise RuntimeError("backup capacity drifted after cleanup")
        save("verified")
        return receipt
    except BaseException as error:
        receipt["error_type"] = type(error).__name__
        save("blocked")
        raise
