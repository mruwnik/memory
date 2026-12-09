#!/bin/bash
# Backup Postgres and Qdrant databases to S3, or, with BACKUP_OUTPUT_DIR set,
# write the encrypted dumps there for the caller to upload (no AWS access needed).

set -euo pipefail

OUTPUT_DIR="${BACKUP_OUTPUT_DIR:-}"
# Configuration - read from environment; there is no default bucket
BUCKET="${S3_BACKUP_BUCKET:-}"
[ -n "$OUTPUT_DIR" ] || : "${BUCKET:?S3 backups are off: set S3_BACKUP_BUCKET (and BACKUP_ENCRYPTION_KEY) to enable them}"
PREFIX="${S3_BACKUP_PREFIX:-memory}/databases"
REGION="${S3_BACKUP_REGION:-eu-central-1}"
# openssl reads the key from the environment: an argument shows in every
# user's process list.
export BACKUP_ENCRYPTION_KEY="${BACKUP_ENCRYPTION_KEY:?BACKUP_ENCRYPTION_KEY not set}"
MAX_BACKUPS="${MAX_BACKUPS:-30}"  # Keep last N backups; 0 never prunes

# The postgres:15 image has neither
missing=()
command -v wget >/dev/null 2>&1 || missing+=(wget)
[ -n "$OUTPUT_DIR" ] || command -v aws >/dev/null 2>&1 || missing+=(awscli)
if [ ${#missing[@]} -gt 0 ]; then
    echo "Installing ${missing[*]} and jq..."
    apt-get update -qq && apt-get install -y -qq "${missing[@]}" jq >/dev/null 2>&1
fi

# Service names (docker-compose network)
POSTGRES_HOST="${POSTGRES_HOST:-postgres}"
POSTGRES_USER="${POSTGRES_USER:-kb}"
POSTGRES_DB="${POSTGRES_DB:-kb}"
QDRANT_URL="${QDRANT_URL:-http://qdrant:6333}"

# Timestamp for backups
DATE=$(date +%Y%m%d-%H%M%S)
DATE_SIMPLE=$(date +%Y%m%d)

# Dumps are staged here and uploaded only once complete: a dump that dies
# part-way still leaves gzip and openssl a well-formed stream to publish.
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

publish() {
    if [ -n "$OUTPUT_DIR" ]; then
        mv "$1" "${OUTPUT_DIR}/${2##*/}"
        return
    fi
    aws s3 cp "$1" "$2" --region "${REGION}" && rm -f "$1"
}

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

error() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERROR: $*" >&2
}

# Clean old backups - keep only last N
cleanup_old_backups() {
    local prefix=$1
    local pattern=$2  # e.g., "postgres-" or "qdrant-"
    [ "$MAX_BACKUPS" -gt 0 ] && [ -z "$OUTPUT_DIR" ] || return 0
    
    log "Checking for old ${pattern} backups to clean up..."

    # List the bucket separately so an S3/credentials failure is loud rather
    # than silently masquerading as "no backups to clean up".
    local listing
    if ! listing=$(aws s3 ls "s3://${BUCKET}/${prefix}/" --region "${REGION}"); then
        error "Could not list s3://${BUCKET}/${prefix}/ — skipping ${pattern} cleanup"
        return 1
    fi

    # Backups matching pattern, sorted by date (oldest first)
    local backups
    backups=$(echo "$listing" | grep "${pattern}" | awk '{print $4}' | sort || true)

    local count=0
    [ -n "$backups" ] && count=$(echo "$backups" | wc -l)

    if [ "$count" -le "$MAX_BACKUPS" ]; then
        log "Found ${count} ${pattern} backups (max: ${MAX_BACKUPS}), no cleanup needed"
        return 0
    fi
    
    local to_delete=$((count - MAX_BACKUPS))
    log "Found ${count} ${pattern} backups, deleting ${to_delete} oldest..."
    
    echo "$backups" | head -n "$to_delete" | while read -r file; do
        if [ -n "$file" ]; then
            log "Deleting old backup: ${file}"
            aws s3 rm "s3://${BUCKET}/${prefix}/${file}" --region "${REGION}"
        fi
    done
}

# Backup Postgres
backup_postgres() {
    log "Starting Postgres backup..."
    
    local output_path="s3://${BUCKET}/${PREFIX}/postgres-${DATE_SIMPLE}.sql.gz.enc"
    local dump="${WORK}/postgres.sql.gz.enc"

    export PGPASSWORD=$(cat "${POSTGRES_PASSWORD_FILE}")
    local dumped=0
    pg_dump -h "${POSTGRES_HOST}" -U "${POSTGRES_USER}" "${POSTGRES_DB}" | \
       gzip | \
       openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:BACKUP_ENCRYPTION_KEY > "${dump}" || dumped=$?
    unset PGPASSWORD
    if [ "$dumped" -ne 0 ] || ! publish "${dump}" "${output_path}"; then
        error "Postgres backup failed"
        return 1
    fi
    log "Postgres backup completed: ${output_path}"
    # A cleanup failure is logged but must not fail the (successful) backup.
    cleanup_old_backups "${PREFIX}" "postgres-" || true
    return 0
}

# Backup Qdrant
backup_qdrant() {
    log "Starting Qdrant backup..."
    
    # Create snapshot via HTTP API (no docker exec needed)
    local snapshot_response
    if ! snapshot_response=$(wget -q -O - --post-data='{}' \
                             --header='Content-Type: application/json' \
                             "${QDRANT_URL}/snapshots" 2>/dev/null); then
        error "Failed to create Qdrant snapshot"
        return 1
    fi
    
    local snapshot_name
    # Parse snapshot name - wget/busybox may not have jq, so use grep/sed
    if command -v jq >/dev/null 2>&1; then
        snapshot_name=$(echo "${snapshot_response}" | jq -r '.result.name // empty')
    else
        # Fallback: parse JSON without jq (fragile but works for simple case)
        snapshot_name=$(echo "${snapshot_response}" | grep -o '"name":"[^"]*"' | cut -d'"' -f4)
    fi
    
    if [ -z "${snapshot_name}" ]; then
        error "Could not extract snapshot name from response: ${snapshot_response}"
        return 1
    fi
    
    log "Created Qdrant snapshot: ${snapshot_name}"
    
    # Download snapshot and upload to S3
    local output_path="s3://${BUCKET}/${PREFIX}/qdrant-${DATE_SIMPLE}.snapshot.enc"
    
    local snapshot="${WORK}/qdrant.snapshot.enc"

    if wget -q -O - "${QDRANT_URL}/snapshots/${snapshot_name}" | \
       openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:BACKUP_ENCRYPTION_KEY > "${snapshot}" && \
       publish "${snapshot}" "${output_path}"; then
        log "Qdrant backup completed: ${output_path}"
        
        # Delete the snapshot from Qdrant
        if wget -q -O - --method=DELETE \
           "${QDRANT_URL}/snapshots/${snapshot_name}" >/dev/null 2>&1; then
            log "Deleted Qdrant snapshot: ${snapshot_name}"
        else
            error "Failed to delete Qdrant snapshot: ${snapshot_name}"
        fi
        
        # A cleanup failure is logged but must not fail the (successful) backup.
        cleanup_old_backups "${PREFIX}" "qdrant-" || true
        return 0
    else
        error "Qdrant backup failed"
        
        # Try to clean up snapshot
        wget -q -O - --method=DELETE \
            "${QDRANT_URL}/snapshots/${snapshot_name}" >/dev/null 2>&1 || true
        
        return 1
    fi
}

# Main execution
main() {
    log "Database backup started"
    
    local postgres_result=0
    local qdrant_result=0
    
    # Backup Postgres
    if ! backup_postgres; then
        postgres_result=1
    fi
    
    # Backup Qdrant
    if ! backup_qdrant; then
        qdrant_result=1
    fi
    
    # Summary
    if [ $postgres_result -eq 0 ] && [ $qdrant_result -eq 0 ]; then
        log "All database backups completed successfully"
        return 0
    elif [ $postgres_result -ne 0 ] && [ $qdrant_result -ne 0 ]; then
        error "All database backups failed"
        return 1
    else
        error "Some database backups failed (Postgres: ${postgres_result}, Qdrant: ${qdrant_result})"
        return 1
    fi
}

# Run main function
main

