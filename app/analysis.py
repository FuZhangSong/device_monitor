#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单台设备的分析结果计算。

供 GUI 点击设备行时按需计算（返回结论行列表，另附最新一条 exceptionlog 与
最新一条 dbCenter 超时记录）。
结论行不携带设备 IP——设备已由左侧列表选中，面板顶部也有设备标识，IP 冗余。

纯本地 SQLite 查询，不依赖 pandas / paramiko，因此既可在脚本进程内运行，
也能在打包成 exe 后由 GUI 直接 import（app 包随 exe 分发）。
"""

import os
import sqlite3

from app.config import (DEVICE_DISK_FULL_ROUNDS_DEFAULT, DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT,
                        DEVICE_DISK_USAGE_THRESHOLD_DEFAULT, MEM_USAGE_THRESHOLD_DEFAULT)
from app.paths import DB_DIR
from app.sql.sqls import DatabaseOperations

# 设备重启判定阈值（秒）：相邻采样推算出的“启动时刻”前移超过该值才计为一次重启，滤除采样抖动
RESTART_BOOT_GAP_SECONDS = 60

# CPU 越限写结论的门槛：越限次数 >= 已监控轮次 * 该比例 才输出（与 ana.py 共用同一套规则）
CPU_OVER_LOG_RATIO = 0.1

# 磁盘满盘判定：同一个分区连续多少轮使用率都是 100% 才输出。
# 默认值取自 config 的 device_disk_full_rounds（配置缺失时用 DEFAULT），调用方按配置传入
DISK_FULL_CONSECUTIVE_ROUNDS = DEVICE_DISK_FULL_ROUNDS_DEFAULT

# ---- 四类检测段的标题与提示语 ----
# 全部分析（ana.py 写 stat.log）与单独分析（GUI 左侧面板）共用这批常量，
# 避免两边出现不同的标题或不同的“有异常/无异常”说法
TITLE_CONTAINER = "[容器CPU]"
TITLE_ZOMBIE = "[僵尸进程]"
TITLE_EXCEPTION = "[异常日志]"
TITLE_TIMEOUT = "[数据中心超时]"

LEAD_CONTAINER = "检测到容器CPU越限："
LEAD_ZOMBIE = "检测到僵尸进程："
LEAD_EXCEPTION = "检测到 Exception 日志："
LEAD_TIMEOUT = '检测到关键字 "{keyword}"，共 {count} 处'

MSG_NO_ISSUE = "无异常"
MSG_NO_ISSUE_RECORD = "无异常（数据库中没有该设备的采集记录）"
MSG_NO_CONTAINER_DATA = "无异常（数据库中没有容器采集数据）"
MSG_NO_CONTAINER_OVER = "无异常（共 {count} 个容器，均未达到越限门槛）"
MSG_LOG_MISSING = "日志文件不存在：{path}，跳过"


def format_float_value(val, dec=1):
    if val is None:
        return 0.0
    try:
        return round(int(val) / 1024, dec)
    except (ValueError, TypeError):
        return 0.0


def round_safe(val, dec=1):
    if val is None:
        return 0.0
    try:
        return round(val, dec)
    except (ValueError, TypeError):
        return 0.0


def int_safe(val):
    if val is None:
        return 0
    try:
        return int(val)
    except (ValueError, TypeError):
        return 0


def connect_db(db_file_path):
    """打开 SQLite 连接并设置 row_factory = sqlite3.Row"""
    db_path = db_file_path
    if not os.path.exists(db_path):
        print(f"警告: 数据库文件不存在 -> {db_path}")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def full_disk_runs(rows, min_rounds=DISK_FULL_CONSECUTIVE_ROUNDS):
    """把 100% 采样点按“分区 + 轮次连续”切段，返回连续轮次 >= min_rounds 的段

    产出 (挂载点, 起始轮次, 结束轮次, 起始时间, 结束时间)。轮次断档（例如某轮
    df 没采到该分区）即视为不连续，重新起算。
    """
    segments = []
    cur = None
    for row in rows:
        rnd = row["round"]
        if rnd is None:
            # 没有轮次无法判断连续性，先断开当前段
            if cur:
                segments.append(cur)
            cur = None
            continue
        seq = row["sequence_number"]
        if cur and cur["seq"] == seq and rnd - cur["end_round"] == 1:
            cur["end_round"] = rnd
            cur["end_time"] = row["collect_time"]
            continue
        if cur:
            segments.append(cur)
        cur = {"seq": seq, "mount": row["mounted_on"], "start_round": rnd,
               "end_round": rnd, "start_time": row["collect_time"],
               "end_time": row["collect_time"]}
    if cur:
        segments.append(cur)

    return [(s["mount"], s["start_round"], s["end_round"], s["start_time"], s["end_time"])
            for s in segments if s["end_round"] - s["start_round"] + 1 >= min_rounds]


def container_cpu_violations(ip, cpu_threshold, ratio=CPU_OVER_LOG_RATIO, db_dir=None):
    """单台设备的容器 CPU 越限结论

    返回 (明细行列表, 容器个数)。明细只包含达到门槛的容器，形如
    ``pid=3663(/opt/appm_docker)  CPU越限（10%）次数：46/465  最大：12.3%  最小：0.0%  平均：1.2%``。

    门槛与 APP 规则一致：越限次数 >= 轮次 * ratio（向下取整，至少 1 次）。
    基准取该容器自身被采集到的轮次：容器重启后 pid 会变化，用设备总轮次会
    让新 pid 永远达不到门槛。

    db_dir 留空表示当前数据源；全部分析切换历史库时要把 --db-dir 传进来，
    否则会去当前 db 目录找库。
    """
    db_path = os.path.join(db_dir or DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return [], 0
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(DatabaseOperations.QUERY_CONTAINER_CPU_ANALYZER,
                            (cpu_threshold,)).fetchall()
    except sqlite3.Error:
        # 老库还没跑过带容器采集的新版本，按“无容器数据”处理
        return [], 0
    finally:
        conn.close()

    details = []
    for row in rows:
        samples = int(row["samples"] or 0)
        over = int(row["cpu_over"] or 0)
        limit = max(1, int(samples * ratio))
        if over < limit:
            continue
        label = f"pid={row['pid']}"
        if row["name"]:
            label += f"({row['name']})"
        details.append(
            f"{label}  CPU越限（{cpu_threshold}%）次数：{over}/{samples}  "
            f"最大：{round_safe(row['cpu_max'])}%  最小：{round_safe(row['cpu_min'])}%  "
            f"平均：{round_safe(row['cpu_avg'])}%")
    return details, len(rows)


def device_stat_lines(ip, apps, cpu_threshold, mem_diff_threshold, sink,
                      prefix="", db_dir=None, error_sink=None, progress=None,
                      mem_threshold=MEM_USAGE_THRESHOLD_DEFAULT,
                      disk_usage_threshold=DEVICE_DISK_USAGE_THRESHOLD_DEFAULT,
                      disk_growth_threshold=DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT,
                      disk_full_rounds=DISK_FULL_CONSECUTIVE_ROUNDS):
    """单台设备的系统级 + APP 级统计结论，逐条交给 sink。

    这是「设备/APP 指标统计」的唯一实现：全部分析（ana.py 写 stat.log）与
    单独分析（GUI 面板）都调这里，避免两侧各写一份导致口径漂移。

    - sink：每条结论的出口（写文件或 append 到列表）；
    - prefix：每条结论的前缀。全部分析传 ``"<ip>  "`` 便于在长日志里定位设备，
      面板留空（左侧已选中该设备，重复 IP 只会挤占宽度）；
    - db_dir：数据源目录，留空表示当前 db；全部分析用 --db-dir 切历史库时传入；
    - error_sink：数据库异常出口，缺省复用 sink（全部分析写控制台而不是 stat.log，
      与改造前的行为一致）；
    - progress：可选回调 ``progress(已监控轮次, CPU 越限记录基准)``，用于打印进度；
    - mem_threshold：总内存占用越限阈值（%），与告警推送共用配置项
      ``mem_usage_threshold``（默认 85）；
    - disk_usage_threshold：设备总磁盘使用率越限判定（%），配置项
      ``device_disk_usage_threshold``（默认 90）；
    - disk_growth_threshold：设备磁盘始终消耗增长判定（%），配置项
      ``device_disk_growth_threshold``（默认 5）；
    - disk_full_rounds：设备磁盘连续满盘轮数判定，配置项
      ``device_disk_full_rounds``（默认 2）。

    库文件不存在时不做任何输出，由调用方给出各自的提示文案。
    """
    if error_sink is None:
        error_sink = sink
    db_path = os.path.join(db_dir or DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return

    def emit(text):
        sink(f"{prefix}{text}")

    with connect_db(db_path) as conn:
        try:
            cursor = conn.cursor()
            # ====================== 【已监控轮次 / CPU 越限门槛】======================
            try:
                cursor.execute(DatabaseOperations.QUERY_MONITORED_ROUNDS)
                rounds_row = cursor.fetchone()
                monitored_rounds = int(rounds_row["total_rounds"] or 0) if rounds_row else 0
            except sqlite3.Error:
                # 老库可能没有 uptime 表，降级为不过滤
                monitored_rounds = 0
            cpu_over_limit = max(1, int(monitored_rounds * CPU_OVER_LOG_RATIO))
            if progress is not None:
                progress(monitored_rounds, cpu_over_limit)
            # ====================== 【设备重启次数与重启时间点】======================
            # uptime 表存的是“分钟”（见 run.py parse_uptime：/proc/uptime 秒数 / 60），
            # 故 启动时刻 = collect_time - uptime * 60；某次采样算出的启动时刻比上次明显向后前移，
            # 且该启动时刻落在本次采样区间内，说明设备在此期间重新启动，该新的启动时刻即为精确的重启时间点
            # （只比“前移”不比区间会把采集延迟/精度抖动算成重启，曾误报整机重启）
            cursor.execute(DatabaseOperations.QUERY_DEVICE_RESTART_POINTS, (RESTART_BOOT_GAP_SECONDS,))
            restart_rows = cursor.fetchall()
            if restart_rows:
                restart_time_points = [row["restart_time"] for row in restart_rows]
                emit(
                    f"设备重启  次数：{len(restart_time_points)}  重启时间点：{restart_time_points}")
            # ====================== 【总 MEM 占用】======================
            cursor.execute(DatabaseOperations.QUERY_TOTAL_MEM_USED)
            mem_rows = cursor.fetchone()
            emit(f"总内存  始终消耗增加{round(mem_rows['t_mem_diff'] / 1024, 1)}M")
            if mem_rows["t_mem_over"] > mem_threshold:
                emit(f"总内存  采集结束时消耗越限（{mem_threshold}%）  "
                     f"实际值：{mem_rows['t_mem_over']}%")
            if mem_rows["t_max_used"] > mem_threshold:
                emit(
                    f"总内存  采集过程中消耗越限（{mem_threshold}%）  "
                    f"实际值：{mem_rows['t_max_used']}%  发生时间点：[{mem_rows['t_min_time']}]")

            # ====================== 【总 DISK 占用】======================
            # 阈值全部来自配置（device_disk_growth_threshold / device_disk_full_rounds /
            # device_disk_usage_threshold），结论文案里的数字与实际判定保持一致
            cursor.execute(DatabaseOperations.QUERY_TOTAL_DISK_DIFF, (disk_growth_threshold,))
            disk_diff_rows = cursor.fetchall()
            for disk_diff_row in disk_diff_rows:
                cursor.execute(DatabaseOperations.QUERY_DISK_MOUNTED_BY_SEQUENCE, (disk_diff_row["sequence_number"],))
                disk_mounted_rows = cursor.fetchone()
                emit(f"总磁盘  始终消耗增加{disk_growth_threshold}%以上  发生分区：{disk_mounted_rows['mounted_on']}  实际增长：{disk_diff_row['disk_diff']}")
            # 连续 N 轮使用率 100%：紧跟“始终消耗增加”之后输出
            cursor.execute(DatabaseOperations.QUERY_DISK_FULL_POINTS)
            for mount, start_round, end_round, start_time, _end_time in full_disk_runs(
                    cursor.fetchall(), disk_full_rounds):
                emit(f"总磁盘  连续{end_round - start_round + 1}轮使用率达到100%"
                     f"  发生分区：{mount}  起始时间点：[{start_time}]")
            cursor.execute(DatabaseOperations.QUERY_TOTAL_DISK_OVER, (disk_usage_threshold,))
            disk_rows = cursor.fetchall()
            for disk_row in disk_rows:
                if disk_row:
                    emit(f"总磁盘  采集过程中消耗越限（{disk_usage_threshold}%）  发生分区：{disk_row['mounted_on']}")

            # 配电类APP总log日志是否大于200M判断
            cursor.execute(DatabaseOperations.QUERY_TOTAL_PEIDIAN_LOG_SIZE)
            log_size_over_data = cursor.fetchone()
            if log_size_over_data["log_over"] > 0:
                emit(f"总配电log日志大小大于200M  超限次数：{log_size_over_data['log_over']}")

            for app in apps:
                app_name = app["name"]
                # ============= 1. 单条SQL完成所有统计（数据库侧计算，性能最高） =============
                cursor.execute(DatabaseOperations.QUERY_APP_ALL_DATA_ANALYZER,
                               (cpu_threshold, app_name, app_name, app_name, app_name, app_name, app_name))
                stats_raw = cursor.fetchone()

                # ============ APP重启统计：用 collect_time - run_time 反推精确的APP启动时间 ============
                cursor.execute(DatabaseOperations.QUERY_APP_RESTART_START_TIMES, (app_name,))
                restart_rows = cursor.fetchall()
                if restart_rows:
                    app_start_times = [
                        row["app_start_time"] or row["collect_time"] for row in restart_rows
                    ]
                    emit(
                        f"{app_name}  APP重启  次数：{len(app_start_times)}  APP启动时间点：{app_start_times}")

                # CPU使用统计计算
                cpu_over = stats_raw["cpu_over"] or 0
                cpu_max = round_safe(stats_raw["cpu_max"])
                cpu_min = round_safe(stats_raw["cpu_min"])
                cpu_avg = round_safe(stats_raw["cpu_avg"])
                if cpu_over >= cpu_over_limit:
                    emit(f"{app_name}  CPU  越限（{cpu_threshold}%）次数：{cpu_over}  最大：{cpu_max}%  最小：{cpu_min}%  平均：{cpu_avg}%")

                # 内存使用统计计算
                mem_max = format_float_value(stats_raw["mem_max"])
                mem_min = format_float_value(stats_raw["mem_min"])
                mem_avg = format_float_value(stats_raw["mem_avg"])
                mem_add = format_float_value(stats_raw["mem_add"])
                mem_high_low = round(mem_max - mem_min, 1)
                # 判断内存增高低差是否超过配置阈值（默认 1M，可在 config.json 调整）
                if mem_high_low > mem_diff_threshold:
                    emit(
                        f"{app_name}  内存  最大：{mem_max}M  最小：{mem_min}M  平均：{mem_avg}M  高低差：{mem_high_low}M  始终增长：{mem_add}M")

                # fd 统计计算
                fd_add = int_safe(stats_raw["fd_add"])
                fd_max = int_safe(stats_raw["fd_max"])
                fd_min = int_safe(stats_raw["fd_min"])
                fd_diff = fd_max - fd_min
                if fd_diff > 2:
                    emit(f"{app_name}  句柄  最大：{fd_max}  最小：{fd_min}  高低差：{fd_diff}  始终增长：{fd_add}")
            sink("")
        except sqlite3.Error as e:
            error_sink(f"数据库错误：{e}")


def _analyze_device_lines(ip, apps, cpu_threshold, mem_diff_threshold, sink,
                          mem_threshold=MEM_USAGE_THRESHOLD_DEFAULT,
                          disk_usage_threshold=DEVICE_DISK_USAGE_THRESHOLD_DEFAULT,
                          disk_growth_threshold=DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT,
                          disk_full_rounds=DISK_FULL_CONSECUTIVE_ROUNDS):
    """单独分析入口：库缺失时给面板一条提示，其余交给共享统计核心"""
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        sink("当前数据目录下无该设备数据库（尚未采集）")
        return
    device_stat_lines(ip, apps, cpu_threshold, mem_diff_threshold, sink,
                      mem_threshold=mem_threshold,
                      disk_usage_threshold=disk_usage_threshold,
                      disk_growth_threshold=disk_growth_threshold,
                      disk_full_rounds=disk_full_rounds)


def container_section_lines(ip, cpu_threshold, prefix="", ratio=CPU_OVER_LOG_RATIO, db_dir=None):
    """容器 CPU 段的文本行

    prefix 为空 = 单独分析面板；传 ``"[<ip>] "`` 时用于 stat.log（带设备标识）。
    标题与提示语取自本模块常量，与全部分析完全一致。
    """
    details, count = container_cpu_violations(ip, cpu_threshold, ratio, db_dir)
    tag = f"{TITLE_CONTAINER} {prefix}".rstrip()
    if details:
        # 明细行与僵尸进程段一致：只带段标题，重复 IP 会占掉大半个屏幕
        return [f"{tag} {LEAD_CONTAINER}"] + [f"{TITLE_CONTAINER}     >> {d}" for d in details]
    if count == 0:
        return [f"{tag} {MSG_NO_CONTAINER_DATA}"]
    return [f"{tag} {MSG_NO_CONTAINER_OVER.format(count=count)}"]


# 问题类型 -> (段标题, 有数据时的引导语)
ISSUE_SECTIONS = {
    "pidstat": (TITLE_ZOMBIE, LEAD_ZOMBIE),
    "exceptionlog": (TITLE_EXCEPTION, LEAD_EXCEPTION),
    "dbcentertimeout": (TITLE_TIMEOUT, LEAD_TIMEOUT),
}


def issue_section_lines(ip, issue_type, keyword="TO sec"):
    """读取该设备某种问题类型最新一条采集记录，按统一标题/提示语拼成展示行"""
    title, lead = ISSUE_SECTIONS[issue_type]
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return [f"{title} {MSG_NO_ISSUE_RECORD}"]
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(DatabaseOperations.QUERY_LATEST_DEVICE_ISSUE, (ip, issue_type)).fetchone()
    except sqlite3.Error:
        # 老库尚未建 device_issue 表（还没跑过新一轮采集）时按无记录处理
        row = None
    finally:
        conn.close()
    if row is None:
        return [f"{title} {MSG_NO_ISSUE_RECORD}"]

    head = f"{title} 采集时间：{row['collect_time']}"
    data = (row["issue_data"] or "").strip()
    if not data:
        return [f"{head}  {MSG_NO_ISSUE}"]
    # 采集时远端日志文件本身就不存在：原样给出与 stat.log 相同的提示
    if data.startswith("日志文件不存在"):
        return [f"{head}  {data}"]
    detail = [ln.strip() for ln in data.splitlines() if ln.strip()]
    message = lead.format(keyword=keyword, count=len(detail)) if "{count}" in lead else lead
    lines = [f"{head}  {message}"]
    for ln in detail:
        # Exception 日志的文件路径行（***** 包裹）与 stat.log 一样不加 >> 前缀
        if ln.startswith("*****") and ln.endswith("*****"):
            lines.append(f"    {ln}")
        else:
            lines.append(f"    >> {ln}")
    return lines


def analyze_device(ip, apps, cpu_threshold, mem_diff_threshold=1,
                   container_cpu_threshold=10, mem_threshold=MEM_USAGE_THRESHOLD_DEFAULT,
                   disk_usage_threshold=DEVICE_DISK_USAGE_THRESHOLD_DEFAULT,
                   disk_growth_threshold=DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT,
                   disk_full_rounds=DISK_FULL_CONSECUTIVE_ROUNDS):
    """单台设备分析结果（供 GUI 点击设备时按需计算，只读当前数据）

    返回：设备/APP 结论 + 四段检测结果，顺序与全部分析（stat.log）一致：
    容器CPU → 僵尸进程 → 异常日志 → 数据中心超时。结论行不携带 IP。
    """
    lines = []
    _analyze_device_lines(ip, apps, cpu_threshold, mem_diff_threshold, lines.append,
                          mem_threshold=mem_threshold,
                          disk_usage_threshold=disk_usage_threshold,
                          disk_growth_threshold=disk_growth_threshold,
                          disk_full_rounds=disk_full_rounds)
    blocks = (
        container_section_lines(ip, container_cpu_threshold),
        issue_section_lines(ip, "pidstat"),
        issue_section_lines(ip, "exceptionlog"),
        issue_section_lines(ip, "dbcentertimeout"),
    )
    for block in blocks:
        lines.append("")
        lines.extend(block)
    return lines
