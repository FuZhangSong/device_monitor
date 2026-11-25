"""前置操作：无通信复位时长规整（NOCOMMTIME）+ Exception 日志清理。

执行策略：多个功能按顺序执行（先清理 Exception 日志、再规整 NOCOMMTIME），
每个功能内多台设备并发执行以节省时间，并发数由 config.json 的 concurrency
控制（2-6，默认 3，旧键 download_concurrency 自动回退）。

NOCOMMTIME 规整流程（单台设备）：
  1. sed 修改 sysMaintain.ini 中的 NOCOMMTIME 为指定秒数
  2. 执行 startup_app.sh 使配置生效
  3. 轮询等待 sysMaintain 进程启动（不再固定等待，进程出现即继续）
  4. grep 验证是否更新成功

设备信息取自 config.json 的 devices 列表。

用法：
  python pre_process.py：仅规整时长，使用默认 432000 秒
  python pre_process.py --seconds 7200：仅规整时长，指定秒数
  python pre_process.py --ops clear：仅清理 Exception 日志
  python pre_process.py --ops nocommtime,clear --seconds 7200：两项都做（按顺序先清理再规整）
"""

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import paramiko

from app.config import get_concurrency, load_config
from app.remote.shells import ShellCommands
from app.ssh_utils import exec_ssh, exec_ssh_output_auto

# 目标配置文件与启动脚本
SYSMAINTAIN_INI = "/usr/local/extapps/sysMaintain/bin/sysMaintain.ini"
STARTUP_APP_SH = "/usr/local/extapps/sysMaintain/bin/startup_app.sh"
# 默认目标值（秒）
NOCOMMTIME_VALUE = 432000
# --ops 可选值
OPS_NOCOMM = "nocommtime"
OPS_CLEAR = "clear"
# 执行 startup_app.sh 后轮询 sysMaintain 进程的参数（进程出现即继续，不再固定等待）
STARTUP_WAIT_TIMEOUT = 60    # 最长等待秒数
POLL_INTERVAL_SECONDS = 2    # 轮询间隔

# 并发执行时保证日志整行输出，不互相交错
_PRINT_LOCK = threading.Lock()


def _log(msg=""):
    """线程安全的逐行日志输出（多设备并发时防止两行日志交错）"""
    with _PRINT_LOCK:
        print(msg, flush=True)


def _force_utf8_output():
    """强制 stdout/stderr 逐行刷出。

    PyInstaller windowed exe 下管道 stdout 是块缓冲，print 会积到进程退出
    才输出，日志窗口表现为“一直没输出像卡死”；逐行刷出 + UTF-8 输出避免该问题。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace",
                            line_buffering=True, write_through=True)
        except Exception:
            pass


def _sysmaintain_count(ssh):
    """查询设备上 sysMaintain 进程数（无进程时返回 0）"""
    out = exec_ssh_output_auto(ssh, "ps | grep -i sysMaintain | grep -v grep | wc -l")
    try:
        return int((out or "0").strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0


def process_device(device, seconds=NOCOMMTIME_VALUE):
    """对单台设备规整 NOCOMMTIME，返回是否成功"""
    ip = device["ip"]
    user = device["username"]
    pwd = device["password"]
    port = device.get("port", 22)

    _log(f"正在处理设备 [{ip}]，目标 NOCOMMTIME = {seconds} 秒 ...")
    ssh = None
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, port=port, username=user, password=pwd, timeout=15)

        # 1. 修改 NOCOMMTIME
        sed_cmd = (f"sed -i 's/^NOCOMMTIME\\s*=\\s*[0-9]*/NOCOMMTIME = {seconds}/' "
                   f"{SYSMAINTAIN_INI}")
        out, err, status = exec_ssh(ssh, sed_cmd, timeout=60, encoding="GB2312")
        if status != 0:
            _log(f"  [{ip}] 修改 NOCOMMTIME 失败，退出状态: {status}，错误: {err}")
            return False
        _log(f"  [{ip}] 已修改 NOCOMMTIME = {seconds}")

        # 2. 执行启动脚本使配置生效。
        # sysMaintain 是 32 位 ARM 二进制，而系统 /lib 是 64 位（aarch64），
        # 不带 32 位库路径启动会报 "libm.so.6: wrong ELF class: ELFCLASS64" 后立即退出，
        # 脚本仍会打印 "program started"，实际进程没起来，所以显式带上 /lib32（目录不存在时无副作用）。
        out, err, status = exec_ssh(ssh, f"LD_LIBRARY_PATH=/lib32:$LD_LIBRARY_PATH sh {STARTUP_APP_SH}",
                                    timeout=60, encoding="GB2312")
        if status != 0:
            _log(f"  [{ip}] 执行 startup_app.sh 失败，退出状态: {status}，错误: {err}")
            return False
        _log(f"  [{ip}] 已执行 startup_app.sh，等待 sysMaintain 进程启动 ...")

        # 3. 等待配置生效：轮询到 sysMaintain 进程起来即可继续（不再固定等待）。
        # 启动脚本打印 started 不代表进程存活，必须以进程检测为准。
        deadline = time.time() + STARTUP_WAIT_TIMEOUT
        running = 0
        while True:
            running = _sysmaintain_count(ssh)
            if running > 0 or time.time() >= deadline:
                break
            time.sleep(POLL_INTERVAL_SECONDS)
        if running <= 0:
            _log(f"  [{ip}] 等待 {STARTUP_WAIT_TIMEOUT}s 仍未检测到 sysMaintain 进程，"
                 f"请检查设备端启动脚本")
            return False
        _log(f"  [{ip}] 检测到 sysMaintain 进程 {running} 个")

        # 4. 验证修改结果（配置写入 + 进程存活都通过才算成功）
        out, err, status = exec_ssh(ssh, f"grep 'NOCOMMTIME' {SYSMAINTAIN_INI}",
                                    timeout=60, encoding="GB2312")
        if f"NOCOMMTIME = {seconds}" not in out:
            _log(f"  [{ip}] 验证失败，当前内容：{out or '(无输出)'}，错误: {err}")
            return False
        _log(f"  [{ip}] 验证成功：{out}")
        return True
    except Exception as e:
        _log(f"  [{ip}] 处理失败：{e}")
        return False
    finally:
        if ssh:
            ssh.close()


def clean_device_exception_logs(device):
    """清理单台设备的 Exception* 日志文件（复用采集端同一条 find 命令查路径），返回是否成功"""
    ip = device["ip"]
    user = device["username"]
    pwd = device["password"]
    port = device.get("port", 22)

    ssh = None
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, port=port, username=user, password=pwd, timeout=15)

        files = exec_ssh_output_auto(ssh, ShellCommands.EXCEPTION_FIND)
        paths = [ln.strip() for ln in (files or "").splitlines() if ln.strip()]
        if not paths:
            _log(f"[{ip}] 未发现 Exception 日志，无需清理")
            return True
        for path in paths:
            exec_ssh(ssh, f"rm -f '{path}'")
        _log(f"[{ip}] 已清理 {len(paths)} 个 Exception 日志文件")
        return True
    except Exception as e:
        _log(f"[{ip}] 清理 Exception 日志失败：{e}")
        return False
    finally:
        if ssh:
            ssh.close()


def _run_parallel(devices, workers, func, *args):
    """对多台设备并发执行 func(device, ...)，并发度取 min(设备数, workers)，返回成功台数"""
    ok = 0
    with ThreadPoolExecutor(max_workers=min(len(devices), workers)) as pool:
        futures = {pool.submit(func, device, *args): device for device in devices}
        for future in as_completed(futures):
            device = futures[future]
            try:
                if future.result():
                    ok += 1
            except Exception as e:
                _log(f"[{device['ip']}] 执行异常：{e}")
    return ok


def main(argv=None):
    _force_utf8_output()
    parser = argparse.ArgumentParser(description="前置操作：NOCOMMTIME 规整 / Exception 日志清理")
    parser.add_argument("--ops", default=OPS_NOCOMM,
                        help="要执行的操作，逗号分隔：nocommtime / clear（默认 nocommtime）")
    parser.add_argument("--seconds", type=int, default=NOCOMMTIME_VALUE,
                        help=f"NOCOMMTIME 目标秒数（默认 {NOCOMMTIME_VALUE}）")
    args = parser.parse_args(argv)

    ops = [item.strip() for item in str(args.ops).split(",") if item.strip()]
    unknown = [item for item in ops if item not in (OPS_NOCOMM, OPS_CLEAR)]
    if not ops or unknown:
        _log(f"--ops 取值无效：{args.ops!r}，可用：{OPS_NOCOMM},{OPS_CLEAR}")
        return 2
    if OPS_NOCOMM in ops and args.seconds <= 0:
        _log(f"--seconds 必须是正整数，当前：{args.seconds}")
        return 2

    try:
        config = load_config()
    except Exception as e:
        _log(f"读取 config.json 失败：{e}")
        return 2

    devices = config.get("devices", [])
    if not devices:
        _log("config.json 中没有设备配置")
        return 2

    concurrency = get_concurrency(config)
    do_clear = OPS_CLEAR in ops
    do_nocomm = OPS_NOCOMM in ops
    _log(f"共 {len(devices)} 台设备，开始前置操作"
         f"（Exception 日志清理：{'是' if do_clear else '否'}，"
         f"NOCOMMTIME 规整：{'是，' + str(args.seconds) + ' 秒' if do_nocomm else '否'}）")
    if do_clear and do_nocomm:
        _log("执行顺序：先清理 Exception 日志，再规整 NOCOMMTIME（规整会重启应用并产生新日志）")
    if do_nocomm:
        _log(f"规整为多台设备并发执行（并发数 {min(len(devices), concurrency)}），"
             f"sysMaintain 启动后按进程就绪判定（无固定等待），日志实时输出，请耐心等待")
    _log()

    # 先清日志再规整：规整会重启应用并产生新的 Exception/业务日志，清理放在前面才不会误删
    if do_clear:
        _log(f"开始 Exception 日志清理（{len(devices)} 台设备，并发数 {min(len(devices), concurrency)}）...")
        ok = _run_parallel(devices, concurrency, clean_device_exception_logs)
        _log(f"Exception 日志清理完成：成功 {ok} 台 / 失败 {len(devices) - ok} 台")
        _log()

    if do_nocomm:
        _log(f"开始 NOCOMMTIME 规整 = {args.seconds} 秒（{len(devices)} 台设备，并发数 {min(len(devices), concurrency)}）...")
        ok = _run_parallel(devices, concurrency, process_device, args.seconds)
        _log(f"NOCOMMTIME 规整完成：成功 {ok} 台 / 失败 {len(devices) - ok} 台")
        _log()

    _log("全部设备前置操作完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
