import sqlite3
import paramiko
import time
import datetime
import os
import random
import socket
import threading
import shutil
import signal
import sys
import atexit
import traceback
import logging
from datetime import datetime
from typing import Dict, Optional
from app.analysis import MSG_LOG_MISSING, RESTART_BOOT_GAP_SECONDS
from app.config import (MEM_USAGE_THRESHOLD_DEFAULT, get_collect_interval_minutes,
                       get_concurrency, get_disk_usage_threshold,
                       get_log_download_interval_hours, get_mem_push_limit,
                       get_mem_usage_threshold, get_total_rounds,
                       load_config, update_config)
from app.iputil import normalize_ip
from app.notify import get_webhook_url, send_wecom_text, take_mem_push_quota
from app.paths import (DB_DIR, DEVICE_LOG_DIR, HISTORY_DIR, RUN_LOG_DIR, STOP_FLAG_FILE,
                       device_cmd_log_file, run_log_file)
from app.remote.shells import ShellCommands
from app.sql.sqls import COLLECT_FAIL, COLLECT_OK, DB_SCHEMA_VERSION, DatabaseOperations
from app.ssh_utils import exec_ssh as _exec_ssh_raw
from app.ssh_utils import exec_ssh_output_auto, prewarm_codecs
from app.storage.log_download import LogDownloader
from app.storage.disk_cleaner import clean_old_logs_when_disk_full

# 抑制 paramiko 的 "Success for unrequested channel" 等通道泄漏警告
# 这是 SSH 服务器在未请求的通道上发送 MOTD/banner 导致的，不影响数据采集
logging.getLogger("paramiko.transport").setLevel(logging.WARNING)

# 全局退出标志，用于优雅停止所有线程
SHUTDOWN_FLAG = threading.Event()

# SSH 连接失败后的重试间隔（秒）：1~2 秒随机抖动。原先是固定 30 秒，
# 网络故障时多台设备会把整轮采集拖长 1~2 分钟，且同一时刻集中重连会加剧拥塞
SSH_RETRY_JITTER_SECONDS = (1.0, 2.0)

# 运行日志写入器与当前句柄（句柄需可随时关闭，否则无法删除/移动 log 目录）
_log_file = None

# GUI「停止」写入的标志文件：让本脚本自己走收尾逻辑（关闭 run.log 等）
# STOP_FLAG_FILE 由 paths.py 提供（BASE_DIR/run.stop）

# 设备侧命令统一由 app/remote/shells.py 的 ShellCommands 提供（与 SQL 集中管理同一思路）

# 运行期配置与采集组件：在入口函数里经 _init_runtime() 初始化，
# 不在 import 时读配置/建线程，保证 `import run` 无副作用、可测试
apps = []
devices = []
collect_interval = 0
total_rounds = 0
history_rounds = 0
ssh_max_retry = 0
zip_log_path = ""
disk_usage_threshold = 0
log_downloader: Optional[LogDownloader] = None

# 总内存占用越限阈值（%）：配置项 mem_usage_threshold，与 ana.py / app/analysis.py 同一口径
mem_usage_threshold = MEM_USAGE_THRESHOLD_DEFAULT

# 压缩日志下载周期（秒）与下一次投递的墙钟时刻（time.monotonic 基准）。
# 原先用「轮次 × 间隔 % 10800」推算，间隔不能整除 3 小时就永远不下载，
# 且单轮耗时会让它与真实时间越跑越偏；改为按墙钟累计。
log_download_interval_sec = 0
next_log_download_at = 0.0


def _init_runtime():
    """读取配置并构造日志下载器（幂等：已初始化则直接返回）"""
    global apps, devices, collect_interval, total_rounds, history_rounds
    global ssh_max_retry, zip_log_path, disk_usage_threshold
    global log_downloader, log_download_interval_sec, mem_usage_threshold
    if log_downloader is not None:
        return

    # 加载配置（统一走 config.py，使用绝对路径，不依赖当前工作目录）
    config = load_config()
    apps = config["apps"]
    devices = config["devices"]
    # 采集不允许设备 IP 重复（界面已校验，这里再兜底防手改 config.json）
    device_ips = [normalize_ip(d["ip"]) for d in devices]
    if len(device_ips) != len(set(device_ips)):
        dup = sorted({ip for ip in device_ips if device_ips.count(ip) > 1})
        raise SystemExit(f"设备 IP 存在重复：{dup}，请在配置中修正后再采集")
    # 采集间隔 1~60 分钟（配置/界面均已限制，这里再兜底防手改 config.json 越界）。
    # 实测单轮采集约 6~7 秒（42 个 APP、9 条远端命令），1 分钟间隔有约 10% 占空比；
    # 注意轮次是「采完再休眠 collect_interval」，即实际周期 ≈ 间隔 + 单轮耗时。
    interval_min = get_collect_interval_minutes(config)
    if interval_min != config.get("collect_interval_min"):
        print(f"警告：采集间隔超出 1~60 分钟范围，已按 {interval_min} 分钟执行")
    collect_interval = interval_min * 60
    total_rounds = get_total_rounds(config)
    history_rounds = config["history_rounds"]
    ssh_max_retry = config["ssh_max_retry"]
    # 设备日志存放路径固定为 data/device_log_files，不再作为配置项
    zip_log_path = DEVICE_LOG_DIR
    disk_usage_threshold = get_disk_usage_threshold(config)
    # 压缩日志下载周期：界面按小时配置（1~24，默认 3），这里换成秒
    log_download_interval_hours = get_log_download_interval_hours(config)
    log_download_interval_sec = log_download_interval_hours * 3600
    print(f"压缩日志下载周期：每 {log_download_interval_hours} 小时一次")
    # 总内存越限阈值：告警推送与分析结论共用（界面可改，1~99）
    mem_usage_threshold = get_mem_usage_threshold(config)
    print(f"总内存越限阈值：{mem_usage_threshold}%")

    # 日志压缩下载器（有界并发，具体逻辑见 log_download.py；并发数由 config 的 concurrency 控制）
    log_downloader = LogDownloader(
        zip_log_path=zip_log_path,
        concurrency=get_concurrency(config),
        shutdown_flag=SHUTDOWN_FLAG
    )


# 检查历史轮次不能大于总轮次
def round_check():
    if history_rounds > total_rounds:
        print("历史轮次不能大于总轮次!")
        exit(1)


# 每次启动备份历史数据
def move_and_rename_folders(source_folders, target_root_dir):
    """
    将多个文件夹剪切到目标目录，并重命名为 '原名_时间戳' 格式

    :param source_folders: 源文件夹路径列表 (list of str)
    :param target_root_dir: 目标根目录路径 (str)
    """
    # 1. 确保目标根目录存在，如果不存在则创建
    if not os.path.exists(target_root_dir):
        os.makedirs(target_root_dir)
        print(f"已创建目标目录: {target_root_dir}")

    # 获取当前时间戳，格式例如: 20260522_202258
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    for src_path in source_folders:
        # 检查源文件夹是否存在
        if not os.path.exists(src_path):
            # print(f"警告: 源文件夹不存在，跳过 -> {src_path}")
            continue

        if not os.path.isdir(src_path):
            # print(f"警告: 路径不是文件夹，跳过 -> {src_path}")
            continue

        # 2. 获取原文件夹名称
        original_name = os.path.basename(src_path)

        # 3. 构建新文件夹名称 (原名 + 时间戳)
        # 例如: "ProjectA" -> "ProjectA_20260522_202258"
        new_folder_name = f"{original_name}_{timestamp}"

        # 4. 构建完整的目标路径
        dst_path = os.path.join(target_root_dir, new_folder_name)

        try:
            # 5. 执行剪切移动操作
            # shutil.move 会自动处理目录的移动
            shutil.move(src_path, dst_path)
            # print(f"成功移动并重命名: \n  原路径: {src_path} \n  新路径: {dst_path}")

        except Exception as e:
            print(f"移动失败: {src_path}, 错误信息: {e}")


# 启动前清空历史数据库
def clean_old_databases():
    db_dir = DB_DIR
    if os.path.exists(db_dir):
        shutil.rmtree(db_dir)
    os.makedirs(db_dir, exist_ok=True)

    # 只清空工具自身日志（data/log）；设备日志压缩包在 data/device_log_files，不受影响
    run_log_dir = RUN_LOG_DIR
    if os.path.exists(run_log_dir):
        shutil.rmtree(run_log_dir)
    os.makedirs(run_log_dir, exist_ok=True)


# 初始化设备数据库（APP表 + CPU总表 + MEM总表 + 磁盘总表 + 负载总表）
def init_device_db(ip, force=False):
    """建表建索引，返回库文件路径。

    库里的 PRAGMA user_version 与 DB_SCHEMA_VERSION 相等时直接返回（快速路径），
    不再跑一遍 DDL——建表建索引需要写锁，会和 web/分析/界面读库排队。
    force=True 时忽略版本号强制重建（表被删、库被替换后的自愈路径）。
    """
    db_name = os.path.join(DB_DIR, f"{ip}_data.db")
    conn = sqlite3.connect(db_name, check_same_thread=False)
    # 启用 WAL 模式，提升多线程并发写入性能，避免 database is locked
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    cursor = conn.cursor()
    if not force:
        try:
            schema_version = cursor.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error:
            schema_version = 0
        if schema_version == DB_SCHEMA_VERSION:
            conn.close()
            return db_name
    # 1. APP监控总表
    cursor.execute(DatabaseOperations.CREATE_APP_MONITOR)
    # 2. 总CPU数据表
    cursor.execute(DatabaseOperations.CREATE_CPU_TOTAL)
    # 3. 总内存数据表
    cursor.execute(DatabaseOperations.CREATE_MEM_TOTAL)
    # 4. 总负载数据表
    cursor.execute(DatabaseOperations.CREATE_LOAD_TOTAL)
    # 5. 总磁盘占用表
    cursor.execute(DatabaseOperations.CREATE_DISK_TOTAL)
    # 6. 终端运行时间表
    cursor.execute(DatabaseOperations.CREATE_UPTIME)
    # 7. 设备问题记录表（dbCenter 超时 / exceptionlog 等，基本数据采集之后写入）
    cursor.execute(DatabaseOperations.CREATE_DEVICE_ISSUE)
    # 8. 容器监控表（原先进 container.log，现每轮入库）
    cursor.execute(DatabaseOperations.CREATE_CONTAINER_MONITOR)
    # 9. 采集状态表（0 成功 / 1 失败，用于后续筛数据时排除采集失败的行）
    cursor.execute(DatabaseOperations.CREATE_COLLECT_STATUS)
    # 核心索引：app_name + start_time 复合索引
    cursor.execute(DatabaseOperations.CREATE_IDX_APP_MONITOR_APP_TIME)
    # 可选：collect_time索引
    cursor.execute(DatabaseOperations.CREATE_IDX_MEM_TOTAL_TIME)
    cursor.execute(DatabaseOperations.CREATE_IDX_APP_MONITOR_TYPE_TIME_LOG)
    cursor.execute(DatabaseOperations.CREATE_IDX_DISK_TOTAL_SEQ_COLLECT)
    cursor.execute(DatabaseOperations.CREATE_IDX_MEM_TOTAL_AVAILABLE)
    cursor.execute(DatabaseOperations.CREATE_IDX_DEVICE_ISSUE_IP_TIME)
    cursor.execute(DatabaseOperations.CREATE_IDX_CONTAINER_MONITOR_PID_TIME)
    cursor.execute(DatabaseOperations.CREATE_IDX_COLLECT_STATUS_ROUND)
    # 记录结构版本：下次启动走快速路径
    cursor.execute(f"PRAGMA user_version={DB_SCHEMA_VERSION}")

    conn.commit()
    conn.close()
    return db_name


def ensure_all_device_dbs(device_list):
    """采集开始前给所有设备建一次库（每轮不再重复建表建索引）。

    必须在「重新监控」的清理/备份动作之后调用，否则刚建好的库会被一起删掉。
    单台设备失败只打印警告并跳过，不阻断整场采集（与该设备线程内的隔离粒度一致）。
    """
    os.makedirs(DB_DIR, exist_ok=True)
    failed = []
    for dev in device_list:
        ip = dev["ip"]
        try:
            init_device_db(ip)
        except sqlite3.Error as e:
            print(f"[{ip}] 数据库初始化失败，本轮跳过：{e}")
            failed.append(ip)
    if failed:
        print(f"警告：{len(failed)} 台设备数据库初始化失败：{', '.join(failed)}")
    return failed


def device_db_ready(db_name, ip):
    """采集前校验库结构是否还在（库被手删/被替换时兜底重建一次）。

    只做一次轻量读查询：表存在就会立刻返回，开销远小于 9 条远端命令。
    """
    try:
        conn = sqlite3.connect(db_name)
        try:
            conn.execute("SELECT 1 FROM app_monitor LIMIT 1")
        finally:
            conn.close()
        return db_name
    except sqlite3.Error:
        print(f"[{ip}] 数据库结构缺失，已自动重建")
        return init_device_db(ip, force=True)


# ==================== 采集状态（collect_status 表）====================
# 列名与状态位一一对应，取值见 app/sql/sqls.py：0 = 采集成功，1 = 采集失败
COLLECT_STATUS_KEYS = (
    "uptime_status", "ps_status", "top_status", "size_status", "mem_status",
    "disk_status", "pidstat_status", "exception_status", "timeout_status",
)

# 状态位 → 中文说明，用于 fail_reason 里拼出"本轮哪些项没采到"
COLLECT_STATUS_LABELS = {
    "uptime_status": "系统运行时长",
    "ps_status": "APP进程",
    "top_status": "CPU/Load/容器",
    "size_status": "APP日志大小",
    "mem_status": "总内存",
    "disk_status": "磁盘",
    "pidstat_status": "僵尸进程检查",
    "exception_status": "Exception日志",
    "timeout_status": "dbCenter超时日志",
}


def new_collect_status():
    """新建一份采集状态，全部预置为失败。

    采用"默认失败、成功才置 0"的写法：采集中途抛异常时，尚未执行到的采集项
    会保持 1，不会出现"根本没跑却被记成成功"的假象。
    """
    status: Dict[str, object] = {key: COLLECT_FAIL for key in COLLECT_STATUS_KEYS}
    status["connected_status"] = COLLECT_FAIL
    status["fail_reason"] = ""
    return status


def mark_status(status, key, ok):
    """标记某个采集项成功/失败；失败时把该项名称追加到 fail_reason"""
    status[key] = COLLECT_OK if ok else COLLECT_FAIL
    if not ok:
        label = str(COLLECT_STATUS_LABELS.get(key, key))
        reason = str(status.get("fail_reason") or "")
        if label not in reason:
            status["fail_reason"] = f"{reason}; {label}" if reason else label


def save_collect_status(ip, db_name, round_num, collect_time, status):
    """把本轮采集状态写进 collect_status（独立连接，不影响本轮已提交的数据）

    round 上有唯一索引 + INSERT OR REPLACE：同一轮重复采（人工回退轮次）时覆盖旧记录，
    不会留下两行互相矛盾的状态。
    """
    try:
        conn = sqlite3.connect(db_name, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            # 兜底：老库可能还没升级到含该表的结构版本
            conn.execute(DatabaseOperations.CREATE_COLLECT_STATUS)
            conn.execute(DatabaseOperations.CREATE_IDX_COLLECT_STATUS_ROUND)
            conn.execute(DatabaseOperations.INSERT_COLLECT_STATUS, (
                round_num, collect_time, status["connected_status"],
                *(status[key] for key in COLLECT_STATUS_KEYS),
                status["fail_reason"] or None,
            ))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"[{ip}] 采集状态写入失败（round={round_num}）：{e}")


# 采集场景当前正在处理的设备 IP（每台设备一个线程，用 thread local 隔离）
_DEVICE_CTX = threading.local()


def _set_current_device_ip(ip):
    """标记当前线程正在采集的设备，供命令日志选择 data/log/<IP>/ 目录"""
    _DEVICE_CTX.ip = ip


# SSH命令执行（采集场景：只要输出文本，失败返回空串；统一实现见 app/ssh_utils.py）
def exec_ssh(ssh, cmd, encoding="utf-8"):
    """执行采集命令，并把命令与原始输出写入 data/log/<设备IP>/cmd_YYYYMMDD.log

    返回值语义与 exec_ssh_output 保持一致：失败或 stderr 非空时返回空串。
    """
    started = time.time()
    out, err, status = _exec_ssh_raw(ssh, cmd, timeout=20, encoding=encoding)
    _write_device_cmd_log(cmd, out, err, status, time.time() - started)
    return out if out and not err else ""


# 解析设备运行时长
def parse_uptime(uptime):
    try:
        # 保留分钟的小数部分：原先 int() 截断到整分钟，反推启动时刻会有 ±60s 误差，
        # 相邻两轮误差叠加后会超过重启判定阈值，造成误报
        return round(float(uptime) / 60, 2)
    except Exception:
        return ""


# 解析总CPU字符串
# 【彻底修复】按空格拆分解析CPU字符串，100%不会出现所有值相同的问题
def parse_cpu_total(cpu_str):
    try:
        # 按空格分割成列表，过滤空字符串
        parts = list(filter(None, cpu_str.strip().split()))
        usr = float(parts[parts.index("usr") - 1].replace('%', ''))
        sys = float(parts[parts.index("sys") - 1].replace('%', ''))
        nic = float(parts[parts.index("nic") - 1].replace('%', ''))
        idle = float(parts[parts.index("idle") - 1].replace('%', ''))
        io = float(parts[parts.index("io") - 1].replace('%', ''))
        irq = float(parts[parts.index("irq") - 1].replace('%', ''))
        sirq = float(parts[parts.index("sirq") - 1].replace('%', ''))
        return usr, sys, nic, idle, io, irq, sirq
    except Exception as e:
        print(f"CPU解析失败: {e}, 原始数据: {cpu_str}")
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0


# 内存解析：按空格分割取值
def parse_mem_total(mem_str):
    try:
        parts = list(filter(None, mem_str.split()))  # 按空格分割并过滤空值
        # Mem: [0] total[1] used[2] free[3] shared[4] buff_cache[5] available[6]
        total = int(parts[1])
        used = int(parts[2])
        free = int(parts[3])
        shared = int(parts[4])
        buff_cache = int(parts[5])
        available = int(parts[6])
        return total, used, free, shared, buff_cache, available
    except Exception as e:
        print(f"MEM解析失败: {e}, 原始数据: {mem_str}")
        return 0, 0, 0, 0, 0, 0


def parse_load_total(load_str):
    try:
        parts = list(filter(None, load_str.split()))
        one_min = float(parts[2])
        five_min = float(parts[3])
        fifteen_min = float(parts[4])
        task_num = str(parts[5])
        recently_process = int(parts[6])
        return one_min, five_min, fifteen_min, task_num, recently_process
    except Exception as e:
        print(f"MEM解析失败: {e}, 原始数据: {load_str}")
        return 0.0, 0.0, 0.0, "", 0


# 磁盘解析：逐行按空格解析
def parse_disk_total(collect_time, round_num, disk_str):
    disk_data = []
    try:
        parts = disk_str.split("\n")
        for idx, line in enumerate(parts):
            # 按任意空白字符分割（处理多空格/制表符）
            part = line.split()
            if len(part) < 6:
                continue
            # 解析字段（对应df -h输出列）
            disk_data.append({
                "collect_time": collect_time,
                "round": round_num,
                "sequence_number": idx,
                "filesystem": part[0],
                "size": part[1],
                "used": part[2],
                "avail": part[3],
                "use_persent": part[4][:-1],
                "mounted_on": part[5]
            })
        return disk_data
    except Exception as e:
        print(f"MEM解析失败: {e}, 原始数据: {disk_str}")
        return []


def val_format_int(ssh_val):
    val = ssh_val.split("|", 1)[1].strip()
    val_res = int(val) if val else None
    print(f"{val} -> {val_res}")
    return val_res


# 设备问题记录入库辅助函数
def _insert_device_issue(cursor, ip, collect_time, round_num, issue_type, issue_data):
    cursor.execute(DatabaseOperations.INSERT_DEVICE_ISSUE,
                   (ip, collect_time, round_num, issue_type, issue_data))


# 采集 pidstat：统计僵尸/不可中断进程，原文入库（每轮一条）
def collect_pidstat(ssh, cursor, ip, collect_time, round_num):
    data = exec_ssh_output_auto(ssh, ShellCommands.PIDSTAT)
    _insert_device_issue(cursor, ip, collect_time, round_num, "pidstat", data)


# 采集 exceptionlog：对每个 Exception* 文件取最新若干行，按「路径 + 内容」拼接入库（每轮一条）
def collect_exception_log(ssh, cursor, ip, collect_time, round_num):
    data = exec_ssh_output_auto(ssh, ShellCommands.EXCEPTION_TAIL_RAW)
    _insert_device_issue(cursor, ip, collect_time, round_num, "exceptionlog", data)


# 采集 dbCenter timeout 超时数据：把检测命令的原文输出入库（每轮一条）
def collect_dbcenter_timeout(ssh, cursor, ip, collect_time, round_num):
    file_check = exec_ssh(ssh, ShellCommands.timeout_file_exists())
    if "NOT_FOUND" in file_check:
        # 存与 stat.log 相同的一句提示，单独分析据此显示一样的结论
        timeout_data = MSG_LOG_MISSING.format(path=ShellCommands.TIMEOUT_LOG)
    else:
        # 取匹配关键字的最近若干行（最新在上），原文整体作为一条记录存储。
        # timeout.log 编码可能是 UTF-8 或 GB2312，用自动探测解码，避免中文乱码
        timeout_data = exec_ssh_output_auto(ssh, ShellCommands.timeout_tail())
    _insert_device_issue(cursor, ip, collect_time, round_num, "dbcentertimeout", timeout_data)


# ===================== 批量采集 APP 数据 =====================
def parse_runtime(etime_val):
    """把 ps etime 字符串解析为 (original_runtime, runtime 秒数)，保持原逻辑"""
    original_runtime = etime_val if etime_val else None
    runtime = ""
    if original_runtime:
        if ":" in original_runtime:
            parts = str(original_runtime).split(":")
            runtime = int(parts[0]) * 60 + int(parts[1])
        elif "h" in original_runtime:
            parts = str(original_runtime).split("h")
            runtime = int(parts[0]) * 60 * 60 + int(parts[1]) * 60
        elif "d" in original_runtime:
            parts = str(original_runtime).split("d")
            runtime = int(parts[0]) * 24 * 60 * 60 + int(parts[1]) * 60 * 60
    return original_runtime, runtime


def _parse_batch_app_basic(text):
    """解析批量 APP 基础信息，返回 {app_name: {pid, etime, vmrss, fd}}"""
    result = {}
    for line in (text or "").splitlines():
        parts = line.split("|")
        if len(parts) < 6 or parts[0] != "APP":
            continue
        result[parts[1]] = {
            "pid": parts[2],
            "etime": parts[3],
            "vmrss": parts[4],
            "fd": parts[5],
        }
    return result


def _parse_batch_app_size(text):
    """解析批量日志大小，返回 {app_name: {run_log_size, log_log_size}}"""
    result = {}
    for line in (text or "").splitlines():
        parts = line.split("|")
        if len(parts) < 4 or parts[0] != "SIZE":
            continue
        result[parts[1]] = {
            "run_log_size": parts[2],
            "log_log_size": parts[3],
        }
    return result


def _recheck_missing_app_pids(ssh, cursor, app_names, app_basic, attempts=2):
    """对批量 ps 里没取到 pid 的 APP 单独复查，返回补全后的 app_basic。

    设备忙时 pidof 偶尔会漏掉个别 APP（批量输出中该行 pid 为空），只凭一轮
    就判「APP 未启动」会误报（192.168.81.114 的 comMonitor 出现过一次）。
    这里只复查“历史上曾经有 pid”的 APP（设备上根本没装的不探测），
    最多再补查 attempts 次（连同批量那次共 3 次）。
    """
    if not app_basic:
        return app_basic
    missing = [name for name in app_names if not (app_basic.get(name) or {}).get("pid")]
    if not missing:
        return app_basic
    try:
        cursor.execute(DatabaseOperations.QUERY_APP_EVER_HAD_PID)
        ever_pid = {row[0] for row in cursor.fetchall() if row[1]}
    except sqlite3.Error:
        return app_basic
    for name in missing:
        if name not in ever_pid:
            continue
        for idx in range(attempts):
            info = _parse_batch_app_basic(
                exec_ssh(ssh, ShellCommands.batch_app_basic([name]))).get(name)
            if info and info.get("pid"):
                app_basic[name] = info
                print(f"[APP复查] {name} 第 {idx + 1} 次补查取到 pid={info['pid']}")
                break
    return app_basic


def parse_top_output(top_text, pid_set):
    """解析一次 top 输出：返回 (总CPU行, Load行, {pid: cpu})"""
    cpu_line = None
    load_line = None
    pid_cpu = {}
    for line in (top_text or "").splitlines():
        if line.startswith("CPU"):
            cpu_line = line
        elif line.startswith("Load"):
            load_line = line
        else:
            parts = line.split()
            if len(parts) >= 8 and parts[0] in pid_set:
                pid_cpu[parts[0]] = parts[7]  # 第 8 列（与旧逻辑 $8 一致）
    return cpu_line, load_line, pid_cpu


def parse_container_processes(top_text):
    """从 top 输出解析容器进程（命令行含 appm_docker）的采样行

    top 列顺序（现场设备实测，共 9 列）：
        PID PPID USER STAT RES %MEM SHR %CPU COMMAND
    即第 1 列 pid、第 5 列常驻内存 KB、第 6 列内存占比、第 8 列 %CPU、第 9 列命令行。
    %CPU 与 APP 采集取同一列（见 parse_top_output），保证口径一致。
    解析失败的数值记 None，不影响该行入库。
    """
    rows = []
    for line in (top_text or "").splitlines():
        if "appm_docker" not in line or "grep" in line:
            continue
        parts = line.split()
        if len(parts) < 9:
            continue
        try:
            cpu = round(float(parts[7]), 1)
        except (TypeError, ValueError):
            cpu = None
        try:
            mem_kb = int(float(parts[4]))
        except (TypeError, ValueError):
            mem_kb = None
        try:
            mem_persent = round(float(parts[5]), 1)
        except (TypeError, ValueError):
            mem_persent = None
        rows.append({
            "pid": parts[0],
            "name": parts[8],
            "cpu": cpu,
            "mem_kb": mem_kb,
            "mem_persent": mem_persent,
        })
    return rows


def _is_permanent_ssh_error(exc):
    """是否为重试也无法恢复的永久错误（认证失败 / 主机密钥不符 / 地址或参数非法）。

    这类错误直接跳过本轮；超时、连接重置、banner 读取失败等瞬时错误才继续重试。
    """
    return isinstance(exc, (
        paramiko.AuthenticationException,                  # 密码/密钥错误、认证方式不支持
        paramiko.BadHostKeyException,                      # 主机密钥与已知记录不一致
        paramiko.ssh_exception.PasswordRequiredException,  # 私钥需要口令
        socket.gaierror,                                   # 主机名解析失败
        ValueError,                                        # 端口等参数非法
    ))


# 采集单台设备
def collect_device(device, round_num, download_logs=False):
    """采一台设备一轮的数据。

    download_logs 由 run_collect_round 按墙钟周期统一决定（不是每台设备各自判断），
    保证同一次下载覆盖全部设备，也不会多台线程重复触发。
    """
    ip = device["ip"]
    _set_current_device_ip(ip)
    user = device["username"]
    pwd = device["password"]
    port = device["port"]
    collect_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 建库建索引已在启动时统一做过，这里只做一次结构校验（库被删/被换时自愈）
    db_name = device_db_ready(os.path.join(DB_DIR, f"{ip}_data.db"), ip)

    # SSH重连
    ssh = None
    for retry in range(ssh_max_retry):
        try:
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(ip, port=port, username=user, password=pwd, timeout=15)
            break
        except Exception as e:
            print(f"[{ip}] SSH连接失败 {retry + 1}/{ssh_max_retry}：{e}")
            ssh = None
            if _is_permanent_ssh_error(e):
                print(f"[{ip}] 认证或配置类错误，重试无法恢复，跳过本轮")
                break
            if retry < ssh_max_retry - 1:
                time.sleep(random.uniform(*SSH_RETRY_JITTER_SECONDS))
    if not ssh:
        print(f"[{ip}] SSH最终失败，跳过本轮")
        # 本轮采集失败也要留痕：connected_status=1，其余采集项保持预置的 1（失败）
        failed_status = new_collect_status()
        failed_status["fail_reason"] = "SSH连接失败"
        save_collect_status(ip, db_name, round_num, collect_time, failed_status)
        return

    # 连接成功后再刷新采集时间：uptime 紧接其后读取，用它反推启动时刻才不会把
    # SSH 重试耗时算成“设备晚启动”（曾导致多台设备误报整机重启）
    collect_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    status = new_collect_status()
    status["connected_status"] = COLLECT_OK     # 设备已连上，下面逐项记录采集结果
    conn = sqlite3.connect(db_name, check_same_thread=False)
    try:
        # synchronous 是连接级参数，init_device_db 里设的不会带到这个连接上。
        # 不设就是默认 FULL，每次 commit 都要 fsync 一次 WAL（实测比 NORMAL 慢 5 倍左右）。
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        cursor = conn.cursor()
        # ================== 采集系统启动时间 ==================
        uptime_all_raw = exec_ssh(ssh, ShellCommands.UPTIME)
        mark_status(status, "uptime_status", bool(uptime_all_raw))
        uptime = parse_uptime(uptime_all_raw)
        cursor.execute(DatabaseOperations.INSERT_UPTIME, (collect_time, round_num, uptime))
        conn.commit()
        # ================== 采集APP数据（批量：3 次命令 + 1 次 top）==================
        # 1) 一次拿所有 APP 的 pid / 运行时 / 内存 / fd
        app_names = [app["name"] for app in apps]
        app_basic_raw = exec_ssh(ssh, ShellCommands.batch_app_basic(app_names))
        mark_status(status, "ps_status", bool(app_basic_raw))
        app_basic = _parse_batch_app_basic(app_basic_raw)
        # 批量结果里缺 pid 的 APP 再单独补查，避免一次 pidof 抖动被当成“APP 未启动”
        app_basic = _recheck_missing_app_pids(ssh, cursor, app_names, app_basic)

        # 2) 一次 top：同时拿所有 APP 的 CPU、总 CPU / Load、容器进程
        top_raw = exec_ssh(ssh, ShellCommands.TOP)
        mark_status(status, "top_status", bool(top_raw))
        pid_set = {info["pid"] for info in app_basic.values() if info["pid"]}
        cpu_line, load_line, pid_cpu = parse_top_output(top_raw, pid_set)

        # 3) 一次拿所有 APP 的日志大小
        app_size_raw = exec_ssh(ssh, ShellCommands.batch_app_size(app_names))
        mark_status(status, "size_status", bool(app_size_raw))
        app_size = _parse_batch_app_size(app_size_raw)

        # 4) 逐 APP 组装入库（字段语义与原逐 APP 采集保持一致）
        for app in apps:
            app_name = app["name"]
            app_type = app["type"]
            info = app_basic.get(app_name, {})
            pid = info.get("pid", "")
            if pid:
                vmrss_kb = int(info["vmrss"]) if info.get("vmrss") else None
                fd_cnt = int(info["fd"]) if info.get("fd") else None
                original_runtime, runtime = parse_runtime(info.get("etime"))
                cpu_val = pid_cpu.get(pid)
                cpu = round(float(cpu_val), 1) if cpu_val else None
            else:
                vmrss_kb = ""
                fd_cnt = ""
                original_runtime = ""
                runtime = ""
                cpu = ""
            size = app_size.get(app_name)
            if size is not None:
                run_log_size = int(size["run_log_size"]) if size.get("run_log_size") else None
                log_log_size = int(size["log_log_size"]) if size.get("log_log_size") else None
            else:
                run_log_size = ""
                log_log_size = ""
            cursor.execute(DatabaseOperations.INSERT_APP_MONITOR,
                           (app_name, app_type, round_num, collect_time, pid, cpu, vmrss_kb, fd_cnt, run_log_size, log_log_size, original_runtime,
                            runtime))
        # 按块提交：整批 app 只 commit 一次（数据是批量采完才入库的，逐行提交没有额外的耐久性收益）
        conn.commit()

        # ================== 采集总CPU、总LOAD并入库（复用上面那次 top）==================
        if cpu_line:
            usr, sys, nic, idle, io, irq, sirq = parse_cpu_total(cpu_line)
            cursor.execute(DatabaseOperations.INSERT_CPU_TOTAL, (collect_time, round_num, usr, sys, nic, idle, io, irq, sirq))
        if load_line:
            one_min, five_min, fifteen_min, task_num, recently_process = parse_load_total(load_line)
            cursor.execute(DatabaseOperations.INSERT_LOAD_TOTAL,
                           (collect_time, round_num, one_min, five_min, fifteen_min, task_num, recently_process))
        conn.commit()

        # ================== 采集总内存并入库 ==================
        mem_all_raw = exec_ssh(ssh, ShellCommands.MEM_TOTAL)
        mark_status(status, "mem_status", bool(mem_all_raw))
        total, used, free, shared, buff_cache, available = parse_mem_total(mem_all_raw)
        cursor.execute(DatabaseOperations.INSERT_MEM_TOTAL, (collect_time, round_num, total, used, free, shared, buff_cache, available))
        conn.commit()

        # ================== 采集磁盘数据并入库 ==================
        disk_all_raw = exec_ssh(ssh, ShellCommands.DISK_TOTAL)
        mark_status(status, "disk_status", bool(disk_all_raw))
        disk_list = parse_disk_total(collect_time, round_num, disk_all_raw)
        for idx, dk in enumerate(disk_list):
            cursor.execute(DatabaseOperations.INSERT_DISK_TOTAL, (
                dk["collect_time"], dk["round"], idx, dk["filesystem"], dk["size"], dk["used"], dk["avail"], dk["use_persent"],
                dk["mounted_on"]))
        # 按块提交：整批磁盘行只 commit 一次
        conn.commit()

        # ================== 容器数据入库（复用上面那次 top 输出）==================
        # 容器数据只写 container_monitor 表，不产生任何日志文件；
        # 历史上的 data/log/<ip>/container.log 已废弃，分析（全部/单独）统一走数据库
        for c in parse_container_processes(top_raw):
            cursor.execute(DatabaseOperations.INSERT_CONTAINER_MONITOR,
                           (round_num, collect_time, c["pid"], c["name"],
                            c["cpu"], c["mem_kb"], c["mem_persent"]))
        conn.commit()

        # ================== 设备问题采集（基本数据采集之后）==================
        # 1) pidstat：僵尸/不可中断进程检测
        #    这三项命令"输出为空"是合法结果（没有僵尸/没有异常日志/没有超时记录），
        #    所以状态只看调用是否抛异常，不能拿输出内容判断
        try:
            collect_pidstat(ssh, cursor, ip, collect_time, round_num)
            conn.commit()
            mark_status(status, "pidstat_status", True)
        except Exception as e:
            mark_status(status, "pidstat_status", False)
            print(f"[{ip}] pidstat 采集失败：{e}")

        # 2) exceptionlog：查找 /data/app、/log/app 下的 Exception* 文件
        try:
            collect_exception_log(ssh, cursor, ip, collect_time, round_num)
            conn.commit()
            mark_status(status, "exception_status", True)
        except Exception as e:
            mark_status(status, "exception_status", False)
            print(f"[{ip}] exceptionlog 采集失败：{e}")

        # 3) dbCenter timeout：检测 /run/log/dbCenter/timeout.log 中的超时记录
        try:
            collect_dbcenter_timeout(ssh, cursor, ip, collect_time, round_num)
            conn.commit()
            mark_status(status, "timeout_status", True)
        except Exception as e:
            mark_status(status, "timeout_status", False)
            print(f"[{ip}] dbCenter 超时采集失败：{e}")

    except Exception as e:
        print(f"[{ip}] 采集异常：{e}")
        traceback.print_exc()
    finally:
        # ====== 优先关闭数据库连接，确保数据完整写入 ======
        conn.close()
        # ====== 记录本轮采集状态（独立连接，0 成功 / 1 失败）======
        save_collect_status(ip, db_name, round_num, collect_time, status)
        # ====== 日志压缩下载（投递到有界并发任务队列，不阻塞主采集） ======
        if download_logs and ssh and log_downloader is not None:
            log_downloader.enqueue(ip, user, pwd, port)
        ssh.close()


def reset_log_download_schedule():
    """采集开始时重排首次下载时刻：第一次投递发生在一个完整周期之后"""
    global next_log_download_at
    if log_download_interval_sec > 0:
        next_log_download_at = time.monotonic() + log_download_interval_sec
    else:
        next_log_download_at = 0.0


def log_download_due():
    """本轮是否该投递压缩日志下载（按墙钟累计，与轮次、采集间隔解耦）

    原先用 ``(轮次 × 采集间隔) % 10800`` 推算，间隔不能整除 3 小时就永远不下载，
    且每轮还有几秒开销，长时间运行会越跑越偏。改用单调时钟排期后，
    任何采集间隔都能按真实时间触发。
    """
    global next_log_download_at
    if log_download_interval_sec <= 0 or next_log_download_at <= 0:
        return False
    now = time.monotonic()
    if now < next_log_download_at:
        return False
    next_log_download_at += log_download_interval_sec
    if next_log_download_at <= now:
        # 落后超过一个周期（例如机器休眠过）：从现在重新排期，避免连续多轮重复下载
        next_log_download_at = now + log_download_interval_sec
    return True


# 多线程采集
def run_collect_round(round_num):
    """启动所有设备采集线程，轮询等待完成，支持 Ctrl+C 立即中断"""
    # 开线程前预热 idna 编码器：打包态下多线程首次建连会竞态报 unknown encoding: idna
    prewarm_codecs()
    # 下载与否在开线程前统一判定一次，让同一轮的所有设备共用同一个结论
    download_logs = log_download_due()
    if download_logs:
        print(f"[日志下载] 到达下载周期（{log_download_interval_sec // 3600} 小时），"
              f"本轮为全部设备投递压缩日志")
    threads = []
    for dev in devices:
        t = threading.Thread(target=collect_device, args=(dev, round_num, download_logs),
                             daemon=True)
        t.start()
        threads.append((t, dev["ip"]))

    # 用短间隔轮询 join，一旦收到退出信号立即跳过等待
    for t, ip in threads:
        while t.is_alive() and not stop_requested():
            t.join(timeout=1)  # 每秒检查一次退出标志
        if t.is_alive():
            print(f"[{ip}] 采集线程被中断，本轮跳过该设备")

# 说明：总内存占用越限阈值（%）来自配置项 mem_usage_threshold（默认 85，见 _init_runtime），
# 与 ana.py / app/analysis.py 的分析结论共用同一口径。


def _round_app_ps_ok(cursor, round_num):
    """本轮 APP 进程采集（ps/pidof）是否成功。

    本轮采集失败时库里所有 APP 的 pid 都是空的，据此判断"APP 未启动"会满屏误报。
    老库没有 collect_status 表/记录时按"成功"处理——宁可少判一类，不要误报。
    """
    try:
        cursor.execute(DatabaseOperations.QUERY_COLLECT_STATUS_BY_ROUND, (round_num,))
        row = cursor.fetchone()
    except sqlite3.Error:
        return True
    if row is None:
        return True
    return row["ps_status"] == COLLECT_OK and row["connected_status"] == COLLECT_OK


def push_round_alerts(round_num):
    """本轮全部设备采集入库后（日志备份下载完成前）从数据库取数做企业微信告警推送。

    1. 总内存占用越限（> 配置项 mem_usage_threshold，默认 85%）：
       设备IP：【采集时间】内存越限，当前总占用X%！
       （额度按设备独立计数：每台设备每天最多 mem_push_daily_limit 次，过日清零）
    2. 整机重启（启动时刻较上一采样明显后移，且落在本次采样区间内）：
       设备IP：【重启时间】整机重启！
    3. APP 未启动（上一轮有 pid、本轮没有）：
       设备IP：【采集时间】app名称未启动！
       判定顺序：
       - 该 APP 在全部采集轮次里从未出现过 pid：设备上没有这个 APP，直接忽略；
       - 上一轮无 pid：不推（本轮起来算"启动"，不是"重启"；两轮都没有更不推）；
       - 上下两轮都有 pid：交给下面的 APP 重启判断；
       - 上一轮有 pid、本轮无 pid：推未启动。
       以下情况整段跳过：
       - 只采到 1 轮数据（没有"上一轮"可比）；
       - 本轮整机重启（APP 会随整机一起拉起，逐条推只会刷屏）；
       - 本轮 APP 进程采集失败（ps 失败/设备没连上，pid 全员为空 ≠ 全员未启动）。
    4. APP 重启（pid 变化或 run_time 回退）：
       设备IP：【重启时间】app名称重启！
       本轮该设备有整机重启时不推 APP 重启（整机重启必然带动全部 APP 重启，避免重复告警）

    四类告警整合为同一条消息推送（超长按换行符边界拆成多条）；无告警则不推送，
    推送失败只记日志不影响采集。
    """
    # 未配置 webhook 时不启用消息推送（不取数、不占用额度）
    if not get_webhook_url():
        print("[告警推送] 未配置 webhook_url，消息推送未启用")
        return
    try:
        mem_push_limit = get_mem_push_limit(load_config())
    except Exception:
        mem_push_limit = get_mem_push_limit({})
    mem_lines, restart_lines, stopped_lines, app_lines = [], [], [], []
    for dev in devices:
        ip = dev["ip"]
        db_name = os.path.join(DB_DIR, f"{ip}_data.db")
        if not os.path.exists(db_name):
            continue
        conn = None
        try:
            conn = sqlite3.connect(db_name)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            # 1. 当前轮次总内存占用是否越限
            cursor.execute(DatabaseOperations.QUERY_ROUND_MEM_OVER, (round_num,))
            row = cursor.fetchone()
            if row and row["used"] is not None and row["used"] > mem_usage_threshold:
                if take_mem_push_quota(ip):
                    mem_lines.append(
                        f"{ip}：【{row['collect_time']}】内存越限，当前总占用{row['used']:g}%！")
                else:
                    print(f"[{ip}] 总内存越限今日推送已达上限"
                          f"（每设备每天最多 {mem_push_limit} 次），本轮跳过该类告警")
            # 2. 当前轮次是否发生整机重启
            cursor.execute(DatabaseOperations.QUERY_ROUND_RESTART_POINTS,
                           (round_num, RESTART_BOOT_GAP_SECONDS))
            machine_restarts = cursor.fetchall()
            for row in machine_restarts:
                restart_lines.append(f"{ip}：【{row['restart_time']}】整机重启！")
            # 3. 当前轮次 APP 未启动（判定顺序：先看历史上有没有 pid → 再看上下两轮）
            #    本轮 APP 进程采集失败（ps 命令挂了/设备没连上）时整段跳过：
            #    命令失败会让所有 APP 都没有 pid，据此判"未启动"就是满屏误报
            if round_num > 1 and not machine_restarts and _round_app_ps_ok(cursor, round_num):
                cursor.execute(DatabaseOperations.QUERY_ROUND_COLLECT_TIME, (round_num,))
                round_row = cursor.fetchone()
                # 本轮该设备没有任何 APP 记录时也不做判断
                round_time = round_row["collect_time"] if round_row else None
                if round_time:
                    cursor.execute(DatabaseOperations.QUERY_ROUND_APP_PID_STATE, (round_num,))
                    cur_state = {r["app_name"]: r for r in cursor.fetchall()}
                    cursor.execute(DatabaseOperations.QUERY_ROUND_APP_PID_STATE, (round_num - 1,))
                    prev_state = {r["app_name"]: r for r in cursor.fetchall()}
                    cursor.execute(DatabaseOperations.QUERY_APP_EVER_HAD_PID)
                    ever_pid = {r["app_name"]: r["ever_pid"] for r in cursor.fetchall()}
                    for app_name, prev in prev_state.items():
                        # 规则1：全部轮次都没有 pid → 设备上没有这个 APP，暂时忽略
                        if not ever_pid.get(app_name):
                            continue
                        # 规则4：上一轮无 pid、本轮有 pid → 不推重启
                        #       （停得久了再起来，重启时间点已经没有排查价值）
                        # 规则5：上一轮无 pid、本轮也无 pid → 什么都不推
                        if not prev["has_pid"]:
                            continue
                        cur = cur_state.get(app_name)
                        # 规则3：上下两轮都有 pid → 交给下面的 APP 重启判断
                        if cur is not None and cur["has_pid"]:
                            continue
                        # 规则2：上一轮有 pid、本轮没有 → 推 APP 未启动
                        app_time = (cur["collect_time"] if cur else round_time) or round_time
                        stopped_lines.append(f"{ip}：【{app_time}】{app_name}未启动！")
            # 4. 当前轮次 APP 重启（本轮整机重启时跳过：APP 必然全部跟着重启）
            if not machine_restarts:
                cursor.execute(DatabaseOperations.QUERY_ROUND_APP_RESTARTS, (round_num,))
                for row in cursor.fetchall():
                    app_lines.append(
                        f"{ip}：【{row['app_start_time'] or row['collect_time']}】"
                        f"{row['app_name']}重启！")
        except Exception as e:
            print(f"[{ip}] 告警推送取数失败：{e}")
        finally:
            if conn:
                conn.close()

    lines = mem_lines + restart_lines + stopped_lines + app_lines
    if not lines:
        return
    print(f"[告警推送] 第 {round_num} 轮检测到 {len(lines)} 条告警，推送企业微信群：")
    # 推送内容逐条落 run_YYYYMMDD.log，事后能按日志回溯当天到底推了什么
    for line in lines:
        print(f"[告警推送]   {line}")
    sent = send_wecom_text("\n".join(lines))
    print(f"[告警推送] 第 {round_num} 轮推送{'成功' if sent else '失败'}")


# 采集完成后统计每个APP的限制内存（单位MB），并打印为dict结构
def print_mem_limit():
    for dev in devices:
        ip = dev["ip"]
        db_name = os.path.join(DB_DIR, f"{ip}_data.db")
        if not os.path.exists(db_name):
            print(f"[{ip}] 数据库不存在，跳过")
            continue
        try:
            conn = sqlite3.connect(db_name)
            cursor = conn.cursor()
            cursor.execute(DatabaseOperations.QUERY_MEM_LIMIT_BY_DEV)
            rows = cursor.fetchall()
            result = {app_name: f"{mem_mb:.2f}" for app_name, mem_mb in rows}
            conn.close()
            print(f"[{ip}] 各APP限制内存(MB): {result}")
        except Exception as e:
            print(f"[{ip}] 查询限制内存失败：{e}")

def _timestamp_prefix():
    """生成日志行前缀：当前时间"""
    return datetime.now().strftime("[%Y-%m-%d %H:%M:%S] ")


class _LineState:
    """共享行首状态：保证 stdout / stderr 交错输出时，时间戳只加在真正的行首"""

    def __init__(self):
        self.lock = threading.RLock()
        self.at_line_start = True
        self.suppress_prefix = False


# 全局共享状态，控制台与 run.log 使用同一份，避免多线程下前缀错乱
_OUTPUT_STATE = _LineState()


def timed_input(prompt=""):
    """交互式输入：提示语不加时间前缀，输入结束后恢复行首状态"""
    _OUTPUT_STATE.suppress_prefix = True
    try:
        sys.stdout.write(prompt)
        sys.stdout.flush()
    finally:
        _OUTPUT_STATE.suppress_prefix = False
    try:
        return input()
    finally:
        with _OUTPUT_STATE.lock:
            _OUTPUT_STATE.at_line_start = True


class _Tee:
    """输出流：同时写入控制台与日志文件，并为每一行自动加上当前时间前缀"""

    def __init__(self, *streams, state=None):
        self._streams = streams
        self._state = state if state is not None else _LineState()

    def _add_timestamp(self, data):
        """按行拆分后为处于行首的片段补上时间戳"""
        state = self._state
        if state.suppress_prefix:
            return data

        segments = data.split("\n")
        buf = []
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            # 数据以换行结尾：末尾空片段不产出内容，行首状态已由上一片段置位
            if is_last and seg == "":
                break
            if seg == "":
                buf.append("\n")
            else:
                prefix = _timestamp_prefix() if state.at_line_start else ""
                tail = "" if is_last else "\n"
                buf.append(prefix + seg + tail)
            state.at_line_start = not is_last
        return "".join(buf)

    def write(self, data):
        if not data:
            return 0
        with self._state.lock:
            text = self._add_timestamp(data)
            for stream in self._streams:
                if stream is None:
                    continue
                try:
                    stream.write(text)
                    stream.flush()
                except Exception:
                    pass
        return len(data)

    def flush(self):
        with self._state.lock:
            for stream in self._streams:
                if stream is None:
                    continue
                try:
                    stream.flush()
                except Exception:
                    pass

    def isatty(self):
        return False


class _DateRollingLog:
    """按日期滚动的运行日志：写入前检查日期，跨天自动切到 run_YYYYMMDD.log。

    采集可能连续跑几天，只在启动时定一次文件名会让日志全部堆在启动那天的文件里，
    所以把"选文件"放在写入时做（比较一次日期字符串，开销可忽略）。
    """

    def __init__(self, path_factory=run_log_file):
        self._path_factory = path_factory
        self._day = None
        self._file = None
        self._lock = threading.RLock()

    @property
    def path(self):
        """当前应写入的文件路径"""
        return self._path_factory()

    def _open_for_today(self):
        day = datetime.now().strftime("%Y%m%d")
        if self._file is not None and self._day == day:
            return
        self._close_quietly()
        path = self._path_factory()
        log_dir = os.path.dirname(path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        self._file = open(path, "a", encoding="utf-8", buffering=1)
        self._day = day
        self._file.write(f"\n===== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} "
                         f"日志开始（{os.path.basename(path)}） =====\n")

    def write(self, text):
        with self._lock:
            try:
                self._open_for_today()
                if self._file is not None:
                    self._file.write(text)
            except Exception:
                pass
        return len(text)

    def flush(self):
        with self._lock:
            if self._file is not None:
                try:
                    self._file.flush()
                except Exception:
                    pass

    def close(self):
        with self._lock:
            self._close_quietly()

    def _close_quietly(self):
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            except Exception:
                pass
            self._file = None


# ===================== 设备命令日志 =====================
# 采集期间在设备上执行的每条命令及其原始输出，按设备 IP 分目录、按日期分文件：
#   data/log/192.168.81.104/cmd_20261204.log
_CMD_LOG_WRITERS = {}
_CMD_LOG_WRITERS_LOCK = threading.Lock()


def _device_cmd_writer(ip):
    """取（或创建）某台设备的命令日志写入器；每个 IP 一个 _DateRollingLog 实例"""
    with _CMD_LOG_WRITERS_LOCK:
        writer = _CMD_LOG_WRITERS.get(ip)
        if writer is None:
            writer = _DateRollingLog(lambda: device_cmd_log_file(ip))
            _CMD_LOG_WRITERS[ip] = writer
        return writer


def _write_device_cmd_log(cmd, out, err, status, elapsed):
    """把一条采集命令及其原始输出追加到该设备的日志文件。

    当前线程没有标记设备（非采集场景）时不写；任何写失败都静默跳过，绝不影响采集。
    """
    ip = getattr(_DEVICE_CTX, "ip", "")
    if not ip:
        return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = (
        f"\n[{ts}] 命令: {cmd}\n"
        f"[{ts}] 状态: {status}  耗时: {elapsed:.2f}s\n"
        f"[{ts}] 输出:\n{out if out else '（空）'}\n"
    )
    if err:
        text += f"[{ts}] 错误:\n{err}\n"
    try:
        _device_cmd_writer(ip).write(text)
    except Exception:
        pass


def close_device_cmd_logs():
    """关闭全部设备命令日志句柄（进程退出时调用）"""
    with _CMD_LOG_WRITERS_LOCK:
        for writer in _CMD_LOG_WRITERS.values():
            writer.close()
        _CMD_LOG_WRITERS.clear()


def close_run_log():
    """关闭运行日志并还原标准输出

    必须先还原 sys.stdout/stderr 再关闭文件，否则之后的 print 会写入已关闭的文件。
    """
    global _log_file
    if _log_file is None:
        return
    try:
        _log_file.flush()
    except Exception:
        pass
    sys.stdout = sys.__stdout__
    sys.stderr = sys.__stderr__
    try:
        _log_file.close()
    except Exception:
        pass
    _log_file = None


def reopen_run_log(mark="", log_path=None):
    """（重新）打开运行日志并恢复重定向；mark 用于写分隔行，便于区分不同阶段

    日志按日期命名（run_YYYYMMDD.log）。log_path 只在测试等特殊场景下指定固定文件，
    正常留空即按当天日期自动选文件，跨天由 _DateRollingLog 自动切换。
    """
    global _log_file
    close_run_log()

    path_factory = (lambda: log_path) if log_path else run_log_file
    # 残留检测：当天文件已存在且非空，说明上次没正常收尾（断电/强杀）
    today_path = path_factory()
    leftover = os.path.exists(today_path) and os.path.getsize(today_path) > 0

    writer = _DateRollingLog(path_factory)
    _log_file = writer
    sys.stdout = _Tee(sys.__stdout__, writer, state=_OUTPUT_STATE)
    sys.stderr = _Tee(sys.__stderr__, writer, state=_OUTPUT_STATE)
    if mark:
        writer.write(f"\n===== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {mark} =====\n")
    if leftover:
        print(f"[提示] 当天日志已存在，本次输出将追加到 {os.path.basename(today_path)}")


def setup_run_log(log_path=None):
    """初始化日志：窗口输出同步写入 log/run_YYYYMMDD.log（均带时间前缀）"""
    reopen_run_log("启动 run.py", log_path)


# 进程正常/异常退出时都关闭日志文件句柄
atexit.register(close_run_log)
atexit.register(close_device_cmd_logs)


def stop_requested():
    """是否已请求停止：退出标志，或 GUI 写入的停止标志文件"""
    if SHUTDOWN_FLAG.is_set():
        return True
    if os.path.exists(STOP_FLAG_FILE):
        SHUTDOWN_FLAG.set()
        return True
    return False


def run():
    """主采集入口函数：支持全新启动 / 接续历史采集两种模式"""

    # 最先初始化日志：窗口输出同步写入 log/run.log
    # （进程退出时由 atexit 关闭句柄，异常场景也不会占用 log 目录）
    setup_run_log()

    # 运行期才加载配置、构造采集组件（import 阶段无副作用）
    _init_runtime()

    # 清理上一次可能残留的停止标志，避免新任务一开始就被判定为停止
    if os.path.exists(STOP_FLAG_FILE):
        try:
            os.remove(STOP_FLAG_FILE)
        except Exception:
            pass

    # 0. 注册信号处理，Ctrl+C 优雅退出
    def _graceful_shutdown(signum, frame):
        print("\n收到退出信号，正在停止采集...")
        SHUTDOWN_FLAG.set()

    signal.signal(signal.SIGINT, _graceful_shutdown)
    signal.signal(signal.SIGTERM, _graceful_shutdown)
    if hasattr(signal, "SIGBREAK"):  # Windows：GUI 停止/任务结束通知
        signal.signal(signal.SIGBREAK, _graceful_shutdown)

    # 1. 获取并校验用户输入
    # restart_tag = ""
    try:
        restart_tag = timed_input("重新监控(0)or接续监控(1)：").strip()
        while restart_tag not in ("0", "1"):
            if stop_requested():
                print("已取消")
                return
            restart_tag = timed_input("输入错误！请输入 0(重新) 或 1(接续)：").strip()
    except (KeyboardInterrupt, EOFError):
        print("\n已取消")
        return

    # 2. 根据选择区分初始化动作、计算起始轮次
    if restart_tag == "0":
        # 全新启动：归档历史文件、清理旧库，从第1轮开始
        try:
            backup_tag = timed_input("是否备份历史数据？（1备份、0不备份）：").strip()
            while backup_tag not in ("0", "1"):
                if stop_requested():
                    print("已取消")
                    return
                backup_tag = timed_input("输入错误！请输入（1备份、0不备份）：").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n已取消")
            return
        start_round = 1
        print(f"开始全新监控，共{total_rounds}轮，每{collect_interval // 60}分钟一次")
        # run.log 此时处于打开状态，Windows 下无法删除或移动，必须先关闭句柄
        close_run_log()
        try:
            if backup_tag == "1":
                move_and_rename_folders([DB_DIR, RUN_LOG_DIR], HISTORY_DIR)
            clean_old_databases()
        finally:
            # 无论备份/清理成功与否，都要恢复日志，否则后续输出全部丢失
            reopen_run_log("全新监控：日志已恢复")
    else:
        # 接续模式：无初始化清理，从历史下一轮开始
        # 接续监控需校验历史轮次不能大于总轮次（重新监控从第 1 轮重新记录，无需校验）
        round_check()
        start_round = history_rounds + 1
        print(f"接续历史监控，共{total_rounds}轮，当前从第{start_round}轮开始，每{collect_interval // 60}分钟一次")

    # 3. 一次性建好各设备库（建表 + 7 个索引）。
    #    必须放在上面的备份/清理之后，否则新建的库会被一起删掉；
    #    之后的每轮采集只做一次结构校验，不再重复跑 DDL（避免与 web/分析抢写锁）。
    ensure_all_device_dbs(devices)

    # 4. 采集前先清理各设备上残留的压缩包，防止上次被中断时留下的压缩日志残留
    if log_downloader is not None:
        log_downloader.cleanup_remote_archives(devices)

    # 5. 公共采集循环（消除重复代码）
    execute_collect_task(start_round)

    print("所有采集任务完成")

    # 采集完成后打印各APP限制内存（MB）
    # print_mem_limit()


def execute_collect_task(start_round: int):
    """
    通用采集执行逻辑
    :param start_round: 采集起始轮次
    """
    # 幂等初始化：经由 run() 进入时已完成，单独调用时在此补上
    _init_runtime()

    # 边界保护：起始轮超过总轮则直接结束
    if start_round > total_rounds:
        print("当前历史轮次已等于/超过总采集轮数，无需执行采集")
        return

    # 首次压缩日志下载排在一个完整周期之后（而不是第 1 轮就下载）
    reset_log_download_schedule()

    # 循环执行每一轮采集
    for current_round in range(start_round, total_rounds + 1):
        if stop_requested():
            print("已停止采集")
            break

        print(f"===== 当前执行第 {current_round}/{total_rounds} 轮采集 =====")
        run_collect_round(current_round)
        # 全部设备采集入库后、日志备份下载完成前，取数判断并推送企业微信告警
        push_round_alerts(current_round)
        # 采集完成后才更新配置文件，防止崩溃导致轮次记录错乱
        update_config(history_rounds=current_round)
        clean_old_logs_when_disk_full(zip_log_path, disk_usage_threshold)
        # 非最后一轮才休眠等待下一次采集
        if current_round < total_rounds and not stop_requested():
            # 分段休眠，每秒检查一次退出请求，避免停止后还要等完整个 interval
            for _ in range(collect_interval):
                if stop_requested():
                    break
                time.sleep(1)


# 主循环
if __name__ == "__main__":
    run()
