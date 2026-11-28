#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""selftest.py — SolidWorks CAD MCP 自检

用法：
    python scripts/selftest.py --quick    只测协议与工具清单（不需要 SolidWorks，2 秒）
    python scripts/selftest.py --model    真建一个方块并截图（会启动 SolidWorks，2~3 分钟）
    python scripts/selftest.py            等同 --quick

退出码：0 通过 / 1 失败
只用标准库；用哪个 Python 跑，就用哪个 Python 起服务端。
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "mcp", "sw_mcp_server.py")

PASS, FAIL = "[PASS]", "[FAIL]"


class Client(object):
    def __init__(self, timeout=90.0):
        self.timeout = timeout
        self.log = tempfile.NamedTemporaryFile(
            mode="w+", suffix=".log", delete=False, encoding="utf-8", errors="replace")
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self.proc = subprocess.Popen(
            [sys.executable, SERVER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            cwd=ROOT, env=env, text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.q = queue.Queue()
        t = threading.Thread(target=self._pump, daemon=True)
        t.start()
        self._id = 0

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.q.put(line)
        except Exception:
            pass
        self.q.put(None)

    def call(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        mid = None
        if not notify:
            self._id += 1
            mid = self._id
            msg["id"] = mid
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            try:
                line = self.q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("id") == mid:
                if "error" in obj:
                    raise RuntimeError("JSON-RPC error: %s" % obj["error"])
                return obj.get("result")
        raise RuntimeError("等待 %s 响应超时（%ss）" % (method, self.timeout))

    def tool(self, name, args=None, timeout=None):
        if timeout:
            old, self.timeout = self.timeout, timeout
        try:
            res = self.call("tools/call", {"name": name, "arguments": args or {}})
        finally:
            if timeout:
                self.timeout = old
        text = ""
        try:
            text = res["content"][0]["text"]
        except Exception:
            text = json.dumps(res, ensure_ascii=False)
        try:
            data = json.loads(text)
        except Exception:
            data = {"_raw": text}
        return res.get("isError"), data

    def stderr_tail(self, n=25):
        try:
            self.log.flush()
            with open(self.log.name, "r", encoding="utf-8", errors="replace") as f:
                return "".join(f.readlines()[-n:])
        except Exception:
            return ""

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def preview(d, limit=400):
    s = json.dumps(d, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + " …"


def run_quick(cli):
    ok = True
    init = cli.call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                   "clientInfo": {"name": "selftest", "version": "1.0"}})
    info = init.get("serverInfo", {})
    print("%s initialize: %s %s" % (PASS, info.get("name"), info.get("version")))
    cli.call("notifications/initialized", notify=True)

    tools = cli.call("tools/list").get("tools", [])
    names = [t["name"] for t in tools]
    expect = ["sw_status", "sw_launch", "sw_new_part", "sw_sketch", "sw_extrude",
              "sw_cut", "sw_hole", "sw_save", "sw_screenshot", "sw_export",
              "sw_run_script", "sw_revolve", "sw_plane", "sw_cleanup"]
    miss = [e for e in expect if e not in names]
    if miss:
        print("%s tools/list: 共 %d 个，缺少 %s" % (FAIL, len(names), miss))
        ok = False
    else:
        print("%s tools/list: 共 %d 个，关键工具齐全" % (PASS, len(names)))

    err, st = cli.tool("sw_status", {}, timeout=120)
    if err or not st.get("ok"):
        print("%s sw_status: %s" % (FAIL, preview(st)))
        ok = False
    else:
        print("%s sw_status: connected=%s lock_held=%s" % (PASS, st.get("connected"),
                                                           st.get("lock_held")))
        print("       tools_dir = %s" % st.get("tools_dir"))
        print("       state_dir = %s" % st.get("state_dir"))
        if not st.get("lock_held"):
            print("   提示：本进程未持实例锁（另一个 MCP 在跑），只能读不能建模；")
            print("        灌 --model 前先 sw_lock{action:'takeover'} 或先关掉另一份。")
    return ok


def run_model(cli, takeover=False):
    ok = True
    print("\n-- 建模自检（会启动 SolidWorks，冷启动 60~120s）--")
    err, st = cli.tool("sw_status", {}, timeout=120)
    print("   状态: connected=%s running=%s" % (st.get("connected"),
                                                (st.get("sw_process") or {}).get("running")))
    if not st.get("connected"):
        print("   启动 SolidWorks …")
        err, res = cli.tool("sw_launch", {}, timeout=300)
        if err and res.get("code") == "SW_BUSY":
            print("   实例锁被占用: %s" % preview(res.get("error"), 160))
            if takeover:
                print("   --takeover：尝试接管实例锁 …")
                err2, lk = cli.tool("sw_lock", {"action": "takeover"}, timeout=180)
                print("   takeover: ok=%s held_by_me=%s" % (lk.get("ok"), lk.get("held_by_me")))
                if lk.get("held_by_me"):
                    err, res = cli.tool("sw_launch", {}, timeout=300)
            if err:
                print("%s sw_launch: %s" % (FAIL, preview(res)))
                print("   提示：如果锁的持有者已经不在了（alive=False），加 --takeover 重试")
                return False
        elif err:
            print("%s sw_launch: %s" % (FAIL, preview(res)))
            return False
        print("%s sw_launch: %s" % (PASS, res.get("brief") or "ok"))

    err, res = cli.tool("sw_new_part", {}, timeout=300)
    if err:
        print("%s sw_new_part: %s" % (FAIL, preview(res)))
        return False
    print("%s sw_new_part: %s" % (PASS, res.get("brief") or res.get("doc") or "ok"))
    v0 = res.get("volume_mm3")

    err, res = cli.tool("sw_sketch", {"plane": "Front Plane", "end": True,
                                      "shapes": [{"type": "rect", "cx": 0, "cy": 0,
                                                  "w": 40, "h": 30}]}, timeout=180)
    if err:
        print("%s sw_sketch: %s" % (FAIL, preview(res)))
        return False
    print("%s sw_sketch: 40x30 矩形" % PASS)

    err, res = cli.tool("sw_extrude", {"depth": 20}, timeout=240)
    if err:
        print("%s sw_extrude: %s" % (FAIL, preview(res)))
        return False
    added = res.get("added_mm3")
    print("%s sw_extrude: added=%s mm³（理论 24000）" % (PASS, added))
    if added is not None and abs(added - 24000) > 1:
        print("%s 体积不符，几何可能跑偏" % FAIL)
        ok = False

    err, res = cli.tool("sw_screenshot", {"view": "iso", "clean": True}, timeout=180)
    if err:
        print("%s sw_screenshot: %s" % (FAIL, preview(res)))
    else:
        print("%s sw_screenshot: %s" % (PASS, res.get("path") or preview(res, 160)))

    print("   体积由 %s 变为当前模型（v0=%s）" % (v0, v0))
    return ok


def main():
    argv = sys.argv[1:]
    quick = "--model" not in argv
    takeover = "--takeover" in argv
    if not os.path.isfile(SERVER):
        print("%s 找不到服务端: %s" % (FAIL, SERVER))
        return 1
    print("server : %s" % SERVER)
    print("python : %s" % sys.executable)
    cli = Client()
    ok = False
    try:
        ok = run_quick(cli)
        if ok and not quick:
            ok = run_model(cli, takeover=takeover)
    except Exception as e:
        print("%s 异常: %r" % (FAIL, e))
        tail = cli.stderr_tail()
        if tail:
            print("--- server stderr ---")
            print(tail)
        ok = False
    finally:
        cli.close()

    print("")
    print("结果: %s" % ("PASS" if ok else "FAIL"))
    if not ok:
        tail = cli.stderr_tail()
        if tail:
            print("--- server stderr（末 25 行）---")
            print(tail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
