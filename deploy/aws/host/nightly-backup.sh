#!/usr/bin/env bash
# Nightly backup on the host (memory-backup.timer), into the same S3 layout the
# worker's backup task and tools/ops/restore-latest-backup.sh use:
#   databases/  Postgres and Qdrant, dumped by tools/backup_databases.sh in the
#               compose backup service, never pruned (the bucket's lifecycle expires them)
#   <dir>.tar.gz.enc|ssl  private file directories, encrypted in a one-off worker
#   <dir>/      the other file directories, synced as they are
# Containers can't reach the instance metadata service, so they only write
# encrypted files into a stage and the host uploads them. Writes "ok" or
# "failed" as the first word of $STATE_DIR/last-backup.
#
# Env (ops.env, written by configure.sh): S3_BACKUP_BUCKET, S3_BACKUP_PREFIX,
#      S3_BACKUP_REGION, BACKUP_ENCRYPTION_KEY. APP_UID (default 1000).
set -Eeuo pipefail
# shellcheck source-path=SCRIPTDIR source=../../../tools/ops/lib.sh
source "$(dirname "$0")/../../../tools/ops/lib.sh"

: "${S3_BACKUP_BUCKET:?}" "${S3_BACKUP_PREFIX:?}" "${S3_BACKUP_REGION:?}" "${BACKUP_ENCRYPTION_KEY:?}"
export S3_BACKUP_BUCKET S3_BACKUP_PREFIX S3_BACKUP_REGION BACKUP_ENCRYPTION_KEY
APP_UID=${APP_UID:-1000}
DEST=s3://$S3_BACKUP_BUCKET/$S3_BACKUP_PREFIX

mkdir -p "$STATE_DIR"
stage=$(mktemp -d "$STATE_DIR/backup-stage.XXXXXX")
# shellcheck disable=SC2329  # called by the EXIT trap
finish() {
    local rc=$?
    rm -rf "$stage"
    echo "$( ((rc)) && echo failed || echo ok) $(date -u +%FT%TZ)" > "$LAST_BACKUP_MARKER"
}
trap finish EXIT

# The backup service writes the encrypted dumps into the stage and the host
# uploads them: the instance role's credentials read every SSM secret, so
# they stay out of containers.
backup_databases() {
    local dump rc=0
    mkdir "$stage/databases" || return 1
    # One database failing must not keep the other's dump from going offsite.
    $COMPOSE --profile backup run --rm -T -v "$stage/databases:/out" \
        -e BACKUP_OUTPUT_DIR=/out -e BACKUP_ENCRYPTION_KEY backup || rc=1
    shopt -s nullglob
    for dump in "$stage"/databases/postgres-*.sql.gz.enc "$stage"/databases/qdrant-*.snapshot.enc; do
        aws s3 cp "$dump" "$DEST/databases/${dump##*/}" --region "$S3_BACKUP_REGION" --only-show-errors || return 1
    done
    return $rc
}

# Same tarballs, ciphers and names as backup_encrypted_directory; prints the
# directories that are synced unencrypted instead.
ENCRYPT='import shutil
from pathlib import Path
from memory.common import settings
from memory.workers.tasks import backup
out = Path("/out")
shutil.rmtree(backup.scratch_dir(), ignore_errors=True)
for d in settings.storage_dirs:
    if not d.exists():
        continue
    if d not in settings.PRIVATE_DIRS:
        print("sync", d.name)
        continue
    with backup.create_tarball_file(d) as tar:
        if tar.stat().st_size > backup.MAX_FERNET_SIZE:
            backup.encrypt_file_streaming(tar, out / f"{d.name}.tar.gz.ssl")
        else:
            (out / f"{d.name}.tar.gz.enc").write_bytes(backup.get_cipher().encrypt(tar.read_bytes()))'

backup_files() {
    local manifest kind name archive
    chown "$APP_UID:$APP_UID" "$stage" || return 1
    manifest=$($COMPOSE run --rm --no-deps -T -e BACKUP_ENCRYPTION_KEY \
        -v "$stage:/out" --entrypoint python worker -c "$ENCRYPT") || return 1
    shopt -s nullglob
    for archive in "$stage"/*.tar.gz.enc "$stage"/*.tar.gz.ssl; do
        aws s3 cp "$archive" "$DEST/${archive##*/}" --region "$S3_BACKUP_REGION" --only-show-errors || return 1
    done
    while read -r kind name; do
        [[ $kind == sync && $name =~ ^[A-Za-z0-9._-]+$ ]] || continue
        # No --delete: the role can't delete, so a removed file stays until it expires.
        aws s3 sync "$ROOT/memory_files/$name" "$DEST/$name" --region "$S3_BACKUP_REGION" \
            --no-follow-symlinks --only-show-errors || return 1
    done <<<"$manifest"
}

# A box rebuilt on an empty volume would otherwise back its emptiness up as the
# newest set, over the file archives, before anyone restores the real one.
refuse_empty_over_backups() {
    local has_items sets
    has_items=$($COMPOSE exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" -tAc \
        'SELECT EXISTS (SELECT 1 FROM source_item)') \
        || { echo "could not tell whether the database holds any items" >&2; return 1; }
    [[ $has_items == t ]] && return 0
    sets=$(aws s3api list-objects-v2 --bucket "$S3_BACKUP_BUCKET" --prefix "$S3_BACKUP_PREFIX/databases/postgres-" \
        --max-keys 1 --query KeyCount --output text --region "$S3_BACKUP_REGION") \
        || { echo "could not list the existing backups" >&2; return 1; }
    [[ $sets == 0 ]] && return 0
    echo "the database holds no items but $DEST already holds backups: restore them first (restore-latest-backup), or set a new S3_BACKUP_PREFIX for a new instance" >&2
    return 1
}

refuse_empty_over_backups || exit 1

failed=0
log "Backing up Postgres and Qdrant"
backup_databases || { echo "database backup failed" >&2; failed=1; }
log "Backing up files"
backup_files || { echo "file backup failed" >&2; failed=1; }
exit "$failed"
