"""Offline execution of the generated production slot bootstrap with a signed old Gate."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release import cli
from release.production_bootstrap import bootstrap_production


REFUSAL = b"wget: can't connect to remote host (127.0.0.1): Connection refused\n"


@pytest.mark.parametrize("profile,mode,selection", [
    ("298", "downtime", "pinned"), ("298", "downtime", "drift"), ("298", "downtime", None),
    ("298", "blue-green", None), ("297", "downtime", None),
])
def test_deploy_selects_only_the_explicit_downtime_bootstrap(monkeypatch, tmp_path, profile, mode, selection):
    args = SimpleNamespace(profile=profile, deployment_mode=mode, commit="a" * 40,
                           release_id=f"{profile}-aaaaaaaaaaaa-1-deadbeef")
    doctor = Mock(commit=args.commit, profile={"name": profile})
    doctor.run.side_effect = [{}, RuntimeError("reached snapshot")]
    runner = doctor._ssh.return_value
    runner.run.return_value.values = {"blue_green_ready": "false"}
    monkeypatch.setattr(cli, "RUN_ROOT", tmp_path)
    for name in ("_event_logger", "install_vm_validator", "ensure_backup_capacity"):
        monkeypatch.setattr(cli, name, Mock())
    if selection:
        args.billing_database_baseline_sha256 = "1" * 64
        manifest = dict(vars(args), schema=2, launch_mode="worker", new_migrations=[])
        directory = tmp_path / args.release_id
        directory.mkdir()
        (directory / "manifest.json").write_text(json.dumps(manifest))
        if selection == "drift":
            args.billing_database_baseline_sha256 = "2" * 64
            with pytest.raises(RuntimeError, match="selection changed"):
                cli.deploy(args, acquire_lock=False, local_doctor=doctor)
            runner.run.assert_not_called()
            return
    with pytest.raises(RuntimeError, match="蓝绿暂停" if mode == "blue-green" else "reached snapshot"):
        cli.deploy(args, acquire_lock=False, local_doctor=doctor)
    runner.run.assert_called_once()
    assert ("slot_policy=downtime-298\n" in runner.run.call_args.args[1]) == (selection == "pinned")


def run_slot(tmp_path, *, target="298", selected=True, old="296", fault="", rc=1, error=REFUSAL, body=b""):
    bash = shutil.which("bash")
    if not bash or not shutil.which("jq") or not shutil.which("openssl"):
        pytest.skip("Bash, jq and OpenSSL are required")
    runner = Mock()
    bootstrap_production(target, runner, billing_downtime=selected)
    call = runner.run.call_args
    assert call.args[0] == "racknerd" and not call.kwargs.get("allow_stderr")
    slot = call.args[1].split("#!/usr/bin/env bash", 1)[1]
    slot = slot.replace("/opt/sub2api/releases", "releases").replace("/opt/sub2api-release-trust/vm-gate-ed25519.pub", "pub")
    commit = "a" * 40
    image = "sha256:" + "b" * 64
    rid = f"{old}-{commit[:12]}-1-deadbeef"
    instance = rid + "-active"
    claim = tmp_path / "releases" / rid / ".consumed"
    claim.mkdir(parents=True)
    gate = dict(gate_version=2, profile_id=int(old), evidence=dict(candidate_image_id=image),
                manifest=dict(profile="297" if fault == "profile" else old, release_id=rid, deployment_mode="downtime",
                              commit_sha=commit, version="0.2.33-baiyu"))
    (claim / "gate.json").write_bytes(json.dumps(gate).encode())
    (claim / "release_id").write_bytes(f"release_id={rid}\n".encode())
    (tmp_path / "data").mkdir()
    (tmp_path / "data/.sub2api-active-instance").write_bytes(b"other" if fault == "marker" else instance.encode())
    original = f"container=sub2api\nport=18080\nimage_id={image}\n"
    if fault not in {"short", "legacy"}:
        original += f"release_id={rid}\ninstance_id={instance}\n"
    if fault == "drift":
        original = original.replace("-active", "-candidate")
    (tmp_path / "slot").write_bytes(original.encode())
    if fault == "intent":
        (tmp_path / "releases/.slot-bootstrap-intent").write_bytes(original.encode())
    if fault == "ready":
        body = json.dumps(dict(schema=1, instance_id=instance, ready=True, billing_managed=True,
                               background_ready=True, background_failed=False, draining=False,
                               boot_id="boot", pending_settlements=0)).encode()
    (tmp_path / "body").write_bytes(body)
    (tmp_path / "error").write_bytes(error)
    setup = r"""
set -Eeuo pipefail
active_slot=slot active_container=sub2api active_port=18080 active_image=$IMAGE
claim=releases/$RID/.consumed
openssl() { "$OPENSSL_BIN" "$@"; }
openssl genpkey -algorithm Ed25519 -out key
openssl pkey -in key -pubout -out pub
openssl pkeyutl -sign -inkey key -rawin -in "$claim/gate.json" -out "$claim/gate.sig"
if [[ $FAULT == signature ]]; then printf x >> "$claim/gate.sig"; fi
mkdir scratch
export TMPDIR=$PWD/scratch
jq() { command jq "$@" | tr -d '\r'; }
timeout() {
  shift
  case "$*" in
    'docker inspect sub2api')
      if [[ $FAULT == legacy ]]; then echo '[{"Config":{"Env":[]}}]'; return; fi
      printf '[{"Image":"%s","State":{"Health":{"Status":"healthy"}},"Config":{"Env":["SUB2API_INSTANCE_ID=%s-active","SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance"]},"Mounts":[{"Source":"%s/data","Destination":"/app/data","RW":true}]}]\n' "$IMAGE" "$RID" "$PWD" ;;
    'docker exec sub2api /app/sub2api --version') echo "Sub2API 0.2.33-baiyu (commit: $COMMIT, built: fixture)" ;;
    'docker inspect -f {{.HostConfig.NetworkMode}} sub2api') echo bridge ;;
    'docker exec sub2api wget -q -T 3 -O - http://127.0.0.1:18081/internal/release')
      echo called >> calls
      cat body
      cat error >&2
      return "$RC" ;;
    *) return 125 ;;
  esac
}
"""
    env = {k: v for k, v in os.environ.items() if k not in {"BASH_ENV", "ENV", "SHELLOPTS"}}
    env.update(IMAGE=image, RID=rid, COMMIT=commit, RC=str(rc), FAULT=fault, MSYS2_ARG_CONV_EXCL="*",
               OPENSSL_BIN=Path(shutil.which("openssl")).as_posix())
    result = subprocess.run([bash, "--noprofile", "--norc", "-s"], input=(setup + slot).encode(),
                            env=env, cwd=tmp_path, capture_output=True, timeout=30)
    assert (tmp_path / "slot").read_bytes() == original.encode()
    assert not (tmp_path / "releases/.slot-bootstrap-verified").exists()
    assert (tmp_path / "scratch").is_dir() and not list((tmp_path / "scratch").iterdir()), result.stderr
    return result


def test_verified_296_refusal_only_reports_unavailable(tmp_path):
    assert len(REFUSAL) == 67
    assert hashlib.sha256(REFUSAL).hexdigest() == "ac153337d03607c359202699b7295059f289e6168a20889e7ca52755271f36eb"
    result = run_slot(tmp_path)
    assert result.returncode == 0 and result.stderr == b"", result.stderr
    assert b"blue_green_ready=false\n" in result.stdout and len(result.stdout) == 148
    assert (tmp_path / "calls").read_text().splitlines() == ["called"]


@pytest.mark.parametrize("old", ["296", "297"])
def test_valid_probe_still_ready(tmp_path, old):
    result = run_slot(tmp_path, old=old, fault="ready", rc=0, error=b"")
    assert result.returncode == 0 and result.stderr == b"" and b"blue_green_ready=true\n" in result.stdout


@pytest.mark.parametrize("kwargs", [{"target": "297"}, {"selected": False}, {"old": "297"}])
def test_other_modes_and_slots_keep_probe_diagnostic(tmp_path, kwargs):
    result = run_slot(tmp_path, **kwargs)
    assert result.stderr == REFUSAL and b"blue_green_ready=true" not in result.stdout


@pytest.mark.parametrize("old", ["295", "296"])
def test_ordinary_legacy_three_field_slot_without_instance(tmp_path, old):
    result = run_slot(tmp_path, selected=False, old=old, fault="legacy")
    assert result.returncode == 0 and not result.stderr and b"blue_green_ready=false\n" in result.stdout
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("fault", ["signature", "marker", "profile", "short", "legacy", "drift", "intent"])
def test_cannot_accept_refusal_for_unverified_slot(tmp_path, fault):
    result = run_slot(tmp_path, fault=fault)
    assert result.returncode != 0 and result.stdout == b""
    if fault in {"signature", "marker", "profile"}:
        assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("rc,error,body", [
    (124, REFUSAL, b""), (2, REFUSAL, b""), (0, REFUSAL, b""), (1, REFUSAL, b"{}"),
    (1, b"docker error\n", b""), (1, REFUSAL + b"\n", b""), (1, b"", b""), (0, b"", b"{}"),
])
def test_other_probe_failures_block_and_retain_diagnostics(tmp_path, rc, error, body):
    result = run_slot(tmp_path, rc=rc, error=error, body=body)
    assert result.returncode != 0 and result.stdout == b"" and result.stderr == error
