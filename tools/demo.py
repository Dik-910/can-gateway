#!/usr/bin/env python3
"""demo.py —— 一条命令拉起全链路并联调

拓扑：

    can-node ──vcan1──> can-gateway ──MQTT──> can-studio record ──> SQLite
        ^                    │
        └─────vcan0──────────┘  tester 经网关读写节点

两个阶段：

  1. 跨仓库功能验证（复用 tools/system_check.py）
     周期数据上云且能被 DBC 解开；UDS 经网关转发；诊断期间采集不中断
  2. 上位机落库
     启动节点与网关，can-studio 订阅上行写入 SQLite，检查库里的帧数与 ID
  3. BMS 节点诊断（--with-bms）
     启动 bms-node，用 can-studio 的独立实现发 UDS：
     读 SOC / 接触器状态 / 母线电压 / 允许电流，写阈值后回读

前置条件由脚本检查并给出具体命令，不会自动 sudo：

    sudo modprobe vcan
    sudo ip link add dev vcan0 type vcan
    sudo ip link add dev vcan1 type vcan
    sudo ip link set up vcan0 && sudo ip link set up vcan1

broker 未运行时，若本机有 mosquitto 则自动拉起，退出时关掉。

用法：

    make demo
    python3 tools/demo.py --seconds 15
    python3 tools/demo.py --skip-system          # 只验证落库
    python3 tools/demo.py --with-bms             # 加上 BMS 诊断
    python3 tools/demo.py --skip-system --skip-studio --with-bms   # 只跑 BMS 诊断
"""

import argparse
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".demo"

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"


def log(msg=""):
    print(msg, flush=True)


def find_dir(name, explicit):
    """仓库可能与其他仓库并列，也可能被 CI 克隆到当前目录下。"""
    if explicit:
        return Path(explicit).resolve()
    for cand in (ROOT.parent / name, ROOT / name):
        if cand.is_dir():
            return cand.resolve()
    return None


def find_bin(name, explicit):
    if explicit:
        return Path(explicit).resolve()
    for cand in (ROOT.parent / name, ROOT / name):
        if cand.is_file():
            return cand.resolve()
    return None


def run(cmd, cwd=None):
    return subprocess.call([str(c) for c in cmd], cwd=str(cwd) if cwd else None)


def start(cmd, name, cwd=None):
    WORK.mkdir(parents=True, exist_ok=True)
    f = open(WORK / f"{name}.log", "w", encoding="utf-8")
    p = subprocess.Popen([str(c) for c in cmd],
                         cwd=str(cwd) if cwd else None,
                         stdout=f, stderr=subprocess.STDOUT)
    p._log = f
    p._name = name
    return p


def stop(p, sig=signal.SIGINT, wait=6.0):
    if p is None or p.poll() is not None:
        return
    try:
        p.send_signal(sig)
        p.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    finally:
        try:
            p._log.close()
        except Exception:
            pass


def port_open(port, host="127.0.0.1"):
    try:
        s = socket.create_connection((host, port), timeout=1)
        s.close()
        return True
    except OSError:
        return False


def vcan_state(names):
    """返回 (是否全部存在且 UP, ip 输出)。"""
    try:
        out = subprocess.check_output(["ip", "-o", "link", "show"],
                                      stderr=subprocess.STDOUT).decode()
    except Exception as exc:            # noqa: BLE001
        return False, str(exc)

    missing = []
    down = []
    for n in names:
        line = next((ln for ln in out.splitlines() if f": {n}:" in ln), None)
        if line is None:
            missing.append(n)
        elif "UP" not in line.split(">")[0]:
            down.append(n)
    if missing or down:
        return False, out
    return True, out


def ensure_broker(port):
    if port_open(port):
        log(f"broker: 已在 127.0.0.1:{port} 运行")
        return None

    exe = shutil.which("mosquitto")
    if exe is None:
        return False

    WORK.mkdir(parents=True, exist_ok=True)
    p = start([exe, "-p", str(port)], "mosquitto")
    for _ in range(30):
        if port_open(port):
            log(f"broker: 已启动 mosquitto (pid {p.pid})")
            return p
        time.sleep(0.2)
    stop(p)
    return False


def db_summary(path):
    if not Path(path).exists():
        return None
    con = sqlite3.connect(str(path))
    try:
        rows = con.execute("SELECT COUNT(*), COALESCE(SUM(n), 0) FROM frames").fetchone()
        ids = [r[0] for r in con.execute(
            "SELECT DISTINCT can_id FROM frames ORDER BY can_id").fetchall()]
        return {"messages": rows[0], "frames": rows[1], "ids": ids}
    finally:
        con.close()



def uds_raw(studio, iface, request, timeout=2.5):
    """用 can-studio 的命令行发一条 UDS 请求，返回响应字节。

    can-studio 的协议层是独立实现，不引用 bms-node 的任何代码 ——
    这样验证的是协议符合性，而不是收发两侧同源。
    """
    cmd = [sys.executable, "cli.py", "raw", "-i", iface, "--p2", "100"] + request.split()
    try:
        out = subprocess.check_output([str(c) for c in cmd], cwd=str(studio),
                                      stderr=subprocess.STDOUT, timeout=timeout + 3)
    except subprocess.CalledProcessError as exc:
        out = exc.output
    except subprocess.TimeoutExpired:
        return b""

    text = out.decode(errors="replace").strip().splitlines()
    if not text:
        return b""
    try:
        return bytes(int(t, 16) for t in text[-1].split())
    except ValueError:
        return b""



def uds_unlock(studio, iface):
    """27 01 取种子 -> 算密钥 -> 27 02。返回 (是否通过, 描述)。"""
    r = uds_raw(studio, iface, "27 01")
    if len(r) < 6 or r[0] != 0x67 or r[1] != 0x01:
        return False, "取种子失败 " + r.hex(" ")

    seed = int.from_bytes(r[2:6], "big")

    # 与 ECU 约定的算法。bms-node 的默认实现与 can-studio 客户端的默认值相同；
    # 真实项目里这套算法由主机厂定义，换 ECU 时两边一起换。
    key = ((seed ^ 0x5A5A5A5A) + 0x12345678) & 0xFFFFFFFF
    req = "27 02 %02X %02X %02X %02X" % ((key >> 24) & 0xFF, (key >> 16) & 0xFF,
                                          (key >> 8) & 0xFF, key & 0xFF)

    r = uds_raw(studio, iface, req)
    if len(r) < 2 or r[0] != 0x67 or r[1] != 0x02:
        return False, "发送密钥被拒 " + r.hex(" ")

    return True, "seed 0x%08X" % seed


def bms_phase(a, studio, log):
    """阶段 3：BMS 节点的诊断接口。返回 (state, detail)。"""
    bms_dir = find_dir("bms-node", None)
    node = find_bin("bms-node/node", a.bms_bin)
    if node is None or not node.exists():
        return FAIL, f"找不到 bms-node 的 node（{bms_dir or '未找到'}），先 make node"

    iface = a.bms_if or a.node_if

    # 参数区放 .demo 下，不污染仓库
    WORK.mkdir(parents=True, exist_ok=True)
    nvm = WORK / "bms_params.bin"
    if nvm.exists():
        nvm.unlink()

    p = start([node, "--if", iface, "--seconds", str(a.bms_seconds),
               "--nvm", str(nvm)], "bms", cwd=WORK)
    checks = []
    try:
        time.sleep(0.5)
        if p.poll() is not None:
            return FAIL, "bms-node 启动即退出，见 .demo/bms.log"

        # 接触器要先走完预充（约 0.7 s），轮询到 CLOSED 再继续
        state = -1
        for _ in range(20):
            r = uds_raw(studio, iface, "22 0113")
            if len(r) >= 4 and r[0] == 0x62:
                state = r[3]
                if state == 2:
                    break
            time.sleep(0.3)

        checks.append(("接触器闭合", state == 2, f"state={state}"))
        if state != 2:
            return FAIL, f"接触器未闭合（state={state}），见 .demo/bms.log"

        # 只读的 DID 不需要解锁，先全部读完
        r = uds_raw(studio, iface, "22 0104")
        soc = ((r[3] << 8) | r[4]) if len(r) >= 5 and r[0] == 0x62 else -1
        checks.append(("读 SOC", 100 <= soc <= 1000, f"{soc}‰"))

        r = uds_raw(studio, iface, "22 0115")
        bus = int.from_bytes(r[3:7], "big") if len(r) >= 7 and r[0] == 0x62 else -1
        checks.append(("读母线电压", bus >= 35000, f"{bus}mV"))

        r = uds_raw(studio, iface, "22 0110")
        lim = int.from_bytes(r[3:7], "big") if len(r) >= 7 and r[0] == 0x62 else -1
        checks.append(("读允许充电电流", lim == 50000, f"{lim}mA"))

        # 写入要扩展会话 + 安全解锁。顺序不能反：切会话会把已解锁状态清零，
        # 所以必须先进会话、再解锁，然后立刻写（S3 只有 5 s）。
        r = uds_raw(studio, iface, "10 03")
        checks.append(("进入扩展会话", len(r) >= 2 and r[0] == 0x50 and r[1] == 0x03,
                       r.hex(" ")))

        ok, detail = uds_unlock(studio, iface)
        checks.append(("安全解锁", ok, detail))

        # 阈值是 4 字节大端（mV），不是 2 字节 —— 写 2 字节会被拒绝（长度不符）
        r = uds_raw(studio, iface, "2E 0201 00 00 B3 B0")     # 46000 mV
        checks.append(("写阈值被接受", len(r) >= 3 and r[0] == 0x6E, r.hex(" ")))

        r = uds_raw(studio, iface, "22 0201")
        back = int.from_bytes(r[3:7], "big") if len(r) >= 7 and r[0] == 0x62 else -1
        checks.append(("阈值回读一致", back == 46000, f"{back}mV"))

        # 越界值必须被拒绝（0 mV 超出 40–50 V 的允许区间）
        r = uds_raw(studio, iface, "2E 0201 00 00 00 00")
        checks.append(("越界阈值被拒绝", len(r) >= 3 and r[0] == 0x7F and r[1] == 0x2E,
                       r.hex(" ")))
    finally:
        stop(p)

    bad = [c for c in checks if not c[1]]
    if bad:
        detail = "；".join(f"{name}={got}" for name, ok, got in bad)
        return FAIL, detail

    return PASS, "；".join(f"{name} {got}" for name, ok, got in checks)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--node-bin", default=None, help="can-node 的 node（默认自动查找）")
    ap.add_argument("--gateway", default=None, help="网关可执行文件（默认 ./gateway）")
    ap.add_argument("--config", default="examples/system.conf",
                    help="网关配置；默认用联调配置（force=2，0x181 也会周期上报）")
    ap.add_argument("--studio-dir", default=None, help="can-studio 仓库路径（默认自动查找）")
    ap.add_argument("--node-if", default="vcan1")
    ap.add_argument("--tester-if", default="vcan0")
    ap.add_argument("--broker-port", type=int, default=1883)
    ap.add_argument("--seconds", type=int, default=12, help="落库采集时长")
    ap.add_argument("--skip-system", action="store_true", help="跳过阶段 1")
    ap.add_argument("--skip-studio", action="store_true", help="跳过阶段 2")
    ap.add_argument("--with-bms", action="store_true", help="加上阶段 3：BMS 节点诊断")
    ap.add_argument("--bms-bin", default=None, help="bms-node 的 node（默认自动查找）")
    ap.add_argument("--bms-if", default=None, help="BMS 节点所在接口（默认与 --node-if 相同）")
    ap.add_argument("--bms-seconds", type=int, default=20, help="BMS 节点运行时长")
    a = ap.parse_args()

    node_dir = find_dir("can-node", None)
    node = find_bin("can-node/node", a.node_bin)
    gw = Path(a.gateway).resolve() if a.gateway else ROOT / "gateway"
    studio = find_dir("can-studio", a.studio_dir)

    if node is not None:
        node_desc = str(node)
    else:
        node_desc = f"{node_dir or '(未找到)'} (未编译)"

    log("=== 全链路联调 ===")
    log(f"can-gateway : {ROOT}")
    log(f"can-node    : {node_desc}")
    log(f"can-studio  : {studio or '(未找到)'}")
    log()

    # ---------- 前置条件 ----------
    ok, listing = vcan_state([a.tester_if, a.node_if])
    if not ok:
        log("vcan 未就绪。依次执行：")
        log("  sudo modprobe vcan")
        log(f"  sudo ip link add dev {a.tester_if} type vcan")
        log(f"  sudo ip link add dev {a.node_if} type vcan")
        log(f"  sudo ip link set up {a.tester_if} && sudo ip link set up {a.node_if}")
        log()
        log("当前接口：")
        log(listing)
        return 2

    # 只跑 BMS 诊断时不需要节点与网关，也不需要用 broker
    need_node = not (a.skip_system and a.skip_studio)

    if need_node and (node is None or not node.exists()):
        log("找不到 can-node 的 node 可执行文件。先编译：")
        log(f"  cd {node_dir or '../can-node'} && make node")
        return 2

    if need_node and not gw.exists():
        log(f"找不到网关可执行文件 {gw}，先 make。")
        return 2

    broker = None
    if need_node:
        broker = ensure_broker(a.broker_port)
        if broker is False:
            log(f"127.0.0.1:{a.broker_port} 上没有 broker，且本机没有 mosquitto。")
            log("  安装：sudo apt install mosquitto")
            return 2

    results = []

    try:
        # ---------- 阶段 1：跨仓库功能 ----------
        if a.skip_system:
            results.append(("跨仓库功能", SKIP, "已跳过"))
        else:
            log("--- 阶段 1/3：周期数据、诊断转发、并发采集 ---")
            cmd = [sys.executable, str(ROOT / "tools" / "system_check.py"),
                   "--node-bin", str(node), "--gateway", str(gw),
                   "--node-if", a.node_if, "--tester-if", a.tester_if]
            dbc = node.parent / "docs" / "can_matrix.dbc"
            if dbc.exists():
                cmd += ["--dbc", str(dbc)]
            rc = run(cmd, cwd=ROOT)
            results.append(("跨仓库功能", PASS if rc == 0 else FAIL,
                            "system_check.py" if rc == 0 else f"exit {rc}"))

        # ---------- 阶段 2：上位机落库 ----------
        if a.skip_studio:
            results.append(("上位机落库", SKIP, "已跳过"))
        elif studio is None:
            results.append(("上位机落库", FAIL, "找不到 can-studio（用 --studio-dir 指定）"))
        else:
            log()
            log(f"--- 阶段 2/3：can-studio 落库 {a.seconds}s ---")
            db = WORK / "gateway.db"
            if db.exists():
                db.unlink()

            node_p = gw_p = rec_p = None
            try:
                node_p = start([node, "--if", a.node_if,
                                "--seconds", str(a.seconds + 12)], "node")
                time.sleep(0.4)
                cfg = (ROOT / a.config).resolve()
                gw_p = start([gw, "--config", cfg, "--stats", "5"], "gateway")
                time.sleep(1.2)

                if gw_p.poll() is not None:
                    results.append(("上位机落库", FAIL, "网关未能启动，见 .demo/gateway.log"))
                else:
                    rec_p = start([sys.executable, "cli.py", "record",
                                   "--db", str(db), "--hours", "1"],
                                  "record", cwd=studio)
                    time.sleep(a.seconds)
                    stop(rec_p)
                    rec_p = None

                    s = db_summary(db)
                    if s is None:
                        results.append(("上位机落库", FAIL, "没有生成数据库"))
                    else:
                        detail = f"{s['messages']} 条消息 / {s['frames']} 帧 / " \
                                 f"{len(s['ids'])} 个 ID"
                        good = (s["messages"] >= 2 and s["frames"] >= 20 and
                                0x180 in s["ids"] and 0x181 in s["ids"])
                        results.append(("上位机落库", PASS if good else FAIL, detail))
                        log(detail)
            finally:
                stop(rec_p)
                stop(gw_p)
                stop(node_p)
        # ---------- 阶段 3：BMS 节点诊断 ----------
        if a.with_bms:
            log()
            log("--- 阶段 3/3：BMS 节点诊断 ---")
            if studio is None:
                results.append(("BMS 诊断", FAIL, "找不到 can-studio（用 --studio-dir 指定）"))
            else:
                state, detail = bms_phase(a, studio, log)
                results.append(("BMS 诊断", state, detail))
                log(detail)
        else:
            results.append(("BMS 诊断", SKIP, "未指定 --with-bms"))

    finally:
        if isinstance(broker, subprocess.Popen):
            stop(broker)

    # ---------- 汇总 ----------
    log()
    log("=== 结果 ===")
    bad = 0
    for name, state, detail in results:
        log(f"  {state:4}  {name:12}  {detail}")
        if state == FAIL:
            bad += 1

    if bad:
        log()
        log(f"日志在 {WORK}")
        return 1

    log()
    log("全链路通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
