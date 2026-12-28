#!/usr/bin/env bash
# 在服务器上以 root 运行：给成员建 ntfy 账号、频道权限和 token。可重复运行，只新增。
set -euo pipefail
umask 077
export LC_ALL=C

usage() {
  cat <<'USAGE'
用法：setup.sh 名字1 名字2 ...
名字只许小写字母、数字、连字符，1 到 20 位。重复运行时把新名字一起写上即可。
token 放在 /root/claude-hub-tokens/<名字>（可用环境变量 HUB_TOKEN_DIR 改目录）。
USAGE
}

die() { echo "setup.sh：$*" >&2; exit 1; }
redact() { printf '%s' "$1" | sed 's/tk_[A-Za-z0-9]*/tk_***/g'; }

# 运行 ntfy，输出存进 OUT（它把结果写在 stderr，且可能含 token，不能直接打到屏幕）
run_ntfy() {
  OUT=$(ntfy "$@" 2>&1) || die "运行 ntfy $* 失败，期望退出码 0：$(redact "${OUT}")"
}

members=""
add_member() {
  case " ${members} " in
    *" $1 "*) ;;
    *) members="${members} $1" ;;
  esac
}

if [ "${1:-}" = "--help" ]; then usage; exit 0; fi
[ $# -ge 1 ] || { usage >&2; die "没有给名字，期望至少一个"; }

name_re='^[a-z0-9-]{1,20}$'
for n in "$@"; do
  [[ ${n} =~ ${name_re} ]] || die "检查参数：名字「${n}」不合法，期望 1 到 20 位小写字母、数字、连字符"
  add_member "${n}"
done

for c in ntfy openssl; do
  command -v "${c}" >/dev/null || die "检查环境：找不到命令 ${c}"
done
if [ -z "${HUB_TOKEN_DIR:-}" ]; then
  [ "$(id -u)" = "0" ] || die "检查环境：需要以 root 运行"
fi

token_dir=${HUB_TOKEN_DIR:-/root/claude-hub-tokens}
mkdir -p "${token_dir}"
chmod 700 "${token_dir}"

# 旧成员从已有的 token 文件名得出，和参数合并
for f in "${token_dir}"/*; do
  [ -f "${f}" ] || continue
  n=${f##*/}
  if [[ ${n} =~ ${name_re} ]]; then
    add_member "${n}"
  else
    echo "setup.sh：注意，${f} 不像成员的 token 文件，没有当作成员" >&2
  fi
done

for n in ${members}; do
  password=$(openssl rand -hex 24)
  NTFY_PASSWORD=${password} run_ntfy user add --ignore-exists "hub-${n}"
done

# 权限逐条写死：自己的收件频道只读，别人的只写，心跳频道读写
for u in ${members}; do
  for v in ${members}; do
    if [ "${u}" = "${v}" ]; then perm=ro; else perm=wo; fi
    run_ntfy access "hub-${u}" "hub-in-${v}" "${perm}"
  done
  run_ntfy access "hub-${u}" hub-beat rw
done

token_re='token (tk_[A-Za-z0-9]+) created for user'
saved_re='^tk_[A-Za-z0-9]+$'
for n in ${members}; do
  file="${token_dir}/${n}"
  if [ -f "${file}" ]; then
    saved=$(cat "${file}")
    run_ntfy token list "hub-${n}"
    if [[ ${saved} =~ ${saved_re} ]] && [[ ${OUT} == *"${saved}"* ]]; then
      chmod 600 "${file}"
      continue
    fi
  fi
  run_ntfy token add --label=claude-hub "hub-${n}"
  [[ ${OUT} =~ ${token_re} ]] || die "给 hub-${n} 建 token：输出里取不到 tk_ 开头的 token：$(redact "${OUT}")"
  printf '%s\n' "${BASH_REMATCH[1]}" > "${file}"
  chmod 600 "${file}"
done

echo "账号已就绪："
for n in ${members}; do echo "  hub-${n}  token 文件：${token_dir}/${n}"; done
echo "下一步：用 scp 把各自的 token 文件取走。"
