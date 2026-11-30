#!/usr/bin/env bash
# ===========================================================================
#  model-start.sh —— 示例：拉起本地 llama-server（model-start.bat 的 sh 版）
#  程序不会调用它。用远程 API 时整个脚本都用不上，删掉也没关系。
#
#  Windows（Git Bash / MSYS2）和 WSL 都能跑：脚本会自己判断要不要把
#  "D:\Models\x.gguf" 换成 WSL 的 /mnt/d/Models/x.gguf。
#
#  用法：
#      ./model-start.sh
#      PIC_PORT=8190 ./model-start.sh            # 换端口
#      PIC_MODEL=/data/models/qwen.gguf ./model-start.sh
#      LLAMA_SERVER=~/llama.cpp/build/bin/llama-server ./model-start.sh
#
#  可覆盖的变量（默认值就是 model-start.bat 里那一行）：
#      PIC_MODEL  PIC_MMPROJ  PIC_PORT  PIC_CTX  PIC_GPU  PIC_THREADS
#      PIC_HOST   LLAMA_SERVER
# ===========================================================================
set -euo pipefail
cd "$(dirname "$0")" || exit 1

MODEL="${PIC_MODEL:-D:\\Models\\model\\Qwen3VL-8B-Instruct-Q4_K_M.gguf}"
MMPROJ="${PIC_MMPROJ:-D:\\Models\\mmproj\\mmproj-Qwen3VL-8B-Instruct-F16.gguf}"
HOST="${PIC_HOST:-0.0.0.0}"
PORT="${PIC_PORT:-8186}"
CTX="${PIC_CTX:-60000}"
GPU="${PIC_GPU:-32}"
THREADS="${PIC_THREADS:-8}"
BIN="${LLAMA_SERVER:-llama-server}"

in_wsl() { [ -r /proc/version ] && grep -qi microsoft /proc/version; }

# "D:\a\b.gguf" -> Git Bash: "D:/a/b.gguf"   WSL: "/mnt/d/a/b.gguf"
to_local() {
    local p="${1//\\//}" drive rest
    if in_wsl && [[ "$p" =~ ^([A-Za-z]):/ ]]; then
        drive=$(printf '%s' "${BASH_REMATCH[1]}" | tr 'A-Z' 'a-z')
        rest="${p:2}"
        printf '/mnt/%s%s' "$drive" "$rest"
    else
        printf '%s' "$p"
    fi
}

MODEL=$(to_local "$MODEL")
MMPROJ=$(to_local "$MMPROJ")

if ! command -v "$BIN" >/dev/null 2>&1; then
    cat >&2 <<EOF

   [x] 找不到 $BIN。
       把 llama.cpp 的 bin 目录加进 PATH，或者：
           LLAMA_SERVER=/path/to/llama-server ./model-start.sh

EOF
    exit 127
fi

[ -f "$MODEL" ] || {
    echo "   [x] 模型文件不存在：$MODEL" >&2
    echo "       用 PIC_MODEL=/你的路径.gguf ./model-start.sh 换一个。" >&2
    exit 2
}
[ -f "$MMPROJ" ] || {
    echo "   [x] mmproj 不存在：$MMPROJ" >&2
    echo "       用 PIC_MMPROJ=/你的路径.gguf ./model-start.sh 换一个。" >&2
    exit 2
}

echo "   model  : $MODEL"
echo "   mmproj : $MMPROJ"
echo "   接口   : http://127.0.0.1:$PORT/v1/chat/completions"
echo "   按 Ctrl+C 停止。"
echo

exec "$BIN" -m "$MODEL" --mmproj "$MMPROJ" \
    --host "$HOST" --port "$PORT" \
    --gpu-layers "$GPU" -c "$CTX" -t "$THREADS" --temp 0.1 \
    --cache-type-k q4_0 --cache-type-v q4_0 --flash-attn on
