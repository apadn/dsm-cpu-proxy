#!/bin/bash
# 状态自检 / 自愈。DSM 升级、配置被覆盖、服务异常时执行。
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH

BAK=/root/dsm_cpu_proxy_backup
PY=/usr/sbin/dsm_cpu_proxy.py
UNIT=/usr/lib/systemd/system/dsm_cpu_proxy.service
ok=1
say() { printf '%-24s %s\n' "$1" "$2"; }

[ "$(id -u)" = "0" ] || { echo "需要 root" >&2; exit 1; }

# 1) 程序本体
if [ -f "$PY" ]; then
  say "程序文件" "OK"
elif [ -f "$BAK/dsm_cpu_proxy.py" ]; then
  install -m 0755 "$BAK/dsm_cpu_proxy.py" "$PY"
  say "程序文件" "已从备份恢复"
else
  say "程序文件" "缺失且无备份"; ok=0
fi
command -v python3 >/dev/null || { say "python3" "缺失"; ok=0; }

# 2) systemd unit
if [ ! -f "$UNIT" ]; then
  if [ -f "$BAK/dsm_cpu_proxy.service" ]; then
    install -m 0644 "$BAK/dsm_cpu_proxy.service" "$UNIT"
    say "unit" "已从备份恢复"
  else
    say "unit" "缺失且无备份"; ok=0
  fi
fi
systemctl daemon-reload
systemctl enable dsm_cpu_proxy >/dev/null 2>&1
say "开机自启" "$(systemctl is-enabled dsm_cpu_proxy 2>&1)"

# 3) nginx 两处指向
for F in /etc/nginx/nginx.conf /usr/syno/share/nginx/nginx.mustache; do
  [ -f "$F" ] || continue
  if grep -q 'unix:/run/scgi_proxy.sock' "$F"; then
    say "$(basename "$F")" "已指向代理"
  else
    [ -d "$BAK" ] || mkdir -p "$BAK"
    [ -f "$BAK/$(basename "$F").orig" ] || cp -pf "$F" "$BAK/$(basename "$F").orig"
    sed -i 's|unix:/run/synoscgi\.sock;|unix:/run/scgi_proxy.sock;|' "$F"
    grep -q 'unix:/run/scgi_proxy.sock' "$F" \
      && say "$(basename "$F")" "已改写" || { say "$(basename "$F")" "改写失败"; ok=0; }
  fi
done

# 4) 起服务并验证
systemctl restart dsm_cpu_proxy 2>/dev/null
sleep 3
say "服务状态" "$(systemctl is-active dsm_cpu_proxy 2>&1)"
nginx -t >/dev/null 2>&1 && say "nginx 语法" "OK" || { say "nginx 语法" "FAILED"; ok=0; }
systemctl reload nginx 2>/dev/null
sleep 1
C=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 https://127.0.0.1:50899/ 2>/dev/null)
say "首页 HTTP" "$C"; [ "$C" = "200" ] || ok=0

# 5) 温度读数
T=$(python3 "$PY" --once 2>/dev/null | awk -F'= ' '/^temp/{print $2}')
say "温度读数" "${T:-读取失败}"

echo
[ "$ok" = "1" ] && echo "结果：正常" || echo "结果：有异常"
