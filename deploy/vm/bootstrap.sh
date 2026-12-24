#!/bin/bash
set -euo pipefail
umask 077

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

# Never infer the data disk from device order, capacity or the absence of a mount.
find_disk() {
    local device kind serial
    while read -r device kind serial; do
        [[ $kind == disk ]] || continue
        if [[ $serial == "$1" || $serial == "${1#d-}" ]]; then
            printf '%s\n' "$device"
        fi
    done < <(lsblk --nodeps --noheadings --output PATH,TYPE,SERIAL)
}

mount_new_disk() {
    local disk='' signatures children uuid
    for _ in {1..90}; do
        disk=$(find_disk "$1")
        [[ -n $disk ]] && break
        sleep 2
    done
    [[ -b $disk ]] || fail 'Cannot identify the unique provisioned disk. Check the attachment and serial.'
    children=$(lsblk --noheadings --raw --output TYPE "$disk")
    signatures=$(wipefs --no-act --noheadings --output TYPE "$disk")
    [[ $children == disk && -z $signatures ]] || fail 'Disk already in use. Inspect it manually; no filesystem was created.'
    mkdir /srv/boss-data
    mkfs.ext4 -L boss-data "$disk"
    uuid=$(blkid -s UUID -o value "$disk")
    [[ -n $uuid ]] || fail 'Missing filesystem UUID. Check the data disk.'
    printf 'UUID=%s /srv/boss-data ext4 defaults,nofail,nodev,nosuid,noexec 0 2\n' "$uuid" >> /etc/fstab
    systemctl daemon-reload
    mount /srv/boss-data
    mountpoint -q /srv/boss-data || fail 'Data disk not mounted. Check /etc/fstab.'
    install -d -m 0700 -o 10001 -g 10001 /srv/boss-data/recruiter
}

init_access() {
    local scopes='"read"' expires
    if [[ $2 == browser ]]; then
        scopes='"read","write","browser"'
    fi
    expires=$(date -u -d '+90 days' +%s)
    mkdir /etc/boss-access
    cd /etc/boss-access
    openssl req -x509 -newkey rsa:3072 -nodes -days 365 -subj '/CN=localhost' \
        -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
        -keyout key.pem -out cert.pem
    printf '[{"client_id":"owner","sha256":"%s","scopes":[%s],"expires_at":%s}]\n' \
        "$1" "$scopes" "$expires" > clients.json
    chown 10001:10001 key.pem cert.pem clients.json /etc/boss-access
}

install_service() {
    local files='-f compose.yaml -f compose.remote.yaml'
    if [[ $1 == browser ]]; then
        files+=' -f compose.browser.yaml'
    fi
    cd /opt/boss-recruiter
    printf '%s\n' 'BOSS_DOCKER_DATA=/srv/boss-data/recruiter' \
        'BOSS_REMOTE_HOST=localhost' 'BOSS_ACCESS_DIR=/etc/boss-access' \
        'BOSS_BIND_IP=127.0.0.1' > .env
    # shellcheck disable=SC2086 # Only the fixed Compose file options above are split.
    docker compose $files build
    printf '%s\n' '[Unit]' 'Description=Self-hosted recruiter MCP' \
        'Requires=docker.service' 'After=docker.service' \
        'RequiresMountsFor=/srv/boss-data' 'ConditionPathIsMountPoint=/srv/boss-data' \
        '[Service]' 'Type=oneshot' 'RemainAfterExit=yes' \
        'WorkingDirectory=/opt/boss-recruiter' \
        "ExecStart=/usr/bin/docker compose $files up -d --no-build --wait --wait-timeout 120" \
        "ExecStop=/usr/bin/docker compose $files stop" \
        '[Install]' 'WantedBy=multi-user.target' > /etc/systemd/system/boss-recruiter.service
    chmod 0644 /etc/systemd/system/boss-recruiter.service
    systemctl daemon-reload
    systemctl enable --now boss-recruiter.service
}

[[ $# == 3 && $1 =~ ^(d|disk)-[a-zA-Z0-9]+$ && $2 =~ ^[0-9a-f]{64}$ ]] || fail 'Check the provisioned disk ID and client digest.'
[[ $3 == readonly || $3 == browser ]] || fail 'Select readonly or browser mode.'
[[ ! -e /etc/boss-access && ! -e /srv/boss-data ]] || fail 'Existing installation detected. Inspect before provisioning.'
mount_new_disk "$1"
init_access "$2" "$3"
install_service "$3"
