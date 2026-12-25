#!/usr/bin/env bash
# Install or update rureach with one command (Debian 12+, Ubuntu 22.04+):
#   bash <(curl -fsSL https://github.com/umbrella-at/rureach/releases/latest/download/get.sh)
# Not "curl | bash": the setup dialog needs the terminal. Without root the privileged steps go through sudo.
# The file of a release installs that very release, this one from the repository the latest of them.
# RUREACH_REF=<branch or tag> takes that version instead.
#
# Everything is inside a function called on the last line, so a download cut short changes nothing: bash stops at the
# unfinished function and this trap says what happened.
trap 'echo "Команда загрузилась не полностью, ничего не установлено. Запустите её ещё раз."; exit 1' EXIT

rureach_get() {
    set -euo pipefail
    umask 022
    cd /

    local repo=https://github.com/umbrella-at/rureach.git
    local app=/opt/rureach
    local fresh=/opt/.rureach-new # a clone in progress; whatever is left of it is thrown away
    local old=/opt/.rureach-old # and what is left of an uninstall cut short
    local manual=https://github.com/umbrella-at/rureach/blob/main/docs/details.md#установка-вручную
    # deploy/release.sh writes the tag in here, release.yml checks it: keep the line as it is
    local release=""
    local unit=/etc/systemd/system/rureach.service
    local wrapper=/usr/local/bin/rureach
    local wrapper_mark="# rureach wrapper, made by deploy/install.sh"
    # uv is taken from its GitHub release and checked against the published sha256. Update the three together.
    local uv_version=0.14.0
    local uv_sha256_x86_64=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
    local uv_sha256_aarch64=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
    local need_mb=500
    # A connection that died on the way ends in half a minute instead of hanging for ever.
    local -a git_limits=(-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30)
    local -a as_root=()
    local work=""

    say() { printf '%s\n' "$*"; }
    # shellcheck disable=SC2317,SC2329  # called by the traps below
    clean_up() { [ -z "$work" ] || rm -rf "$work"; }
    fail() {
        printf '\n%s\n' "$1" >&2
        exit "${2:-1}"
    }
    # A command whose output matters only if it fails.
    quiet() {
        local what=$1
        shift
        if ! "$@" >"$work/log" 2>&1 </dev/null; then
            tail -n 15 "$work/log" >&2
            fail "Не получилось: $what. Выше то, что ответила система. Когда причина устранена, запустите ту же команду ещё раз."
        fi
    }
    root() { "${as_root[@]}" "$@"; }
    git_app() { root git "${git_limits[@]}" -c "safe.directory=$app" -C "$app" "$@"; }
    reachable() {
        local try
        for try in 1 2 3; do
            curl -sS -o /dev/null --connect-timeout 7 --max-time 15 "$1" 2>/dev/null && return 0
            [ "$try" = 3 ] || sleep 2
        done
        return 1
    }

    trap clean_up EXIT
    trap 'printf "\n\nПрервано. Чтобы продолжить, запустите ту же команду ещё раз.\n"; exit 130' INT

    # ---------------------------------------------------------------- checks: nothing is changed before they all pass
    local id="" version="" pretty=""
    if [ -r /etc/os-release ]; then
        # shellcheck source=/dev/null
        id=$(. /etc/os-release && printf '%s' "${ID:-}")
        # shellcheck source=/dev/null
        version=$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")
        # shellcheck source=/dev/null
        pretty=$(. /etc/os-release && printf '%s' "${PRETTY_NAME:-}")
    fi
    local major=${version%%.*} supported=no
    case "$major" in "" | *[!0-9]*) major=0 ;; esac
    if [ "$id" = debian ] && [ "$major" -ge 12 ]; then supported=yes; fi
    if [ "$id" = ubuntu ] && [ "$major" -ge 22 ]; then supported=yes; fi
    [ "$supported" = yes ] || fail "Эта система не подходит: ${pretty:-$(uname -s)}. rureach ставится на Debian 12 и новее или Ubuntu 22.04 и новее.
Что сделать: переустановите сервер с одной из этих систем в панели хостера или возьмите другой сервер."

    local arch sha256
    arch=$(uname -m)
    case "$arch" in
        x86_64) sha256=$uv_sha256_x86_64 ;;
        aarch64) sha256=$uv_sha256_aarch64 ;;
        *) fail "Процессор этого сервера не подходит: $arch. Нужен x86_64 или aarch64 (ARM), обычные VPS такие и есть." ;;
    esac

    [ -d /run/systemd/system ] || fail "На этом сервере не работает systemd, а rureach запускается как его служба.
Так бывает в контейнерах. Что сделать: возьмите обычный VPS или запускайте rureach вручную: $manual"

    if [ "$(id -u)" -ne 0 ]; then
        command -v sudo >/dev/null || fail "Нужны права администратора, а команды sudo здесь нет.
Что сделать: зайдите на сервер под пользователем root и запустите ту же команду."
        sudo true || fail "Не получилось получить права администратора через sudo.
Что сделать: проверьте пароль или зайдите на сервер под пользователем root и запустите ту же команду."
        as_root=(sudo)
    fi

    local update=no
    if root test -e "$app"; then update=yes; fi

    if [ ! -t 0 ] || [ ! -t 1 ]; then
        [ "$update" = yes ] || fail "Здесь нет терминала, поэтому мастер не сможет задать вопросы. Ничего не установлено.
Что сделать: зайдите на сервер по SSH и вставьте команду целиком, вместе с «bash <(». Как настроить вручную: $manual" 2
    fi

    if [ -s "$unit" ] && ! grep -qF "$app/.venv/bin/rureach" "$unit"; then
        fail "rureach здесь уже установлен, но не в $app. Обновите его там, где он стоит: git pull и ./deploy/install.sh
Каталог указан в файле $unit, строка ExecStart."
    fi
    if [ "$update" = no ] && [ -e "$wrapper" ] && ! grep -qxF "$wrapper_mark" "$wrapper"; then
        fail "Команда rureach уже занята другой программой: $wrapper. Ничего не установлено.
Что сделать: если она не нужна, удалите или переименуйте этот файл и запустите команду ещё раз."
    fi

    local free_mb
    free_mb=$(df -Pm "$([ -d /opt ] && echo /opt || echo /)" 2>/dev/null | awk 'NR == 2 { print $4 }')
    if [ "$update" = no ] && [ "${free_mb:-0}" -lt "$need_mb" ]; then
        fail "Мало места на диске: свободно ${free_mb:-0} МБ, нужно не меньше $need_mb МБ.
Что сделать: удалите лишнее (для начала: apt-get clean) или увеличьте диск в панели хостера."
    fi

    command -v curl >/dev/null || fail "Нет программы curl. Поставьте её и запустите команду ещё раз: apt-get install curl"
    say "Проверяю, что с этого сервера доступны GitHub и Telegram..."
    reachable https://github.com/umbrella-at/rureach || fail "С этого сервера не открывается GitHub, а rureach загружается оттуда. Ничего не установлено.
Что сделать: проверьте интернет на сервере (curl -I https://github.com) и попробуйте позже."
    reachable https://pypi.org/simple/pip/ || fail "С этого сервера не открывается pypi.org, откуда берутся части rureach. Ничего не установлено.
Что сделать: проверьте интернет на сервере (curl -I https://pypi.org) и попробуйте позже."
    reachable https://api.telegram.org/ || fail "С этого сервера не открывается Telegram (api.telegram.org), поэтому rureach не сможет вам писать. Ничего не установлено.
Что сделать: если это временный сбой, запустите команду позже. Если нет, нужен сервер в другой стране или у другого
хостера: в России, например, Telegram с серверов часто не открывается."

    work=$(mktemp -d)

    # ---------------------------------------------------------------- an existing copy: is it safe to update?
    if [ "$update" = yes ]; then
        local inside changes
        if ! command -v git >/dev/null || ! inside=$(git_app rev-parse --show-toplevel 2>/dev/null) || [ "$inside" != "$app" ]; then
            fail "Каталог $app уже есть, но это не копия rureach из GitHub. Ничего не тронуто.
Что сделать: если он не нужен, переименуйте его и запустите команду ещё раз."
        fi
        case "$(git_app remote get-url origin 2>/dev/null)" in
            *[/:]umbrella-at/rureach | *[/:]umbrella-at/rureach.git) ;;
            *) fail "Каталог $app это копия другого проекта или чужой ветки rureach. Ничего не тронуто." ;;
        esac
        changes=$(git_app --no-optional-locks status --porcelain --untracked-files=all)
        [ -z "$changes" ] || fail "В $app есть изменения, сделанные на этом сервере:
$changes
Обновление остановлено, ничего не тронуто. Что сделать: сохраните эти файлы в другом месте, верните $app
в исходный вид и запустите команду ещё раз. Настройкам место в /etc/rureach."
    fi

    # ---------------------------------------------------------------- missing programs
    # root has to find uv too, whoever runs this
    if ! command -v git >/dev/null || ! root sh -c 'command -v uv' >/dev/null 2>&1; then
        say "Ставлю вспомогательные программы..."
    fi
    if ! command -v git >/dev/null; then
        # a fresh server is often busy with its own updates for the first minutes
        local try
        for try in $(seq 1 30); do
            root apt-get update >"$work/log" 2>&1 </dev/null && break
            if [ "$try" = 30 ] || ! grep -q "Could not get lock" "$work/log"; then break; fi
            [ "$try" -gt 1 ] || say "Сервер сейчас ставит свои обновления, жду..."
            sleep 10
        done
        quiet "поставить git" root env DEBIAN_FRONTEND=noninteractive \
            apt-get install -y --no-install-recommends -o DPkg::Lock::Timeout=300 git
    fi
    if ! root sh -c 'command -v uv' >/dev/null 2>&1; then
        local name="uv-$arch-unknown-linux-gnu"
        # HTTP/1.1: over HTTP/2 the retries would go into the same dead connection
        quiet "загрузить uv" curl -fsSL --http1.1 --retry 3 --connect-timeout 10 --speed-limit 1000 --speed-time 30 -o "$work/uv.tar.gz" \
            "https://github.com/astral-sh/uv/releases/download/$uv_version/$name.tar.gz"
        printf '%s  %s\n' "$sha256" "$work/uv.tar.gz" | sha256sum -c --status - ||
            fail "Файл uv загрузился с ошибкой: контрольная сумма не та. Запустите ту же команду ещё раз."
        tar -xzf "$work/uv.tar.gz" -C "$work"
        root install -m 755 -o root -g root "$work/$name/uv" /usr/local/bin/uv
    fi

    # ---------------------------------------------------------------- the version
    local ref=${RUREACH_REF:-$release} tags
    if [ -z "$ref" ]; then
        tags=$(git "${git_limits[@]}" ls-remote --tags --refs "$repo" 'v*') || fail "GitHub не ответил, какая версия последняя. Запустите ту же команду ещё раз."
        ref=$(printf '%s\n' "$tags" | sed -nE 's#^.*refs/tags/(v[0-9]+\.[0-9]+\.[0-9]+)$#\1#p' | sort -V | tail -n 1)
        [ -n "$ref" ] || fail "На GitHub не нашлось ни одного выпуска rureach. Попробуйте позже."
    fi

    if [ "$update" = no ]; then
        say "Загружаю rureach ($ref)..."
        root mkdir -p /opt
        root rm -rf "$fresh" "$old"
        quiet "загрузить rureach $ref" root git "${git_limits[@]}" clone --quiet -c advice.detachedHead=false --branch "$ref" "$repo" "$fresh"
        root mv -T "$fresh" "$app"
    else
        update_copy "$ref"
    fi

    say "Ставлю rureach, это займёт около минуты..."
    if ! root "$app/deploy/install.sh" --no-next >"$work/log" 2>&1 </dev/null; then
        tail -n 15 "$work/log" >&2
        fail "Установка не закончилась. Выше то, что ответила система. Запустите ту же команду ещё раз: она продолжит с этого места."
    fi
    say "Установлен rureach $(root "$app/.venv/bin/rureach" --version)."

    # versions before 0.6.0 have no setup dialog
    [ -f "$app/src/rureach/wizard.py" ] || fail "В этой версии нет мастера настройки. Дальше вручную: $manual" 0
    say
    clean_up
    work=""
    trap - INT EXIT
    local code=0
    root "$app/.venv/bin/rureach" setup --if-needed || code=$?
    exit "$code"
}

# Move an existing copy to the version, keeping its branch if it has one: copies made by hand stand on main and are
# updated with git pull, which must go on working. Commits that GitHub does not know are never left behind.
update_copy() {
    local ref=$1 branch before target
    say "Обновляю rureach..."
    quiet "узнать у GitHub о новых версиях" git_app fetch --quiet origin '+refs/heads/*:refs/remotes/origin/*'
    quiet "узнать у GitHub о новых выпусках" git_app fetch --quiet --force origin 'refs/tags/*:refs/tags/*'
    target=$(git_app rev-parse --verify --quiet "refs/tags/$ref^{commit}" || git_app rev-parse --verify --quiet "refs/remotes/origin/$ref^{commit}") ||
        fail "Версии $ref на GitHub нет. Ничего не тронуто."
    before=$(git_app rev-parse HEAD)
    if [ -z "$(git_app branch --remotes --contains "$before")" ] && [ -z "$(git_app tag --contains "$before")" ]; then
        fail "В $app есть коммиты, которых нет на GitHub. Обновление остановлено, ничего не тронуто."
    fi
    branch=$(git_app symbolic-ref --quiet --short HEAD || true)
    if [ "$before" = "$target" ]; then
        say "Новее версии нет."
    elif [ "$branch" = main ] && [ "${RUREACH_REF:-main}" = main ]; then
        if git_app merge-base --is-ancestor "$target" "$before"; then
            say "Здесь ветка main, и она новее последнего выпуска ($ref). Оставляю как есть."
        else
            quiet "перейти на $ref" git_app merge --quiet --ff-only "$target"
        fi
    else
        quiet "перейти на $ref" git_app -c advice.detachedHead=false checkout --quiet --detach "$target"
    fi
}

rureach_get
