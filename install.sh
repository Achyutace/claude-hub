#!/bin/sh
# claude-hub 安装入口：只检查环境，真正干活的是同目录的 installer.py。
set -eu

fail() { echo "失败：$*" >&2; exit 1; }

[ "$(uname -s)" = Darwin ] || fail "检查系统：这台电脑不是苹果电脑（macOS），claude-hub 只支持 macOS。"
# 没装命令行工具时，/usr/bin/python3 只是个会弹窗的空壳，所以先问 xcode-select
xcode-select -p >/dev/null 2>&1 || fail "检查 Python：还没装苹果的命令行工具。请在终端运行 xcode-select --install，装完再重新运行本命令。"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
    fail "检查 Python：/usr/bin/python3 不能运行，或版本低于 3.9。请更新 macOS 或命令行工具后重试。"

# 找到脚本真正所在的目录（本文件可能是软链接，路径里可能有空格）
self=$0
while [ -L "$self" ]; do
    target=$(readlink "$self")
    case $target in
        /*) self=$target ;;
        *) self=$(dirname "$self")/$target ;;
    esac
done
dir=$(cd "$(dirname "$self")" && pwd -P)

exec /usr/bin/python3 "$dir/installer.py" "$@"
