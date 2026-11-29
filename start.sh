#!/usr/bin/env bash
# ===========================================================================
#  Pic-AI-Workflow v2 —— 启动脚本（Linux / macOS / WSL / Git Bash）
#
#  用法：
#      ./start.sh                  # 默认 8280，自动开浏览器
#      ./start.sh --port 8300      # 换端口
#      ./start.sh --port 8300 --no-browser
#
#  和 start.bat 一样，它只做一件事：挑一个真能 import PIL 的解释器，
#  然后把参数原样交给 app.py。找不到就明确告诉你缺什么，而不是报个栈就退。
# ===========================================================================
set -u
cd "$(dirname "$0")" || exit 1

have_pil() { "$1" -c 'import PIL' >/dev/null 2>&1; }

PY=""
for cand in ./.venv/bin/python ./.venv/Scripts/python.exe python3 python; do
    if command -v "$cand" >/dev/null 2>&1 && have_pil "$cand"; then
        PY="$cand"
        break
    fi
done

if [ -z "$PY" ]; then
    cat <<'EOF'

  ---------------------------------------------------------------
   [x] 没找到能 import PIL 的 Python。
       试过：.venv/bin/python、.venv/Scripts/python.exe、python3、python
  ---------------------------------------------------------------

   用 uv（推荐）：
       uv venv .venv
       uv pip install -r requirements.txt

   用系统 Python：
       python3 -m venv .venv
       ./.venv/bin/python -m pip install -r requirements.txt

   然后再运行 ./start.sh

EOF
    exit 1
fi

echo "   Python : $PY"
echo "   Folder : $(pwd)"
echo "   按 Ctrl+C 停止服务。"
echo
exec "$PY" app.py "$@"
