#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DSM 信息中心 CPU 温度 / 型号修正代理
=====================================

背景
----
这台机器是 Intel i5-8400 + 华硕 B360M，但引导成 SA6400（AMD EPYC 平台），
DSM 的 synobios 从错误的 I2C 通道取温度，信息中心恒显 58~65°C，真实值 31~42°C。

本程序插在 nginx 与 synoscgi 之间，只做一件事：在 API 响应里把
sys_temp / cpu_vendor / cpu_family / cpu_series / cpu_cores / cpu_clock_speed
这几个字段换成真实值，其余字节原样透传。

为什么自己写
------------
原方案用第三方二进制（UPX 加壳，root 运行，代理全部 DSM API）。
本程序的全部行为在下面 300 行内可见，无外部依赖、无网络请求、无子进程。

行为边界（可逐条核对）
----------------------
1. 监听 unix socket，只接受本机连接（文件权限 0660，属主 http）
2. 收什么就转什么，不解析、不记录、不落盘请求内容
3. 只在上游响应体含 "cpu_clock_speed" 时改写那几个字段
4. 任何解析异常都降级为原样透传，绝不影响 DSM 可用性
5. 不发起任何出站 TCP 连接，不执行任何外部命令

用法：dm_cpu_proxy.py [--listen PATH] [--upstream PATH] [--debug]
"""

import argparse
import errno
import os
import re
import signal
import socket
import sys
import threading
import time

# ---------------------------------------------------------------- 配置默认值
DEFAULT_LISTEN = "/run/scgi_proxy.sock"
DEFAULT_UPSTREAM = "/run/synoscgi.sock"

UPSTREAM_PATH = DEFAULT_UPSTREAM   # 运行时由 main() 覆盖

MAX_RESPONSE = 32 * 1024 * 1024   # 响应超过 32MB 就放弃改写，直接透传
PEEK_BYTES = 256 * 1024           # 大响应探测窗口：窗口内没有目标字段就转透传
MARKER = b'"cpu_clock_speed"'     # 只改写含该字段的响应
RECV_TIMEOUT = 60                 # 单个连接读超时（秒）
SOCK_GROUP = "http"               # socket 属组（nginx worker 用户）

DEBUG = False


def log(msg):
    sys.stderr.write("[cpu-proxy] %s\n" % msg)
    sys.stderr.flush()


def dbg(msg):
    if DEBUG:
        log(msg)


# ---------------------------------------------------------------- 读取硬件真值
def read_cpu_temp():
    """返回 CPU 温度（摄氏度，整数），读不到返回 None。

    只读 /sys/class/hwmon 下的 hwmon 节点，优先 coretemp（Intel）/ k10temp（AMD）。
    取所有 temp*_input 的最大值 —— 与各核最高温一致。
    """
    base = "/sys/class/hwmon"
    candidates = ("coretemp", "k10temp", "cpu_thermal", "zenpower")
    best = None
    try:
        entries = os.listdir(base)
    except OSError:
        return None

    for d in entries:
        path = os.path.join(base, d)
        try:
            with open(os.path.join(path, "name")) as f:
                name = f.read().strip()
        except (OSError, IOError):
            continue
        if name not in candidates:
            continue
        try:
            files = os.listdir(path)
        except OSError:
            continue
        for fn in files:
            if not re.match(r"^temp\d+_input$", fn):
                continue
            try:
                with open(os.path.join(path, fn)) as f:
                    milli = int(f.read().strip())
            except (OSError, IOError, ValueError):
                continue
            c = milli // 1000
            if 0 < c < 150:            # 合理性过滤
                if best is None or c > best:
                    best = c
    return best


def read_cpu_info():
    """从 /proc/cpuinfo 读型号、核心数、主频。返回 dict。"""
    model = ""
    cores = 0
    mhz = 0
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if not model and line.startswith("model name"):
                    model = line.split(":", 1)[1].strip()
                elif not cores and line.startswith("cpu cores"):
                    try:
                        cores = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        pass
                elif not mhz and line.startswith("cpu MHz"):
                    try:
                        mhz = int(float(line.split(":", 1)[1].strip()))
                    except ValueError:
                        pass
    except (OSError, IOError):
        pass

    vendor = "Intel" if "Intel" in model else ("AMD" if "AMD" in model else "")
    family = ""
    if "Xeon" in model:
        family = "Xeon"
    elif "Core" in model:
        family = "Core"
    elif "Ryzen" in model:
        family = "Ryzen"
    elif "EPYC" in model:
        family = "EPYC"
    elif "Celeron" in model:
        family = "Celeron"
    elif "Pentium" in model:
        family = "Pentium"

    # 型号串，例如 i5-8400 / i7-12700K / Ryzen 5 5600X
    series = ""
    m = re.search(r"(i[3579]-\d{4,5}[A-Z]{0,5})", model)
    if m:
        series = m.group(1)
    else:
        m = re.search(r"(Ryzen\s+\d\s+\d{4}[A-Z]{0,3})", model)
        if m:
            series = m.group(1)

    if not cores:
        try:
            cores = len([x for x in os.listdir("/sys/devices/system/cpu")
                         if re.match(r"^cpu\d+$", x)])
        except OSError:
            cores = 0

    return {"vendor": vendor, "family": family, "series": series,
            "cores": cores, "mhz": mhz, "model": model}


# ---------------------------------------------------------------- chunked 编解码
def dechunk(body):
    """把 chunked 体解成原始字节；格式不对返回 None。"""
    out = bytearray()
    i = 0
    n = len(body)
    while True:
        j = body.find(b"\r\n", i)
        if j < 0:
            return None
        try:
            size = int(body[i:j].split(b";")[0].strip(), 16)
        except ValueError:
            return None
        if size == 0:
            return bytes(out)
        start = j + 2
        end = start + size
        if end > n:
            return None
        out += body[start:end]
        i = end + 2
        if i > n:
            return None


def enchunk(data):
    out = bytearray()
    step = 8192
    for i in range(0, len(data), step):
        piece = data[i:i + step]
        out += ("%x\r\n" % len(piece)).encode() + piece + b"\r\n"
    out += b"0\r\n\r\n"
    return bytes(out)


# ---------------------------------------------------------------- 响应改写
RE_SYS_TEMP = re.compile(rb'"sys_temp"\s*:\s*-?\d+')
RE_CLOCK = re.compile(rb'"cpu_clock_speed"\s*:\s*\d+')
RE_VENDOR = re.compile(rb'"cpu_vendor"\s*:\s*"[^"]*"')
RE_FAMILY = re.compile(rb'"cpu_family"\s*:\s*"[^"]*"')
RE_SERIES = re.compile(rb'"cpu_series"\s*:\s*"[^"]*"')
RE_CORES = re.compile(rb'"cpu_cores"\s*:\s*"?\d+"?')

_cache = {"ts": 0.0, "temp": None, "info": None}
_stats = {"n": 0}
_lock = threading.Lock()


def snapshot():
    """缓存 5 秒，避免每个请求都读 sysfs。"""
    now = time.time()
    if now - _cache["ts"] > 5 or _cache["temp"] is None:
        _cache["temp"] = read_cpu_temp()
        _cache["info"] = read_cpu_info()
        _cache["ts"] = now
    return _cache["temp"], _cache["info"]


def rewrite_body(body):
    """只改那几个字段。返回 (新 body, 是否改过)。"""
    if MARKER not in body:
        return body, False

    temp, info = snapshot()
    new = body
    try:
        if temp is not None:
            new = RE_SYS_TEMP.sub(b'"sys_temp":%d' % temp, new)
        if info:
            if info["mhz"] > 0:
                new = RE_CLOCK.sub(b'"cpu_clock_speed":%d' % info["mhz"], new)
            if info["vendor"]:
                new = RE_VENDOR.sub(b'"cpu_vendor":"%s"' % info["vendor"].encode(), new)
            if info["family"]:
                new = RE_FAMILY.sub(b'"cpu_family":"%s"' % info["family"].encode(), new)
            if info["series"]:
                new = RE_SERIES.sub(b'"cpu_series":"%s"' % info["series"].encode(), new)
            if info["cores"]:
                new = RE_CORES.sub(b'"cpu_cores":"%d"' % info["cores"], new)
    except Exception as e:                  # 任何异常都不影响透传
        log("rewrite failed: %r" % (e,))
        return body, False

    if new != body:
        with _lock:
            _stats["n"] += 1
            n = _stats["n"]
        # 首次和每 100 次打一行，便于确认链路在工作
        if n == 1 or n % 100 == 0:
            log("已改写 %d 次响应（temp=%s）" % (n, temp))
        return new, True

    return body, False


def rewrite_response(resp):
    """分离 HTTP 头与体，必要时改写并修正长度。失败一律原样返回。"""
    try:
        i = resp.find(b"\r\n\r\n")
        if i < 0:
            return resp
        head = resp[:i + 4]
        body = resp[i + 4:]
        low = head.lower()

        # chunked 必须先解块再找标记。标记可能跨 chunk 边界，
        # 直接在原始 chunked 字节里搜会漏掉。
        if b"transfer-encoding: chunked" in low:
            raw = dechunk(body)
            if raw is None:
                return resp
            new_body, changed = rewrite_body(raw)
            if not changed:
                return resp
            return head + enchunk(new_body)

        new_body, changed = rewrite_body(body)
        if not changed:
            return resp

        if b"content-length:" in low:
            head = re.sub(rb"(?i)content-length:\s*\d+",
                          b"Content-Length: %d" % len(new_body), head)
            return head + new_body

        # 没有长度也没有 chunked：补一个长度，避免 nginx 读不到边界
        head = head.rstrip(b"\r\n") + \
            b"\r\nContent-Length: %d\r\n\r\n" % len(new_body)
        return head + new_body
    except Exception as e:
        log("rewrite_response failed: %r" % (e,))
        return resp


# ---------------------------------------------------------------- 连接处理
def pump_client_to_upstream(client, upstream):
    """请求方向：原样转发，客户端半关闭则半关闭上游。"""
    try:
        while True:
            data = client.recv(65536)
            if not data:
                break
            upstream.sendall(data)
    except (OSError, socket.timeout):
        pass
    finally:
        try:
            upstream.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def read_full_response(upstream, limit):
    """按 HTTP 分帧读一个完整响应，不依赖上游关闭连接。

    上游可能保持连接（keep-alive），若读到 EOF 才算结束，每个请求都会被
    拖到超时，nginx worker 会全部堵住。所以这里按 Content-Length /
    chunked 判断边界，读完即返回。

    大响应另作处理：如果读过 PEEK_BYTES 还没出现目标字段，说明这不是需要
    改写的接口（文件下载等），直接返回 complete=False 由上层边读边透传，
    避免为几十 MB 的下载在每个连接上缓冲 32MB。

    返回 (payload, complete)。complete=False 表示上游提前关闭、超限，
    或是大响应放弃了改写。
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        data = upstream.recv(65536)
        if not data:
            return buf, False
        buf += data
        if len(buf) > limit:
            return buf, False

    i = buf.find(b"\r\n\r\n") + 4
    head, body = buf[:i], buf[i:]
    low = head.lower()
    hlen = len(head)

    chunked = b"transfer-encoding: chunked" in low
    m = re.search(rb"(?i)content-length:\s*(\d+)", head)
    need = int(m.group(1)) if m else None

    def give_up():
        """大响应且前 PEEK_BYTES 内没有目标字段 -> 放弃改写。"""
        if len(body) < PEEK_BYTES:
            return False
        if MARKER in head or MARKER in body:
            return False
        return need is None or need > PEEK_BYTES

    def more():
        nonlocal body
        data = upstream.recv(65536)
        if not data:
            return False
        body += data
        return True

    if chunked:
        while not body.endswith(b"0\r\n\r\n"):
            if give_up():
                return head + body, False
            if not more():
                return head + body, False
            if hlen + len(body) > limit:
                return head + body, False
        return head + body, True

    if need is not None:
        while len(body) < need:
            if give_up():
                return head + body, False
            if not more():
                return head + body, False
            if hlen + len(body) > limit:
                return head + body, False
        return head + body, True

    # 无长度信息：只能读到 EOF
    while True:
        if give_up():
            return head + body, False
        if not more():
            return head + body, True
        if hlen + len(body) > limit:
            return head + body, False


def relay_upstream_to_client(upstream, client):
    """响应方向：读完整响应后改写，再发回客户端。"""
    try:
        payload, complete = read_full_response(upstream, MAX_RESPONSE)
    except (OSError, socket.timeout):
        return

    if not payload:
        return

    # 没读全（超限或上游提前关闭）：已读部分原样发出，剩余边读边透传
    if not complete:
        dbg("response incomplete or oversized, passthrough %d bytes" % len(payload))
        try:
            client.sendall(payload)
            while True:
                data = upstream.recv(262144)
                if not data:
                    break
                client.sendall(data)
        except (OSError, socket.timeout):
            pass
        return

    out = rewrite_response(payload)
    try:
        client.sendall(out)
    except (OSError, socket.timeout):
        pass


def handle(client):
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    upstream.settimeout(RECV_TIMEOUT)
    try:
        upstream.connect(UPSTREAM_PATH)
    except OSError as e:
        log("upstream connect failed: %r" % (e,))
        try:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n"
                           b"Content-Length: 11\r\nConnection: close\r\n\r\n"
                           b"bad gateway")
        except OSError:
            pass
        upstream.close()
        client.close()
        return

    t = threading.Thread(target=pump_client_to_upstream,
                         args=(client, upstream), daemon=True)
    t.start()
    try:
        relay_upstream_to_client(upstream, client)
    finally:
        # 必须先 shutdown 再 close。
        # 请求方向的线程此刻阻塞在 client.recv() 上，Python 的 close()
        # 不会打断其他线程的阻塞读，socket 不释放就不会发 FIN，
        # nginx 会一直等上游关闭，请求挂到超时。
        for s in (client, upstream):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for s in (upstream, client):
            try:
                s.close()
            except OSError:
                pass
        t.join(timeout=1)


# ---------------------------------------------------------------- 主程序
def bind_socket(path, group):
    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(path)
    s.listen(128)

    # 权限收紧：只给属主和 http 组，其他本地用户连不上
    try:
        import grp
        gid = grp.getgrnam(group).gr_gid
        os.chmod(path, 0o660)
        os.chown(path, 0, gid)
    except (KeyError, OSError, ImportError) as e:
        log("chmod/chown failed (%r), fallback 0666" % (e,))
        try:
            os.chmod(path, 0o666)
        except OSError:
            pass
    return s


def main():
    global DEBUG, UPSTREAM_PATH
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default=DEFAULT_LISTEN)
    ap.add_argument("--upstream", default=DEFAULT_UPSTREAM)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--once", action="store_true",
                    help="只跑一次自检后退出（打印读数）")
    args = ap.parse_args()
    DEBUG = args.debug or args.once
    UPSTREAM_PATH = args.upstream

    if args.once:
        temp, info = snapshot()
        print("temp      = %s" % (("%d°C" % temp) if temp is not None else "读取失败"))
        print("model     = %s" % info["model"])
        print("vendor    = %s" % info["vendor"])
        print("family    = %s" % info["family"])
        print("series    = %s" % info["series"])
        print("cores     = %s" % info["cores"])
        print("clock_mhz = %s" % info["mhz"])
        return 0

    temp, info = snapshot()
    log("start: temp=%s model=%s cores=%s" % (temp, info["model"], info["cores"]))
    if temp is None:
        log("WARNING: 读不到 CPU 温度，只改写型号字段")

    srv = bind_socket(args.listen, SOCK_GROUP)
    log("listening on %s -> %s" % (args.listen, args.upstream))

    stopping = {"v": False}

    def stop(signum, frame):
        stopping["v"] = True
        try:
            srv.close()
        except OSError:
            pass

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    while not stopping["v"]:
        try:
            client, _ = srv.accept()
        except OSError as e:
            if stopping["v"]:
                break
            if e.errno == errno.EINTR:
                continue
            log("accept failed: %r" % (e,))
            time.sleep(0.2)
            continue
        client.settimeout(RECV_TIMEOUT)
        threading.Thread(target=handle, args=(client,), daemon=True).start()

    try:
        os.unlink(args.listen)
    except OSError:
        pass
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
