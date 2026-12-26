"""Capacity policy selected by the exact signed release helper closure."""
from __future__ import annotations

import hashlib
import shlex
from pathlib import Path

from .paths import WORKSPACE, skill_asset_path


CAPACITY_POLICY = "production-backup-capacity-v1"
FIXED_FREE_BYTES = 1024 ** 3
UPLOAD_RESERVE_BYTES = 512 * 1024 ** 2  # Historical release maintenance only.
ASSET = skill_asset_path("release/capacity_policy.py")


def capacity_v1(manifest: dict) -> bool:
    assets = manifest.get("release_asset_sha256", {})
    if ASSET not in assets:
        return False
    if manifest.get("schema") != 2 or assets[ASSET] != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        raise RuntimeError("release capacity policy differs from the signed helper")
    return True


def commit_capacity_v1(commit: str | None) -> bool:
    from .manifest import _git_output

    tree = _git_output(["git", "ls-tree", "--name-only", commit or "HEAD", "--", ASSET], cwd=WORKSPACE, text=True)
    if not tree:
        return False
    raw = _git_output(["git", "show", f"{commit or 'HEAD'}:{ASSET}"], cwd=WORKSPACE)
    return capacity_v1({"schema": 2, "release_asset_sha256": {ASSET: hashlib.sha256(raw).hexdigest()}})


def rack_free_bytes(profile: dict, active: bool) -> int:
    return FIXED_FREE_BYTES if active else profile["minimum_rack_free_bytes"]


def backup_free_bytes(profile: dict, active: bool, *, reserve: bool) -> int:
    if active:
        return FIXED_FREE_BYTES
    return profile["minimum_backup_free_bytes"] + (UPLOAD_RESERVE_BYTES if reserve else 0)


def verify_managed_backup_capacity(runner, environment) -> None:
    from . import install_backup_capacity as assets

    checks = r'''set -Eeuo pipefail
managed_backup_file() {
  local path=$1 mode=$2 checksum parent permissions expected
  shift 2
  test -f "$path" && test "$(realpath -e "$path")" = "$path"
  test "$(stat -c '%u:%g:%a:%h' -- "$path")" = "0:0:$mode:1"
  for parent in /usr /usr/local "${path%/*}"; do
    test "$(stat -c '%u' -- "$parent")" = 0
    permissions=$(stat -c '%a' -- "$parent")
    (( (8#$permissions & 022) == 0 ))
  done
  checksum=$(sha256sum < "$path")
  for expected; do
    if [[ ${checksum%% *} == "$expected" ]]; then return 0; fi
  done
  return 1
}
'''
    by_node = (
        (environment.direct_route["target_node"], ((assets.SENDER, assets.SENDER_SHA),)),
        (environment.deployment["backup_upload"]["node"], (
            (assets.RECEIVER, assets.RECEIVER_SHA), (assets.HELPER, assets.HELPER_SHA),
            (assets.LEGACY_HELPER, assets.LEGACY_HELPER_SHA), (assets.CLEANER, *sorted(assets.CLEANER_SHAS)),
        )),
    )
    for node, files in by_node:
        script = checks + "".join(
            f"managed_backup_file {shlex.quote(path.as_posix())} 755 {' '.join(digests)}\n"
            for path, *digests in files
        )
        environment.assert_current()
        runner.assert_configuration_current()
        expected = {"backup_capacity_assets": "verified"}
        result = runner.run(node, script + "printf 'backup_capacity_assets=verified\\n'\n", set(expected), timeout=30)
        if result.values != expected:
            raise RuntimeError("managed backup capacity assets are unproven")
