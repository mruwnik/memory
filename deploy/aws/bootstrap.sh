#!/bin/bash
# First-boot setup of a memory instance: user data, rendered by instance.tf.
# Keeps a copy as /usr/local/sbin/memory-bootstrap; re-running that as root
# keeps whatever is already set up, but until an install succeeds it moves to
# the newest signed release. Logs to /var/log/memory-bootstrap.log,
# never secret values.
set -Eeuo pipefail
umask 022
if [[ ! $0 -ef /usr/local/sbin/memory-bootstrap ]]; then
    install -m 0700 "$0" /usr/local/sbin/memory-bootstrap
elif [[ ! -v MEMORY_BOOTSTRAP_UNIT ]]; then
    # Started from SSM, it would run inside the SSM agent's snap service, where
    # writes to redirected files have silently vanished; a transient unit runs
    # as cloud-init did.
    # KillMode=process lets the log's tee drain after the script exits.
    exec systemd-run --quiet --wait --pipe --collect --property=KillMode=process \
        --setenv=MEMORY_BOOTSTRAP_UNIT=1 /usr/local/sbin/memory-bootstrap
fi
touch /var/log/memory-bootstrap.log
chmod 600 /var/log/memory-bootstrap.log
exec > >(tee -a /var/log/memory-bootstrap.log) 2>&1

REGION=${region}
PREFIX=${ssm_prefix}
ROOT=${install_dir}
VOLUME=${data_volume_id}
# Everything that must outlive the root disk lives on the data volume.
DATA=/srv/memory
STATE_DIR=/var/lib/memory
SIGNERS=/etc/memory/allowed_signers
SELECT_RELEASE=/usr/local/lib/memory/select_release.sh
export DEBIAN_FRONTEND=noninteractive

log() { echo "==> $(date -u +%FT%TZ) $*"; }
trap 'log "bootstrap FAILED at line $LINENO"' ERR
apt_get() { apt-get -y -qq -o DPkg::Lock::Timeout=600 "$@"; }
param() {
    aws ssm get-parameter --region "$REGION" --name "$PREFIX/$1" --with-decryption \
        --query Parameter.Value --output text
}

# Empty when the parameter doesn't exist; any other failure still fails.
optional_param() {
    local out err rc=0
    err=$(mktemp)
    # stderr apart from stdout, so a CLI warning can't end up in the value.
    out=$(param "$1" 2>"$err") || rc=$?
    if ((rc == 0)); then
        printf %s "$out"
    elif ! grep -q ParameterNotFound "$err"; then
        cat "$err" >&2
        rm -f "$err"
        return 1
    fi
    rm -f "$err"
}

log "Base packages"
apt_get update
apt_get install ca-certificates curl gnupg git openssl unattended-upgrades unzip
if ! /usr/local/bin/aws --version >/dev/null 2>&1; then
    log "AWS CLI"
    d=$(mktemp -d)
    url=https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip
    curl -fsSL -o "$d/aws.zip" "$url"
    curl -fsSL -o "$d/aws.sig" "$url.sig"
    # The AWS CLI Team's key, from the AWS CLI user guide's install page.
    gpg --homedir "$d" --batch --quiet --import <<'AWS_CLI_KEY'
-----BEGIN PGP PUBLIC KEY BLOCK-----

mQINBF2Cr7UBEADJZHcgusOJl7ENSyumXh85z0TRV0xJorM2B/JL0kHOyigQluUG
ZMLhENaG0bYatdrKP+3H91lvK050pXwnO/R7fB/FSTouki4ciIx5OuLlnJZIxSzx
PqGl0mkxImLNbGWoi6Lto0LYxqHN2iQtzlwTVmq9733zd3XfcXrZ3+LblHAgEt5G
TfNxEKJ8soPLyWmwDH6HWCnjZ/aIQRBTIQ05uVeEoYxSh6wOai7ss/KveoSNBbYz
gbdzoqI2Y8cgH2nbfgp3DSasaLZEdCSsIsK1u05CinE7k2qZ7KgKAUIcT/cR/grk
C6VwsnDU0OUCideXcQ8WeHutqvgZH1JgKDbznoIzeQHJD238GEu+eKhRHcz8/jeG
94zkcgJOz3KbZGYMiTh277Fvj9zzvZsbMBCedV1BTg3TqgvdX4bdkhf5cH+7NtWO
lrFj6UwAsGukBTAOxC0l/dnSmZhJ7Z1KmEWilro/gOrjtOxqRQutlIqG22TaqoPG
fYVN+en3Zwbt97kcgZDwqbuykNt64oZWc4XKCa3mprEGC3IbJTBFqglXmZ7l9ywG
EEUJYOlb2XrSuPWml39beWdKM8kzr1OjnlOm6+lpTRCBfo0wa9F8YZRhHPAkwKkX
XDeOGpWRj4ohOx0d2GWkyV5xyN14p2tQOCdOODmz80yUTgRpPVQUtOEhXQARAQAB
tCFBV1MgQ0xJIFRlYW0gPGF3cy1jbGlAYW1hem9uLmNvbT6JAlQEEwEIAD4CGwMF
CwkIBwIGFQoJCAsCBBYCAwECHgECF4AWIQT7Xbd/1cEYuAURraimMQrMRnJHXAUC
akV0ygUJDqP4lQAKCRCmMQrMRnJHXFHjD/9eyZLYcKuQOlLvtqSDtUBiEZf6ZZjM
i3ygYH8rJNtuToUH+HvSpe819urJCquXhDrlK6N+aqW0hCLtNABJG/vsafIgvIYJ
hSGgpgtNnQyMV1jViRWqPjbouw8OkYKBThUfT1i2Y+wn58ifs6ODBCmTexWtXspA
Si+Gt49xDOW0APmbOPnI+a4HJW6tVEo6MWS0WjzpiBayR3d1A4pt4YrPfSdDgpLo
h2SLQqlRqvvVZJaWBjhkErNFpfsBA06sDcPEOb0G8LBUbR4WOcdvhe5LubJbZuxC
AG9kNPCVeQP1ixwjgjXKysaxeQ6rv0VzIQgRp6tLVLWhy6AKDNvLjFSsmXZ1Wl08
Y/RlOHXlzLuQMRE6sR1wOdRxc9TsrNWTGiBK65cvSWOy03JeBkQQ8pesqltiyxI9
U21kkgiXtTSKNGfKK8pO27D81YANhRqPK7iTp6kuFiY2WtOg90KTMNlIT+Ff85Y2
b1rHj6Z0SrCkJujhWk3IBPic/wJgz01LEc/OAdUPlby90RJZcIBhSlWhT7mXnXIO
c0HWlNQrns2s3CTyYwZSiSlYe9ApeLwhjDo8NhbFuCAy61l6O5UsR4AfZxx/rGKv
2wFb1/RN/P4gNe6vmxZAPjR0AQcwD3tc2McimOLr/22kmPz8IH3I0X7WoSFr0Biz
E91G7bb0hOb/cA==
=knv7
-----END PGP PUBLIC KEY BLOCK-----
AWS_CLI_KEY
    # Captured first: grep -q quitting early would SIGPIPE gpg and fail the pipeline.
    sig=$(gpg --homedir "$d" --batch --status-fd 1 --verify "$d/aws.sig" "$d/aws.zip" 2>/dev/null)
    grep -q '^\[GNUPG:\] VALIDSIG .* FB5DB77FD5C118B80511ADA8A6310ACC4672475C$' <<< "$sig"
    unzip -q "$d/aws.zip" -d "$d"
    "$d/aws/install" --update
    rm -rf "$d"
fi

log "Data volume $VOLUME"
dev=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_$${VOLUME//-/}
for _ in $(seq 120); do [[ -e $dev ]] && break; sleep 5; done
[[ -e $dev ]] || { log "data volume never attached"; exit 1; }
# blkid also exits 2 when it can't read the device, so prove it reads first.
dd if="$dev" of=/dev/null bs=1M count=1 status=none || { log "cannot read $dev"; exit 1; }
rc=0
blkid -p "$dev" >/dev/null || rc=$?
# 2 is "no filesystem or partition table": only then is it safe to format.
if ((rc == 2)); then
    mkfs.ext4 -q -L memory-data "$dev"
elif ((rc)); then
    log "cannot probe $dev"
    exit 1
fi
uuid=$(blkid -p -s UUID -o value "$dev")
[[ -n $uuid ]] || { log "$dev has no filesystem (a partition table?); not touching it"; exit 1; }
grep -q "^UUID=$uuid " /etc/fstab || echo "UUID=$uuid $DATA ext4 defaults,nofail 0 2" >> /etc/fstab
mkdir -p "$DATA"
mountpoint -q "$DATA" || mount "$DATA"
mkdir -p "$DATA/docker" "$DATA/app" "$DATA/state"
chmod 700 "$DATA/state"
ln -sfnT "$DATA/app" "$ROOT"
ln -sfnT "$DATA/state" "$STATE_DIR"

log "Docker"
mkdir -p /etc/docker /etc/systemd/system/docker.service.d
# Docker's default containerd image store keeps layers in /var/lib/containerd,
# on the small root disk; the classic store keeps them under data-root.
daemon_json="{\"data-root\": \"$DATA/docker\", \"features\": {\"containerd-snapshotter\": false}}"
docker_changed=0
if [[ $(cat /etc/docker/daemon.json 2>/dev/null) != "$daemon_json" ]]; then
    # On a running daemon this hides images and containers in the other store;
    # README "Moving images off the root disk" frees their space first.
    log "Writing a changed /etc/docker/daemon.json; docker restarts with it"
    echo "$daemon_json" > /etc/docker/daemon.json
    docker_changed=1
fi
printf '[Unit]\nRequiresMountsFor=%s\n' "$DATA" > /etc/systemd/system/docker.service.d/memory.conf
install -m 0755 -d /etc/apt/keyrings
# A vendor's signing key is trusted only if it is exactly the pinned primary key:
# docker-ce and caddy install as root from whatever repo it signs.
trusted_apt_key() {
    local url=$1 fingerprint=$2 dest=$3 d found
    d=$(mktemp -d)
    curl -fsSL -o "$d/key" "$url"
    found=$(gpg --homedir "$d" --batch --show-keys --with-colons "$d/key" \
        | awk -F: '$1=="pub"{p=1} $1=="sub"{p=0} $1=="fpr"&&p{print $10; p=0}')
    if [[ $found != "$fingerprint" ]]; then
        log "the key at $url is not the pinned $fingerprint"
        rm -rf "$d"
        return 1
    fi
    gpg --batch --yes --dearmor -o "$dest" < "$d/key"
    rm -rf "$d"
}
# Docker's and Caddy's keys, from their Ubuntu install pages.
trusted_apt_key https://download.docker.com/linux/ubuntu/gpg 9DC858229FC7DD38854AE2D88D81803C0EBFCD88 /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
trusted_apt_key https://dl.cloudsmith.io/public/caddy/stable/gpg.key 65760C51EDEA2017CEA2CA15155B6D79CA56EA34 \
    /usr/share/keyrings/caddy-stable-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/caddy-stable-archive-keyring.gpg] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main" \
    > /etc/apt/sources.list.d/caddy-stable.list
apt_get update
apt_get install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin caddy
systemctl daemon-reload
systemctl enable --now docker
# A running daemon (a re-run) reads a changed daemon.json only on restart.
if ((docker_changed)); then systemctl restart docker; fi

log "Unattended upgrades"
# memory-reboot.timer reboots instead, in the 03:30 window with a random delay.
cat > /etc/apt/apt.conf.d/52memory-unattended-upgrades <<'EOF'
Unattended-Upgrade::Origins-Pattern { "origin=*"; };
Unattended-Upgrade::Automatic-Reboot "false";
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

log "App user (uid 1000, which the containers run as)"
getent passwd 1000 >/dev/null || useradd --uid 1000 --user-group --create-home --shell /usr/sbin/nologin memory
app_user=$(getent passwd 1000 | cut -d: -f1)
# On the Ubuntu AMI uid 1000 is cloud-init's default user, with passwordless
# sudo. Nothing here needs it: admins get in through SSM's own ssm-user.
rm -f /etc/sudoers.d/90-cloud-init-users
drop_groups() {
    local group
    for group in "$@"; do
        if id -nG "$app_user" | grep -qw "$group"; then gpasswd -d "$app_user" "$group" >/dev/null; fi
    done
}
drop_groups sudo

log "Config from SSM $PREFIX"
for _ in $(seq 30); do param domain >/dev/null && break; sleep 10; done
domain=$(param domain)
repo_url=$(param repo_url)
mkdir -p /etc/memory
chmod 700 /etc/memory
# Needed to pick the release; configure.sh renders the rest of the host config.
(
    umask 077
    param release_signers > "$SIGNERS.tmp"
    mv "$SIGNERS.tmp" "$SIGNERS"
)

log "Checkout"
for dir in "$ROOT" "$DATA/app"; do
    git config --system --get-all safe.directory | grep -qxF "$dir" || git config --system --add safe.directory "$dir"
done
checkout_release() {
    local min_age=0 rc=0 tag
    # Until an install succeeds, perhaps after a failed attempt, take the newest
    # signed release however young, so a fixed release replaces a broken one.
    # After that only the update path moves the checkout, unless it is gone.
    if [[ -e $STATE_DIR/installed ]]; then
        git -C "$ROOT" rev-parse -q --verify HEAD >/dev/null && return
        min_age=$(param update_delay_hours)
    fi
    # The copy embedded at apply time picks the release, not the repo's code.
    install -m 0755 -d "$(dirname "$SELECT_RELEASE")"
    cat > "$SELECT_RELEASE" <<'MEMORY_SELECT_RELEASE'
${select_release}
MEMORY_SELECT_RELEASE
    [[ -d $ROOT/.git ]] || git init -q "$ROOT"
    git -C "$ROOT" remote get-url origin >/dev/null 2>&1 || git -C "$ROOT" remote add origin "$repo_url"
    git -C "$ROOT" fetch -q --tags --force origin
    tag=$(cd "$ROOT" && STATE_DIR=$STATE_DIR bash "$SELECT_RELEASE" \
        --require-signed "$SIGNERS" --min-age-hours "$min_age") || rc=$?
    # 3: HEAD already holds the newest signed release.
    ((rc == 3)) && { log "Keeping $(git -C "$ROOT" describe --tags)"; return; }
    ((rc == 0)) || return "$rc"
    log "Installing $tag"
    git -C "$ROOT" checkout -q --detach "refs/tags/$tag"
}
checkout_release
# The code stays root's; the app user gets the top directory for .env,
# secrets/ and memory_files/.
chown "$app_user:" "$DATA/app"

if [[ -e $STATE_DIR/installed ]]; then
    # Installed before (this is a new root disk, or a re-run): .env and secrets/
    # are on the data volume. update.sh's checkouts aren't readable by the app user.
    log "Starting the installed stack"
    (cd "$ROOT" && APP_VERSION=$(git describe --tags --always) docker compose up -d)
else
    log "Install"
    runuser -u "$app_user" -- mkdir -p -m 700 "$ROOT/secrets"
    # install.sh generates this key unless it exists; SSM keeps the copy a restore needs.
    if [[ ! -s $ROOT/secrets/secrets_encryption_key.txt ]]; then
        key=$(param secrets_encryption_key)
        # shellcheck disable=SC2016
        printf %s "$key" | runuser -u "$app_user" -- sh -c 'umask 077; cat > "$1"' sh "$ROOT/secrets/secrets_encryption_key.txt"
    fi
    (
        DOMAIN=$domain
        # Terraform leaves it out when the owner will enter it in the web UI.
        VOYAGE_API_KEY=$(optional_param voyage_api_key)
        POSTGRES_PASSWORD=$(param postgres_password)
        REDIS_PASSWORD=$(param redis_password)
        APP_VERSION=$(git -C "$ROOT" describe --tags --always)
        # Backups run on the host (memory-backup.timer): containers can't reach the
        # instance role.
        S3_BACKUP=off
        export DOMAIN VOYAGE_API_KEY POSTGRES_PASSWORD REDIS_PASSWORD APP_VERSION S3_BACKUP
        cd "$ROOT"
        usermod -aG docker "$app_user"
        # Through $ROOT, the symlink: install.sh names the compose project after it.
        runuser -u "$app_user" -- bash "$ROOT/tools/install.sh" --non-interactive || { drop_groups docker lxd; exit 1; }
    )
fi
# docker and lxd are root-equivalent. Only install.sh runs docker as the app
# user; the timers and ops scripts run as root.
drop_groups docker lxd

log "Host config, Caddy for $domain and timers"
# ops.env holds the backup settings; .env never gets them, so the app's own S3
# backup task stays off.
systemctl enable --now caddy
MEMORY_SSM_PREFIX=$PREFIX AWS_DEFAULT_REGION=$REGION "$ROOT/deploy/aws/host/configure.sh"

touch "$STATE_DIR/installed"
log "Bootstrap complete"
