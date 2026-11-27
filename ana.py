#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Author : 小魔王
import argparse
import sqlite3
import os
import paramiko
import pandas as pd
from app.config import (get_container_cpu_threshold, get_cpu_threshold,
                        get_device_disk_full_rounds, get_device_disk_growth_threshold,
                        get_device_disk_usage_threshold, get_mem_diff_threshold,
                        get_mem_usage_threshold, load_config)
from app.paths import DB_DIR as DB_ROOT, RUN_LOG_DIR, ensure_dir
from app.remote.shells import ShellCommands
from app.sql.sqls import DatabaseOperations
from app.ssh_utils import exec_ssh_output_auto
# 与「单独分析」（GUI 点击设备）共用同一套判定规则、提示语与统计实现，避免两处口径漂移
from app.analysis import (LEAD_EXCEPTION, LEAD_TIMEOUT, LEAD_ZOMBIE, MSG_LOG_MISSING,
                          MSG_NO_ISSUE, TITLE_CONTAINER, TITLE_EXCEPTION, TITLE_TIMEOUT,
                          TITLE_ZOMBIE, container_section_lines, device_stat_lines)

# 运行期配置：在 main() 里经 _init_config() 加载。
# 不在 import 阶段读配置——配置缺失/损坏时子进程会在 import 时就抛栈，
# GUI 日志窗口只剩 traceback；改为入口里判空并给出可读提示。
apps = []
devices = []
cpu_threshold = 10
mem_diff_threshold = 1
# 总内存占用越限阈值（%）：与告警推送共用配置项 mem_usage_threshold
mem_threshold = 85
# 容器 CPU 越限阈值：独立配置项，与 APP 的 cpu_warning_threshold 互不影响
container_cpu_threshold = 10
# 设备磁盘分析口径：总磁盘使用率越限（%）、始终消耗增长判定（%）、连续满盘轮数
disk_usage_threshold = 90
disk_growth_threshold = 5
disk_full_rounds = 2

# 数据源目录：默认当前 db，启动时可通过 --db-dir 切换为历史库
DB_DIR = DB_ROOT


# 统计结果日志文件
STAT_LOG_FILE = os.path.join(RUN_LOG_DIR, "stat.log")


def _init_config():
    """加载 config.json 并填充运行期参数；失败时返回可读的错误提示（成功返回 None）"""
    global apps, devices, cpu_threshold, mem_diff_threshold, mem_threshold
    global container_cpu_threshold, disk_usage_threshold, disk_growth_threshold
    global disk_full_rounds
    try:
        config = load_config()
        # 先全部读进局部变量，避免配置缺键时只赋值了一半
        loaded_apps = config["apps"]
        loaded_devices = config["devices"]
        loaded_cpu = get_cpu_threshold(config)
    except (OSError, ValueError, KeyError) as e:
        return f"读取配置失败：{e}"
    apps = loaded_apps
    devices = loaded_devices
    cpu_threshold = loaded_cpu
    mem_diff_threshold = get_mem_diff_threshold(config)
    mem_threshold = get_mem_usage_threshold(config)
    container_cpu_threshold = get_container_cpu_threshold(config)
    disk_usage_threshold = get_device_disk_usage_threshold(config)
    disk_growth_threshold = get_device_disk_growth_threshold(config)
    disk_full_rounds = get_device_disk_full_rounds(config)
    return None


# 实时检测命令统一由 app/remote/shells.py 提供，与 run.py 采集共用同一份定义


def clean_stat_log():
    ensure_dir(RUN_LOG_DIR)
    # 打印绝对路径，方便在多个 data 目录下定位生成位置
    print(f"stat.log 生成目录：{os.path.dirname(os.path.abspath(STAT_LOG_FILE))}")
    with open(STAT_LOG_FILE, "w", encoding="utf-8"):
        pass


def write_stat_log(msg):
    ensure_dir(RUN_LOG_DIR)
    with open(STAT_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{msg}\n")


def connect_db(db_file_path):
    """
    根据 IP 获取对应的 SQLite 数据库连接，
    并自动设置 row_factory 为 sqlite3.Row。
    """
    db_path = db_file_path
    if not os.path.exists(db_path):
        print(f"警告: 数据库文件不存在 -> {db_path}")  # 修复原代码字符串格式化错误
    # 上下文管理器封装，外部调用时用 with 自动关闭
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def get_app_stats(ip, db_dir=None):
    """单台设备的统计结论写入 stat.log（统计实现与「单独分析」共用 device_stat_lines）

    db_dir 留空表示当前 db 目录；用 --db-dir 切历史库时由 main 传入。
    """
    db_dir = db_dir or DB_DIR
    db_path = os.path.join(db_dir, f"{ip}_data.db")
    # 库文件缺失时直接跳过：sqlite3.connect 会自动建出空库，随后所有查询都会
    # 报 "no such table"，既看不到有效结果，还会在数据源目录里留下无用文件
    if not os.path.exists(db_path):
        print(f"警告: 数据库文件不存在，跳过分析 -> {db_path}")
        return None

    def _write(line):
        # 原先每台设备段落结束时用 write_stat_log("\n") 多留一个空行；
        # 共享实现用空字符串表示“段末空行”，这里还原成同样的落盘字节
        write_stat_log(line if line else "\n")

    device_stat_lines(
        ip, apps, cpu_threshold, mem_diff_threshold, _write,
        prefix=f"{ip}  ",
        db_dir=db_dir,
        error_sink=lambda msg: print(msg),
        progress=lambda rounds, limit: print(
            f"{ip}  已监控轮次：{rounds}  CPU越限记录基准：{limit} 次"),
        mem_threshold=mem_threshold,
        disk_usage_threshold=disk_usage_threshold,
        disk_growth_threshold=disk_growth_threshold,
        disk_full_rounds=disk_full_rounds,
    )
    return None


def build_memory_pivot(db_dir=None):
    """汇总所有设备各 APP 的最大内存占用，生成一张跨设备透视表

    返回 (表格文本, 纳入的设备数, 无库/无数据的设备列表)。
    所有设备合成一张表（行=APP，列=设备），便于整块复制到 Excel；
    原来的做法是每台设备单独透视一次，表里只有一列，24 台设备就是 24 张表。
    """
    db_dir = db_dir or DB_DIR
    frames = []
    missing = []
    for device in devices:
        ip = device["ip"]
        db_path = os.path.join(db_dir, f"{ip}_data.db")
        if not os.path.exists(db_path):
            # 缺库时不 connect，避免误建空库
            missing.append(ip)
            continue
        conn = connect_db(db_path)
        try:
            df = pd.read_sql_query(DatabaseOperations.QUERY_AVG_MEM_BY_DEV, conn)
        finally:
            conn.close()
        if df.empty:
            missing.append(ip)
            continue
        df["ip"] = ip
        frames.append(df)

    if not frames:
        return "", 0, missing

    all_df = pd.concat(frames, ignore_index=True)
    pivot = all_df.pivot_table(index="app_name", columns="ip", values="max_mem", aggfunc="max")
    # 列按设备配置顺序排，方便和左侧设备列表对照
    order = [d["ip"] for d in devices if d["ip"] in pivot.columns]
    pivot = pivot.reindex(columns=order).fillna(0)
    return pivot.to_string(float_format="%.0f"), len(frames), missing


def print_memory_pivot(db_dir=None):
    """打印跨设备内存透视表（全部分析的最后一步）"""
    table, used, missing = build_memory_pivot(db_dir)
    print(f"\n===== 各设备 APP 最大内存占用（KB，共 {used} 台设备）=====")
    print(table if table else "未读取到有效数据，透视表为空")
    if missing:
        print(f"以下 {len(missing)} 台设备无数据库或数据为空，未纳入透视表：{', '.join(missing)}")


# ============ 实时检测：每台设备只建一次 SSH 连接，三项检测共用一个连接 ============
# 原先僵尸进程 / Exception 日志 / dbCenter timeout 各扫一遍全设备列表，
# 等于每台设备要建 3 次 SSH；改为“连上终端后把三项一次跑完，再去下一台”。
# stat.log 的落盘顺序仍保持原样：僵尸进程段 → 异常日志段 → 数据中心超时段，
# 所以单台设备的三组结果先在内存里攒着，全部设备跑完再按段写出。

def _zombie_lines(ssh, ip):
    """僵尸进程检测结果 -> stat.log 行列表"""
    lines = []
    pidstat_out = exec_ssh_output_auto(ssh, ShellCommands.PIDSTAT)
    if pidstat_out and pidstat_out.strip():
        lines.append(f"{TITLE_ZOMBIE} [{ip}] {LEAD_ZOMBIE}")
        for ln in pidstat_out.splitlines():
            if ln.strip():
                lines.append(f"{TITLE_ZOMBIE}     >> {ln.strip()}")
    else:
        lines.append(f"{TITLE_ZOMBIE} [{ip}] {MSG_NO_ISSUE}")
    return lines


def _exception_lines(ssh, ip):
    """Exception 日志检测结果（每个文件最新若干行）-> stat.log 行列表"""
    lines = []
    exception_out = exec_ssh_output_auto(ssh, ShellCommands.EXCEPTION_TAIL_MARKED)
    if not (exception_out and exception_out.strip()):
        lines.append(f"{TITLE_EXCEPTION} [{ip}] {MSG_NO_ISSUE}")
        return lines

    lines.append(f"{TITLE_EXCEPTION} [{ip}] {LEAD_EXCEPTION}")
    items = [ln.strip() for ln in exception_out.splitlines() if ln.strip()]
    for idx, ln in enumerate(items):
        is_path = ln.startswith("*****") and ln.endswith("*****")
        if is_path:
            # 文件路径行：左右加 * 提高辨识度
            lines.append(f"{TITLE_EXCEPTION} {ln}")
        else:
            lines.append(f"{TITLE_EXCEPTION}     >> {ln}")
        # 每个文件内容输出完（下一行是路径行或已到结尾）后额外加一个空行
        if not is_path and (
            idx + 1 >= len(items)
            or (items[idx + 1].startswith("*****") and items[idx + 1].endswith("*****"))
        ):
            lines.append("")
    return lines


def _timeout_lines(ssh, ip):
    """dbCenter timeout.log 检测结果 -> stat.log 行列表"""
    lines = []
    # 先判断文件是否存在
    file_check = exec_ssh_output_auto(ssh, ShellCommands.timeout_file_exists())
    if "NOT_FOUND" in file_check:
        lines.append(f"{TITLE_TIMEOUT} [{ip}] "
                     + MSG_LOG_MISSING.format(path=ShellCommands.TIMEOUT_LOG))
        return lines

    # 检测文件中是否包含关键字
    check_result = exec_ssh_output_auto(ssh, ShellCommands.timeout_count())
    try:
        count = int(check_result.strip().splitlines()[-1]) if check_result else 0
    except ValueError:
        count = 0

    if count > 0:
        lines.append(f"{TITLE_TIMEOUT} [{ip}] "
                     + LEAD_TIMEOUT.format(keyword=ShellCommands.TIMEOUT_KEYWORD, count=count))
        # 打印包含关键字的最近若干行，并按倒序（最新的在上）输出，方便定位。
        # 行数与采集端共用 TIMEOUT_TAIL_LINES，避免报告与 Web 显示不一致
        tail = exec_ssh_output_auto(ssh, ShellCommands.timeout_tail())
        for line in tail.splitlines():
            if line.strip():
                lines.append(f"{TITLE_TIMEOUT}     >> {line}")
    else:
        lines.append(f"{TITLE_TIMEOUT} [{ip}] {MSG_NO_ISSUE}")
    return lines


# 三项检测：(生成日志行的函数, stat.log 段标题)
DEVICE_CHECKS = (
    (_zombie_lines, TITLE_ZOMBIE),
    (_exception_lines, TITLE_EXCEPTION),
    (_timeout_lines, TITLE_TIMEOUT),
)


def collect_device_checks(device):
    """单台设备：一次 SSH 连接内跑完三项检测

    返回 (僵尸进程行, 异常日志行, timeout 行)。连接失败时三项都记失败行；
    某一项在已连接的会话里出错，只影响该项，与原先各自建连时的表现一致。
    """
    ip = device["ip"]
    user = device["username"]
    pwd = device["password"]
    port = device.get("port", 22)

    ssh = paramiko.SSHClient()
    try:
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, port=port, username=user, password=pwd, timeout=15)
    except Exception as e:
        msg = f"连接或检测失败：{e}"
        try:
            ssh.close()
        except Exception:
            pass
        return tuple([f"{prefix} [{ip}] {msg}"] for _, prefix in DEVICE_CHECKS)

    try:
        results = []
        for func, prefix in DEVICE_CHECKS:
            try:
                results.append(func(ssh, ip))
            except Exception as e:
                results.append([f"{prefix} [{ip}] 连接或检测失败：{e}"])
        return tuple(results)
    finally:
        try:
            ssh.close()
        except Exception:
            pass


# ============ 容器 CPU 越限（读数据库统计，stat.log 里排在僵尸进程段之前）============

def write_container_section(lines):
    """按僵尸进程段的格式写出容器 CPU 段（标题取自 analysis.py，与单独分析一致）"""
    if not devices:
        write_stat_log(f"{TITLE_CONTAINER} config.json 中没有设备配置")
        return
    write_stat_log(f"{TITLE_CONTAINER} 共 {len(devices)} 台设备，开始检测...")
    for line in lines:
        write_stat_log(line)
    write_stat_log(f"{TITLE_CONTAINER} 全部设备检测完成\n")


def check_remote_issues():
    """逐台设备检测僵尸进程 / Exception 日志 / dbCenter timeout，结果写入 stat.log

    连接次数：每台设备 1 次（原先是 3 次），24 台设备从 72 次降到 24 次。
    """
    if not devices:
        for _, prefix in DEVICE_CHECKS:
            write_stat_log(f"{prefix} config.json 中没有设备配置")
        return

    blocks = [[] for _ in DEVICE_CHECKS]
    total = len(devices)
    for idx, device in enumerate(devices, start=1):
        for bucket, lines in zip(blocks, collect_device_checks(device)):
            bucket.extend(lines)
        # 结果最后统一落盘，这里打印进度，避免界面长时间无输出看起来像卡住
        print(f"[实时检测] {idx}/{total} 台设备已完成：{device['ip']}")

    for (_, prefix), lines in zip(DEVICE_CHECKS, blocks):
        write_stat_log(f"{prefix} 共 {len(devices)} 台设备，开始检测...")
        for line in lines:
            write_stat_log(line)
        write_stat_log(f"{prefix} 全部设备检测完成\n")


def main():
    """统计入口：清空 stat.log 后逐台设备汇总指标，并实时检测问题（不走数据库）"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-dir", default=None,
                        help="数据源目录，留空表示当前 db，可指定 history 下的历史库")
    parser.add_argument("--no-pivot", action="store_true",
                        help="跳过「各设备 APP 最大内存」透视表（只用部分设备内存对比时可省掉这一步）")
    args = parser.parse_args()

    # 数据源目录按参数下传（不改模块级常量，避免全局状态被入口函数改写）
    db_dir = args.db_dir or DB_DIR

    # 配置在入口处加载：缺失/损坏时给出可读提示，而不是在 import 阶段抛栈
    error = _init_config()
    if error:
        print(f"{error}（请先在界面「编辑配置」保存，或参考 config.example.json 生成 config.json）")
        raise SystemExit(2)

    clean_stat_log()
    container_lines = []
    for device in devices:
        ip = device["ip"]
        get_app_stats(ip, db_dir)
        # 容器 CPU 也取数据库（container_monitor），行文案与单独分析共用
        container_lines.extend(container_section_lines(
            ip, container_cpu_threshold, prefix=f"[{ip}] ", db_dir=db_dir))

    # 容器 CPU 段：按僵尸进程的格式输出，位置排在僵尸进程段之前
    write_container_section(container_lines)

    # 实时检测（不走数据库）：僵尸进程 / Exception 日志 / dbCenter 超时，
    # 每台设备只建一次 SSH 连接，三项在该连接内依次跑完
    check_remote_issues()

    # 透视表放最后：所有设备合成一张表，便于整块复制到 Excel。
    # GUI 会先问一句要不要生成（默认不生成），不需要时跳过以省掉读全库 + pandas 透视的开销
    if args.no_pivot:
        print("\n已跳过「各设备 APP 最大内存」透视表（本次未勾选生成）")
    else:
        print_memory_pivot(db_dir)


if __name__ == "__main__":
    main()
