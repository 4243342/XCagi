#!/usr/bin/env bash
# Publish the exact production release payload to the restricted DR receiver.
# Called after a successful production deploy; component payloads may arrive
# independently and are verified/applied independently on DR.

set -euo pipefail

fail() {
  local code="$1"; shift
  if declare -F log >/dev/null; then log "ERROR: $*"; else printf '%s\n' "$*" >&2; fi
  exit "$code"
}
readonly preserve_history="${XCMAX_PRESERVE_RELEASE_HISTORY:-0}"
[[ "${EUID}" == "0" ]] || fail 2 "请以 root 运行"

ENV_FILE="${OPS_ENV_FILE:-/etc/xcmax-ops.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

COMPONENT=""
SHA=""
while (($#)); do
  case "$1" in
    --component) COMPONENT="${2:-}"; shift 2 ;;
    --sha) SHA="${2:-}"; shift 2 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done
[[ "$COMPONENT" == "fhd" || "$COMPONENT" == "modstore" ]] || fail 2 "--component 必须为 fhd 或 modstore"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || fail 2 "--sha 必须是 40 位提交"

TARGET="${OPS_BACKUP_SSH_TARGET:-}"
KEY="${OPS_BACKUP_SSH_KEY:-/root/.ssh/xcmax_dr_ed25519}"
REMOTE_ROOT="${OPS_BACKUP_SSH_DEST:-.}"
SOURCE_ROOT="${OPS_XCMAX_ROOT:-/root/XCMAX}"
FHD_ARTIFACT_DIR="${OPS_FHD_ARTIFACT_DIR:-/var/www/update/releases/stable/server}"
MODSTORE_CURRENT="${OPS_MODSTORE_CURRENT:-/opt/xcmax/current}"
SPOOL="${OPS_RELEASE_SPOOL:-/var/backups/xcmax/releases}"
STATE="${OPS_STATE_DIR:-/var/lib/xcmax-ops}/state"
LOG="${OPS_LOG_DIR:-/var/log/xcmax-ops}/release-sync.log"
LOCK="/run/lock/xcmax-release-sync-${COMPONENT}.lock"
TRANSFER_LOCK="${OPS_DR_TRANSFER_LOCK:-/run/lock/xcmax-dr-transfer.lock}"
TRANSFER_WAIT_SECONDS="${OPS_DR_TRANSFER_WAIT_SECONDS:-1800}"
REMOTE_COMPONENT_KEEP="${OPS_DR_INCOMING_COMPONENT_KEEP:-2}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Release archives place the helper beside this script. Checkouts use ops/dr.
PRUNE_HELPER="${OPS_RELEASE_SYNC_PRUNE_HELPER:-$SCRIPT_DIR/xcmax_release_sync_prune.py}"
if [[ -z "${OPS_RELEASE_SYNC_PRUNE_HELPER:-}" && ! -f "$PRUNE_HELPER" && -e "$SCRIPT_DIR/../../../.git" ]]; then
  PRUNE_HELPER="$SCRIPT_DIR/../../../ops/dr/xcmax_release_sync_prune.py"
fi

[[ -n "$TARGET" && -f "$KEY" ]] || fail 1 "温备 SSH 目标或私钥未配置"
[[ "$REMOTE_COMPONENT_KEEP" =~ ^[0-9]+$ && "$REMOTE_COMPONENT_KEEP" -ge 2 ]] || fail 2 "OPS_DR_INCOMING_COMPONENT_KEEP 必须是不小于 2 的整数"
[[ -r "$PRUNE_HELPER" ]] || fail 1 "DR 入站容量选择器不可用: $PRUNE_HELPER"
install -d -m 0700 "$SPOOL" "$STATE" "$(dirname "$LOG")"
touch "$LOG"
exec 9>"$LOCK"
# Another uploader holding the component lock is not a delivery receipt.
# Wait for it to finish, then check the requested SHA under the same lock.
flock -w "$TRANSFER_WAIT_SECONDS" 9 || fail 75 "DR 同步仍在进行，未确认完成: component=$COMPONENT sha=$SHA"

log() {
  echo "[$(date -Is)] $*" | tee -a "$LOG"
}

last_sha_file="$STATE/release_sync_${COMPONENT}_sha"
if [[ "$COMPONENT" == modstore && -f "$last_sha_file" && "$(cat "$last_sha_file")" == "$SHA" ]]; then
  exit 0
fi

staging="$SPOOL/.staging-${SHA}-${COMPONENT}-$$"
remote_listing="$SPOOL/.remote-listing-${SHA}-${COMPONENT}-$$"
remote_victims="$SPOOL/.remote-victims-${SHA}-${COMPONENT}-$$"
remote_cleared_listing="$SPOOL/.remote-cleared-listing-${SHA}-${COMPONENT}-$$"
missing_source_dir="$SPOOL/.remote-delete-missing-${SHA}-${COMPONENT}-$$"
cleanup() {
  rm -rf -- "$staging" "$missing_source_dir"
  rm -f -- "$remote_listing" "$remote_victims" "$remote_cleared_listing"
}
trap cleanup EXIT
[[ ! -e "$missing_source_dir" ]] || fail 1 "拒绝使用已存在的删除源目录: $missing_source_dir"
install -d -m 0700 "$staging" "$missing_source_dir"

transfer_options=(-a --partial --delay-updates)
if [[ "$COMPONENT" == "modstore" ]]; then
  git -C "$SOURCE_ROOT" cat-file -e "${SHA}^{commit}"
  active_sha="$(
    python3 - "$MODSTORE_CURRENT/.xcmax-release.json" <<'PY'
import json
import sys
print(json.load(open(sys.argv[1], encoding="utf-8")).get("git_sha", ""))
PY
  )"
  [[ "$active_sha" == "$SHA" ]] || fail 1 "MODstore 生产运行 SHA=$active_sha，拒绝同步请求 SHA=$SHA"
  # Match the immutable production artifact byte for byte before transport
  # compression; partial re-archives cannot prove the manifest's artifact hash.
  git -C "$SOURCE_ROOT" -c tar.umask=0002 archive --format=tar "$SHA" |
    gzip -n >"$staging/modstore-source.tar.gz"
  expected_artifact_sha="$(python3 - "$MODSTORE_CURRENT/.xcmax-release.json" <<'PY'
import json
import sys
print(json.load(open(sys.argv[1], encoding="utf-8"))["artifact_sha256"])
PY
  )"
  [[ "$(gzip -dc "$staging/modstore-source.tar.gz" | sha256sum | awk '{print $1}')" == "$expected_artifact_sha" ]] ||
    fail 1 "MODstore Git archive 与生产不可变制品哈希不一致"
  runtime_dist="$MODSTORE_CURRENT/成都修茈科技有限公司/MODstore_deploy/market/dist"
  [[ -f "$runtime_dist/index.html" ]] || fail 1 "MODstore 生产前端产物不存在: $runtime_dist/index.html"
  tar -C "$(dirname "$runtime_dist")" -czf \
    "$staging/modstore-static.tar.gz" dist
  cp "$MODSTORE_CURRENT/.xcmax-release.json" "$staging/modstore-release.json"
  (
    cd "$staging"
    sha256sum \
      modstore-source.tar.gz modstore-static.tar.gz modstore-release.json \
      >modstore.MANIFEST.txt
  )
else
  # A commit can be rebuilt with a different console bundle. Bind the receipt
  # to the copied manifest and every file actually sent, including optional images.
  fhd_receipt="$STATE/release_sync_fhd_payload"
  payload_digest="$(python3 - "$FHD_ARTIFACT_DIR" "$staging" "$SHA" <<'PY'
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

source, stage = map(Path, sys.argv[1:3])
manifest = stage / "fhd-manifest.json"
shutil.copyfile(source / manifest.name, manifest)
def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous release identity")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("invalid JSON constant")


try:
    doc = json.loads(manifest.read_bytes(), object_pairs_hook=unique_object,
                     parse_constant=reject_constant)
except (ValueError, RecursionError):
    raise SystemExit("Invalid FHD manifest JSON") from None
if not isinstance(doc, dict):
    raise SystemExit("FHD manifest must be an object")
if doc.get("git_sha") != sys.argv[3]:
    raise SystemExit("FHD manifest commit does not match the requested release")
artifact = doc.get("artifact")
if (not isinstance(artifact, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", artifact)
        or artifact in {manifest.name, "fhd.MANIFEST.txt", "fhd.SHA", "fhd.CREATED_AT"}):
    raise SystemExit("Invalid FHD artifact name")
files = {artifact}
image = "fhd-api-image.tar.gz"
if doc.get("deploy_mode") == "image" and (source / image).is_file():
    files.add(image)
for name in files:
    path = source / name
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise SystemExit("Missing FHD release file")
    shutil.copyfile(path, stage / name)
entries = []
for name in sorted(files | {manifest.name}):
    h = hashlib.sha256()
    with (stage / name).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    if name == artifact and h.hexdigest() != doc.get("sha256"):
        raise SystemExit("FHD artifact checksum mismatch")
    entries.append(f"{h.hexdigest()}  ./{name}\n")
inventory = "".join(entries).encode()
(stage / "fhd.MANIFEST.txt").write_bytes(inventory)
print(hashlib.sha256(inventory).hexdigest())
PY
)"
  [[ "$payload_digest" =~ ^[0-9a-f]{64}$ ]] || fail 1 "FHD payload digest missing"
  if [[ -f "$last_sha_file" && "$(cat "$last_sha_file")" == "$SHA" &&
        -f "$fhd_receipt" && "$(cat "$fhd_receipt")" == "$SHA $payload_digest" ]]; then
    exit 0
  fi
  # An interrupted upload can leave only part of the old release at the receiver.
  # Do not let a rollback reuse its previous success marker in that case.
  rm -f -- "$fhd_receipt"
  transfer_options+=(--checksum)
fi

printf '%s\n' "$SHA" >"$staging/${COMPONENT}.SHA"
date -u +%s >"$staging/${COMPONENT}.CREATED_AT"

(
  flock -w "$TRANSFER_WAIT_SECONDS" 8 || exit 1
  LC_ALL=C rsync --list-only -r \
    -e "ssh -i $KEY -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes" \
    "${TARGET}:${REMOTE_ROOT}/runtime-releases/" \
    >"$remote_listing" 2>>"$LOG"
  python3 "$PRUNE_HELPER" \
    --component "$COMPONENT" \
    --target-sha "$SHA" \
    --keep "$REMOTE_COMPONENT_KEEP" --preserve-history "$preserve_history" \
    <"$remote_listing" >"$remote_victims"
  while IFS= read -r victim; do
    [[ "$victim" =~ ^[0-9a-f]{40}$ && "$victim" != "$SHA" ]] || fail 1 "DR 入站容量选择器返回非法 SHA"
    rsync -r --force --delete-missing-args --ignore-missing-args \
      -e "ssh -i $KEY -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes" \
      "$missing_source_dir/$victim" \
      "${TARGET}:${REMOTE_ROOT}/runtime-releases/" \
      >>"$LOG" 2>&1
    LC_ALL=C rsync --list-only -r \
      -e "ssh -i $KEY -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes" \
      "${TARGET}:${REMOTE_ROOT}/runtime-releases/" \
      >"$remote_cleared_listing" 2>>"$LOG"
    if awk -v victim="$victim" -v prefix="${victim}/" \
      'NF >= 5 && ($5 == victim || index($5, prefix) == 1) { found = 1 }
       END { exit found ? 0 : 1 }' \
      "$remote_cleared_listing"; then
      fail 1 "DR 入站候选腾位后仍存在: component=$COMPONENT sha=$victim"
    fi
    log "DR 入站发布已安全腾位: component=$COMPONENT removed_sha=$victim"
  done <"$remote_victims"
  rsync "${transfer_options[@]}" \
    -e "ssh -i $KEY -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes" \
    "$staging/" "${TARGET}:${REMOTE_ROOT}/runtime-releases/${SHA}/" \
    >>"$LOG" 2>&1
) 8>"$TRANSFER_LOCK"

printf '%s\n' "$SHA" >"$STATE/release_sync_${COMPONENT}_sha"
date -u +%s >"$STATE/release_sync_${COMPONENT}_last_success"
if [[ "$COMPONENT" == fhd ]]; then
  marker="$(mktemp "$STATE/.fhd-payload.XXXXXX")"
  printf '%s %s\n' "$SHA" "$payload_digest" >"$marker"
  mv -f -- "$marker" "$fhd_receipt"
fi
log "生产发布已同步到 DR: component=$COMPONENT sha=$SHA"
