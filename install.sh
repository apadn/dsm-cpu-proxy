#!/bin/bash
# 安装 dsm-cpu-proxy：把 nginx 的 synoscgi upstream 指向本地代理
# 用法: sudo ./install.sh        安装
#       sudo ./install.sh --uninstall  卸载还原
set -u

PY_DST=/usr/sbin/dsm_cpu_proxy.py
UNIT=/usr/lib/systemd/system/dsm_cpu_proxy.service
CONF=/etc/nginx/nginx.conf
MUSTACHE=/usr/syno/share/nginx/nginx.mustache
BAK=/root/dsm_cpu_proxy_backup
SRC_DIR=$(cd "$(dirname "$0")" && pwd)

say() { printf '%-24s %s\n' "$1" "$2"; }
die() { echo "错误: $1" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "需要 root"

uninstall() {
  systemctl disable --now dsm_cpu_proxy 2>/dev/null
  rm -f "$UNIT" "$PY_DST"
  systemctl daemon-reload
  for f in "$CONF" "$MUSTACHE"; do
    [ -f "$BAK/$(basename "$f")" ] && cp -pf "$BAK/$(basename "$f")" "$f"
  done
  nginx -t && systemctl reload nginx
  say "卸载" "完成，nginx 已还原"
  exit 0
}
[ "${1:-}" = "--uninstall" ] && uninstall

command -v python3 >/dev/null || die "缺少 python3"
[ -f "$SRC_DIR/dsm_cpu_proxy.py" ] || die "缺少 dsm_cpu_proxy.py"

# 1) 备份原始 nginx 配置（只备份一次）
mkdir -p "$BAK"
for f in "$CONF" "$MUSTACHE"; do
  [ -f "$f" ] || continue
  [ -f "$BAK/$(basename "$f")" ] || cp -pf "$f" "$BAK/$(basename "$f")"
done

# 2) 程序与 unit
install -m 0755 "$SRC_DIR/dsm_cpu_proxy.py" "$PY_DST"
install -m 0644 "$SRC_DIR/systemd/dsm_cpu_proxy.service" "$UNIT"
systemctl daemon-reload
systemctl enable dsm_cpu_proxy >/dev/null 2>&1

# 3) nginx 指向代理。注意备份文件名不能用 .bak —— RR 引导的 cpuinfo 插件
#    开机会把 nginx.conf.bak 还原覆盖，会冲掉这里的改动。
for f in "$CONF" "$MUSTACHE"; do
  [ -f "$f" ] || continue
  if grep -q 'unix:/run/scgi_proxy.sock' "$f"; then
    say "$(basename "$f")" "已指向代理"
  else
    sed -i 's|unix:/run/synoscgi\.sock;|unix:/run/scgi_proxy.sock;|' "$f"
    grep -q 'unix:/run/scgi_proxy.sock' "$f" \
      && say "$(basename "$f")" "已改写" || die "$f 改写失败"
  fi
done

# 4) 启动并验证
systemctl restart dsm_cpu_proxy
sleep 3
nginx -t >/dev/null 2>&1 || die "nginx 配置检查失败，执行 $0 --uninstall 回滚"
systemctl reload nginx
sleep 1

say "服务状态" "$(systemctl is-active dsm_cpu_proxy)"
code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 https://127.0.0.1:50899/)
say "首页 HTTP" "$code"
python3 "$PY_DST" --once | sed 's/^/  /'

[ "$code" = "200" ] || die "首页返回 $code，执行 $0 --uninstall 回滚"
echo "安装完成"
