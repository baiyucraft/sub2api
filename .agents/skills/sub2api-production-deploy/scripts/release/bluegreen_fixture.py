"""VM-only mixed-version rehearsal. All state is synthetic and disposable."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import copy
import hashlib
import ipaddress
import json
import re
import select
import shutil
from pathlib import Path
import secrets
import struct
import subprocess
import tempfile
import time

from .bluegreen_peak import PeakSampler
from .bluegreen_traffic import Traffic, clock_ms
from .bluegreen_vm import SCENARIOS, binding, digest, online_evidence, require, valid_image, valid_sha


HERE = Path(__file__).resolve().parent
RELEASE = HERE.parent / "maintenance/release"
MARKER = ".sub2api-active-instance"
DB = "sub2api_bluegreen_test"
LOCK = 694208311321144027
HISTORY = "SELECT filename,checksum,xmin FROM schema_migrations ORDER BY filename"
NGINX = """
worker_processes 1;
events { worker_connections 1024; }
http {
    access_log off;
    map $http_upgrade $connection_upgrade { default upgrade; '' close; }
    server {
        listen 8080;
        listen 8082 http2;
        location / {
            proxy_pass http://BACKEND:8080;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_buffering off;
            proxy_read_timeout 3600s;
            proxy_next_upstream off;
        }
    }
}
"""
PROBE = r'''
source "$1/compose-contract.sh"
source "$1/slot-identity.sh"
source "$1/rollback-input.sh"
source "$1/downtime.sh"
source "$1/blue-green.sh"
state_dir=$2 release_id=$3 proxy=$4
vm_generation() {
  timeout 5 docker inspect -f '{{.Id}} {{.Image}} {{.HostConfig.NetworkMode}} {{.State.StartedAt}} {{.RestartCount}}' "$1"
}
bg_receiving_live() {
  local sample
  [[ $1 == "$source_name" && $(vm_generation "$1") == "$source_generation" &&
     $(vm_generation "$proxy") == "$proxy_generation" ]] || return 1
  if [[ $receiver == offline ]]; then
    [[ $1 == "${proxy%-nginx}-candidate-$release_id" && $source_instance == "$release_id-candidate" &&
       $(timeout 5 docker inspect -f '{{.State.Status}} {{.State.Pid}} {{.State.ExitCode}}' "$proxy") == 'exited 0 0' ]] || return 1
    bg_shared_directory "$1" "$1" "$source_instance"
    return
  fi
  [[ $receiver != "$1" && $receiver_boot != "$source_boot" && $(vm_generation "$receiver") == "$receiver_generation" &&
     $(timeout 5 docker inspect -f '{{.State.Health.Status}}' "$receiver") == healthy ]] || return 1
  bg_shared_directory "$1" "$receiver" "$source_instance" || return 1
  sample=$(bg_probe "$receiver" "$receiver_instance" "$receiver_boot") || return 1
  jq -e '.ready and (.background_ready or .background_failed or .draining | not)' <<<"$sample" >/dev/null || return 1
  bg_http "$proxy_url" "$receiver_instance" false --noproxy '*'
}
vm_drain() {
  local source_name=$1 source_instance=$2 source_boot=$3 source_generation=$4 proxy_generation=$5 receiver=$6
  local receiver_instance=${7:-} receiver_boot=${8:-} receiver_generation=${9:-} proxy_url=${10:-}
  [[ $receiver == offline && $# == 6 || $receiver != offline && $# == 10 && -n $receiver_boot ]] || return 1
  bg_drain "$source_name" "$source_instance" "$source_boot" || return 1
  bg_receiving_live "$source_name" || return 1
  bg_drain_result "$source_instance" "$source_boot"
}
vm_lost_reply() {
  "$@" || return 1
  exit 75
}
vm_eligible() (
  local assets=$1 old_mount=$2 active_container=$3 active_instance_id=$3 address=$4 candidate_image_id=$5
  local active_claim=$6 active_slot_file=$state_dir/old-slot active_port=18080 active_release_id=fixture blue_green_v1=true
  bg_slot_identity() {
    [[ $1 == "$active_container" && $2 == "$active_port" && $3 == "$(<"$state_dir/pre-image-id")" ]] || return 1
    vm_generation "$1" | cut -d' ' -f1-3
  }
  bg_restart_mount() (
    source "$assets/rollback-input.sh"
    bg_restart_mount "$1" "$old_mount" "$3" "$4"
  )
  bg_http() (
    source "$assets/blue-green.sh"
    bg_http "http://$address:8080" "$2" "$3" --noproxy '*'
  )
  bg_action eligible
)
vm_expired_prefix() (
  local active_claim=$1 postgres_id=$2
  [[ $postgres_id =~ ^[0-9a-f]{64}$ ]] || return 1
  timeout() {
    [[ $# == 16 && ${*:1:15} == '20 docker exec sub2api-postgres psql -X -A -t -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c' &&
       ${16} == 'SELECT COALESCE('*' FROM schema_migrations' ]] || return 1
    command timeout 20 docker exec "$postgres_id" psql -X -A -t -v ON_ERROR_STOP=1 -U postgres -d sub2api_bluegreen_test -c "${16}"
  }
  bg_expired_prefix
)
application_connection_count() {
  timeout 5 docker exec "$1" awk 'FNR==1 {if ($2!="local_address") exit 1; headers++; next}
    $2 ~ /:1F90$/ && $4=="01" {count++} END {if (headers!=2) exit 1; print count+0}' /proc/net/tcp /proc/net/tcp6
}
vm_nginx_workers() {
  timeout 5 docker top "$proxy" -eo pid,args | awk '
    NR==1 {if (NF!=2 || $1!="PID" || $2!="COMMAND") exit 1; next}
    $1 !~ /^[1-9][0-9]*$/ || seen[$1]++ || NF<2 {bad=1; exit 1}
    $2=="nginx:" && $3=="master" && $4=="process" && NF>=5 {masters++; master=$1; next}
    $2=="nginx:" && $3=="worker" && $4=="process" {
      if (NF==4) active=active " " $1
      else if (NF==7 && $5=="is" && $6=="shutting" && $7=="down") draining++
      else {bad=1; exit 1}
      next
    }
    {bad=1; exit 1}
    END {
      if (bad || masters!=1 || (!active && !draining)) exit 1
      printf "%s %d%s\n", master, draining, active
    }'
}
nginx_draining_worker_count() {
  local status workers
  status=$(timeout 5 docker inspect -f '{{.State.Status}} {{.State.Pid}}' "$proxy") || return 1
  if [[ $status == 'exited 0' ]]; then
    printf '0\n'
    return
  fi
  [[ $status =~ ^running\ [1-9][0-9]*$ ]] || return 1
  workers=$(vm_nginx_workers) || return 1
  awk '{print $2}' <<<"$workers"
}
shift 4
"$@"
'''
CLAIM_ROOT = r'''
root=$1 source_dir=$2 old_mount=$3
shift 3
[[ $EUID == 0 && $root == /*/bg-*/claim-root && $(realpath -e "$root") == "$root" &&
   $old_mount == "${root%/*}/blue-restart" && $(realpath -e "$old_mount") == "$old_mount" ]]
for directory in /usr /bin /sbin /lib /lib64 /dev /proc; do
  [[ -d $directory ]] || continue
  mkdir -p "$root$directory"
  mount --bind "$directory" "$root$directory"
  mount -o remount,bind,ro "$root$directory"
done
mkdir -p "$root/run" "$root/scripts" "$root$old_mount" "$root/opt/sub2api/releases/fixture/restart-input"
touch "$root/run/docker.sock"
mount --bind /run/docker.sock "$root/run/docker.sock"
mount --bind "$source_dir" "$root/scripts"
mount -o remount,bind,ro "$root/scripts"
mount --bind "$old_mount" "$root$old_mount"
mount --bind "$old_mount" "$root/opt/sub2api/releases/fixture/restart-input"
exec env -i PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin HOME=/tmp DOCKER_HOST=unix:///run/docker.sock \
  chroot "$root" /bin/bash -euo pipefail -c "$1" claim "$old_mount" "${@:2}"
'''
CLAIM = r'''
source /scripts/slot-identity.sh
source /scripts/rollback-input.sh
source /scripts/blue-green.sh
old_mount=$1 release_id=$2 successor_id=$3 gate_digest=$4 candidate_image_id=$5 network=$6 postgres_id=$7 migration_id=$8 action=$9
active_container="$network-blue" active_instance_id="$network-blue" active_port=18080 active_release_id=fixture
candidate_container="$network-green" blue_green_v1=true active_slot_file=/case/slot
release_dir="/opt/sub2api/releases/$release_id" active_claim=/opt/sub2api/releases/.active-release
assets_dir=/case/assets state_dir=/case/live
[[ $action != stale ]] || state_dir=/case/stale
[[ $network =~ ^bg-[0-9a-f]{20}$ && $postgres_id =~ ^[0-9a-f]{64}$ && $migration_id =~ ^[0-9a-f]{64}$ ]]
exec 8>/case/release.lock; flock -n 8
exec 9>/case/backup.lock; flock -n 9
docker() {
  if [[ $1 == inspect && ${4:-} == "sub2api-migrate-$release_id" ]]; then
    [[ $3 == '{{.Image}} {{.State.Status}}' ]] || return 1
    command docker inspect -f "$3" "$migration_id"
  else
    command docker "$@"
  fi
}
timeout() {
  if [[ ${4:-} == sub2api-postgres ]]; then
    [[ $# == 16 && ${*:1:15} == '20 docker exec sub2api-postgres psql -X -A -t -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c' &&
       ${16} == 'SELECT COALESCE('*' FROM schema_migrations' ]] || return 1
    command timeout 20 docker exec "$postgres_id" psql -X -A -t -v ON_ERROR_STOP=1 -U postgres -d sub2api_bluegreen_test -c "${16}"
  else
    command timeout "$@"
  fi
}
bg_downtime_slot() { [[ $1 == "$network-blue" && $2 == "$network-blue" ]]; }
bg_slot_identity() {
  [[ $1 == "$active_container" && $2 == "$active_port" && $3 == "$(<"$state_dir/pre-image-id")" ]] || return 1
  docker inspect -f '{{.Id}} {{.Image}} {{.HostConfig.NetworkMode}}' "$1"
}
bg_restart_mount() (
  [[ $2 -ef $old_mount ]] || return 1
  source /scripts/rollback-input.sh
  bg_restart_mount "$1" "$old_mount" "$3" "$4"
)
bg_verify_backup() { (cd "$state_dir" && sha256sum --status -c backup-result.sha256); }
bg_same_record() (
  source /scripts/blue-green.sh
  if [[ $1 == eligible ]]; then printf '%s\n' "$3" >> "$state_dir/probed-boots"; fi
  bg_same_record "$@"
)
archived="$release_dir/.expired"
if [[ ! -e $archived ]]; then
  [[ $(sha256sum "$active_claim/gate.json" | cut -d' ' -f1) == "$gate_digest" ]]
  bg_signed_inputs "$release_dir/rollback-input"
  if [[ $action == stale ]]; then
    if bg_release_expired "$successor_id" "$gate_digest"; then exit 1; fi
    [[ -d $active_claim && ! -e $archived && ! -e $old_mount/successor && ! -e $old_mount/active/progress ]]
    sample=$(bg_probe "$active_container" "$active_instance_id")
    [[ $(jq -er '.boot_id' <<<"$sample") == "$(<"$state_dir/probed-boots")" &&
       $(<"$state_dir/probed-boots") != "$(sed -n '2p' "$state_dir/bg-eligible")" ]]
    exit 73
  fi
  [[ $action == handoff ]]
  bg_release_expired "$successor_id" "$gate_digest"
  boot=$(sed -n '2p' "$state_dir/bg-eligible")
  printf '%s\n' "$boot" "$boot" | cmp -s - "$state_dir/probed-boots"
  exit 75
fi
[[ $action == retry && ! -e $active_claim && ! -L $archived && -d $archived ]]
active_claim=$archived
bg_signed_inputs "$release_dir/rollback-input"
[[ $(sha256sum "$archived/gate.json" | cut -d' ' -f1) == "$gate_digest" ]]
count=$(bg_expired_prefix)
bg_immutable_receipt "$archived/successor" check "$release_id" "$successor_id" "$gate_digest" "$count"
bg_expired_eligible "$(<"$state_dir/old-container-id")" "$(<"$state_dir/pre-image-id")"
'''
SLOT = r'''
source "$1/slot-identity.sh"
source "$1/freeze-recovery.sh"
source "$1/downtime.sh"
state_dir=$2 release_id=$3 network=$4 proxy=$5 active_container=$6 active_instance_id=$7 old_image=$8 action=$9
assets_dir=$1 context_profile=${release_id%%-*} active_release_id=$release_id
active_claim="$state_dir/claim"
identifier=$(<"$state_dir/old-container-id")
[[ $network =~ ^bg-[a-f0-9]{20}$ && $proxy == "$network-nginx" && $active_container == "$network-candidate-$release_id" ]]
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$identifier") == "$network" ]]
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$proxy") == "$network" ]]
slot=("$active_container" "$active_instance_id" "$identifier" "$old_image")
if [[ $action == freeze ]]; then
  bg_assert_slot_runtime "${slot[@]}" running "$network"
  runtime=$(downtime_runtime)
  assert_downtime_generation "$runtime"
  freeze_marker "$active_claim/freeze-published" "${runtime% *}"
  freeze_private_file "$active_claim/freeze-published" 400
  exit 0
fi
if [[ $action == stale ]]; then
  bg_assert_slot_runtime "${slot[@]}" running "$network"
  running_runtime="$(<"$active_claim/freeze-published") running" running_id=$identifier
  assert_resume_runtime
  exit 1
fi
if [[ $action == resume ]]; then
  bg_assert_slot_runtime "${slot[@]}" exited "$network"
  [[ $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$identifier") == no ]]
  [[ $(sed -n '3p' "$state_dir/billing-fence") == managed ]]
  runtime=$(downtime_runtime)
  assert_downtime_generation "$runtime"
  [[ $(<"$active_claim/freeze-published") == "${runtime% *}" ]]
  [[ $(downtime_application_sample resume) == 0 ]]
  downtime_stop_identity
  exit 0
fi
[[ $action == stop ]]
bg_assert_slot_runtime "${slot[@]}" running "$network"
[[ $(downtime_runtime) == "$(<"$active_claim/freeze-published") running" ]]
[[ $(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$proxy") == 'exited 0' ]]
downtime_probe() {
  case "$*" in
    'docker ps -q --no-trunc') command timeout 5 docker ps -q --no-trunc --filter "network=$network" ;;
    'docker inspect '*) command timeout 5 "$@" ;;
    'ps -eo comm=') command timeout 5 docker inspect -f '{{.State.Status}}' "$proxy" ;;
    *) return 1 ;;
  esac
}
downtime_nginx_state() {
  [[ $(docker inspect -f '{{.State.Status}} {{.State.Pid}}' "$proxy") == 'exited 0' ]] && printf 'inactive\n'
}
nginx_draining_worker_count() { [[ $(downtime_nginx_state) == inactive ]] && printf '0\n'; }
application_connection_count() {
  command timeout 5 docker exec "$identifier" awk '$2 ~ /:1F90$/ && $4=="01" {count++} END {print count+0}' /proc/net/tcp /proc/net/tcp6
}
timeout() {
  if [[ $* == "65s docker stop -t -1 $identifier" ]]; then
    [[ $(<"$state_dir/downtime-stop-intent") == "$(<"$active_claim/freeze-published")" ]] || return 1
    command timeout "$@" || return 1
    exit 75
  fi
  command timeout "$@"
}
stop_downtime_application old "$old_image"
exit 1
'''


def command(*args, stdin=None, timeout=60, expected=0, error_marker=None) -> str:
    try:
        process = subprocess.run(args, input=stdin, text=True, timeout=timeout,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"blue-green {args[0]} timeout") from None
    require(process.returncode == expected, f"{args[0]} {args[1]} exit {process.returncode}")
    if error_marker:
        require(error_marker in process.stderr, "injected failure category")
    return process.stdout.strip()


def docker(*args, **kwargs) -> str:
    return command("docker", *args, **kwargs)


def wait_until(probe, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(1)
    raise RuntimeError("blue-green readiness timeout")


def fixture_zone(midnight_epoch: int) -> bytes:
    offset = (-midnight_epoch + 43200) % 86400 - 43200
    return b"TZif" + bytes(16) + struct.pack(">6IiBB", 0, 0, 0, 0, 1, 4, offset, 0, 0) + b"BGT\0"


MIGRATION_TESTS = ("TestOnlineMigrationPostgres", "TestOnlineMigrationPostgres/resign_and_restart",
                   "TestOnlineMigrationPostgres/rollback")
SERVICE_TESTS = (
    "TestReleaseLockTwoProcesses", "TestReleaseBackgroundRestartRequiresMatchingMarker",
    "TestReleaseMidnightCatchupAndReplay", "TestReleaseSettlementFirstWriteRejectsAllWork",
    "TestReleaseSettlementReconcilesFilesAcrossBoot", "TestReleaseSettlementConcurrentReceipts",
    "TestReleaseSettlementFailedReservationSurvivesBoot", "TestReleaseSettlementGatewayRequiresCommittedBillingAndLog",
    "TestReleaseSettlementReplaysCommitAndFailedLog", "TestReleaseSettlementPanicOverflowAndUnknownRestart",
    "TestReleaseSettlementsSurviveCanceledHandler",
)


def verify_suite(output, package, tests):
    records = [json.loads(line) for line in output.splitlines()]
    passed = [row for row in records if row.get("Action") == "pass"]
    names = [row.get("Test") for row in passed]
    require(all(row.get("Package") == package for row in passed) and names.count(None) == 1
            and all(names.count(test) == 1 for test in tests)
            and not any(row.get("Action") in {"skip", "fail", "build-fail"} for row in records), "Linux Go suite")


class Lab:
    def __init__(self, state: Path, gate: dict, stack: ExitStack):
        self.stack = stack
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=state, prefix="bg-")))
        self.gate = gate
        self.manifest = gate["manifest"]
        self.release = self.manifest["release_id"]
        self.migration_release = self.release
        self.network = "bg-" + secrets.token_hex(10)
        self.images = {
            "postgres": docker("inspect", "-f", "{{.Image}}", "sub2api-postgres"),
            "redis": docker("inspect", "-f", "{{.Image}}", "sub2api-redis"),
            "nginx": docker("image", "inspect", "-f", "{{.Id}}", "sub2api:vm-bg-nginx"),
            "python": docker("image", "inspect", "-f", "{{.Id}}", "sub2api:vm-bg-python"),
        }
        require(all(valid_image(image) for image in self.images.values()), "fixture image")
        self.apps = {"blue": self.manifest["production_current_image_id"],
                     "green": gate["evidence"]["candidate_image_id"]}
        if not gate.get("isolated_only"):
            for image in self.apps.values():
                labels = json.loads(docker("image", "inspect", "-f", "{{json .Config.Labels}}", image)) or {}
                require("sub2api.isolated" not in labels, "isolated image in formal Gate")
        self.data = self.root / "data"
        self.data.mkdir()
        self.key = "sk-" + secrets.token_hex(20)
        self.password = secrets.token_hex(20)
        self.ledger = []
        self.lifecycle = {"old_restarts": []}
        self.scenarios = []
        self.metrics = {"http2_requests": 0}
        self.boot = {}
        self.containers = {}
        self.generations = {}
        network_id = docker("network", "create", "--internal", "--driver", "bridge", self.network)
        stack.callback(docker, "network", "rm", network_id)
        require(docker("network", "inspect", "-f", "{{.Internal}}", network_id) == "true", "network")

    def name(self, role):
        if role == "reverse":
            return f"{self.network}-candidate-{self.release}"
        return f"{self.network}-{role}"

    def instance(self, role):
        if role == "bootstrap":
            return self.release + "-active"
        return self.release + "-candidate" if role == "reverse" else self.name(role)

    def start(self, role, image, options=(), args=()):
        container = docker("create", "--pull=never", "--name", self.name(role), "--network", self.network,
                           "--network-alias", role, "--log-driver=local", "--log-opt", "max-size=2m",
                           "--log-opt", "max-file=1", "--log-opt", "compress=false", *options, image, *args)
        self.stack.callback(docker, "rm", "-fv", container)
        self.containers[role] = (container, image)
        require(docker("inspect", "-f", "{{.Image}}", container) == image, "container image")
        if role in {"postgres", "redis"}:
            self.lifecycle[role + "_container_id"] = container
        if role == "green":
            self.lifecycle["candidate_container_id"] = container
            self.sampler = PeakSampler(container, self.name("postgres"), self.name("redis"), image,
                                       self.images["postgres"], self.images["redis"])
            self.sampler.start()
            self.metrics.update(launch_ms=clock_ms(), launch_epoch=int(time.time()))
        docker("start", container)
        if role == "green":
            self.sampler.started()
            self.stack.callback(self.stop_sampling)

    def stop_sampling(self):
        if self.sampler is not None:
            sampler, self.sampler = self.sampler, None
            self.peak = sampler.stop()

    def address(self, role):
        host = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", self.name(role))
        require(ipaddress.IPv4Address(host).is_private, "internal address")
        return host

    def sql(self, query):
        return docker("exec", "-i", self.name("postgres"), "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                      "-U", "postgres", "-d", DB, stdin=query)

    def database(self):
        self.start("postgres", self.images["postgres"], ["-e", "POSTGRES_DB=" + DB,
                                                         "-e", "POSTGRES_PASSWORD=" + self.password])
        self.start("redis", self.images["redis"], args=["redis-server", "--save", "", "--appendonly", "no"])
        wait_until(lambda: docker("exec", self.name("postgres"), "sh", "-c",
                                  "pg_isready -h 127.0.0.1 -U postgres >/dev/null && echo yes || true"))
        require(docker("exec", self.name("redis"), "redis-cli", "PING") == "PONG", "redis")
        config = {
            "server": {"host": "0.0.0.0", "port": 8080, "mode": "release"}, "timezone": "Asia/Shanghai",
            "database": {"host": "postgres", "port": 5432, "user": "postgres", "password": self.password,
                         "dbname": DB, "sslmode": "disable"}, "redis": {"host": "redis", "port": 6379},
            "jwt": {"secret": secrets.token_hex(32), "expire_hour": 24},
            "security": {"url_allowlist": {"enabled": False, "allow_private_hosts": True, "allow_insecure_http": True}},
            "gateway": {"openai_ws": {"mode_router_v2_enabled": True, "enabled": True, "apikey_enabled": True,
                                      "ingress_mode_default": "http_bridge", "responses_websockets_v2": True}},
        }
        (self.data / "config.yaml").write_text(json.dumps(config))
        (self.data / ".installed").touch()
        self.cli("blue", "--migrate-only")

    def prepare(self):
        self.database()
        self.billing_handoff("green", self.empty_billing_proof(), "ordinary-to-managed")
        self.start("upstream", self.images["python"], ["-v", f"{HERE}/bluegreen_traffic.py:/fixture.py:ro",
                                                      "--entrypoint", "python3"], ["-IB", "/fixture.py"])
        self.sql("CREATE DATABASE sub2api_online_test;")
        self.test_online()
        self.sql(f"""
            INSERT INTO users(email,password_hash,balance,concurrency) VALUES ('vm@example.invalid','disabled',1000,50);
            INSERT INTO groups(name,platform) VALUES ('bg-fixture','openai');
            INSERT INTO accounts(name,platform,type,credentials,extra,concurrency)
                VALUES ('vm-upstream','openai','apikey','{{"api_key":"fixture","base_url":"http://upstream:9080"}}',
                        '{{"openai_apikey_responses_websockets_v2_mode":"http_bridge"}}',50);
            INSERT INTO account_groups(account_id,group_id) SELECT a.id,g.id FROM accounts a, groups g
                WHERE a.name='vm-upstream' AND g.name='bg-fixture';
            INSERT INTO api_keys(user_id,key,name,group_id) SELECT u.id,'{self.key}','vm-fixture',g.id
                FROM users u, groups g WHERE u.email='vm@example.invalid' AND g.name='bg-fixture';
        """)
        self.activate("blue")
        self.start_app("blue", True)
        self.route("blue", initial=True)
        self.traffic = Traffic(self.address("nginx"), self.key)

    def go_build_cache(self):
        if "isolated_inventory_sha256" not in self.gate:
            return self.root / "go-cache"
        frozen = self.gate["isolated_inventory_sha256"]
        directory = HERE.parents[5]
        require(self.gate.get("isolated_only") is True and valid_sha(frozen) and self.root.parents[1] == directory
                and re.fullmatch(r"bg-lab-[0-9a-f]{16}", directory.name), "isolated Go cache scope")
        cache = directory / ("go-cache-" + frozen)
        cache.mkdir(mode=0o700, exist_ok=True)
        info = cache.lstat()
        require(cache.is_dir() and cache.resolve() == cache and not cache.is_symlink()
                and info.st_uid == info.st_gid == 0 and info.st_mode & 0o7777 == 0o700, "isolated Go cache")
        return cache

    def test_online(self):
        source = HERE.parents[4] / "backend"
        proof = self.manifest["build_dependencies"]
        toolchain = proof["roles"]["golang"]["pinned_ref"]
        require(toolchain.startswith("docker.io/library/golang@") and valid_image(toolchain.split("@", 1)[1]),
                "pinned Go toolchain")
        cache = Path("/opt/sub2api-deploy/bluegreen-go-mod")
        require(cache.is_dir() and not cache.is_symlink(), "offline Go modules")
        options = ["run", "--rm", "--pull=never", "--network", self.network,
                   "-v", f"{source}:/src:ro", "-w", "/src", "-v", f"{cache}:/go/pkg/mod:ro",
                   "-v", f"{self.go_build_cache()}:/root/.cache/go-build", "-e", "GOMAXPROCS=1",
                   "-e", "GOMEMLIMIT=1700MiB", "-e", "GOGC=50",
                   "-e", "GOPROXY=off", "-e", "GOTOOLCHAIN=local", "-e", "CGO_ENABLED=0", "-e",
                   f"SUB2API_ONLINE_TEST_DSN=postgres://postgres:{self.password}@postgres/sub2api_online_test?sslmode=disable",
                   toolchain, "go", "test", "-mod=readonly", "-json", "-count=1", "-p=1",
                   "-gcflags=github.com/Wei-Shaw/sub2api/...=-c=1"]
        groups = ["TestReleaseLockTwoProcesses", "TestReleaseBackground", "TestReleaseSettlement", "TestReleaseMidnight"]
        for name, flags, tests in (
            ("repository", ["-run", "^TestOnlineMigrationPostgres$"], MIGRATION_TESTS),
            ("service", ["-tags", "unit", "-run", "^(" + "|".join(groups) + ")"], SERVICE_TESTS),
        ):
            package = "github.com/Wei-Shaw/sub2api/internal/" + name
            verify_suite(docker(*options, *flags, "./internal/" + name, timeout=1800), package, tests)
            if self.gate.get("isolated_only"):
                print(json.dumps({"package": package, "passed": tests}), flush=True)
        self.scenarios.append("online_failure_recovery")

    def cli(self, role, *args, options=(), expected=0, error_marker=None):
        return docker("run", "--rm", "--pull=never", "--network", self.network, "-v", f"{self.data}:/app/data",
                      *options, self.apps[role], "/app/sub2api", *args, expected=expected, timeout=1800,
                      error_marker=error_marker)

    def redis(self, *args):
        return docker("exec", self.containers["redis"][0], "redis-cli", "--raw", *args)

    def empty_billing_proof(self):
        totals = self.sql("SELECT (SELECT count(*) FROM usage_logs), (SELECT count(*) FROM usage_billing_dedup), "
                          "(SELECT count(*) FROM users WHERE balance<>0)")
        require(totals == "0|0|0" and self.redis("SCARD", "billing:upq:dirty") == "0"
                and self.redis("HLEN", "billing:upq:flushing") == "0", "unreconciled synthetic billing")
        return digest({"fixture": self.network, "release": self.release, "totals": totals,
                       "postgres": self.containers["postgres"], "redis": self.containers["redis"]})

    def billing_handoff(self, role, proof, direction, blocked=None):
        marker = self.data / ".sub2api-billing-mode"
        candidate = self.data / ".sub2api-billing-candidate"
        instance = self.instance(role)

        def local_markers():
            require(not marker.is_symlink() and not candidate.is_symlink(), "unsafe billing markers")
            return tuple(path.read_bytes() if path.exists() else None for path in (marker, candidate))

        before = local_markers()
        remote = self.redis("GET", "billing:writer-mode")
        result = self.cli(role, "-billing-handoff-json=" + direction,
                          options=["-e", "DATA_DIR=/app/data", "-e", "SUB2API_BILLING_RECONCILIATION_SHA256=" + proof,
                                   "-e", "SUB2API_BILLING_CANDIDATE_INSTANCE=" + instance],
                          expected=1 if blocked else 0, error_marker=blocked)
        if blocked:
            require(local_markers() == before
                    and remote == self.redis("GET", "billing:writer-mode"), "blocked billing handoff changed mode")
            return
        expected = direction + ":" + proof
        require(len(result.splitlines()) == 1 and digest(json.loads(result)) == digest({"schema": 1, "direction": direction,
                "reconciliation_sha256": proof, "pending_quota": 0, "cache_cleared": True})
                and local_markers() == (expected.encode(), (proof + ":" + instance).encode())
                and self.redis("GET", "billing:writer-mode") == expected, "billing handoff proof")

    def rejected_quota_handoff(self, role, proof):
        isolated = copy.copy(self)
        isolated.data = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=self.root, prefix="quota-")))
        for filename in ("config.yaml", ".installed"):
            shutil.copyfile(self.data / filename, isolated.data / filename)
        isolated.billing_handoff(role, proof, "ordinary-to-managed", "quota claims require reconciliation")
        blocked = isolated.data / ".sub2api-settlements/.legacy-quota"
        require(not blocked.is_symlink() and blocked.is_file() and blocked.read_bytes() == proof.encode(),
                "missing legacy quota barrier")

    def activate(self, role):
        temporary = self.data / (MARKER + ".tmp")
        temporary.write_text(self.instance(role) + "\n")
        temporary.chmod(0o644)
        temporary.replace(self.data / MARKER)

    def helper(self, *args, timeout=20, expected=0, state=None):
        return command("bash", "-euo", "pipefail", "-c", PROBE, "probe", RELEASE, state or self.root, self.release,
                       self.name("nginx"), *args, timeout=timeout, expected=expected)

    def generation(self, role):
        value = self.helper("vm_generation", self.name(role))
        require(value.split()[:3] == [*self.containers[role], self.network] and len(value.split()) == 5,
                "isolated container generation")
        return value

    def status(self, role):
        name = self.name(role)
        sample = json.loads(self.helper("bg_probe", name, self.instance(role), self.boot.get(role, "")))
        require(not sample["background_failed"] and sample["errors_5xx_total"] == 0, "application")
        return sample

    def ready(self, role, active):
        def check():
            if docker("inspect", "-f", "{{.State.Health.Status}}", self.name(role)) != "healthy":
                return False
            try:
                sample = self.status(role)
            except RuntimeError as error:
                if role == "blue":
                    raise RuntimeError("blue-green paused: old application needs explicit downtime bootstrap") from error
                raise
            if not active:
                require(not sample["background_ready"], "overlapping activation")
            return sample["ready"] and sample["background_ready"] == active and sample["boot_id"]

        self.boot[role] = wait_until(check, 180)
        self.generations[role] = self.generation(role)

    def start_app(self, role, active, mode="blue_green"):
        extra = self.rollback_options if role in {"reverse", "handoff", "forward"} else []
        args = []
        if role in {"blue", "green"}:
            mount = self.root / (role + "-restart")
            self.helper("bg_prepare_restart_dir", mount, self.instance(role), self.apps[role])
            extra = ["-v", f"{mount}:/run/sub2api-rollback:ro"]
            args = ["/bin/sh", "/run/sub2api-rollback/start.sh"]
        self.start(role, self.apps[role], [
            *extra,
            "-v", f"{self.data}:/app/data", "-e", "SUB2API_INSTANCE_ID=" + self.instance(role),
            "-e", "SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/" + MARKER,
            "-e", "SUB2API_RELEASE_MODE=" + mode, "-e",
            "SUB2API_MIGRATION_MODE=" + ("auto" if mode == "downtime" else "verify-only"),
            "-e", "UPSTREAM_SYNC_AUTO_ENABLED=false", "-e", "ZONEINFO=/app/data/zoneinfo",
            "--health-cmd", "wget -qO- http://127.0.0.1:8080/health", "--health-interval", "3s",
        ], args)
        self.ready(role, active)

    def route(self, role, initial=False):
        proxy = self.root / "proxy"
        proxy.mkdir(exist_ok=True)
        target = proxy / "nginx.conf"
        target.write_text(NGINX.replace("BACKEND", self.address(role)))
        if initial:
            self.start("nginx", self.images["nginx"], ["-v", f"{proxy}:/fixture:ro", "--entrypoint", "nginx"],
                       ["-c", "/fixture/nginx.conf", "-g", "daemon off;"])
        baseline = self.generation("nginx")
        if not initial:
            docker("exec", self.name("nginx"), "nginx", "-c", "/fixture/nginx.conf", "-t")
            master, _, *old = self.helper("vm_nginx_workers").split()
            require(old, "no active nginx worker before reload")
            docker("kill", "--signal=HUP", self.name("nginx"))
        url = f"http://{self.address('nginx')}:8080/health"
        consecutive = 0

        def check():
            nonlocal consecutive
            if not initial:
                current, _, *active = self.helper("vm_nginx_workers").split()
                require(current == master, "nginx master changed")
                if not active or not set(old).isdisjoint(active):
                    consecutive = 0
                    return False
            response = subprocess.run(["curl", "-q", "--noproxy", "*", "-fs", "--max-time", "4", "-D", "-",
                                       "-o", "/dev/null", url], capture_output=True, text=True, timeout=6)
            lines = response.stdout.splitlines()
            instances = [line.split(":", 1)[1].strip() for line in lines
                         if line.lower().startswith("x-sub2api-instance:")]
            matched = (response.returncode == 0 and lines and lines[0].split()[1:2] == ["200"]
                       and instances == [self.instance(role)])
            consecutive = consecutive + 1 if matched else 0
            return consecutive >= 2

        timeout = 30
        deadline = time.monotonic() + timeout
        wait_until(check, timeout)
        require(time.monotonic() < deadline, "nginx route timeout")
        generation = self.generation("nginx")
        require(time.monotonic() < deadline, "nginx generation timeout")
        require(generation == baseline, "nginx generation changed")
        self.generations["nginx"] = generation
        self.routed = role

    def record(self, phase, event):
        request_id = event["request_id"]
        require(re.fullmatch(r"(?:client:[a-f0-9-]{36}|resp_[a-f0-9]{32})", request_id), "billing identity")
        wait_until(lambda: self.sql("SELECT count(*) FROM usage_billing_dedup d JOIN api_keys k ON d.api_key_id=k.id "
                                    f"WHERE k.name='vm-fixture' AND d.request_id='{request_id}'") == "1", 45)
        self.ledger.append({"phase": phase, **event, "seen_ms": clock_ms()})
        if phase in {"before_h2", "http2", "after_h2"}:
            self.metrics["http2_requests"] += 1

    def charge(self, role, phase):
        method = self.traffic.http2 if phase in {"before_h2", "after_h2"} else self.traffic.stream
        started = clock_ms()
        event = method(self.instance(role))
        self.record(phase, {**event, "start_ms": started})

    def overlap(self, executor, apply, suffix):
        blocked = ("SELECT a.pid FROM pg_locks a JOIN pg_locks w USING(pid) WHERE a.locktype='advisory' AND a.granted "
                   f"AND a.classid={LOCK >> 32} AND a.objid={LOCK & 0xffffffff} AND NOT w.granted "
                   "AND w.relation='schema_migrations'::regclass")
        with subprocess.Popen(["docker", "exec", "-i", self.name("postgres"), "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                               "-U", "postgres", "-d", DB], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as blocker:
            try:
                blocker.stdin.write("BEGIN; SET LOCAL lock_timeout='3s'; SET LOCAL idle_in_transaction_session_timeout='15s'; "
                                    "LOCK TABLE schema_migrations IN ACCESS EXCLUSIVE MODE; SELECT 'held';\n")
                blocker.stdin.flush()
                require(select.select([blocker.stdout], [], [], 6)[0] and blocker.stdout.readline() == "held\n",
                        "controlled schema lock")
                migration = executor.submit(apply)
                deadline = time.monotonic() + 10
                while True:
                    pid = self.sql(blocked)
                    if pid:
                        break
                    require(not migration.done() and time.monotonic() < deadline, "migration lock not observed")
                begin = clock_ms()
                self.charge("blue", "concurrent")
                require(pid.isdigit() and self.sql(blocked) == pid, "same migration lock during committed write")
                blocker.stdin.close()
                require(blocker.wait(timeout=8) == 0, "schema lock release")
                if suffix:
                    writing = ("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep' AND pid=" + pid +
                               " AND state='active' AND query ILIKE '%schema_migrations%'")
                    wait_until(lambda: self.sql(writing) == "1", 8)
                    self.metrics["write_start_ms"] = clock_ms()
                    first = len(self.ledger)
                    while True:
                        self.charge("blue", "concurrent")
                        require(self.sql(writing) == "1", "same in-progress migration transaction")
                        if len(self.ledger) >= first + 2 and self.ledger[-1]["seen_ms"] - self.ledger[first]["start_ms"] >= 3000:
                            break
                        time.sleep(0.2)
                    self.metrics["write_end_ms"] = clock_ms()
            finally:
                if blocker.poll() is None:
                    blocker.kill()
        cli_start, cli_end = migration.result()
        require(cli_start <= begin < cli_end, "migration overlap")
        writes = sum(row["phase"] == "concurrent" for row in self.ledger)
        self.metrics.update(apply_start_ms=cli_start, apply_end_ms=cli_end, concurrent_writes=writes)

    def restart_binding(self):
        return (self.root / "blue-restart", self.instance("blue"), self.apps["blue"], self.apps["green"],
                self.migration_release, self.root / "input")

    def restart_old(self, phase, expected_pending):
        name = self.name("blue")
        container = docker("inspect", "-f", "{{.Id}}", name)
        before = self.boot["blue"]
        query = HISTORY
        history = self.sql(query)
        self.helper("bg_check_restart", name, *self.restart_binding())
        self.restart("blue", True)
        self.helper("bg_check_restart", name, *self.restart_binding())
        plan = json.loads(self.cli("green", "--migration-plan-json"))
        require(history and self.sql(query) == history and docker("inspect", "-f", "{{.Id}}", name) == container
                and plan.get("existing_checksums_verified") is True and plan.get("unknown") == plan.get("conflicts") == []
                and [{key: row[key] for key in ("filename", "checksum")} for row in plan["pending"]] == expected_pending,
                "read-only old restart")
        self.route("blue")
        self.charge("blue", phase)
        self.lifecycle["old_restarts"].append({"phase": phase, "container_id": container, "before": before,
            "after": self.boot["blue"], "history_sha256": digest(history), "pending": expected_pending})

    def capture_eligible(self, case):
        state = self.root / "claim-root/case" / case
        state.mkdir(parents=True)
        (state / "old-slot").write_text(" ".join(self.generation("blue").split()[:3]) + "\n")
        (state / "old-container-id").write_text(self.containers["blue"][0] + "\n")
        (state / "pre-image-id").write_text(self.apps["blue"] + "\n")
        self.helper("vm_eligible", RELEASE, self.root / "blue-restart", self.name("blue"), self.address("blue"),
                    self.apps["green"], self.root / "input", state=state)
        require((state / "bg-eligible").read_text().splitlines() == [self.instance("blue"), self.boot["blue"]],
                "eligible generation")

    def interrupt_migration(self, options):
        identifier = docker("create", "--pull=never", "--network", self.network, "-v", f"{self.data}:/app/data",
                            *options, self.apps["green"], "/app/sub2api", "--migration-online-json", "/input/gate.json")
        self.stack.callback(docker, "rm", "-fv", identifier)
        docker("start", "-a", identifier, expected=1, timeout=1800, error_marker="vm-prefix-stop")
        require(docker("inspect", "-f", "{{.Image}} {{.HostConfig.NetworkMode}} {{.State.Status}} {{.State.ExitCode}}",
                       identifier) == f"{self.apps['green']} {self.network} exited 1", "failed migration container")
        return identifier

    def release_claim(self, successor, unrelated, previous_sha, count, migration):
        root = self.root / "claim-root"
        releases = root / "opt/sub2api/releases"
        claim = releases / ".active-release"
        claim.mkdir(parents=True)
        (releases / self.release).mkdir()
        (root / "tmp").mkdir()
        trust = root / "opt/sub2api-release-trust"
        trust.mkdir()
        shutil.copyfile(self.root / "input/gate.pub", trust / "vm-gate-ed25519.pub")
        for name in ("gate.json", "gate.sig"):
            shutil.copyfile(self.root / "input" / name, claim / name)
        config = root / "etc/nginx/conf.d/sub2api-release-upstream.conf"
        config.parent.mkdir(parents=True)
        shutil.copyfile(self.root / "proxy/nginx.conf", config)
        assets = root / "case/assets"
        assets.mkdir()
        restore = assets / "restore-backup-units.sh"
        restore.write_text('#!/bin/bash\n[[ $STATE_DIR == /case/live ]] && (cd "$STATE_DIR" && sha256sum --status -c backup-result.sha256)\n')
        restore.chmod(0o700)
        generation = self.generation("blue")
        require(self.routed == "blue" and generation == self.generations["blue"], "claim runtime")
        (root / "case/slot").write_text(" ".join(generation.split()[:3]) + "\n")
        for case in ("stale", "live"):
            state = root / "case" / case
            (state / "nginx-ingress-transaction").mkdir()
            (state / "nginx-ingress-transaction/rollback-complete").touch()
            shutil.copyfile(config, state / "nginx-upstream.conf")
            shutil.copyfile(self.root / "pre-migrations.tsv", state / "pre-migrations.tsv")
            (state / "backup-result").write_text("isolated-only\n")
            (state / "recovery-point.age").write_text("isolated-only\n")
            for key, values in (("migration-intent", (self.release, self.apps["blue"], self.apps["green"], previous_sha)),
                                ("armed", (self.release, self.instance("blue"), previous_sha)),
                                ("migration-container", ("sub2api-migrate-" + self.release,))):
                self.helper("bg_record", key, *values, state=state)
            for filename, checksum in (("pre-migrations.tsv", "SHA256SUMS"), ("backup-result", "backup-result.sha256"),
                                       ("recovery-point.age", "recovery-point.age.sha256")):
                (state / checksum).write_text(hashlib.sha256((state / filename).read_bytes()).hexdigest() + "  " + filename + "\n")
        def invoke(target, action, expected):
            command("unshare", "--mount", "--propagation", "private", "bash", "-euo", "pipefail", "-c", CLAIM_ROOT,
                    "claim-root", root, RELEASE, self.root / "blue-restart", CLAIM, self.release, target, previous_sha,
                    self.apps["green"], self.network, self.containers["postgres"][0], migration, action,
                    expected=expected, timeout=90)
        invoke(successor, "stale", 73)
        invoke(successor, "handoff", 75)
        invoke(unrelated, "retry", 1)
        invoke(successor, "retry", 0)
        archive = releases / self.release / ".expired"
        receipt = archive / "successor"
        require(not claim.exists() and not claim.is_symlink() and not receipt.is_symlink()
                and receipt.stat().st_mode & 0o777 == 0o444
                and receipt.read_bytes() == f"{self.release}\n{successor}\n{previous_sha}\n{count}\n".encode()
                and hashlib.sha256((archive / "gate.json").read_bytes()).hexdigest() == previous_sha,
                "expired claim archive")
        return hashlib.sha256(receipt.read_bytes()).hexdigest()

    def expire_and_handoff(self, initial, rehearsal, options, sign, migration):
        directory, instance, old, candidate, previous, folder = self.restart_binding()
        active = directory / "active"
        originals = {name: (active / name).read_bytes() for name in ("gate.json", "gate.sig", "gate.pub", "identity")}
        previous_sha = hashlib.sha256(originals["gate.json"]).hexdigest()
        history = self.sql(HISTORY)
        expiry = initial["manifest"]["expires_at"]
        require(time.time() < expiry, "partial commit before expiry")
        time.sleep(max(0, expiry + 1 - time.time()))
        self.cli("green", "--migration-online-json", "/input/gate.json", options=options, expected=1,
                 error_marker="expired or mismatched online Gate identity")
        created = int(time.time())
        prefix = rehearsal["evidence"]["online_migration"]["completed_prefix"]
        actual = self.helper("vm_expired_prefix", active, self.containers["postgres"][0], timeout=25)
        require(actual == str(len(prefix)), "expired migration history")
        stem = f'{self.manifest["profile"]}-{self.manifest["commit_sha"][:12]}-{created}-'
        successor, unrelated = stem + secrets.token_hex(4), stem + secrets.token_hex(4)
        require(expiry <= created < self.manifest["expires_at"] and len({successor, unrelated, previous}) == 3,
                "new Gate identity")
        claim_sha = self.release_claim(successor, unrelated, previous_sha, actual, migration)
        self.helper("bg_check_restart", self.name("blue"), *self.restart_binding())
        self.helper("bg_arm_restart", *self.restart_binding(), expected=1)
        rehearsal["manifest"].update(created_at=created, release_id=unrelated)
        sign(rehearsal)
        self.helper("bg_arm_restart", directory, instance, old, candidate, unrelated, folder, expected=1)
        self.migration_release = successor
        rehearsal["manifest"]["release_id"] = successor
        sign(rehearsal)
        current_sha = hashlib.sha256((folder / "gate.json").read_bytes()).hexdigest()
        arm = ("bg_arm_restart", *self.restart_binding())
        self.helper("vm_lost_reply", *arm, expected=75)
        self.helper(*arm)
        sign(rehearsal, extra=b"\n")
        self.helper(*arm, expected=1)
        sign(rehearsal)
        self.helper(*arm)
        require(self.helper("vm_expired_prefix", active, self.containers["postgres"][0], timeout=25) == actual
                and self.sql(HISTORY) == history and all((active / name).read_bytes() == content
                for name, content in originals.items()), "immutable handoff baseline")
        receipts = {"successor": [previous, successor, previous_sha, str(len(prefix)), instance, old, candidate],
                    "accepted": [successor, current_sha], "active/progress": [str(len(prefix))]}
        for name, lines in receipts.items():
            path = directory / name
            require(not path.is_symlink() and path.stat().st_mode & 0o777 == 0o444
                    and path.read_bytes() == ("\n".join(lines) + "\n").encode(), "handoff receipt")
        self.lifecycle["successor"] = {"previous_release_id": previous, "release_id": successor,
            "previous_gate_sha256": previous_sha, "gate_sha256": current_sha, "expires_at": expiry,
            "created_at": created, "history_sha256": digest(history), "interruptions": [75, 75],
            "rejections": ["expired", "stale_boot", "unrelated", "digest"], "instance": instance,
            "claim_sha256": claim_sha, "eligible_boot": self.boot["blue"],
            "successor_sha256": hashlib.sha256((directory / "successor").read_bytes()).hexdigest(),
            "accepted_sha256": hashlib.sha256((directory / "accepted").read_bytes()).hexdigest()}

    def online(self):
        self.charge("blue", "old")
        self.scenarios.append("old_read_write")
        rehearsal = copy.deepcopy(self.gate)
        identity = binding(self.manifest, self.gate["evidence"])
        rehearsal["evidence"]["online_migration"] = online_evidence(identity)
        rehearsal["isolated_fixture"] = self.network
        plans = json.loads(self.cli("green", "--migration-plan-json"))
        pending = [{key: step[key] for key in ("filename", "checksum")} for step in plans["pending"]]
        suffix = rehearsal["evidence"]["migration_evidence"]["pending"]
        require(pending == identity["completed_prefix"] + suffix, "old schema")
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix=self.network) as scratch:
            temporary = Path(scratch)
            folder = self.root / "input"
            folder.mkdir(mode=0o755)
            folder.chmod(0o755)
            key = temporary / "fixture.pem"
            command("openssl", "genpkey", "-algorithm", "ED25519", "-out", key)
            command("openssl", "pkey", "-in", key, "-pubout", "-out", folder / "gate.pub")
            def temporary_gate(document, extra=b""):
                for name in ("gate.json", "gate.sig"):
                    (folder / name).unlink(missing_ok=True)
                (folder / "gate.json").write_bytes(json.dumps(document).encode() + extra)
                command("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key,
                        "-in", folder / "gate.json", "-out", folder / "gate.sig")
                for path in folder.iterdir():
                    path.chmod(0o444)
            options = ["-v", f"{folder}:/input:ro", "-e", "SUB2API_RELEASE_ID=" + self.release,
                       "-e", "SUB2API_OLD_IMAGE_ID=" + self.apps["blue"],
                       "-e", "SUB2API_CANDIDATE_IMAGE_ID=" + self.apps["green"]]
            initial = copy.deepcopy(rehearsal)
            partial = bool(identity["completed_prefix"] and suffix)
            if partial:
                baseline = self.sql("SELECT filename,checksum FROM schema_migrations ORDER BY filename")
                (self.root / "pre-migrations.tsv").write_bytes((baseline + "\n").encode())
                initial["manifest"]["expires_at"] = int(time.time()) + 120
            initial["evidence"]["online_migration"].pop("completed_prefix", None)
            initial["evidence"]["migration_evidence"]["pending"] = pending
            temporary_gate(initial)
            self.helper("bg_arm_restart", *self.restart_binding())
            if partial:
                self.capture_eligible("stale")
            self.restart_old("armed", pending)
            if identity["completed_prefix"]:
                if suffix:
                    self.capture_eligible("live")
                    self.sql(f"""CREATE FUNCTION stop_after_prefix() RETURNS trigger LANGUAGE plpgsql AS $$
                        BEGIN IF NEW.filename='{suffix[0]['filename']}' THEN RAISE EXCEPTION 'vm-prefix-stop'; END IF;
                        RETURN NEW; END $$;
                        CREATE TRIGGER stop_after_prefix BEFORE INSERT ON schema_migrations FOR EACH ROW
                        EXECUTE FUNCTION stop_after_prefix();""")
                    migration = self.interrupt_migration(options)
                    self.sql("DROP TRIGGER stop_after_prefix ON schema_migrations; DROP FUNCTION stop_after_prefix();")
                else:
                    self.cli("green", "--migration-online-json", "/input/gate.json", options=options)
                plans = json.loads(self.cli("green", "--migration-plan-json"))
                require([{key: item[key] for key in ("filename", "checksum")} for item in plans["pending"]] == suffix,
                        "committed prefix")
                if partial:
                    self.expire_and_handoff(initial, rehearsal, options, temporary_gate, migration)
                    options[3] = "SUB2API_RELEASE_ID=" + self.migration_release
                else:
                    self.helper("bg_confirm_restart", self.root / "blue-restart", str(len(pending)))
                    self.helper("bg_arm_restart", *self.restart_binding())
                    self.restart_old("prefix", suffix)
            self.rollback_options = [*options, "-e", "SUB2API_ROLLBACK_GATE=/input/gate.json"] if pending else []
            key.unlink()
            self.sql("""CREATE TABLE vm_applied(seq bigserial, filename text, checksum text);
                CREATE FUNCTION vm_record_step() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                    IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'vm-history-rewrite'; END IF;
                    INSERT INTO vm_applied(filename,checksum) VALUES (NEW.filename, NEW.checksum);
                    IF (SELECT count(*) FROM vm_applied)=1 THEN PERFORM pg_sleep(6); END IF;
                    RETURN NEW; END $$;
                CREATE TRIGGER vm_record_step AFTER INSERT OR DELETE OR UPDATE ON schema_migrations
                    FOR EACH ROW EXECUTE FUNCTION vm_record_step();""")

            def apply():
                begin = clock_ms()
                result = json.loads(self.cli("green", "--migration-online-json", "/input/gate.json", options=options))
                finish = clock_ms()
                require(result.get("online_migration_verified") is True and result["release_id"] == self.migration_release
                        and result["pending"] == [] and result["catalog_sha256"] == self.manifest["catalog_sha256"],
                        "online migration result")
                return begin, finish

            with ThreadPoolExecutor(max_workers=2) as executor:
                lock_seconds = self.manifest["online_migration"]["limits"]["lock_timeout_ms"] // 1000 + 15
                lock = executor.submit(docker, "exec", "-i", self.name("postgres"), "psql", "-XqAt",
                                       "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", DB, timeout=lock_seconds + 20,
                                       stdin=f"SELECT pg_advisory_lock({LOCK}); SELECT pg_sleep({lock_seconds});")
                wait_until(lambda: self.sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
                                           f"AND classid={LOCK >> 32} AND objid={LOCK & 0xffffffff}") == "1", 8)
                failed = executor.submit(self.cli, "green", "--migration-online-json", "/input/gate.json",
                                         options=options, expected=1, error_marker="online migration lock:")
                self.charge("blue", "lock")
                failed.result()
                require(not lock.done(), "lock fault injection")
                lock.result()
                require(json.loads(self.cli("green", "--migration-plan-json"))["pending"] == plans["pending"],
                        "migration failure rollback")
                self.overlap(executor, apply, suffix)
                self.scenarios.extend(["concurrent_writes", "online_apply"])
            require(json.loads(self.cli("green", "--migration-plan-json"))["pending"] == [], "pending after apply")
            if pending:
                self.helper("bg_confirm_restart", self.root / "blue-restart", str(len(pending)))
            history = self.sql(HISTORY)
            apply()
            committed = json.loads(self.sql("SELECT coalesce(json_agg(json_build_object('filename',filename,"
                "'checksum',checksum) ORDER BY seq),'[]') FROM vm_applied"))
            require(committed == suffix and history == self.sql(HISTORY), "exact suffix and idempotent replay")
            if partial:
                current = self.status("blue")["boot_id"]
                require(current == self.lifecycle["successor"]["eligible_boot"] and self.generations["blue"] == self.generation("blue"),
                        "old boot through suffix commit")
                self.lifecycle["successor"].update(committed=committed, final_history_sha256=digest(history), resumed_boot=current)
                self.restart_old("prefix", [])
            self.sql("DROP TRIGGER vm_record_step ON schema_migrations; DROP FUNCTION vm_record_step(); DROP TABLE vm_applied;")
            self.scenarios.append("no_migration_replay")

    def drain(self, role, receiver, round_id, interrupt=False):
        instance, boot = self.instance(role), self.boot[role]
        directory = self.root / "drains" / role / round_id
        directory.mkdir(parents=True, exist_ok=True)
        args = ["vm_drain", self.name(role), instance, boot, self.generations[role], self.generations["nginx"]]
        if receiver == "offline":
            require(role == self.routed == "reverse" and not interrupt, "offline drain slot")
            args.append(receiver)
        else:
            require(self.routed == receiver and receiver != role, "receiving route")
            args.extend([self.name(receiver), self.instance(receiver), self.boot[receiver], self.generations[receiver],
                         f"http://{self.address('nginx')}:8080"])
        intent = directory / f"bg-drain-{instance}-intent"
        drained = directory / f"bg-drained-{instance}"
        prior = intent.read_bytes() if intent.exists() else None
        if prior is not None or (directory / "round.json").exists():
            require((directory / "round.json").read_bytes() == json.dumps(args).encode(), "drain round binding")
        else:
            (directory / "round.json").write_bytes(json.dumps(args).encode())
        started = int(time.time())
        if interrupt:
            self.helper("timeout", "-k", "2s", "6s", "bash", "-euo", "pipefail", "-c", PROBE, "probe",
                        RELEASE, directory, self.release, self.name("nginx"), *args, expected=124)
        else:
            result = self.helper(*args, timeout=3700, state=directory)
        fields = intent.read_text().splitlines()
        require(len(fields) == 3 and fields[:2] == [self.release, boot] and re.fullmatch(r"[0-9]{10}", fields[2])
                and int(fields[2]) <= time.time() and (intent.read_bytes() == prior if prior else int(fields[2]) >= started),
                "drain intent receipt")
        if interrupt:
            require(not drained.exists() and not prior, "interrupted drain")
            sample = self.status(role)
            require(sample["ready"] and sample["inflight_ws"] > 0 and sample["inflight_sse"] > 0,
                    "disconnect preservation")
            return
        completed = drained.read_text().splitlines()
        require(len(completed) == 2 and completed[0] == boot and 0 <= int(completed[1]) < 3600, "drained receipt")
        for index in range(1, 4):
            lines = (directory / f"bg-settlements-{instance}-{index}").read_text().splitlines()
            require(len(lines) == 3 and lines[:2] == [self.release, boot], "settlement receipt")
            observed = json.loads(lines[2])
            require(observed["boot_id"] == boot and observed["instance_id"] == instance
                    and observed["settlement_verified"] is True and observed["pending_settlements"] == 0,
                    "settlement identity")
        sample = self.status(role)
        require(result.splitlines() == [f"drained_instance={instance}", f"drained_boot={boot}", "drain_zero_samples=3",
                "settlement_receipt_sha256=" + observed["settlement_receipt_sha256"]], "drain summary")
        require(sample["draining"] and sample["settlement_verified"] and all(sample[key] == 0 for key in
                ("inflight_http", "inflight_ws", "inflight_sse", "pending_settlements", "pending_usage_tasks",
                 "pending_cache_writes", "pending_reservations", "pending_durable")), "drain")

    def streams(self):
        self.midnight_epoch = (int(time.time()) // 60 + 37) * 60
        zone = self.data / "zoneinfo/Asia/Shanghai"
        zone.parent.mkdir(parents=True)
        zone.write_bytes(fixture_zone(self.midnight_epoch))
        zone.parent.parent.chmod(0o755)
        zone.parent.chmod(0o755)
        zone.chmod(0o644)
        postgres = self.containers["postgres"][0]
        docker("cp", str(zone), postgres + ":/tmp/bg-zone")
        docker("exec", "-u", "0", postgres, "sh", "-ec", r'''
            root=$(pg_config --sharedir)/timezone
            if pg_config --configure | grep -q -- '--with-system-tzdata'; then root=/usr/share/zoneinfo; fi
            test -f "$root/Asia/Shanghai" && test ! -L "$root/Asia/Shanghai"
            cp /tmp/bg-zone "$root/Asia/Shanghai"
        ''')
        require(self.sql(f"SELECT (to_timestamp({self.midnight_epoch}) AT TIME ZONE 'Asia/Shanghai')::time")
                == "00:00:00", "isolated PostgreSQL midnight")
        self.start_app("green", False)
        with ThreadPoolExecutor(max_workers=3) as executor:
            streams = {"sse": executor.submit(self.traffic.stream, self.name("blue"), True),
                       "ws": executor.submit(self.traffic.websocket, self.name("blue")),
                       "http2": executor.submit(self.traffic.http2, self.name("blue"), True)}
            wait_until(lambda: self.status("blue")["inflight_sse"] >= 2 and self.status("blue")["inflight_ws"], 30)
            self.charge("blue", "before_h2")
            self.metrics["switch_ms"] = clock_ms()
            self.route("green")
            self.metrics["switched_ms"] = clock_ms()
            self.charge("green", "candidate")
            self.charge("green", "after_h2")
            self.route("blue")
            self.charge("blue", "hot")
            require(self.status("blue")["inflight_ws"] > 0 and self.status("blue")["inflight_sse"] >= 2,
                    "live old streams on hot rollback")
            self.route("green")
            self.scenarios.extend(["candidate_read_write", "http2"])
            self.drain("blue", "green", "streams", interrupt=True)
            self.metrics["interrupted_ms"] = clock_ms()
            self.drain("blue", "green", "streams")
            self.metrics["drained_ms"] = clock_ms()
            for protocol, future in streams.items():
                event = future.result(timeout=45)
                self.record(protocol, event)
                self.metrics[protocol + "_seconds"] = (event["end_ms"] - event["start_ms"]) // 1000
            self.scenarios.extend(["sse", "websocket", "timeout_resume"])
        self.helper("bg_internal", self.name("blue"), "resume", self.boot["blue"])
        self.ready("blue", True)
        self.route("blue")
        self.charge("blue", "rollback")
        self.restart_old("rollback_restart", [])
        self.scenarios.append("rollback_read_write")

    def stop(self, role):
        docker("stop", "-t", "45", self.name(role))
        require(docker("inspect", "-f", "{{.State.ExitCode}}", self.name(role)) == "0", "graceful exit")

    def restart(self, role, active):
        previous = self.boot.pop(role)
        docker("restart", "-t", "45", self.name(role))
        self.ready(role, active)
        require(self.boot[role] != previous, "changed boot identity")

    def midnight(self):
        midnight = self.midnight_epoch
        self.route("green")
        self.drain("blue", "green", "midnight")
        self.stop("blue")
        self.apps["handoff"] = self.apps["blue"]
        self.activate("handoff")
        self.start_app("handoff", True)
        self.route("handoff")
        self.charge("handoff", "handoff")
        self.route("green")
        self.drain("handoff", "green", "midnight")
        offset = (-midnight + 43200) % 86400 - 43200
        stamp = f"{'-' if offset <= -3600 else '+'}{abs(offset) // 3600:02d}:{abs(offset) % 3600 // 60:02d}"
        for role in ("handoff", "green"):
            logs = subprocess.run(["docker", "logs", "--tail", "500", self.name(role)],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, timeout=10)
            require(f"Timezone initialized: Asia/Shanghai (UTC offset: {stamp})".encode() in logs.stdout,
                    "isolated midnight timezone")
        require(time.time() < midnight - 35, "midnight window")
        self.sql(f"""
            INSERT INTO groups(name,platform) VALUES ('bg-expiry','openai');
            INSERT INTO user_subscriptions(user_id,group_id,starts_at,expires_at,status)
                SELECT u.id,g.id,now(),to_timestamp({midnight}),'active' FROM users u,groups g
                WHERE u.email='vm@example.invalid' AND g.name='bg-expiry';
            CREATE TABLE bg_expiry(epoch bigint NOT NULL);
            CREATE FUNCTION bg_expiry_record() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                INSERT INTO bg_expiry VALUES(floor(extract(epoch FROM clock_timestamp()))::bigint); RETURN NEW; END $$;
            CREATE TRIGGER bg_expired AFTER UPDATE OF status ON user_subscriptions
                FOR EACH ROW WHEN (NEW.status='expired') EXECUTE FUNCTION bg_expiry_record();
        """)
        self.sql("""
            UPDATE user_rate_discount_settings SET pending_tiers=active_tiers,pending_version=active_version+1,
                pending_effective_on=(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date+1 WHERE id=1;
            CREATE TABLE bg_rollover(epoch bigint NOT NULL);
            CREATE FUNCTION bg_rollover_record() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                INSERT INTO bg_rollover VALUES(floor(extract(epoch FROM clock_timestamp()))::bigint); RETURN NEW; END $$;
            CREATE TRIGGER bg_published AFTER UPDATE OF active_version ON user_rate_discount_settings
                FOR EACH ROW WHEN (NEW.active_version=OLD.active_version+1) EXECUTE FUNCTION bg_rollover_record();
        """)
        due = self.sql("SELECT pending_effective_on FROM user_rate_discount_settings WHERE id=1")
        while time.time() < midnight - 30:
            require(self.status("handoff")["background_ready"] and not self.status("green")["background_ready"],
                    "single background owner")
            time.sleep(2)
        self.stop("handoff")
        self.metrics["old_exit_epoch"] = int(time.time())
        require(time.time() < midnight, "old exit before midnight")
        time.sleep(max(0, midnight + 1 - time.time()))
        require(due and self.sql("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date") == due,
                "actual discount publication day")
        require(not self.status("green")["background_ready"], "premature handoff")
        require(self.sql("SELECT count(*) FROM bg_expiry") == "0", "premature expiry")
        require(self.sql("SELECT count(*) FROM bg_rollover") == "0", "premature discount rollover")
        self.activate("green")
        self.ready("green", True)
        expiry = wait_until(lambda: self.sql("SELECT epoch FROM bg_expiry"), 45)
        rollover = wait_until(lambda: self.sql("SELECT epoch FROM bg_rollover"), 45)
        self.metrics.update(midnight_epoch=midnight, expiry_epoch=int(expiry), activated_epoch=int(time.time()),
                            rollover_epoch=int(rollover), activated_ms=clock_ms())
        self.charge("green", "activated")
        self.stop_sampling()
        self.scenarios.append("midnight_handoff")
        self.lifecycle["boot_before"] = self.boot["green"]
        self.settlement_replay()
        self.lifecycle["boot_after"] = self.boot["green"]
        self.metrics["restarted_ms"] = clock_ms()
        require(docker("inspect", "-f", "{{.Id}}", self.name("green")) == self.lifecycle["candidate_container_id"],
                "same container after restart")
        self.route("green")
        self.charge("green", "restarted")
        self.scenarios.append("container_restart")

    def settlement_replay(self):
        role = "green"
        instance = self.instance(role)
        directory = self.data / ".sub2api-settlements" / instance
        receipt = directory / "receipt.json"
        wait_until(lambda: self.status(role)["settlement_verified"], 30)
        self.sql("""CREATE FUNCTION bg_log_fail() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'vm-log-interrupted'; END $$;
            CREATE TRIGGER bg_log_fail BEFORE INSERT ON usage_logs FOR EACH ROW EXECUTE FUNCTION bg_log_fail();""")
        self.charge(role, "replay")
        request = self.ledger[-1]["request_id"]
        lookup = f"SELECT count(*) FROM usage_logs WHERE request_id='{request}'"
        balance = "SELECT balance FROM users WHERE email='vm@example.invalid'"
        after_debit = self.sql(balance)
        self.stop(role)
        original = receipt.read_bytes()
        pending = json.loads(original)
        require(self.sql(lookup) == "0" and pending["pending_durable"] == len(pending["jobs"]) == 1
                and pending["accepted"] - pending["completed"] == 1 and pending["boot_id"] == self.boot[role],
                "failed usage log")
        job, marker = next(iter(pending["jobs"].items()))
        require(re.fullmatch(r"[a-f0-9-]{36}", job), "settlement job")
        payload = (directory / (job + ".json")).read_bytes()
        require(marker == "log:" + hashlib.sha256(payload).hexdigest() and request.encode() in payload,
                "committed usage intent")
        self.sql("DROP TRIGGER bg_log_fail ON usage_logs; DROP FUNCTION bg_log_fail();")
        for case in ("missing", "invalid", "orphan"):
            isolated = self.root / case
            incomplete = isolated / ".sub2api-settlements" / instance
            incomplete.mkdir(parents=True)
            for name in ("config.yaml", ".installed", ".sub2api-billing-mode", ".sub2api-billing-candidate"):
                shutil.copyfile(self.data / name, isolated / name)
            if case == "invalid":
                (incomplete / (job + ".json")).write_bytes(payload + b"\n")
            (incomplete / "receipt.json").write_bytes(original.replace(marker.encode(), b"request")
                                                       if case == "orphan" else original)
            self.start(case, self.apps[role], ["-v", f"{isolated}:/app/data", "-e", "SUB2API_INSTANCE_ID=" + instance,
                "-e", "SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/" + MARKER, "-e", "SUB2API_RELEASE_MODE=blue_green",
                "-e", "SUB2API_MIGRATION_MODE=verify-only", "-e", "UPSTREAM_SYNC_AUTO_ENABLED=false",
                "--health-cmd", "wget -qO- http://127.0.0.1:8080/health", "--health-interval", "3s"])
            if case != "orphan":
                require(docker("wait", self.name(case), timeout=45) == "1", "invalid journal startup exit")
                logs = subprocess.run(["docker", "logs", "--tail", "60", self.name(case)], check=True, timeout=10,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                require(f"Failed to initialize settlement journal: {case} settlement file".encode() in logs.stdout,
                        "invalid journal startup category")
        name = self.name("orphan")
        wait_until(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", name) == "healthy", 90)
        current = json.loads(self.helper("bg_probe", name, instance))
        require(not current["ready"] and not current["draining"] and current["pending_durable"] == 1
                and command("curl", "--noproxy", "*", "--max-time", "5", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                            f"http://{self.address('orphan')}:8080/v1/models") == "503", "unknown settlement blocks admission")
        self.helper("bg_internal", name, "drain", current["boot_id"])
        blocked = json.loads(self.helper("bg_probe", name, instance, current["boot_id"]))
        require(blocked["draining"] and not blocked["background_ready"] and not blocked["settlement_verified"]
                and blocked["pending_durable"] == 1, "unknown settlement blocks retirement")
        command("bash", "-euo", "pipefail", "-c", 'source "$1/blue-green.sh"; bg_quiescent', "probe", RELEASE,
                stdin=json.dumps(blocked), expected=1)
        self.stop("orphan")
        require(original == receipt.read_bytes() and (directory / (job + ".json")).read_bytes() == payload
                and self.sql(balance) == after_debit and self.sql(lookup) == "0", "intact recovery input")
        self.boot.pop(role)
        docker("start", self.name(role))
        self.ready(role, True)
        wait_until(lambda: self.status(role)["settlement_verified"] and self.sql(lookup) == "1", 45)
        recovered = json.loads(receipt.read_bytes())
        require(self.sql(balance) == after_debit and self.boot[role] != pending["boot_id"]
                and recovered["boot_id"] == self.boot[role] and recovered["jobs"] == {} and recovered["pending_durable"] == 0
                and recovered["accepted"] == recovered["completed"] and not (directory / (job + ".json")).exists(),
                "single settlement replay")
        self.lifecycle["replay"] = {"request_id": request, "job_sha256": marker[4:], "unknown_pending": 1,
                                    "missing_exit": 1, "damaged_exit": 1,
                                    "replayed_rows": 1, "receipt_sha256": self.status(role)["settlement_receipt_sha256"]}

    def promoted_stop(self):
        name = self.name("reverse")
        instance = self.instance("reverse")
        identifier = docker("inspect", "-f", "{{.Id}}", name)
        directory = self.root / "downtime"
        (directory / "claim").mkdir(parents=True)
        for key, value in (("old-container-id", identifier), ("pre-image-id", self.apps["reverse"]),
                           ("downtime-drain-intent", self.release)):
            (directory / key).write_text(value + "\n")
        args = ("bash", "-euo", "pipefail", "-c", SLOT, "slot", RELEASE, directory, self.release, self.network,
                self.name("nginx"), name, instance, self.apps["reverse"])
        command(*args, "freeze")
        self.helper("bg_assert_slot_runtime", name, instance, self.lifecycle["candidate_container_id"],
                    self.apps["reverse"], "running", self.network, expected=1)
        stale = (directory / "claim/freeze-published").read_text().strip()
        self.restart("reverse", True)
        self.route("reverse")
        command(*args, "stale", expected=73, error_marker="downtime_failure=generation_changed")
        require(not (directory / "downtime-stop-intent").exists(), "stale generation stopped")
        command(*args, "freeze")
        docker("kill", "--signal=QUIT", self.name("nginx"))
        wait_until(lambda: docker("inspect", "-f", "{{.State.Status}}", self.name("nginx")) == "exited", 45)
        self.drain("reverse", "offline", "downtime")
        self.helper("bg_internal", name, "resume", self.boot["reverse"])
        self.ready("reverse", True)
        command(*args, "stop", expected=75, timeout=90)
        intent = (directory / "downtime-stop-intent").read_text().strip()
        observed = command(*args, "resume")
        require(observed.startswith(identifier + " " + intent.split()[2] + " ") and observed.endswith(" exited 0"),
                "downtime resume after lost response")
        self.lifecycle["promoted_stop"] = {"container_id": identifier, "instance": instance,
            "stale_generation": stale, "stale_exit": 73,
            "intent": intent, "exit": observed, "interrupted_exit": 75}

    def transitions(self):
        self.apps.update(reverse=self.apps["blue"], downtime=self.apps["green"], forward=self.apps["blue"])
        self.start_app("reverse", False)
        self.route("reverse")
        self.charge("reverse", "reverse")
        self.drain("green", "reverse", "rollback")
        self.stop("green")
        self.activate("reverse")
        self.ready("reverse", True)
        self.charge("reverse", "reverse_active")
        self.scenarios.append("reverse_release")
        self.promoted_stop()
        history = self.sql(HISTORY)
        self.cli("downtime", "--migrate-only", options=["-e", "SUB2API_RELEASE_MODE=downtime",
                                                       "-e", "SUB2API_MIGRATION_MODE=auto"])
        self.activate("downtime")
        self.start_app("downtime", True, mode="downtime")
        require(self.sql(HISTORY) == history, "downtime migration replay")
        docker("start", self.name("nginx"))
        self.traffic = Traffic(self.address("nginx"), self.key)
        self.route("downtime")
        self.charge("downtime", "downtime")
        self.scenarios.append("blue_green_to_downtime")
        self.start_app("forward", False)
        self.route("forward")
        self.charge("forward", "forward")
        self.drain("downtime", "forward", "forward")
        self.stop("downtime")
        self.activate("forward")
        self.ready("forward", True)
        self.charge("forward", "forward_active")
        self.metrics.update(completed_ms=clock_ms(), completed_epoch=int(time.time()))
        self.scenarios.append("downtime_to_blue_green")

    def billing(self):
        self.metrics["expiry_updates"] = int(self.sql("SELECT count(*) FROM bg_expiry"))
        self.metrics["rollover_updates"] = int(self.sql("SELECT count(*) FROM bg_rollover"))
        require(self.sql("SELECT count(*) FROM user_rate_discount_settings WHERE id=1 AND pending_version IS NULL "
                         "AND published_on=(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date") == "1",
                "daily discount publication after restart")
        require(self.sql("SELECT status FROM user_subscriptions WHERE group_id=(SELECT id FROM groups WHERE "
                         "name='bg-expiry')") == "expired", "subscription catch-up")

        def reconcile():
            result = self.sql("""
                WITH fixture AS (SELECT id,user_id FROM api_keys WHERE name='vm-fixture'),
                billed AS (SELECT d.request_id FROM usage_billing_dedup d JOIN fixture f ON d.api_key_id=f.id),
                usage AS (SELECT l.request_id,l.actual_cost FROM usage_logs l JOIN fixture f ON l.api_key_id=f.id)
                SELECT (SELECT count(*) FROM usage), (SELECT count(*) FROM billed),
                       (SELECT count(DISTINCT u.request_id) FROM usage u JOIN billed b USING(request_id)
                         WHERE u.actual_cost>0),
                       (SELECT COALESCE(SUM(actual_cost)*100000000,0)::bigint FROM usage),
                       (SELECT ((1000-balance)*100000000)::bigint FROM users WHERE email='vm@example.invalid');
            """)
            rows, dedup, matched, cost, delta = map(int, result.split("|"))
            if rows == dedup == matched == len(self.ledger) and cost == delta > 0:
                return {"requests": len(self.ledger), "usage_rows": rows, "dedup_rows": dedup,
                        "actual_cost_e8": cost, "balance_delta_e8": delta}
            return None

        self.metrics.update(wait_until(reconcile, 90))
        charges = json.loads(self.sql("""
            SELECT json_object_agg(l.request_id,(l.actual_cost*100000000)::bigint)
            FROM usage_logs l JOIN usage_billing_dedup d USING(api_key_id,request_id)
            JOIN api_keys k ON l.api_key_id=k.id WHERE k.name='vm-fixture' AND l.model='gpt-5.4'
                AND l.input_tokens=1000 AND l.output_tokens=1000 AND l.actual_cost=0.0175;
        """))
        require(len(charges) == len(self.ledger), "billing joins")
        for record in self.ledger:
            record["cost_e8"] = charges.pop(record["request_id"])
        self.scenarios.append("billing")


def rehearse(state: Path, gate: dict) -> tuple[dict, dict]:
    with ExitStack() as stack:
        lab = Lab(state, gate, stack)
        for stage in (lab.prepare, lab.online, lab.streams, lab.midnight, lab.transitions, lab.billing):
            (state / "bluegreen-stage").write_text(stage.__name__ + "\n")
            stage()
        require(lab.scenarios == list(SCENARIOS), "scenario completion")
        return {"images": lab.images, "scenarios": lab.scenarios, "measurements": lab.metrics,
                "ledger": lab.ledger, "lifecycle": lab.lifecycle}, lab.peak
