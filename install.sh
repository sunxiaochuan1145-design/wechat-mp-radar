#!/bin/sh
# 安装 微信公众号推文雷达 skill（macOS / Linux）
#   sh install.sh                       → ~/.dsh/skills/wechat-mp-radar
#   sh install.sh ~/.claude/skills      → 装给别的 agent
#   SKIP_DOCTOR=1 sh install.sh         → 只装不体检
set -eu

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
NAME="wechat-mp-radar"
DEST_BASE="${1:-$HOME/.dsh/skills}"
TARGET="$DEST_BASE/$NAME"

echo "源目录：$SRC"
echo "安装到：$TARGET"

# 1) 找 python3
PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1; then
        if "$c" -c 'import sys;raise SystemExit(0 if sys.version_info[0]==3 else 1)' 2>/dev/null; then
            PY="$c"; break
        fi
    fi
done
if [ -z "$PY" ]; then
    echo "没找到可用的 Python 3，先装（apt install python3 / brew install python）再重跑。" >&2
    exit 1
fi
echo "Python：$PY"

# 2) 备份旧版本
if [ -e "$TARGET" ]; then
    BAK="$TARGET.bak-$(date +%Y%m%d-%H%M%S)"
    echo "已有旧版本，备份到 $BAK"
    mv "$TARGET" "$BAK"
fi

# 3) 复制
mkdir -p "$TARGET"
(cd "$SRC" && tar -cf - --exclude .selftest-tmp --exclude __pycache__ --exclude .e2e-data .) | (cd "$TARGET" && tar -xf -)
rm -f "$TARGET"/tests/_*.py
rm -rf "$TARGET"/scripts/__pycache__ "$TARGET"/tests/.e2e-data "$TARGET"/.selftest-tmp

# 4) 自检
if [ "${SKIP_SELFTEST:-0}" != "1" ]; then
    echo
    echo "== 离线自检 =="
    "$PY" "$TARGET/scripts/wxradar.py" selftest
else
    chmod +x "$TARGET/scripts/wxradar.py" 2>/dev/null || true
fi
chmod +x "$TARGET/scripts/wxradar.py" 2>/dev/null || true

# 5) 体检
if [ "${SKIP_DOCTOR:-0}" != "1" ]; then
    echo
    echo "== 数据源体检（联网） =="
    "$PY" "$TARGET/scripts/wxradar.py" doctor || echo "体检没跑通（多半是没网/代理没开），不影响安装。"
fi

echo
echo "装好了。常用命令："
echo "  $PY \"$TARGET/scripts/wxradar.py\" fetch"
echo "  $PY \"$TARGET/scripts/wxradar.py\" digest"
echo "  $PY \"$TARGET/scripts/wxradar.py\" serve --port 8799"
echo "配置文件：$TARGET/config.json"
