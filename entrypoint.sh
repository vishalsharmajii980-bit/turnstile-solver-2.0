#!/bin/bash
# Start headed Camoufox under a verified Xvfb display.
# Real CF widgets fingerprint --headless and refuse to mount; Xvfb keeps UA clean.
set -e

# Packaging validation only: fail before starting display/app retry loops.
# No runtime downloads or package upgrades are performed here.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python3 "${SCRIPT_DIR}/release_info.py" --verify
python3 "${SCRIPT_DIR}/browser_preflight.py"

DISP_NUM="${XVFB_DISPLAY:-99}"
export DISPLAY=":${DISP_NUM}"

start_xvfb() {
    local num="$1"
    local logf="/tmp/xvfb-${num}.log"

    # Stale locks from a previous crash-restart block a new Xvfb.
    pkill -f "Xvfb :${num}" 2>/dev/null || true
    sleep 0.2
    rm -f "/tmp/.X${num}-lock" "/tmp/.X11-unix/X${num}" 2>/dev/null || true
    mkdir -p /tmp/.X11-unix
    chmod 1777 /tmp/.X11-unix 2>/dev/null || true

    # -ac: disable access control (container-local only)
    Xvfb ":${num}" -screen 0 1280x900x24 -nolisten tcp -ac \
        +extension RANDR +extension GLX +extension RENDER -noreset \
        >"${logf}" 2>&1 &
    local pid=$!
    echo "[entrypoint] Xvfb :${num} started pid=${pid}"

    local i
    for i in $(seq 1 30); do
        if ! kill -0 "${pid}" 2>/dev/null; then
            echo "[entrypoint] Xvfb :${num} exited early. log:"
            cat "${logf}" 2>/dev/null || true
            return 1
        fi
        if command -v xdpyinfo >/dev/null 2>&1; then
            if xdpyinfo -display ":${num}" >/dev/null 2>&1; then
                echo "[entrypoint] DISPLAY=:${num} ready (xdpyinfo ok)"
                export DISPLAY=":${num}"
                export XVFB_PID="${pid}"
                return 0
            fi
        else
            if [ "${i}" -ge 5 ]; then
                echo "[entrypoint] DISPLAY=:${num} assumed ready (no xdpyinfo, pid alive)"
                export DISPLAY=":${num}"
                export XVFB_PID="${pid}"
                return 0
            fi
        fi
        sleep 0.3
    done

    echo "[entrypoint] Xvfb :${num} timed out waiting for display"
    cat "${logf}" 2>/dev/null || true
    kill "${pid}" 2>/dev/null || true
    return 1
}

need_display=1
case "${HEADLESS:-false}" in
    true|1|yes|TRUE|YES) need_display=0 ;;
esac

if [ "${need_display}" = "1" ]; then
    ok=0
    for try_num in "${DISP_NUM}" 99 98 97; do
        if start_xvfb "${try_num}"; then
            ok=1
            break
        fi
        echo "[entrypoint] retry next display after failure on :${try_num}"
    done
    if [ "${ok}" != "1" ]; then
        echo "[entrypoint] FATAL: could not start Xvfb."
        echo "[entrypoint] Falling back to HEADLESS=true (CF widgets may refuse to mount)."
        export HEADLESS=true
        unset DISPLAY
    fi
else
    echo "[entrypoint] HEADLESS=${HEADLESS} — skipping Xvfb"
fi

echo "[entrypoint] DISPLAY=${DISPLAY:-<unset>} HEADLESS=${HEADLESS:-false} PORT=${PORT:-9988}"
exec python3 -m app
