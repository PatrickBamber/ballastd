#!/bin/bash
# Installs bcoord and ballastd from this checkout into a temporary directory and runs them.
#
# HOME and the caches are inside that directory too. It needs no root and starts one small ballastd
# with made-up memory on a free loopback port. Works with the bash 3.2 of macOS.
# Exit code: 0 if nothing failed, 1 if a check failed, 2 if it could not begin.

set -u

ROOT="$(cd "$(dirname "$0")/../../.." && pwd -P)"
PYTHON=""
for candidate in python3 python3.14 python3.13 python3.12 python3.11; do
    found="$(command -v "$candidate" 2>/dev/null)" || continue
    if "$found" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        PYTHON="$found"
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "Python 3.11 or later is missing" >&2
    exit 2
fi
WORK="$(mktemp -d "${TMPDIR:-/tmp}/bcoord-smoke.XXXXXX")" || exit 2
WORK="$(cd "$WORK" && pwd -P)"
DAEMON=""
BATCH=""
PASSED=0
FAILED=0

clean_up() {
    trap - EXIT INT TERM
    for pid in $BATCH $DAEMON; do
        kill "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
    done
    rm -rf "$WORK"
}
trap clean_up EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

check() {
    local name="$1" wanted="$2" text="$3" code
    shift 3
    "$@" >"$WORK/out" 2>&1 </dev/null
    code=$?
    if [ "$code" = "$wanted" ] && { [ -z "$text" ] || grep -qF -- "$text" "$WORK/out"; }; then
        PASSED=$((PASSED + 1))
        echo "PASS  $name"
    else
        FAILED=$((FAILED + 1))
        echo "FAIL  $name: exit code $code, expected $wanted and \"$text\""
        tail -n 15 "$WORK/out" | sed -e "s#$WORK#[temp]#g" -e "s#$ROOT#[checkout]#g" -e 's/^/      /'
    fi
}

shows() {
    local left=100
    while [ "$left" -gt 0 ]; do
        bcoord status 2>/dev/null | grep -qF -- "$1" && return 0
        left=$((left - 1))
        sleep 0.2
    done
    return 1
}

for name in $(env | sed -n 's/^\(BALLAST[A-Z_]*\)=.*/\1/p'); do
    unset "$name"
done
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV BCOORD_JOB T3CODE_THREAD_ID XDG_CONFIG_HOME XDG_STATE_HOME XDG_CACHE_HOME
mkdir "$WORK/home" "$WORK/bin" "$WORK/empty" || exit 2
export HOME="$WORK/home" PIP_CACHE_DIR="$WORK/pip" PIP_DISABLE_PIP_VERSION_CHECK=1
cd "$WORK/empty" || exit 2
echo "bcoord smoke: $(uname -s) $(uname -m), $("$PYTHON" -V 2>&1)"

if ! { "$PYTHON" -m venv "$WORK/venv" && "$PYTHON" -m venv "$WORK/daemon" &&
    "$WORK/venv/bin/pip" wheel -q --no-deps -w "$WORK/dist" "$ROOT/packages/coord" &&
    "$WORK/venv/bin/pip" install -q --no-index "$WORK"/dist/ballastd_coord-*.whl &&
    "$WORK/daemon/bin/pip" install -q "$ROOT"; } >"$WORK/out" 2>&1; then
    tail -n 15 "$WORK/out"
    echo "the installation failed" >&2
    exit 2
fi
ln -s "$WORK/venv/bin/bcoord" "$WORK/bin/bcoord"
export PATH="$WORK/bin:$PATH"

check "version" 0 "bcoord 0." bcoord --version
check "it is off after the installation" 0 "off (" bcoord status
check "off: the command runs as it is" 7 "turns it on" bcoord run -- sh -c 'exit 7'
check "enable" 0 "on: " bcoord enable
check "change a setting" 0 "weights.batch = 50" bcoord config set weights.batch 50
check "the change is in the file" 0 "50" bcoord config get weights.batch
check "a wrong value is refused" 2 "whole number" bcoord config set weights.batch 0
check "the default again" 0 "weights.batch = 35" bcoord config reset weights.batch
if [ "$(uname -s)" = Darwin ]; then
    check "the platform" 0 "platform: macos-qos" bcoord status
    check "a batch job gets the utility level" 0 "utility QoS" bcoord status
    check "that is not the background" 0 "0" \
        bcoord run -- "$PYTHON" -c 'import os; print(os.getpriority(4, 0))'
    bcoord config set macos.batch background >/dev/null
    check "the background, if asked for" 0 "1" \
        bcoord run -- "$PYTHON" -c 'import os; print(os.getpriority(4, 0))'
    bcoord config reset macos.batch >/dev/null
    bcoord config set limits.allowed true >/dev/null
    check "a limited job runs" 5 "" bcoord run --cpus 0.5 -- sh -c 'exit 5'
    bcoord config reset limits.allowed >/dev/null
fi
check "a batch job is nice" 0 "19" bcoord run -- sh -c 'ps -o ni= -p $$'
check "the exit code of the command" 7 "" bcoord run -- sh -c 'exit 7'
check "memory that fits" 0 "ran" bcoord run --mem 1M -- echo ran
check "memory that does not fit" 75 "it needs" bcoord run --mem 900T --max-wait 1 -- echo ran
check "a hard limit is off by default" 2 "not allowed" bcoord run --cpus 1 -- echo ran

bcoord run --label long -- sh -c 'while bcoord checkpoint; do sleep 0.2; done' 2>/dev/null &
BATCH=$!
check "status shows a running job" 0 "" shows "running: long"
check "a benchmark runs while the batch job pauses" 0 "paused: long" \
    bcoord run --class benchmark --max-wait 30 -- sh -c 'sleep 1; bcoord status'
check "the batch job goes on" 0 "" shows "running: long"
kill "$BATCH"
wait "$BATCH" 2>/dev/null
BATCH=""
check "nothing is left" 0 "jobs: none" bcoord status

check "submit prints an ID at once" 0 "" bcoord submit --key one -- sh -c 'echo from the job; exit 3'
JOB="$(cat "$WORK/out")"
check "the same key is the same job" 0 "$JOB" bcoord submit --key one -- sh -c 'echo from the job; exit 3'
check "wait ends with the code of the job" 3 "" bcoord wait "$JOB" --timeout 60
check "the output is kept" 0 "from the job" bcoord output "$JOB"
check "submit something long" 0 "" bcoord submit -- sleep 300
JOB="$(cat "$WORK/out")"
check "wait has a limit" 124 "" bcoord wait "$JOB" --timeout 1
check "cancel" 0 "" bcoord cancel "$JOB"
check "it was cancelled" 143 "" bcoord wait "$JOB" --timeout 60
check "the list says so" 0 "cancelled" bcoord jobs

check "without a harness nobody is woken, and it says so" 0 "nobody is woken" bcoord submit --wake -- true
cat >"$WORK/bin/my-agent" <<END
#!/bin/sh
printf '%s\n' "\$@" >"$WORK/woken"
END
chmod +x "$WORK/bin/my-agent"
check "any command can be the harness" 0 "" \
    bcoord config set jobs.wake_command "my-agent --to={thread} {message}"
check "submit for a thread" 0 "" bcoord submit --wake --thread some-thread -- sh -c 'exit 6'
JOB="$(cat "$WORK/out")"
check "that job fails" 6 "" bcoord wait "$JOB" --timeout 60
woken() {
    local left=100
    while [ "$left" -gt 0 ]; do
        grep -qF -- "bcoord job $JOB" "$WORK/woken" 2>/dev/null && cat "$WORK/woken" && return 0
        left=$((left - 1))
        sleep 0.2
    done
    return 1
}
check "the harness was told" 0 "--to=some-thread" woken
check "with the result" 0 "ended: failed, exit code 6" woken
mcp() {
    printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
        "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":$1}" | bcoord mcp ${2:-}
}
check "MCP shows a job" 0 '"exit_code":6' mcp "{\"name\":\"get_job\",\"arguments\":{\"job_id\":\"$JOB\"}}"
check "MCP starts nothing by default" 0 "Unknown tool" \
    mcp '{"name":"submit_job","arguments":{"command":["true"]}}'
check "MCP starts a job if allowed" 0 '"isError":false' \
    mcp '{"name":"submit_job","arguments":{"command":["true"]}}' --allow-submit

PORT="$("$PYTHON" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
mkdir -p "$HOME/.config/ballastd"
CONFIG="$HOME/.config/ballastd/ballastd.toml"
check "a configuration for ballastd" 0 "" \
    "$WORK/daemon/bin/ballast" init --detect --driver fake --output "$CONFIG"
ln -s "$WORK/daemon/bin/ballast" "$WORK/bin/ballast"
ballast serve --config "$CONFIG" --fake --port "$PORT" >"$WORK/daemon.log" 2>&1 &
DAEMON=$!
left=100
until ballast status --url "http://127.0.0.1:$PORT" >/dev/null 2>&1 || [ "$left" = 0 ]; do
    left=$((left - 1))
    sleep 0.2
done
export BALLAST_URL="http://127.0.0.1:$PORT"
check "bcoord finds ballastd" 0 "checked by ballastd" bcoord status
check "ballastd holds the memory of a job" 0 "held" \
    bcoord run --mem 1G --label held -- ballast reservations
check "the job inside is nice too" 0 "19" bcoord run --mem 1G -- sh -c 'ps -o ni= -p $$'
check "ballastd shows whose memory it is" 0 "thread=smoke-thread" \
    bcoord run --mem 1G --thread smoke-thread -- ballast reservations
check "the exit code comes through ballastd" 4 "" bcoord run --mem 1G -- sh -c 'exit 4'
check "ballastd has no room" 75 "ballastd has room for" \
    bcoord run --mem 900T --max-wait 1 -- echo ran
check "waiting jobs start in the order of ballastd's policy" 0 "priority: ann-2 bob-1 ann-1" \
    "$PYTHON" "$ROOT/packages/coord/scripts/queue_order.py"
check "disable" 0 "off" bcoord disable
check "off again" 0 "off (" bcoord status

if [ "$FAILED" != 0 ]; then
    tail -n 15 "$WORK/daemon.log" | sed -e "s#$WORK#[temp]#g"
fi
echo
echo "$PASSED passed, $FAILED failed"
[ "$FAILED" = 0 ]
