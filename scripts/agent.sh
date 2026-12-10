#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
state_dir="$root/runtime/.agent"
pid_file="$state_dir/server.pid"
log_file="$state_dir/server.log"
default_model="$state_dir/qwen2.5-0.5b-instruct-q4_k_m.gguf"
model=${TWINBI_AGENT_MODEL_PATH:-$default_model}
port=${TWINBI_AGENT_PORT:-11434}
alias=${TWINBI_AGENT_MODEL_ALIAS:-twinbi-local}
model_url="https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf?download=true"
model_sha256=74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db

checksum() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    else
        sha256sum "$1" | awk '{print $1}'
    fi
}

ready() {
    response=$(curl -fsS --max-time 2 "http://127.0.0.1:$port/v1/models" 2>/dev/null) || return 1
    printf '%s' "$response" | python3 -c '
import json, sys
expected = sys.argv[1]
models = json.load(sys.stdin).get("data", [])
raise SystemExit(0 if any(item.get("id") == expected for item in models) else 1)
' "$alias"
}

download_model() {
    [ "$model" = "$default_model" ] || return 0
    [ -f "$model" ] || {
        echo "Downloading pinned 491 MB local Agent model..."
        curl -fL --retry 3 -o "$model.tmp" "$model_url"
        mv "$model.tmp" "$model"
    }
    observed=$(checksum "$model")
    [ "$observed" = "$model_sha256" ] || {
        echo "Agent model checksum mismatch" >&2
        exit 1
    }
}

start() {
    command -v llama-server >/dev/null 2>&1 || {
        echo "llama-server is required (macOS: brew install llama.cpp)" >&2
        exit 1
    }
    mkdir -p "$state_dir"
    if ready; then
        echo "Local Agent ready at http://127.0.0.1:$port/v1"
        return
    fi
    download_model
    if [ -f "$pid_file" ]; then
        old_pid=$(cat "$pid_file")
        kill -0 "$old_pid" 2>/dev/null && {
            echo "Agent process is running but not ready; see $log_file" >&2
            exit 1
        }
        rm -f "$pid_file"
    fi
    nohup llama-server \
        --model "$model" \
        --alias "$alias" \
        --host 127.0.0.1 \
        --port "$port" \
        --ctx-size 2048 \
        --parallel 1 \
        --jinja \
        --reasoning off \
        --no-webui \
        --cors-origins http://127.0.0.1:$port \
        --no-cors-credentials \
        --log-verbosity 2 \
        > "$log_file" 2>&1 &
    server_pid=$!
    printf '%s\n' "$server_pid" > "$pid_file"
    attempts=0
    while [ "$attempts" -lt 120 ]; do
        ready && {
            echo "Local Agent ready at http://127.0.0.1:$port/v1"
            return
        }
        kill -0 "$server_pid" 2>/dev/null || {
            echo "Agent failed to start; see $log_file" >&2
            exit 1
        }
        sleep 1
        attempts=$((attempts + 1))
    done
    echo "Agent startup timed out; see $log_file" >&2
    exit 1
}

stop() {
    [ -f "$pid_file" ] || return 0
    server_pid=$(cat "$pid_file")
    kill "$server_pid" 2>/dev/null || true
    attempts=0
    while kill -0 "$server_pid" 2>/dev/null && [ "$attempts" -lt 10 ]; do
        sleep 1
        attempts=$((attempts + 1))
    done
    rm -f "$pid_file"
    echo "Local Agent stopped"
}

case ${1:-start} in
    start) start ;;
    stop) stop ;;
    status)
        ready && { echo "Local Agent ready"; exit 0; }
        echo "Local Agent unavailable" >&2
        exit 1
        ;;
    *) echo "usage: $0 {start|stop|status}" >&2; exit 2 ;;
esac
