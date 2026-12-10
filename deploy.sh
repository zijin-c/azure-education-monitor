#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
umask 077

root=()
if (( EUID != 0 )); then root=(sudo); fi

if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    . /etc/os-release
    case "$ID" in
        ubuntu|debian) ;;
        *) printf '请先在 %s 上安装 Docker Engine 与 Compose 插件。\n' "$ID" >&2; exit 1 ;;
    esac
    "${root[@]}" apt-get update
    "${root[@]}" apt-get install -y ca-certificates curl
    "${root[@]}" install -m 0755 -d /etc/apt/keyrings
    "${root[@]}" curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
    "${root[@]}" chmod a+r /etc/apt/keyrings/docker.asc
    if ! compgen -G '/etc/apt/sources.list.d/docker.*' >/dev/null; then
        printf 'Types: deb\nURIs: https://download.docker.com/linux/%s\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n' \
            "$ID" "${UBUNTU_CODENAME:-$VERSION_CODENAME}" "$(dpkg --print-architecture)" |
            "${root[@]}" tee /etc/apt/sources.list.d/docker.sources >/dev/null
    fi
    "${root[@]}" apt-get update
    if command -v docker >/dev/null; then
        "${root[@]}" apt-get install -y docker-compose-plugin
    else
        "${root[@]}" apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    fi
fi

docker_cmd=(docker)
if ! docker info >/dev/null 2>&1; then
    if command -v systemctl >/dev/null; then
        "${root[@]}" systemctl enable --now docker
    fi
    if ! docker info >/dev/null 2>&1; then docker_cmd=("${root[@]}" docker); fi
fi
compose=("${docker_cmd[@]}" compose)
mkdir -p runtime/data runtime/results
if [[ ! -f .env ]]; then
    printf 'MONITOR_UID=%s\nMONITOR_GID=%s\n' "$(id -u)" "$(id -g)" > .env
fi
ensure_port() {
    local name=$1 excluded=${2:-} port= candidate attempt
    if [[ -z ${!name:-} ]]; then unset "$name"; fi
    grep -Eq "^[[:space:]]*(export[[:space:]]+)?$name[[:space:]]*=[[:space:]]*[^[:space:]#]" .env && return 0
    [[ -v $name ]] && return 0
    for ((attempt = 0; attempt < 30; attempt++)); do
        candidate=$((20000 + RANDOM))
        [[ $candidate != "$excluded" ]] || continue
        if command -v ss >/dev/null; then
            [[ -z $(ss -H -ltn "sport = :$candidate") ]] || continue
        elif (exec 3<>"/dev/tcp/127.0.0.1/$candidate") 2>/dev/null; then
            continue
        fi
        port=$candidate
        break
    done
    if [[ -z $port ]]; then
        printf '未找到空闲端口。请在 .env 中指定 %s。\n' "$name" >&2
        exit 1
    fi
    printf '\n%s=%s\n' "$name" "$port" >> .env
}
ensure_port ADMIN_PORT
admin_port=${ADMIN_PORT:-$(awk -F= '/^[[:space:]]*(export[[:space:]]+)?ADMIN_PORT[[:space:]]*=/{if (match($2, /[0-9]+/)) value=substr($2, RSTART, RLENGTH)} END{print value}' .env)}
ensure_port STATUS_PORT "$admin_port"
"${compose[@]}" build
if [[ ! -f runtime/data/server/admin.json ]]; then
    "${compose[@]}" run --rm monitor python server.py --init-admin
fi
"${compose[@]}" up -d
"${compose[@]}" ps
address=$("${compose[@]}" port monitor 8080)
status_address=$("${compose[@]}" port monitor 8081)
printf '免登录状态页：http://服务器地址:%s/\n' "${status_address##*:}"
printf '管理员后台监听 %s，请通过 SSH 端口转发打开。\n' "$address"
printf '在本机运行：ssh -N -L 8080:%s 用户名@服务器地址\n' "$address"
