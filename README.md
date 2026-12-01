# dsm-cpu-proxy

插在 nginx 与 synoscgi 之间的本地代理，把 DSM API 响应里的 CPU 温度和型号字段换成真实值，其余字节原样透传。

## 适用场景

黑群晖引导的机型与真实硬件不一致时，`synobios` 从错误的 I2C 通道取温度，信息中心显示值远高于实际（如恒显 58~65°C，实际 31~42°C）。同理 CPU 型号可能被显示成引导机型的型号。

本程序只在响应体含 `"cpu_clock_speed"` 时改写以下字段，读值来源为 `/sys/class/hwmon`（coretemp / k10temp）与 `/proc/cpuinfo`：

`sys_temp` `cpu_vendor` `cpu_family` `cpu_series` `cpu_cores` `cpu_clock_speed`

## 安装

需要 DSM 7.x、`python3`、root。DSM 自带 python3 的版本为 3.8，本程序无第三方依赖。

```bash
sudo ./install.sh
```

安装做的事：

1. 备份 `/etc/nginx/nginx.conf` 与 `/usr/syno/share/nginx/nginx.mustache` 到 `/root/dsm_cpu_proxy_backup/`
2. 安装程序到 `/usr/sbin/dsm_cpu_proxy.py`，unit 到 `/usr/lib/systemd/system/`
3. 把两处 `unix:/run/synoscgi.sock` 改为 `unix:/run/scgi_proxy.sock`
4. 启动服务、检查 nginx 语法、reload、验证首页返回 200

任一步失败会提示回滚命令。

## 卸载

```bash
sudo ./install.sh --uninstall
```

停止并删除服务，从备份还原两处 nginx 配置，reload。

## 自检 / 自愈

```bash
sudo ./repair.sh
```

逐项检查程序文件、开机自启、两处 nginx 指向、服务状态、nginx 语法、首页 HTTP、温度读数，缺失项自动补齐。DSM 升级后执行一次。

单独读一次硬件值：

```bash
python3 /usr/sbin/dsm_cpu_proxy.py --once
```

## 测试

```bash
python3 tests/test_framing.py
```

用假上游造各类响应，经代理转发后检查耗时与完整性，覆盖：keep-alive 不关连接、
chunked 且标记跨块、无长度信息、上游提前断开、40MB 大响应、非 HTTP 响应、
204、空响应、跨 256KB 的改写。

## 行为边界

| 项 | 约束 |
|---|---|
| 监听 | 仅 `/run/scgi_proxy.sock`（unix socket），权限 0660 root:http |
| 请求内容 | 原样转发，不解析、不记录、不落盘 |
| 出站连接 | 无，unit 中 `RestrictAddressFamilies=AF_UNIX` |
| 外部命令 | 无，仅用标准库 |
| 响应上限 | 超过 32MB 放弃改写，直接透传 |
| 大响应 | 前 256KB 内无目标字段即转流式透传，不缓冲整个响应 |
| 异常处理 | 任何解析失败降级为原样透传 |

导入模块：`argparse errno grp os re signal socket sys threading time`。

## 注意

- 备份文件名不要用 `nginx.conf.bak`。使用 RR 引导时，其 cpuinfo 插件每次开机会把 `nginx.conf.bak` 还原覆盖 `nginx.conf`，代理配置会被冲掉。
- 群晖的 systemd 是 219，`ProtectSystem=strict`、`ReadWritePaths`、`RestrictRealtime` 会被静默忽略，unit 里用的是 219 支持的写法。
- 收尾必须先 `shutdown` 再 `close`。转发请求的线程阻塞在 `client.recv()` 上，Python 的 `close()` 不会打断其他线程的阻塞读，socket 不释放就不发 FIN，nginx 会一直等上游关闭，表现为每个请求卡到超时、整页打不开。
- 读响应要按 `Content-Length` / `chunked` 判定结尾，不能读到 EOF 为止。上游保持连接时，等 EOF 会把请求拖到超时。
- `chunked` 响应必须先解块再找标记。标记可能正好跨在两个 chunk 中间，直接在原始 chunked 字节里搜会漏掉，导致改写无声失效。
- 大响应只在前 256KB 内探测标记，超出即透传。DSM 需要改写的接口响应只有几百字节，不受影响；若将来某接口的该字段出现在 256KB 之后，需要调大 `PEEK_BYTES`。
- `/run` 是 tmpfs，重启后 socket 需重建，unit 里用 `Before=nginx.service` 保证代理先于 nginx 启动。
- 会阻挡所有 DSM 网页 API 请求，服务异常时界面返回 502，可用 SSH 执行卸载脚本恢复。
