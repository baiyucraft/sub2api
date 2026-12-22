from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest


CLEANER = Path(__file__).resolve().parents[2] / "release/vm-space-clean.sh"
NEEDED = "43717442635"
BASE_FREE = 37_640_691_712
DEVICE = "2051"
TOTAL = 66_571_993_088
AFTER_FREE = 43_440_691_712

STUB = r"""
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["CACHE_FIXTURE"])
state_path = root / "state.json"
state = json.loads(state_path.read_bytes())
cmd, *args = sys.argv[1:]
with (root / "calls").open("a", encoding="utf-8") as log:
    log.write(json.dumps([cmd, *args]) + "\n")

if cmd == "curl":
    assert "--unix-socket" in args
    assert args[-1] == "http://localhost/system/df?type=build-cache"
    print(json.dumps({"BuildCache": state["records"]}))
elif cmd == "docker":
    assert args[:2] == ["--context", "default"]
    args = args[2:]
    if args[:3] == ["context", "inspect", "default"]:
        print(state.get("endpoint", "unix://" + (root / "socket").as_posix()))
    elif args[:2] == ["info", "--format"]:
        if args[2] == "{{.DockerRootDir}}":
            print((root / "docker").as_posix())
        else:
            assert args[2] == "{{.ID}}"
            print("fixture-daemon")
    elif args == ["buildx", "inspect", "default"]:
        print("Name: default")
        print("Driver:", state.get("driver", "docker"))
        print("Name: default")
        print("Endpoint: default")
        print("Status: running")
        print("BuildKit version: v0.28.0")
    elif args[:2] == ["buildx", "du"]:
        assert args[2:] == ["--builder", "default", "--filter", 'private=""', "--format", "{{json .}}"]
        for row in state["records"]:
            if state.get("filter_drift") or not row["Shared"]:
                print(json.dumps(dict(ID=row["ID"], Shared=row["Shared"], Reclaimable=not row["InUse"])))
    elif args[:2] == ["buildx", "prune"]:
        assert args[2:] == ["--builder", "default", "--all", "--force", "--filter", 'private=""',
                            "--max-used-space", "1gb", "--reserved-space", "1gb"]
        if state.get("prune_failure"):
            sys.exit(42)
        if not state.get("no_change"):
            state["free"] = state["after_free"]
            state["records"] = [row for row in state["records"] if row["Shared"]]
            if state.get("shared_loss"):
                state["records"] = []
            state_path.write_text(json.dumps(state), encoding="utf-8")
            (root / "free_bytes").write_text(str(state["free"]) + "\n", encoding="ascii", newline="\n")
    elif args[:2] in (["ps", "--all"], ["image", "ls"], ["volume", "ls"]):
        print("protected")
    else:
        sys.exit("unexpected Docker command")
else:
    sys.exit("unexpected command")
"""

SHELL_STUBS = {
    "flock": '[[ "$*" == "-n 9" && $CACHE_LOCK_BUSY == False ]]',
    "readlink": '[[ $1 == -e && $2 == -- ]] && printf "%s\\n" "$3"',
    "ps": 'if [[ $CACHE_BUILD_BUSY == True ]]; then printf "docker docker --context default buildx build .\\n"; fi',
    "stat": r'''
[[ $1 == -Lc && $3 == -- ]]
device=2051
if [[ $CACHE_WRONG_DISK == True && $4 == */drills ]]; then device=9000; fi
if [[ $2 == %d:%i ]]; then device+=:100; else [[ $2 == %d ]]; fi
printf '%s\n' "$device"
''',
    "df": r'''
[[ $1 == -PB1 && $2 == -- ]]
read -r free < "$CACHE_FIXTURE/free_bytes"
printf 'Filesystem 1-blocks Used Available Use%% Mounted\ntest %s 1000 %s 50%% /test\n' "$CACHE_TOTAL" "$free"
''',
}


@pytest.fixture
def cache_vm(tmp_path):
    bash = shutil.which("bash")
    if os.name == "nt":
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/bin/bash.exe"
        if git_bash.is_file():
            bash = str(git_bash)
    if not bash:
        pytest.skip("Bash is required")
    for path in ("opt", "input", "drills", "docker/buildkit", "containerd", "gates", "bin"):
        (tmp_path / path).mkdir(parents=True)
    (tmp_path / "socket").touch()
    (tmp_path / "gates/release.lock").write_text("preserve existing lock bytes", encoding="utf-8")
    (tmp_path / "stub.py").write_text(STUB, encoding="utf-8")
    for tool in ("docker", "curl"):
        stub = tmp_path / "bin" / tool
        stub.write_text(
            '#!/usr/bin/env bash\nexec "$CACHE_PYTHON" "$CACHE_FIXTURE/stub.py" ' + tool + ' "$@"\n',
            encoding="utf-8", newline="\n",
        )
        stub.chmod(0o700)
    python = tmp_path / "bin/python3"
    python.write_text('#!/usr/bin/env bash\nexec "$CACHE_PYTHON" "$@"\n', encoding="utf-8", newline="\n")
    python.chmod(0o700)
    source = CLEANER.read_text(encoding="utf-8")
    source = source.replace("gate_root=/opt/sub2api-deploy/release-gates", 'gate_root="$CACHE_FIXTURE/gates"')
    source = source.replace("socket=/var/run/docker.sock", 'socket="$CACHE_FIXTURE/socket"')
    source = source.replace("[[ -S $socket ]]", "[[ -f $socket ]]")
    source = source.replace("[[ $docker_root == /var/lib/docker ]]", '[[ $docker_root == "$CACHE_FIXTURE/docker" ]]')
    source = source.replace(
        "cache_paths=(/opt /opt/sub2api-full-recovery-input /var/lib/sub2api-full-recovery-drills",
        'cache_paths=("$CACHE_FIXTURE/opt" "$CACHE_FIXTURE/input" "$CACHE_FIXTURE/drills"',
    )
    source = source.replace(' "$docker_root/buildkit" /var/lib/containerd "$gate_root")',
                            ' "$docker_root/buildkit" "$CACHE_FIXTURE/containerd" "$gate_root")')

    class Fixture:
        def configure(self, **updates):
            state = json.loads((tmp_path / "state.json").read_bytes())
            state.update(updates)
            (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (tmp_path / "free_bytes").write_text(f"{state['free']}\n", encoding="ascii", newline="\n")

        def run(self, *args):
            state = json.loads((tmp_path / "state.json").read_bytes())
            env = {**os.environ, "CACHE_PYTHON": Path(sys.executable).as_posix(),
                   "CACHE_FIXTURE": tmp_path.as_posix(), "CACHE_TOTAL": str(state["total"]),
                   "CACHE_LOCK_BUSY": str(state.get("lock_busy", False)),
                   "CACHE_BUILD_BUSY": str(state.get("build_busy", False)),
                   "CACHE_WRONG_DISK": str(state.get("wrong_disk", False))}
            # Bash uses colon-separated paths even with a native Python stub on Windows.
            bin_path = '$(cygpath -u "$CACHE_FIXTURE")/bin' if os.name == "nt" else "$CACHE_FIXTURE/bin"
            functions = "".join(f"{tool}() (\nset -eu\n{body}\n)\n" for tool, body in SHELL_STUBS.items())
            script = f'export PATH="{bin_path}:$PATH"\n' + functions + source
            command = [bash, "--noprofile", "--norc", "-s", "--", "full-dr-cache", *args]
            if os.name != "nt":
                return subprocess.run(command, input=script, text=True, capture_output=True, env=env, timeout=35)
            # Git Bash descendants may keep a pipe open after Bash exits.
            with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout, \
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr:
                result = subprocess.run(command, input=script, text=True, stdout=stdout, stderr=stderr,
                                        env=env, timeout=35)
                stdout.seek(0)
                stderr.seek(0)
                return subprocess.CompletedProcess(command, result.returncode, stdout.read(), stderr.read())

        def plan(self, threshold=NEEDED):
            result = self.run("dry-run", threshold, DEVICE)
            assert result.returncode == 0, result
            return dict(line.split("=", 1) for line in result.stdout.splitlines())

        def calls(self):
            path = tmp_path / "calls"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def prune_calls(self):
            return [call for call in self.calls() if call[:5] == ["docker", "--context", "default", "buildx", "prune"]]

    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    fixture = Fixture()
    fixture.configure(free=BASE_FREE, after_free=AFTER_FREE, total=TOTAL, records=[
        {"ID": "privaterecord", "Size": 6_786_209_926, "Shared": False, "InUse": False},
        {"ID": "sharedrecord", "Size": 3_033_911_951, "Shared": True, "InUse": False},
    ])
    return fixture


def test_full_dr_cache_matches_plan_and_reports_physical_result(cache_vm, tmp_path):
    before = cache_vm.plan()
    assert before["build_cache_gc_ready"] == "true"
    assert before["build_cache_gc_attempted"] == "false"
    assert before["space_status"] == "insufficient"
    assert before["private_logical_before_bytes"] == "6786209926"
    assert before["free_bytes"] == str(BASE_FREE)
    assert cache_vm.prune_calls() == []

    cache_vm.configure(free=BASE_FREE - 4096)
    result = cache_vm.run("apply", NEEDED, DEVICE, before["plan_sha256"])
    assert result.returncode == 0, result
    after = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert after["space_status"] == "insufficient"
    assert after["build_cache_gc_attempted"] == "true"
    assert after["free_before_bytes"] == str(BASE_FREE - 4096)
    assert after["free_bytes"] == str(AFTER_FREE)
    assert after["build_cache_records_after"] == "1"
    assert after["build_cache_snapshot_after_sha256"] != after["build_cache_snapshot_before_sha256"]
    assert len(cache_vm.prune_calls()) == 1
    assert list((tmp_path / "gates").glob(".full-dr-cache-*.attempt"))
    assert (tmp_path / "gates/release.lock").read_text() == "preserve existing lock bytes"


@pytest.mark.parametrize("scenario", ["prune_failure", "no_change"])
def test_full_dr_cache_plan_runs_at_most_once_even_without_progress(cache_vm, scenario):
    cache_vm.configure(**{scenario: True})
    plan = cache_vm.plan()["plan_sha256"]
    first = cache_vm.run("apply", NEEDED, DEVICE, plan)
    assert first.returncode == (42 if scenario == "prune_failure" else 0), first
    second = cache_vm.run("apply", NEEDED, DEVICE, plan)
    assert second.returncode != 0
    assert len(cache_vm.prune_calls()) == 1


def test_full_dr_cache_rejects_loss_of_a_shared_record(cache_vm):
    cache_vm.configure(shared_loss=True)
    plan = cache_vm.plan()["plan_sha256"]
    result = cache_vm.run("apply", NEEDED, DEVICE, plan)
    assert result.returncode != 0
    assert len(cache_vm.prune_calls()) == 1


def test_full_dr_cache_never_creates_a_missing_release_lock(cache_vm, tmp_path):
    lock = tmp_path / "gates/release.lock"
    lock.unlink()
    assert cache_vm.run("dry-run", NEEDED, DEVICE).returncode != 0
    assert not lock.exists()
    assert cache_vm.prune_calls() == []


@pytest.mark.parametrize("changes", [
    {"lock_busy": True}, {"wrong_disk": True}, {"build_busy": True}, {"driver": "remote"},
    {"endpoint": "tcp://203.0.113.1:2375"}, {"filter_drift": True},
    {"records": [{"ID": "active", "Size": 6_786_209_926, "Shared": False, "InUse": True}]},
    {"records": [{"ID": "unknown", "Size": -1, "Shared": False, "InUse": False}]},
])
def test_full_dr_cache_rejects_unproven_source_before_mutation(cache_vm, changes):
    cache_vm.configure(**changes)
    assert cache_vm.run("dry-run", NEEDED, DEVICE).returncode != 0
    assert cache_vm.run("apply", NEEDED, DEVICE, "a" * 64).returncode != 0
    assert cache_vm.prune_calls() == []


@pytest.mark.parametrize("args", [
    ("dry-run",), ("dry-run", "0", DEVICE), ("dry-run", "1e20", DEVICE), ("dry-run", "0001", DEVICE),
    ("dry-run", "99999999999999999999", DEVICE), ("dry-run", str(TOTAL + 1), DEVICE), ("dry-run", "1024", DEVICE),
    ("dry-run", NEEDED, "1"), ("apply", NEEDED, DEVICE),
])
def test_full_dr_cache_rejects_unbounded_or_missing_inputs(cache_vm, args):
    assert cache_vm.run(*args).returncode != 0
    assert cache_vm.prune_calls() == []


@pytest.mark.parametrize("drift", ["cache_bytes", "fs_size", "threshold", "sufficient", "shortfall_grew"])
def test_full_dr_cache_rejects_drift_since_preview(cache_vm, drift):
    plan = cache_vm.plan()["plan_sha256"]
    threshold = NEEDED
    if drift == "cache_bytes":
        cache_vm.configure(records=[{"ID": "privaterecord", "Size": 6_786_209_927, "Shared": False, "InUse": False}])
    elif drift == "fs_size":
        cache_vm.configure(total=TOTAL + 4096)
    elif drift == "threshold":
        threshold = str(int(NEEDED) + 1)
    elif drift == "shortfall_grew":
        cache_vm.configure(free=BASE_FREE - 1024 ** 3)
    else:
        cache_vm.configure(free=int(NEEDED))
    assert cache_vm.run("apply", threshold, DEVICE, plan).returncode != 0
    assert cache_vm.prune_calls() == []
