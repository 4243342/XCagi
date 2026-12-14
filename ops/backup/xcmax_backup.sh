#!/usr/bin/env bash
# Snapshot only the MODstore primary before migration. Never rotate other backups.
set -euo pipefail
umask 077
[[ $# == 2 && "$1" == --modstore-release && "$2" =~ ^[0-9a-f]{40}$ ]] || exit 64
target="$2"
root=/var/backups/xcmax/modstore-release
install -d -m 0700 "$root/$target"
dest=$(mktemp -d "$root/$target/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
cd "$dest"
pg=(docker exec -i -u postgres modstore_deploy-postgres-1)
"${pg[@]}" sh -c 'exec pg_dump -Fc -U "$POSTGRES_USER" -d modstore' > modstore_pg.dump
"${pg[@]}" pg_restore --list < modstore_pg.dump >/dev/null
"${pg[@]}" pg_restore --file=/dev/null < modstore_pg.dump
sha256sum modstore_pg.dump > MANIFEST.txt
sha256sum --check --quiet MANIFEST.txt
{
  printf 'scope=modstore-postgres\ntarget_sha=%s\ncreated_at=%s\n' "$target" "$(date -u +%FT%TZ)"
  printf 'tool_versions=%s\n' "$("${pg[@]}" pg_dump --version)"
  printf 'archive_validation=pg_restore --list and full stream passed\n'
} > release-backup.txt
echo "MODstore pre-migration archive verified for $target"
