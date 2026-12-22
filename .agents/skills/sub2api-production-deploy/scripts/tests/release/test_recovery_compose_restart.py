"""Check the release-specific restart mount in live and copied Compose models."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ASSETS = Path(__file__).resolve().parents[2] / "maintenance/release"
BASH = shutil.which("bash") or (r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else None)
pytestmark = pytest.mark.skipif(not BASH or not shutil.which("jq"), reason="requires Bash and jq")
OWNER = "298-475438424f8a-1797618550-c984893a"


def model(root="/opt/sub2api", owner=OWNER, suffix="active"):
    return {
        "environment": {"SUB2API_INSTANCE_ID": f"{owner}-{suffix}"},
        "container_name": "sub2api" if suffix == "active" else f"sub2api-candidate-{owner}",
        "command": ["/bin/sh", "/run/sub2api-rollback/start.sh"],
        "volumes": [
            {"type": "bind", "source": f"{root}/data", "target": "/app/data"},
            {
                "type": "bind",
                "source": f"/opt/sub2api/releases/{owner}/restart-input",
                "read_only": True,
                "target": "/run/sub2api-rollback",
                "bind": {"create_host_path": False},
            },
        ],
    }


def render(service, root="/opt/sub2api", *, invalid=False):
    script = r"""
set -Eeuo pipefail
source ./recovery-compose.sh
_recovery_compose_config() { cat; }
_recovery_compose_model "$1" render
"""
    result = subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", script, "check", root],
        cwd=ASSETS, env={**os.environ, "MSYS2_ARG_CONV_EXCL": "*"},
        input=json.dumps({"services": {"sub2api": service}}), capture_output=True, text=True, timeout=20,
    )
    if invalid:
        assert result.returncode != 0 and not result.stdout.strip()
        return
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]["sub2api"]


@pytest.mark.parametrize("suffix", ["active", "candidate"])
def test_only_the_bound_restart_input_is_portable(suffix):
    other = "/private/restore"
    before = render(model(suffix=suffix))
    assert before == render(model(other, suffix=suffix), other)
    assert before["volumes"][1]["source"] == f"<COMPOSE_ROOT>/releases/{OWNER}/restart-input"
    changed = model(other, OWNER.replace("298-", "301-"), suffix)
    assert before != render(changed, other)
    drift = model(other, suffix=suffix)
    drift["volumes"][0]["source"] = "/opt/sub2api/data"
    assert before != render(drift, other)


@pytest.mark.parametrize("change", [
    "mount", "instance", "container", "command", "type", "read_only", "create", "missing_flag",
    "missing", "multiple", "nested", "target", "legacy", "relative",
])
def test_inconsistent_or_writable_restart_is_rejected(change):
    app = model()
    bind = app["volumes"][1]
    if change == "mount":
        bind["source"] = bind["source"].replace("298-", "301-")
    elif change == "instance":
        app["environment"]["SUB2API_INSTANCE_ID"] += "-extra"
    elif change == "container":
        app["container_name"] = "other"
    elif change == "command":
        app["command"] = ["/app/sub2api"]
    elif change == "type":
        bind["type"] = "volume"
    elif change == "read_only":
        bind["read_only"] = False
    elif change == "create":
        bind["bind"]["create_host_path"] = True
    elif change == "missing_flag":
        del bind["bind"]
    elif change == "missing":
        app["volumes"].pop()
    elif change == "multiple":
        app["volumes"].append(dict(bind))
    elif change == "nested":
        app["volumes"].append(dict(bind, target=bind["target"] + "/active"))
    elif change == "target":
        bind["target"] = "/other"
    elif change == "legacy":
        app = model(owner=OWNER.replace("298-", "296-"))
    elif change == "relative":
        bind["source"] = "./releases/" + OWNER + "/restart-input"
    render(app, invalid=True)


def test_older_compose_only_rewrites_local_paths():
    assert render({"volumes": model()["volumes"][:1]}) == {
        "volumes": [{"type": "bind", "source": "<COMPOSE_ROOT>/data", "target": "/app/data"}],
    }
