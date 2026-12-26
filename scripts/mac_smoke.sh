#!/bin/bash
# Installs ballastd into a temporary directory of a real Mac and runs it end to end.
#
#   scripts/mac_smoke.sh                  this checkout
#   scripts/mac_smoke.sh --wheel FILE     a wheel that was built before
#   scripts/mac_smoke.sh --pypi [VERSION] PyPI
#   --python PATH uses this Python instead of the first one on the PATH that is new enough
#   --keep leaves the temporary directory in place, --no-tray skips the icon in the menu bar
#
# Everything, also HOME and the caches, is inside one temporary directory, which is removed at
# the end. It installs nothing for the system, needs no root, and starts one small daemon on a
# free loopback port. Works with the bash 3.2 of macOS. On Linux it runs too, without real
# workloads. Exit code: 0 if nothing failed, 1 if a check failed, 2 if it could not begin.

set -u

usage() {
    sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
}

die() {
    echo "mac_smoke: $1" >&2
    exit 2
}

SOURCE=checkout
WHEEL=""
VERSION=""
KEEP=0
TRAY=1
PYTHONS=(python3 python3.14 python3.13 python3.12 python3.11)
while [ $# -gt 0 ]; do
    case "$1" in
        --wheel)
            [ $# -ge 2 ] || die "--wheel needs a file"
            SOURCE=wheel
            WHEEL="$2"
            shift
            ;;
        --pypi)
            SOURCE=pypi
            case "${2:-}" in
                "" | -*) ;;
                *)
                    VERSION="$2"
                    shift
                    ;;
            esac
            ;;
        --python)
            [ $# -ge 2 ] || die "--python needs a path"
            PYTHONS=("$2")
            shift
            ;;
        --keep) KEEP=1 ;;
        --no-tray) TRAY=0 ;;
        -h | --help)
            usage
            exit 0
            ;;
        *) die "unknown option $1 (see --help)" ;;
    esac
    shift
done

case "$SOURCE" in
    checkout)
        ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
        [ -f "$ROOT/src/ballastd/__init__.py" ] ||
            die "this is no checkout of ballastd: use --wheel FILE or --pypi"
        TARGET="$ROOT"
        ;;
    wheel)
        [ -f "$WHEEL" ] || die "no such file: $WHEEL"
        TARGET="$(cd "$(dirname "$WHEEL")" && pwd -P)/$(basename "$WHEEL")"
        ;;
    pypi) TARGET="" ;;
esac
command -v curl >/dev/null || die "curl is missing"

PYTHON=""
for candidate in "${PYTHONS[@]}"; do
    found="$(command -v "$candidate" 2>/dev/null)" || continue
    if "$found" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        PYTHON="$("$found" -c 'import sys; print(sys.executable)')"
        break
    fi
done
[ -n "$PYTHON" ] || die "Python 3.11 or later is missing"

SYSTEM="$(uname -s)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/ballastd-smoke.XXXXXX")" || die "no temporary directory"
WORK="$(cd "$WORK" && pwd -P)"
USER_HOME="${HOME:-/nonexistent}"
DAEMON=""
TRAY_PID=""
CHILD=""
PASSED=0
FAILED=0
SKIPPED=0

ends_within() {
    local left=$(($2 * 5))
    while kill -0 "$1" 2>/dev/null; do
        [ "$left" -gt 0 ] || return 1
        left=$((left - 1))
        sleep 0.2
    done
}

end_process() {
    [ -n "$1" ] || return 0
    kill -TERM "$1" 2>/dev/null
    ends_within "$1" 20 || kill -KILL "$1" 2>/dev/null
    wait "$1" 2>/dev/null
}

clean_up() {
    trap - EXIT INT TERM HUP
    end_process "$TRAY_PID"
    if [ -n "$DAEMON" ] && kill -0 "$DAEMON" 2>/dev/null; then
        "$BALLAST" drain --url "$URL" --timeout 15 >/dev/null 2>&1
    fi
    end_process "$DAEMON"
    end_process "$CHILD"
    if [ "$KEEP" = 1 ]; then
        echo "kept: $WORK"
    else
        rm -rf "$WORK"
    fi
}
trap clean_up EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

private() {
    sed -e "s#$WORK#[temp]#g" -e "s#$USER_HOME#~#g"
}

pass() {
    PASSED=$((PASSED + 1))
    echo "PASS  $1"
}

skip() {
    SKIPPED=$((SKIPPED + 1))
    echo "SKIP  $1: $2"
}

fail() {
    FAILED=$((FAILED + 1))
    echo "FAIL  $1"
    if [ -s "$WORK/out" ]; then
        tail -n 15 "$WORK/out" | private | sed 's/^/      /'
    fi
}

# expect NAME CODE COMMAND...: the command ends with this exit code.
expect() {
    local name="$1" wanted="$2" code
    shift 2
    "$@" >"$WORK/out" 2>&1 </dev/null
    code=$?
    if [ "$code" = "$wanted" ]; then
        pass "$name"
        return 0
    fi
    echo "exit code $code, expected $wanted" >>"$WORK/out"
    fail "$name"
    return 1
}

# says NAME TEXT: the output of the last command holds this text.
says() {
    if grep -qF -- "$2" "$WORK/out"; then
        pass "$1"
    else
        fail "$1"
    fi
}

field() {
    "$PY" -c '
import json, sys
value = json.load(open(sys.argv[1]))
for key in sys.argv[2:]:
    value = value[int(key) if isinstance(value, list) else key]
print(value)' "$WORK/out" "$@" 2>/dev/null
}

for name in $(env | sed -n 's/^\(BALLAST[A-Z_]*\)=.*/\1/p'); do
    unset "$name"
done
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV XDG_CONFIG_HOME XDG_STATE_HOME XDG_CACHE_HOME XDG_DATA_HOME
mkdir "$WORK/home" "$WORK/tmp" || die "cannot write to the temporary directory"
export HOME="$WORK/home" TMPDIR="$WORK/tmp" UV_CACHE_DIR="$WORK/uv" PIP_CACHE_DIR="$WORK/pip"
export UV_PYTHON_DOWNLOADS=never PIP_DISABLE_PIP_VERSION_CHECK=1
cd "$WORK" || die "cannot use the temporary directory"

echo "ballastd smoke: $SYSTEM $(uname -m), $("$PYTHON" -V 2>&1), from $SOURCE"

echo
echo "Installation"
EXTRAS="links"
[ "$SYSTEM" = Darwin ] && EXTRAS="links,tray"
case "$SOURCE" in
    pypi) REQUIREMENT="ballastd[$EXTRAS]${VERSION:+==$VERSION}" ;;
    *) REQUIREMENT="ballastd[$EXTRAS] @ $("$PYTHON" -c '
import pathlib, sys
print(pathlib.Path(sys.argv[1]).as_uri())' "$TARGET")" ;;
esac
PY="$WORK/venv/bin/python"
if command -v uv >/dev/null; then
    expect "a virtual environment, by uv" 0 uv venv --quiet --python "$PYTHON" "$WORK/venv" &&
        expect "ballastd[$EXTRAS] installs" 0 uv pip install --quiet --python "$PY" "$REQUIREMENT"
else
    expect "a virtual environment" 0 "$PYTHON" -m venv "$WORK/venv" &&
        expect "ballastd[$EXTRAS] installs" 0 "$PY" -m pip install --quiet "$REQUIREMENT"
fi
BALLAST="$WORK/venv/bin/ballast"
if [ ! -x "$BALLAST" ]; then
    echo
    echo "RESULT: FAIL ($PASSED passed, $FAILED failed, $SKIPPED skipped)"
    exit 1
fi

echo
echo "Command line, without a daemon"
expect "ballast --version" 0 "$BALLAST" --version
private <"$WORK/out" | sed 's/^/      /'
[ -z "$VERSION" ] || says "it is version $VERSION" "$VERSION"
expect "ballastd is the same command" 0 "$WORK/venv/bin/ballastd" --version
expect "ballast --help" 0 "$BALLAST" --help
for name in calibrate config demo doctor drain init lease link mcp optimise plan reservations \
    reserve run serve service state status tray; do
    "$BALLAST" "$name" --help >"$WORK/help" 2>&1 || echo "$name" >>"$WORK/no-help"
done
if [ -s "$WORK/no-help" ]; then
    cp "$WORK/no-help" "$WORK/out"
    fail "each command has --help"
else
    pass "each command has --help"
fi
PORT="$("$PY" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
URL="http://127.0.0.1:$PORT"
CONFIG="$WORK/ballastd.toml"
DRIVER=process
[ "$SYSTEM" = Darwin ] || DRIVER=fake
expect "init --detect reads the hardware" 0 \
    "$BALLAST" init --detect --driver "$DRIVER" --output "$CONFIG"
touch "$CONFIG"
grep -E '^# Detected|capacity_bytes|floor_bytes' "$CONFIG" | sed 's/^/      /'
DOMAIN="$(sed -n '/topology.domains/,$ s/^id = "\(.*\)"/\1/p' "$CONFIG" | head -n 1)"
cat >>"$CONFIG" <<TOML

[[workloads]]
name = "smoke"
charges = { $DOMAIN = "64MiB" }
stop_grace_s = 5.0
[workloads.launch]
argv = ["/bin/sleep", "600"]
TOML
expect "config check" 0 "$BALLAST" config check "$CONFIG"
expect "doctor" 0 "$BALLAST" doctor --config "$CONFIG"
expect "service print" 0 "$BALLAST" service print --config "$CONFIG"
if [ -e "$HOME/Library/LaunchAgents" ] || [ -e "$HOME/.config/systemd" ]; then
    fail "it installs nothing"
else
    pass "it installs nothing"
fi
expect "mcp config" 0 "$BALLAST" mcp config --client generic
expect "status without a daemon ends with 3" 3 "$BALLAST" status --url "$URL"

echo
echo "Daemon"
"$BALLAST" serve --config "$CONFIG" --port "$PORT" >"$WORK/daemon.log" 2>&1 </dev/null &
DAEMON=$!
READY=0
for _ in $(seq 150); do
    if curl -fsS --max-time 2 "$URL/ready" >/dev/null 2>&1; then
        READY=1
        break
    fi
    kill -0 "$DAEMON" 2>/dev/null || break
    sleep 0.2
done
if [ "$READY" = 1 ]; then
    pass "it starts and is ready"
    expect "status" 0 "$BALLAST" status --url "$URL"
    sed 's/^/      /' "$WORK/out" | private
    expect "status --json" 0 "$BALLAST" status --url "$URL" --json
    MEASURED="$(field pools 0 headroom_bytes)"
    if [ "$DRIVER" = fake ]; then
        skip "the memory of this computer is measured" "only checked on macOS"
    elif [ -n "$MEASURED" ] && [ "$MEASURED" != None ]; then
        pass "the memory of this computer is measured"
    else
        fail "the memory of this computer is measured"
    fi
    expect "lease list" 0 "$BALLAST" lease list --url "$URL"
    expect "reservations" 0 "$BALLAST" reservations --url "$URL"
    expect "optimise --dry-run" 0 "$BALLAST" optimise --dry-run --url "$URL"
    expect "plan" 0 "$BALLAST" plan smoke --url "$URL" --json
    if [ "$(field feasible)" = True ]; then
        if expect "a workload starts under a lease" 0 \
            "$BALLAST" lease acquire smoke --owner smoke --url "$URL" --json; then
            LEASE="$(field lease lease_id)"
            expect "it is running" 0 "$BALLAST" status --url "$URL" --json
            says "status shows it" '"state": "running"'
            if [ "$DRIVER" = process ]; then
                CHILD="$(pgrep -P "$DAEMON" -f 'sleep 600' | head -n 1)"
                if [ -n "$CHILD" ] && kill -0 "$CHILD" 2>/dev/null; then
                    pass "its process exists"
                else
                    fail "its process exists"
                    CHILD=""
                fi
            fi
            expect "it stops when the lease is released" 0 \
                "$BALLAST" lease release "$LEASE" --owner smoke --url "$URL"
            if [ "$DRIVER" = process ] && [ -n "$CHILD" ]; then
                if ends_within "$CHILD" 5; then
                    pass "its process is gone"
                    CHILD=""
                else
                    fail "its process is gone"
                fi
            fi
        fi
        expect "run holds a lease for a command" 0 \
            "$BALLAST" run smoke --url "$URL" -- /usr/bin/true
        expect "reserve holds memory for a command" 0 \
            "$BALLAST" reserve 16MiB --url "$URL" -- /usr/bin/true
    elif [ -n "${CI:-}" ]; then
        fail "workloads and reservations: there is no room for 64 MiB"
    else
        skip "workloads and reservations" "this computer has too little free memory now"
    fi
    if "$PY" - "$BALLAST" "$URL" >"$WORK/out" 2>&1 <<'PYTHON'; then
import json
import subprocess
import sys

calls = [
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "smoke", "version": "1"},
        },
    },
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "get_status", "arguments": {}},
    },
]
done = subprocess.run(
    [sys.argv[1], "mcp", "--transport", "stdio", "--url", sys.argv[2]],
    input="".join(json.dumps(call) + "\n" for call in calls),
    capture_output=True,
    text=True,
    timeout=30,
)
answers = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
print(done.stderr, answers)
last = next(answer for answer in answers if answer.get("id") == 2)
sys.exit("pools" not in last["result"]["structuredContent"])
PYTHON
        pass "an agent reads the status over MCP"
    else
        fail "an agent reads the status over MCP"
    fi

    echo
    echo "Web GUI"
    if curl -fsS --max-time 10 -D "$WORK/headers" -o "$WORK/page.html" "$URL/ui" 2>"$WORK/out" &&
        grep -qi '^content-type: text/html' "$WORK/headers" &&
        grep -qi '^content-security-policy:' "$WORK/headers" &&
        grep -q '<title>' "$WORK/page.html"; then
        pass "the page is served"
    else
        fail "the page is served"
    fi
    : >"$WORK/out"
    touch "$WORK/page.html"
    COUNT=0
    TODO="$(grep -oE 'ui/assets/[a-z-]+\.[a-z]+' "$WORK/page.html" | sed 's#.*/##' | sort -u)"
    SEEN=" "
    while [ -n "$TODO" ]; do
        NEXT=""
        for asset in $TODO; do
            case "$SEEN" in *" $asset "*) continue ;; esac
            SEEN="$SEEN$asset "
            COUNT=$((COUNT + 1))
            if ! curl -fsS --max-time 10 -o "$WORK/asset" "$URL/ui/assets/$asset" 2>>"$WORK/out" ||
                [ ! -s "$WORK/asset" ]; then
                echo "$asset is missing or empty" >>"$WORK/out"
            fi
            case "$asset" in
                *.js)
                    NEXT="$NEXT $(grep -oE 'from "\./[a-z-]+\.js"' "$WORK/asset" |
                        sed 's#.*/\(.*\)"#\1#')"
                    ;;
            esac
        done
        TODO="${NEXT# }"
    done
    if [ "$COUNT" -ge 10 ] && [ ! -s "$WORK/out" ]; then
        pass "all $COUNT files that it loads are served"
    else
        fail "all $COUNT files that it loads are served"
    fi
    expect "the figures that it shows are served" 0 curl -fsS --max-time 10 "$URL/about"

    echo
    echo "Tray"
    if [ "$SYSTEM" != Darwin ]; then
        skip "the icon in the menu bar" "only checked on macOS"
    elif [ "$TRAY" = 0 ]; then
        skip "the icon in the menu bar" "--no-tray"
    elif [ "$(launchctl managername 2>/dev/null)" != Aqua ]; then
        skip "the icon in the menu bar" "no display session"
    else
        "$BALLAST" tray --url "$URL" >"$WORK/out" 2>&1 </dev/null &
        TRAY_PID=$!
        STAYS=1
        ends_within "$TRAY_PID" 6 && STAYS=0
        end_process "$TRAY_PID"
        TRAY_PID=""
        if [ "$STAYS" = 1 ] && ! grep -q 'Traceback' "$WORK/out"; then
            pass "the icon in the menu bar stays for 6 seconds"
        else
            fail "the icon in the menu bar stays for 6 seconds"
        fi
    fi

    echo
    echo "End"
    kill -TERM "$DAEMON"
    if ends_within "$DAEMON" 20; then
        wait "$DAEMON"
        CODE=$?
        cp "$WORK/daemon.log" "$WORK/out"
        if [ "$CODE" = 0 ] || [ "$CODE" = 143 ]; then
            pass "the daemon ends when asked to"
        else
            echo "exit code $CODE" >>"$WORK/out"
            fail "the daemon ends when asked to"
        fi
        DAEMON=""
    else
        cp "$WORK/daemon.log" "$WORK/out"
        fail "the daemon ends when asked to"
    fi
    expect "its port is free again" 7 curl -sS --max-time 2 "$URL/health"
    expect "what it stored is valid" 0 "$BALLAST" state check "$(find "$WORK/state" -name '*.db' | head -n 1)"
    if grep -q 'Traceback' "$WORK/daemon.log"; then
        cp "$WORK/daemon.log" "$WORK/out"
        fail "no crash in its log"
    else
        pass "no crash in its log"
    fi
else
    cp "$WORK/daemon.log" "$WORK/out"
    fail "it starts and is ready"
fi

echo
if [ "$FAILED" -gt 0 ]; then
    echo "RESULT: FAIL ($PASSED passed, $FAILED failed, $SKIPPED skipped)"
    exit 1
fi
echo "RESULT: PASS ($PASSED passed, $SKIPPED skipped)"
