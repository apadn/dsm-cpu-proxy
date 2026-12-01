#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分帧与改写边界测试。

用一个假上游造各种响应（keep-alive / chunked 跨块 / 无长度 /
提前断开 / 40MB 大响应 / 非 HTTP / 204 / 空响应），经被测代理转发，
检查耗时、完整性与改写结果。

用法：
    python3 tests/test_framing.py [代理路径]
默认取仓库根目录的 dsm_cpu_proxy.py。
"""
import os
import socket
import subprocess
import sys
import threading
import time

FAKE = "/tmp/fake_up.sock"
PROXY = "/tmp/test_proxy.sock"
DEFAULT_PROXY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "dsm_cpu_proxy.py")
GOOD = b'{"cpu_vendor":"AMD","cpu_family":"EPYC","cpu_series":"7272",' \
       b'"cpu_cores":"12","cpu_clock_speed":2200,"sys_temp":63}'


def build(case):
    """返回 (响应字节, 发送后是否关闭上游连接)"""
    if case == "keepalive":
        return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(GOOD) + GOOD, False
    if case == "chunked_split":
        # 把 "cpu_clock_speed" 从中间切开，分两个 chunk
        i = GOOD.index(b'"cpu_clock_speed"') + 8
        a, b = GOOD[:i], GOOD[i:]
        return (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                + b"%x\r\n" % len(a) + a + b"\r\n"
                + b"%x\r\n" % len(b) + b + b"\r\n0\r\n\r\n"), False
    if case == "no_length":
        return b"HTTP/1.1 200 OK\r\n\r\n" + GOOD, True
    if case == "short_body":
        # 声明 1000 字节，实际只发 100 就断
        return b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n" + b"x" * 100, True
    if case == "huge":
        head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % (40 * 1024 * 1024)
        return head, None          # None: 特殊处理，边发边流
    if case == "garbage":
        return b"\x00\x01not http at all", True
    if case == "nocontent":
        return b"HTTP/1.1 204 No Content\r\n\r\n", True
    if case == "empty":
        return b"", True
    if case == "huge_nomarker":
        return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % (40 * 1024 * 1024), "nomarker"
    if case == "big_marker":
        pad = b"z" * (900 * 1024)
        body = GOOD + pad
        return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body, True
    if case == "norewrite":
        return b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n" + b'{"a":"b"}' + b" " * 11, False
    raise ValueError(case)


def fake_server(stop):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(FAKE):
        os.unlink(FAKE)
    srv.bind(FAKE)
    srv.listen(64)
    srv.settimeout(0.5)

    def serve(conn):
        try:
            conn.settimeout(10)
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = conn.recv(65536)
                if not d:
                    return
                buf += d
            line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
            case = line.split(" ")[1].lstrip("/") or "keepalive"
            resp, close = build(case)

            if close == "nomarker":                # 40MB 且不含标记
                conn.sendall(resp)
                chunk = b"y" * 65536
                sent = 0
                while sent < 40 * 1024 * 1024:
                    conn.sendall(chunk)
                    sent += len(chunk)
                conn.close()
                return

            if close is None:                      # huge：流式
                conn.sendall(resp)
                chunk = b"y" * 65536
                sent = 0
                while sent < 40 * 1024 * 1024:
                    conn.sendall(chunk)
                    sent += len(chunk)
                conn.close()
                return

            conn.sendall(resp)
            if close:
                conn.close()
            else:
                time.sleep(6)                  # 模拟 keep-alive：发完不关
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    while not stop.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(target=serve, args=(conn,), daemon=True).start()
    srv.close()


def client(case, timeout=12):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(PROXY)
    s.sendall(("GET /%s HTTP/1.1\r\nHost: t\r\n\r\n" % case).encode())
    data = b""
    t0 = time.time()
    first = None
    try:
        while True:
            d = s.recv(262144)
            if not d:
                break
            if first is None:
                first = time.time() - t0
            data += d
    except socket.timeout:
        return data, time.time() - t0, "TIMEOUT", first or 0
    except OSError as e:
        return data, time.time() - t0, repr(e), first or 0
    finally:
        s.close()
    return data, time.time() - t0, None, first or 0


def main():
    stop = threading.Event()
    threading.Thread(target=fake_server, args=(stop,), daemon=True).start()
    time.sleep(0.5)

    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PROXY
    proc = subprocess.Popen([sys.executable, target,
                             "--listen", PROXY, "--upstream", FAKE],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    if not os.path.exists(PROXY):
        print("代理未启动"); return 1

    cases = ["keepalive", "chunked_split", "no_length", "short_body",
             "garbage", "nocontent", "empty", "norewrite",
             "huge", "huge_nomarker", "big_marker"]
    print("%-15s %-7s %7s %7s %10s %8s  %s" % ("用例", "结果", "耗时", "首字节", "字节", "内存峰值", "说明"))
    print("-" * 88)
    fail = 0
    for c in cases:
        try:
            data, dt, err, ttfb = client(c, timeout=30 if c.startswith("huge") else 12)
        except Exception as e:
            print("%-14s 异常 %r" % (c, e)); fail += 1; continue

        if err:
            status, note = "FAIL", err
            fail += 1
        else:
            status, note = "OK", ""

        body = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else data
        if c in ("keepalive", "chunked_split", "no_length"):
            ok = b"i5-8400" in body and b'"sys_temp"' in body
            if not ok:
                status, note = "FAIL", "未改写"; fail += 1
        if c == "short_body":
            if dt > 10:
                status, note = "FAIL", "卡到超时"; fail += 1
        if c in ("huge", "huge_nomarker"):
            if len(data) < 40 * 1024 * 1024:
                status, note = "FAIL", "截断 %d" % len(data); fail += 1
        if c == "huge_nomarker" and ttfb > 2:
            status, note = "FAIL", "首字节 %.1fs" % ttfb; fail += 1
        if c == "big_marker":
            if b"i5-8400" not in body:
                status, note = "FAIL", "未改写"; fail += 1
        if c in ("garbage", "nocontent", "empty", "norewrite") and status == "OK":
            note = "原样透传"

        hwm = 0
        try:
            for line in open("/proc/%d/status" % proc.pid):
                if line.startswith("VmHWM"):
                    hwm = int(line.split()[1]); break
        except OSError:
            pass
        print("%-15s %-7s %6.2fs %6.2fs %10d %7dMB  %s"
              % (c, status, dt, ttfb, len(data), hwm // 1024, note))

    proc.terminate(); proc.wait(timeout=5)
    stop.set()
    for p in (FAKE, PROXY):
        try:
            os.unlink(p)
        except OSError:
            pass
    print("-" * 78)
    print("失败 %d / %d" % (fail, len(cases)))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
