"""Pre-commit VM rehearsal from an explicitly frozen, disposable source bundle."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from release.bluegreen_fixture import DB, Lab, RELEASE, command, docker, wait_until
from release.bluegreen_vm import DRILL_ASSETS, SCRIPTS, digest, exercise, require, valid_image, valid_sha
from release.migration_planner import catalog_sha256, checksum_policy_sha256, discover_migration_catalog, migration_checksum


ROOT = Path(__file__).resolve().parents[5]
ORIGINAL = "sha256:12ecb1581fb601b47d9009ed82451269d87547c4eb460a489b9450f2288eff0d"
ORIGINAL_COMMIT = "3aeb71ec44cd0c46775dad095f99ee98598f78b7"
HISTORICAL = "25be05a03091d11a2ae92735bb795774a1b9b451"
OVERLAY = "backend/internal/repository/dashboard_aggregation_repo.go"
OVERLAY_BLOB = "c9882d37da26624dc09456b20a69c9b7927c0bee"
DEPENDENCIES = {"frontend": "docker/dockerfile", "golang": "library/golang", "node": "library/node",
                "alpine": "library/alpine", "postgres": "library/postgres"}
EXPANSIONS = {"990001_vm_expand_a.sql": b"ALTER TABLE redeem_codes ADD COLUMN vm_optional_a text;\n",
              "990002_vm_expand_b.sql": b"ALTER TABLE redeem_codes ADD COLUMN vm_optional_b text;\n"}
SOURCES = ("Dockerfile", ".dockerignore", "deploy/docker-entrypoint.sh", "backend", "frontend", "docs/legal")
SCRIPT_DIRS = ("release/", "logging/", "maintenance/release/", "tests/release/")
CHECK_INPUTS = ("release.py", "postrelease_business.py", "release/postrelease_business.sql", "release/trust/vm-gate-ed25519.pub",
                "release/sub2api-version-watchdog.service", "release/sub2api-version-watchdog.timer",
                "daily/release_transport.py")
LINUX_CASES = (
    "tests/release/test_backup_keys.py::BackupKeyBoundaryTest::test_unix_tool_mode_retains_owner_execute",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_busy_retention_or_promotion_lock_blocks_before_deletion",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_directory_delete_failure_after_file_removal_never_reports_completion",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_dry_run_does_not_create_retention_lock_or_delete",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_file_delete_failure_never_reports_completion",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_pointer_created_at_lock_acquisition_invalidates_stale_plan",
    "tests/release/test_backup_release_retention_concurrency.py::ReleaseRetentionConcurrencyTest::test_success_deletes_only_planned_bundles_and_retains_newest",
    "tests/release/test_doctor.py::DoctorTest::test_vm_unit_lock_real_symlink_is_rejected_before_touching_target",
    "tests/release/test_errexit_additional_cleaners.py::AdditionalCleanerErrexitTest::test_native_symlink_slot_and_bundle_are_rejected_at_formal_callers",
    "tests/release/test_errexit_family_guards.py::test_recovered_archive_proof_checks_signed_gate_and_terminal_state",
    "tests/release/test_full_recovery_authorization.py::Fixtures::test_registered_receipt_rejects_permissions_changed_after_registration",
    "tests/release/test_full_recovery_drill.py::FullRecoveryDrillTests::test_guest_entry_creates_private_files_before_reading_inputs",
    "tests/release/test_full_recovery_drill.py::FullRecoveryDrillTests::test_optional_boot_services_reject_root_escape",
    "tests/release/test_full_recovery_drill.py::FullRecoveryDrillTests::test_optional_boot_services_resolve_absolute_links_inside_guest_rootfs",
    "tests/release/test_full_recovery_drill.py::ForeignResourceTests::test_fingerprint_file_is_private_and_exclusive",
    "tests/release/test_full_recovery_source.py::FullRecoverySourceTests::test_decryption_creates_private_plaintext_without_changing_caller_umask",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_contract_mismatch_stops_before_claim_and_retains_candidate",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_insufficient_import_space_preserves_candidate_archive_for_retry",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_invalid_signature_stops_before_docker",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_restore_flags_are_required_booleans_matching_the_signed_mode",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_signed_fast_gate_prepares_for_two_profiles_and_release_ids",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_signed_restore_modes_and_legacy_gates_still_prepare",
    "tests/release/test_prepare_gate_policy.py::PrepareGatePolicyTest::test_unknown_mode_schema_and_integration_failure_stop_before_docker",
    "tests/release/test_production_capture_clean.py::test_rechecks_all_files_before_unlink",
    "tests/release/test_production_capture_clean.py::test_rejects_same_size_wrong_content",
    "tests/release/test_production_capture_clean.py::test_unlinks_only_approved_files",
    "tests/release/test_production_capture_clean.py::test_new_plan_skips_staging_already_removed",
    "tests/release/test_production_capture_clean.py::test_rejects_linked_staging_file",
    "tests/release/test_production_capture_clean.py::test_rejects_linked_staging_directory",
    "tests/release/test_production_capture_clean.py::test_default_plan_reports_and_cleans_modern_and_legacy_capture_exports",
    "tests/release/test_production_capture_clean.py::test_session_and_automatic_candidates_use_one_row_and_keep_evidence",
    "tests/release/test_production_capture_clean.py::test_default_scan_retains_hardlinked_images_and_ignores_symlinks",
    "tests/release/test_production_capture_clean.py::test_default_candidate_rechecks_identity_discovered_by_scan",
    "tests/release/test_recovery_evidence.py::RecoveryEvidenceTests::test_registered_receipt_rejects_permissions_changed_after_registration",
    "tests/release/test_terminal_receipt.py::test_posix_receipt_alias_cleanup_failure_is_invalid_and_not_a_success",
    "tests/release/test_vm_build_dependencies.py::test_existing_derived_descriptor_is_never_overwritten[True]",
    "tests/release/test_vm_probe_config.py::test_symlinked_authority_or_destination_is_rejected[source]",
    "tests/release/test_vm_probe_config.py::test_symlinked_authority_or_destination_is_rejected[probe]",
    "tests/release/test_vm_probe_config.py::test_symlinked_authority_or_destination_is_rejected[output_parent]",
    "tests/release/test_supervisor.py::SupervisorTest::test_symlinked_parent_is_rejected",
    "logging/tests/test_release_logging.py::EventLoggerTest::test_symlink_log_is_rejected",
    "tests/release/test_release_transport.py::test_linux_kernel_primitives_on_synthetic_files_only",
)
POSTGRES_CASES = (
    "tests/release/test_postrelease_business.py::BusinessPostgresTests::test_cursor_and_eligibility",
    "tests/release/test_recovery_postgres_fingerprint.py::RecoveryPostgresFingerprintIntegrationTest::test_large_rows_old_sort_exceeds_temp_limit_new_function_succeeds",
    "tests/release/test_recovery_postgres_fingerprint.py::RecoveryPostgresFingerprintIntegrationTest::test_real_rows_order_duplicates_changes_empty_tables_and_unicode",
)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def files(root):
    for source in SOURCES:
        entry = root / source
        require(entry.exists() and not entry.is_symlink(), "source root")
        for path in sorted(entry.rglob("*")) if entry.is_dir() else [entry]:
            require(not path.is_symlink() and path.resolve() == path, "source link")
            if path.is_dir():
                continue
            relative = path.relative_to(root)
            require(path.is_file() and not set(relative.parts).intersection({".git", "node_modules", ".ssh.local", ".tmp"})
                    and path.name not in {".env", "deploy.local.json"} and path.suffix not in {".key", ".pem"},
                    "unscoped build input")
            yield relative.as_posix(), path


def pinned(proof):
    roles = proof["roles"]
    require(set(roles) == set(DEPENDENCIES), "build roles")
    refs = {}
    for role, repository in DEPENDENCIES.items():
        reference = roles[role]["pinned_ref"]
        require(valid_image(roles[role]["manifest_digest"]) and
                reference == "docker.io/" + repository + "@" + roles[role]["manifest_digest"], "pinned build dependency")
        refs[role] = reference
    return refs


def script_input(relative):
    return relative in CHECK_INPUTS or (relative.startswith(SCRIPT_DIRS) and not relative.startswith("release/trust/")
                                        and relative.endswith((".py", ".sh")))


def check_assets(assets):
    required = (*DRILL_ASSETS, *CHECK_INPUTS, "release/bluegreen_isolated.py", "release/migration_planner.py", "release/__init__.py",
                *(case.split("::")[0] for case in (*LINUX_CASES, *POSTGRES_CASES)))
    require(all(SCRIPTS + name in assets for name in required), "incomplete script bundle")


def package(proof_path, archive_path):
    def git(*args):
        return subprocess.run(["git", "-C", ROOT, *args], check=True, stdout=subprocess.PIPE).stdout

    require(git("branch", "--show-current").strip() == b"main", "main checkout")
    require(archive_path.parent.resolve() == ROOT / ".tmp" and archive_path.suffix == ".tar", "local bundle path")
    proof = json.loads(proof_path.read_bytes())
    refs = pinned(proof.get("build_dependencies", proof))
    minimal = {"roles": {role: {"pinned_ref": ref, "manifest_digest": ref.split("@")[1]} for role, ref in refs.items()}}
    roots = [*SOURCES, *(SCRIPTS + name for name in (*SCRIPT_DIRS, *CHECK_INPUTS))]
    paths = sorted(git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *roots).decode().split("\0")[:-1])
    legacy = git("show", HISTORICAL + ":" + OVERLAY)
    require(git("rev-parse", HISTORICAL + ":" + OVERLAY).decode().strip() == OVERLAY_BLOB, "overlay blob")
    context, assets = {}, {}
    with archive_path.open("xb") as output, tarfile.open(fileobj=output, mode="w") as archive:
        def add(name, data):
            header = tarfile.TarInfo(name)
            header.size = len(data)
            header.mode = 0o755 if name.endswith(".sh") else 0o644
            archive.addfile(header, io.BytesIO(data))

        for name in paths:
            path = ROOT / name
            script = name.startswith(SCRIPTS)
            if script and not script_input(name.removeprefix(SCRIPTS)):
                continue
            require(path.is_file() and not path.is_symlink() and path.resolve() == path and not path.name.startswith(".env")
                    and path.suffix.lower() not in {".key", ".pem", ".pfx"} and path.name != "deploy.local.json"
                    and not {"node_modules", ".git", ".ssh.local", ".tmp"}.intersection(Path(name).parts), "bundle path")
            data = path.read_bytes()
            if script and path.suffix == ".pub":
                require(data == git("show", "HEAD:" + name), "uncommitted trust key")
            if path.name == ".npmrc":
                require(not re.search(rb"(?i)(auth|token|password|username)", data), "npm credentials")
            if path.suffix == ".sh":
                require(b"\r" not in data, "shell line endings")
            add("source/" + name, data)
            (assets if script else context)[name] = sha(data)
        check_assets(assets)
        require(context[OVERLAY] != sha(legacy), "bundle contents")
        add("dependencies.json", json.dumps(minimal, sort_keys=True).encode())
        add("legacy-aggregation.go", legacy)
    frozen = {"candidate": context, "assets": assets, "compatibility_commit": HISTORICAL, "overlay": sha(legacy),
              "dependencies": refs, "proof_sha256": digest(minimal)}
    print(json.dumps({"inventory_sha256": digest(frozen), "archive_sha256": sha(archive_path.read_bytes()),
                      "candidate_files": len(context), "script_files": len(assets)}))


def inventory(root):
    context = {name: sha(path.read_bytes()) for name, path in files(root)}
    scripts = root / SCRIPTS
    assets = {}
    for path in sorted(scripts.rglob("*")):
        require(not path.is_symlink() and path.resolve() == path, "script link")
        if path.is_file():
            require(script_input(path.relative_to(scripts).as_posix()), "unexpected script input")
            assets[path.relative_to(root).as_posix()] = sha(path.read_bytes())
    check_assets(assets)
    legacy = (root.parent / "legacy-aggregation.go").read_bytes()
    blob = hashlib.sha1(f"blob {len(legacy)}\0".encode() + legacy).hexdigest()
    require(blob == OVERLAY_BLOB and context[OVERLAY] != sha(legacy), "historical overlay")
    proof = json.loads((root.parent / "dependencies.json").read_bytes())
    refs = pinned(proof)
    return {"candidate": context, "assets": assets, "compatibility_commit": HISTORICAL, "overlay": sha(legacy),
            "dependencies": refs, "proof_sha256": digest(proof)}


def check_vm(boot_id):
    import fcntl

    require(os.geteuid() == 0 and ROOT.name == "source" and ROOT.parent.parent == Path("/opt/sub2api-deploy")
            and re.fullmatch(r"bg-lab-[a-f0-9]{16}", ROOT.parent.name)
            and Path("/proc/sys/kernel/random/boot_id").read_text().strip() == boot_id, "managed VM identity")
    lock = Path("/usr/local/libexec/.sub2api-release-unit.lock")
    info = os.fstat(8)
    require(not lock.is_symlink() and lock.is_file() and os.path.samestat(info, lock.stat())
            and info.st_uid == info.st_gid == 0 and info.st_nlink == 1 and info.st_mode & 0o7777 == 0o600, "VM unit lock")
    fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(shutil.disk_usage(ROOT).free >= 8 * 1024**3, "VM free space")


def build(context, source, refs, role, stack):
    identity = digest(source)[:40]
    tag = "sub2api:vm-bg-" + secrets.token_hex(12)
    arguments = ["--build-arg", "BUILDKIT_SYNTAX=" + refs["frontend"]]
    for name in ("node", "golang", "alpine", "postgres"):
        arguments.extend(["--build-arg", name.upper() + "_IMAGE=" + refs[name]])
    docker("buildx", "build", "--load", "--platform=linux/amd64", "--pull=false", "--network=host", *arguments,
           "--build-arg", "COMMIT=" + identity, "--build-arg", "VERSION=0.0.0-vm-" + role,
           "--build-arg", "DATE=2026-01-01T00:00:00Z", "--build-arg", "SOURCE_DATE_EPOCH=1767225600",
           "--label", "sub2api.isolated=" + digest(source), "-t", tag, str(context), timeout=3600)
    stack.callback(docker, "image", "rm", tag)
    image = docker("image", "inspect", "-f", "{{.Id}}", tag)
    require(valid_image(image), "isolated build")
    version = subprocess.run(["docker", "run", "--rm", "--pull=never", "--network", "none", "--entrypoint",
                              "/app/sub2api", image, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             check=True, timeout=30, text=True).stdout
    require(identity in version and "0.0.0-vm-" + role in version, "embedded source identity")
    return image


LEGACY = r'''
assets_dir=$1 state_dir=$2 deploy_dir=$2 release_id=$3 network=$4 candidate_image_id=$5 action=$6 database=$7
active_container="$network-blue" context_profile=297 active_release_id=296-isolated
source "$assets_dir/compose-contract.sh"
source "$assets_dir/downtime.sh"
[[ $network =~ ^bg-[0-9a-f]{20}$ && $release_id =~ ^297-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
docker() {
  if [[ $* == 'ps -q --no-trunc' ]]; then
    command docker "$@" --filter "network=$network"
  else
    command docker "$@"
  fi
}
downtime_nginx_state() {
  local containers
  containers=$(command docker ps -aq --no-trunc --filter "network=$network" --filter "name=^$network-nginx$") || return 1
  [[ -z $containers ]] && printf 'inactive\n'
}
assert_downtime_frozen() {
  local sessions clients
  [[ $(docker inspect -f '{{.Image}}' "$active_container") == "$(<"$state_dir/pre-image-id")" ]] || return 1
  sessions=$(docker exec "$network-postgres" psql -XAt -U postgres -d "$database" -c \
    "SELECT count(*) + (SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'") || return 1
  clients=$(docker exec "$network-redis" redis-cli --raw CLIENT LIST | awk '/^id=/ {n++; next} NF {exit 1} END {print n+0}') || return 1
  [[ $sessions == 0 && $clients == 1 ]]
}
case $action in
  fence)
    prepare_billing_review
    runtime=$(downtime_runtime)
    [[ $runtime == "$(<"$state_dir/old-container-id") $(<"$state_dir/pre-image-id") "*' running' ]]
    billing_writer_fence old "${runtime%% *}" "$runtime"
    printf '%s\n' "${runtime% *}" > "$state_dir/downtime-stop-intent" ;;
  review)
    stopped=$(downtime_stop_identity)
    printf '%s\n' "$stopped" > "$state_dir/downtime-stopped"
    assert_legacy_handoff ordinary-to-managed check ;;
  verify-audit)
    billing_audit_digest "$(<"$state_dir/downtime-stop-intent")" "$(downtime_stop_identity)" >/dev/null ;;
  ordinary-to-managed|managed-to-ordinary)
    assert_legacy_handoff "$action"
    if [[ $action == ordinary-to-managed ]]; then
      record_billing_state start-intent "$release_id" "$candidate_image_id" "$release_id-active"
    fi ;;
  *) exit 1 ;;
esac
'''


def legacy_control(lab, action, expected=0):
    directory = lab.root / ("altered-audit" if action == "verify-audit" else "legacy")
    if action == "fence":
        directory.mkdir()
        history = (lab.empty_billing_proof() + "\n").encode()
        publish_review(directory / "billing-history", history)
        precheck = {"schema": 1, "release_id": lab.release, "old_image_id": ORIGINAL,
                    "history_sha256": sha(history), "historical_quota": "verified", "source_id": lab.network,
                    "through": "isolated-empty", "unresolved": 0, "reviewer": "isolated-empty-fixture"}
        publish_review(directory / "billing-precheck.json", json.dumps(precheck).encode())
        (directory / "old-container-id").write_text(lab.containers["blue"][0] + "\n")
        (directory / "pre-image-id").write_text(ORIGINAL + "\n")
        (directory / ".env").touch()
        service = {"image": lab.apps["bootstrap"], "networks": ["fixture"],
                   "volumes": [{"type": "bind", "source": str(lab.data), "target": "/app/data"}]}
        (directory / "docker-compose.yml").write_text(json.dumps({"name": lab.network, "services": {"sub2api": service},
            "networks": {"fixture": {"external": True, "name": lab.network}}}))
    command("bash", "-euo", "pipefail", "-c", LEGACY, "legacy", RELEASE, directory, lab.release, lab.network,
            lab.apps["bootstrap"], action, DB, timeout=180, expected=expected)


def publish_review(path, raw):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(raw)
    Path(staged.name).replace(path)


def legacy_audit(lab, empty):
    directory = lab.root / "legacy"
    request = directory / "billing-request"
    require((directory / "billing-history").read_bytes() == (empty + "\n").encode(), "changed isolated history")
    ledger = directory / "billing-ledger"
    publish_review(ledger, (json.dumps({"isolated_empty": empty, "release_id": lab.release}) + "\n").encode())
    stopped = (directory / "downtime-stopped").read_text().strip()
    audit = directory / "billing-audit.json"
    publish_review(audit, json.dumps({"schema": 1, "release_id": lab.release, "stopped": stopped, "historical_quota": "verified",
        "precheck_sha256": sha((directory / "billing-precheck.json").read_bytes()), "final_delta": "verified",
        "deferred_writes": "settled", "balance": "verified", "unresolved": 0, "ledger_sha256": sha(ledger.read_bytes()),
        "reviewer": "isolated-empty-fixture"}).encode())
    proof = request.read_bytes() + (sha(audit.read_bytes()) + "\n").encode()
    altered = shutil.copytree(directory, lab.root / "altered-audit")
    publish_review(altered / "billing-reconciliation", proof)
    legacy_control(lab, "verify-audit")
    publish_review(altered / ledger.name, ledger.read_bytes() + b"\n")
    legacy_control(lab, "verify-audit", expected=1)
    require(not (directory / "billing-approved").exists(), "altered ledger accepted")
    publish_review(directory / "billing-reconciliation", proof)
    return sha(proof)


def legacy_review(lab):
    directory = lab.root / "legacy"
    with ThreadPoolExecutor(max_workers=1) as executor:
        review = executor.submit(legacy_control, lab, "review")
        wait_until(lambda: (directory / "billing-request").is_file() or review.done(), 60)
        if review.done():
            review.result()
            raise RuntimeError("isolated billing review ended without audit")
        request_second = (directory / "billing-request").stat().st_mtime_ns // 10**9
        wait_until(lambda: int(time.time()) > request_second, 5)
        empty = lab.empty_billing_proof()
        proof = legacy_audit(lab, empty)
        review.result()
    require((directory / "billing-approved").read_bytes() == (proof + "\n").encode(), "billing approval")
    return empty, {"billing_proof_sha256": proof, "billing_precheck_sha256": sha((directory / "billing-precheck.json").read_bytes()),
                   "billing_ledger_sha256": sha((directory / "billing-ledger").read_bytes())}


def legacy_transfer(lab, direction, proof):
    legacy_control(lab, direction)
    expected = direction + ":" + proof
    require((lab.root / "legacy" / ("billing-" + direction + "-done")).read_bytes() == (proof + "\n").encode()
            and lab.redis("GET", "billing:writer-mode") == expected
            and (lab.data / ".sub2api-billing-mode").read_bytes() == expected.encode()
            and (lab.data / ".sub2api-billing-candidate").read_bytes() == (proof + ":" + lab.instance("bootstrap")).encode(),
            "downtime billing mode")


def legacy_rejection(state, compatible, source_digest):
    require(valid_sha(source_digest), "bootstrap source")
    release = f"297-{source_digest[:12]}-{int(time.time())}-{secrets.token_hex(4)}"
    gate = {"isolated_only": True, "manifest": {"release_id": release, "production_current_image_id": ORIGINAL},
            "evidence": {"candidate_image_id": compatible}}
    with ExitStack() as stack:
        lab = Lab(state, gate, stack)
        lab.database()
        lab.start("blue", ORIGINAL, ["-v", f"{lab.data}:/app/data", "-e", "UPSTREAM_SYNC_AUTO_ENABLED=false",
                                     "--health-cmd", "wget -qO- http://127.0.0.1:8080/health", "--health-interval", "3s"])
        old = lab.name("blue")
        wait_until(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", old) == "healthy", 180)
        query = "SELECT filename,checksum FROM schema_migrations ORDER BY filename"
        before = lab.sql(query)
        require(before and docker("inspect", "-f", "{{.State.Health.Status}}", old) == "healthy", "296 health")
        docker("exec", old, "wget", "-qO-", "http://127.0.0.1:8080/health")
        sockets = docker("exec", old, "cat", "/proc/net/tcp", "/proc/net/tcp6")
        listening = {fields[1].split(":")[-1] for line in sockets.splitlines()
                     if (fields := line.split()) and len(fields) > 3 and fields[3] == "0A"}
        require("1F90" in listening and f"{18081:04X}" not in listening, "296 missing release listener")
        lab.helper("bg_probe", old, old, expected=1)
        lab.helper("bg_slot_identity", old, "18080", ORIGINAL, expected=1)
        try:
            lab.ready("blue", True)
        except RuntimeError as error:
            require("explicit downtime bootstrap" in str(error), "296 rejection reason")
        else:
            raise RuntimeError("original 296 unexpectedly admitted")
        require(lab.sql(query) == before and not (lab.root / "proxy").exists(), "296 early pause")
        lab.apps["bootstrap"] = compatible
        legacy_control(lab, "fence")
        lab.stop("blue")
        empty, review = legacy_review(lab)
        proof = review["billing_proof_sha256"]
        dirty, flushing = "billing:upq:dirty", "billing:upq:flushing"
        require(lab.redis("SADD", dirty, "1:openai") == "1", "isolated dirty quota")
        lab.rejected_quota_handoff("bootstrap", proof)
        require(lab.redis("HSET", flushing, "1:openai", "legacy") == "1"
                and lab.redis("SREM", dirty, "1:openai") == "1", "isolated claimed quota")
        lab.rejected_quota_handoff("bootstrap", proof)
        require(lab.redis("HDEL", flushing, "1:openai") == "1" and lab.empty_billing_proof() == empty,
                "isolated quota reconciliation")
        stale = ["billing:balance:1", "billing:user_platform_quota:1:openai"]
        require(lab.redis("SET", stale[0], "17") == "OK" and lab.redis("HSET", stale[1], "daily_usage", "17") == "1",
                "isolated stale billing cache")
        legacy_transfer(lab, "ordinary-to-managed", proof)
        require(lab.redis("EXISTS", *stale) == "0", "old cache removed")
        lab.activate("bootstrap")
        lab.start_app("bootstrap", True, mode="downtime")
        lab.billing_handoff("bootstrap", proof, "managed-to-ordinary", "billing writers still active")
        lab.stop("bootstrap")
        legacy_transfer(lab, "managed-to-ordinary", proof)
        lab.start("ordinary", compatible, ["-v", f"{lab.data}:/app/data", "-e", "UPSTREAM_SYNC_AUTO_ENABLED=false",
                  "--health-cmd", "wget -qO- http://127.0.0.1:8080/health", "--health-interval", "3s"])
        wait_until(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", lab.name("ordinary")) == "healthy", 180)
        lab.billing_handoff("bootstrap", proof, "ordinary-to-managed", "billing writers still active")
        lab.stop("ordinary")
        require(lab.sql(query) == before, "downtime bootstrap history")
        return {"commit": ORIGINAL_COMMIT, "image": ORIGINAL, "history_sha256": sha(before.encode()),
                "paused_before_migration_and_route": True, "bootstrap_boot_id": lab.boot["bootstrap"],
                **review, "ordinary_resumed": True}


def isolated_gate(context, inventory_data, old, candidate, scenario, source):
    steps = []
    if scenario != "empty":
        for name, raw in EXPANSIONS.items():
            require((context / "backend/migrations" / name).read_bytes() == raw, "synthetic SQL")
            steps.append({"filename": name, "raw_sha256": sha(raw), "checksum": migration_checksum(raw), "kind": "expand"})
    catalog = discover_migration_catalog(context)
    prefix = {"empty": 0, "expand": 0, "prefix": 1, "complete": 2}[scenario]
    pending = [{key: step[key] for key in ("filename", "checksum")} for step in steps[prefix:]]
    missing = {step["filename"] for step in pending}
    history = [{key: row[key] for key in ("filename", "checksum")} for row in catalog if row["filename"] not in missing]
    snapshot = {"current_image_id": old, "production_current_commit_sha": digest(compatibility(inventory_data))[:40],
                "schema_migrations": history}
    identity = digest(source)[:40]
    now = int(time.time())
    baseline = {"production_current_image_id": old, "production_snapshot_sha256": digest(snapshot),
                "catalog_sha256": catalog_sha256(catalog), "checksum_policy_sha256": checksum_policy_sha256()}
    manifest = {
        **baseline, "schema": 2, "profile": "297", "deployment_mode": "blue-green", "commit_sha": identity,
        "release_id": f"297-{identity[:12]}-{now}-{secrets.token_hex(4)}", "created_at": now, "expires_at": now + 14400,
        "recovery_gate": {"mode": "specialized"}, "release_asset_sha256": inventory_data["assets"],
        "runner_sha256": inventory_data["assets"][SCRIPTS + "release/bluegreen_isolated.py"], "migration_catalog": catalog,
        "build_dependencies": {"roles": {key: {"pinned_ref": value} for key, value in inventory_data["dependencies"].items()}},
        "online_migration": {"schema": 1, "steps": steps, "limits": {"lock_timeout_ms": 2000,
            "statement_timeout_ms": 30000, "index_timeout_ms": 900000, "batch_size": 1000, "batch_interval_ms": 100}},
    }
    return {"isolated_only": True, "isolated_snapshot": snapshot, "gate_version": 2, "profile_id": 297,
            "manifest": manifest, "evidence": {**baseline, "candidate_image_id": candidate,
                "migration_evidence": {"pending": pending, "existing_checksums_verified": True}}}


def compatibility(inventory_data):
    return {**inventory_data["candidate"], OVERLAY: inventory_data["overlay"]}


def run(expected, boot_id, scenario):
    check_vm(boot_id)
    frozen = inventory(ROOT)
    require(valid_sha(expected) and digest(frozen) == expected, "frozen inventory")
    if scenario == "linux":
        linux_checks(expected)
        return
    original = frozen["candidate"]
    baseline = compatibility(frozen)
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT.parent, prefix="run-")))
        context = work / "context"
        for name, path in files(ROOT):
            destination = context / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            destination.chmod(0o755 if name.endswith(".sh") else 0o644)
        require({name: sha(path.read_bytes()) for name, path in files(context)} == original, "copied build inputs")
        shutil.copyfile(ROOT.parent / "legacy-aggregation.go", context / OVERLAY)
        require(sha((context / OVERLAY).read_bytes()) == baseline[OVERLAY], "copied historical overlay")
        old = build(context, baseline, frozen["dependencies"], "compat", stack)
        bootstrap = legacy_rejection(work, old, digest(baseline))
        shutil.copyfile(ROOT / OVERLAY, context / OVERLAY)
        target = dict(original)
        if scenario != "empty":
            for name, raw in EXPANSIONS.items():
                relative = "backend/migrations/" + name
                with (context / relative).open("xb") as sql:
                    sql.write(raw)
                target[relative] = sha(raw)
        require({name: sha(path.read_bytes()) for name, path in files(context)} == target, "candidate inputs")
        candidate = build(context, target, frozen["dependencies"], "candidate", stack)
        gate = isolated_gate(context, frozen, old, candidate, scenario, target)
        gate["isolated_inventory_sha256"] = expected
        (work / "production-snapshot.json").write_text(json.dumps(gate["isolated_snapshot"]))
        exercise(work, gate)
        require(digest(inventory(ROOT)) == expected, "immutable source after exercise")
        changes = {key: {"compatibility": baseline.get(key), "candidate": target.get(key)}
                   for key in sorted(set(baseline) | set(target)) if baseline.get(key) != target.get(key)}
        report = {"isolated_only": True, "scenario": scenario, "frozen_sha256": expected, "legacy": bootstrap,
                  "compatible_source": digest(baseline), "candidate_source": digest(target), "changes": changes,
                  "compatible_image_id": old, "candidate_image_id": candidate, "dependencies": frozen["dependencies"],
                  "drill": gate["evidence"]["bluegreen_drill"], "peak": gate["evidence"]["dual_instance_peak"]}
    with (ROOT.parent / f"observed-{scenario}.json").open("x", encoding="utf-8") as output:
        json.dump(report, output, sort_keys=True, allow_nan=False)
    print("isolated_report_sha256=" + digest(report))


def linux_passed(path):
    cases = list(ET.parse(path).iter("testcase"))
    expected = []
    for node in LINUX_CASES:
        filename, *classes, name = node.split("::")
        expected.append((".".join([Path(filename).stem, *classes]), name))
    for case in cases:
        classname = "." + case.get("classname", "")
        matches = [entry for entry in expected if classname.endswith("." + entry[0]) and case.get("name") == entry[1]]
        if len(matches) != 1 or list(case):
            return False
        expected.remove(matches[0])
    return not expected


def linux_checks(expected):
    output = ROOT.parent / "linux-checks"
    output.mkdir(mode=0o700)
    log, junit = output / "pytest.log", output / "pytest.xml"
    tests = ROOT / SCRIPTS / "tests/release"
    require('assertRaisesRegex(RuntimeError, "unsafe state")' in (tests / "test_supervisor.py").read_text(),
            "supervisor unsafe state assertion")
    environment = dict(os.environ, SUB2API_APP_ROOT="/opt/sub2api-src", SUB2API_RUN_ROOT=str(output / "runs"),
                       PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", TMPDIR=str(output))
    with log.open("xb") as stream:
        result = subprocess.run([sys.executable, "-IB", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", "/dev/null",
                                 "--rootdir", str(ROOT), "--junitxml", str(junit), *(SCRIPTS + case for case in LINUX_CASES)],
                                cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT, timeout=900)
    report = {"frozen_sha256": expected, "exit": result.returncode, "log_sha256": sha(log.read_bytes()),
              "junit_sha256": sha(junit.read_bytes()) if junit.is_file() else None,
              "cases": len(LINUX_CASES), "all_passed": result.returncode == 0 and junit.is_file() and linux_passed(junit),
              "unchanged": digest(inventory(ROOT)) == expected}
    (output / "results.json").write_text(json.dumps(report, sort_keys=True))
    require(report["all_passed"] and report["unchanged"], "Linux regression")
    print("linux_report_sha256=" + digest(report))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--proof", type=Path)
    parser.add_argument("--inventory", action="store_true")
    parser.add_argument("--case-list", choices=("linux", "postgres"))
    parser.add_argument("--frozen-sha256")
    parser.add_argument("--boot-id")
    parser.add_argument("--scenario", choices=("linux", "empty", "expand", "prefix", "complete"))
    args = parser.parse_args()
    if args.case_list:
        for case in LINUX_CASES if args.case_list == "linux" else POSTGRES_CASES:
            print(SCRIPTS + case)
    elif args.bundle:
        require(args.proof and not (args.inventory or args.scenario or args.boot_id or args.frozen_sha256), "bundle arguments")
        package(args.proof, args.bundle)
    elif args.inventory:
        print(digest(inventory(ROOT)))
    else:
        require(args.frozen_sha256 and args.boot_id and args.scenario, "isolated run arguments")
        run(args.frozen_sha256, args.boot_id, args.scenario)


if __name__ == "__main__":
    main()
