#!/usr/bin/env python3
"""config.json 的读写入口。

全项目只在这里读写配置文件，避免各模块各自 ``open("config.json")`` 导致
（1）依赖当前工作目录；（2）默认值分散且不一致。
"""

import copy
import json
import os

from app.paths import CONFIG_FILE

# 配置文件缺失时使用的默认值（GUI 首次启动、脚本容错）
DEFAULT_CONFIG = {
    "storage_disk": "D:\\ift_log",
    "disk_usage_threshold": 90,
    "download_concurrency": 3,   # 已废弃：由 concurrency 取代，仅为兼容旧配置保留
    "concurrency": 3,
    "collect_interval_min": 15,
    "total_rounds": 288,
    "history_rounds": 3,
    "ssh_retry_interval_sec": 30,
    "ssh_max_retry": 3,
    "cpu_warning_threshold": 10,
    "container_cpu_warning_threshold": 10,
    # 总内存占用越限阈值（%）：采集告警推送与分析结论共用这一口径
    "mem_usage_threshold": 85,
    "mem_diff_threshold": 1,
    # 设备磁盘分析口径：总磁盘使用率越限、采集期间持续增长、连续满盘轮数
    "device_disk_usage_threshold": 90,
    "device_disk_growth_threshold": 5,
    "device_disk_full_rounds": 2,
    # 压缩日志下载周期（小时）：按墙钟累计，每满该时长在本轮给全部设备投递一次
    "log_download_interval_hours": 3,
    "web_port": 5000,
    # 企业微信群机器人 webhook（告警推送用；不进 GUI 编辑界面，需要更换时手动改这里）
    # 留空 = 不启用消息推送功能
    "webhook_url": "",
    "mem_push_daily_limit": 3,
    "apps": [],
    "devices": [],
}

# 统一并发数（日志压缩下载、前置操作等多设备并发执行共用），范围 [2, 6]
CONCURRENCY_DEFAULT = 3
CONCURRENCY_MIN = 2
CONCURRENCY_MAX = 6

# 「内存越限」告警每日推送额度（每台设备每天），范围 [1, 10]
MEM_PUSH_LIMIT_DEFAULT = 3
MEM_PUSH_LIMIT_MIN = 1
MEM_PUSH_LIMIT_MAX = 10

# 压缩日志下载周期（小时），范围 [1, 24]
LOG_DOWNLOAD_INTERVAL_DEFAULT = 3
LOG_DOWNLOAD_INTERVAL_MIN = 1
LOG_DOWNLOAD_INTERVAL_MAX = 24

# 采集间隔（分钟），范围 [1, 60]
COLLECT_INTERVAL_DEFAULT = 15
COLLECT_INTERVAL_MIN = 1
COLLECT_INTERVAL_MAX = 60

# 总采集轮次，范围 [1, 100000]（与 GUI 输入框上限一致）
TOTAL_ROUNDS_DEFAULT = 288
TOTAL_ROUNDS_MIN = 1
TOTAL_ROUNDS_MAX = 100000

# APP CPU 越限阈值（%），范围 [1, 100]
CPU_THRESHOLD_DEFAULT = 10
CPU_THRESHOLD_MIN = 1
CPU_THRESHOLD_MAX = 100

# 容器 CPU 越限阈值（%），范围 [1, 100]
CONTAINER_CPU_THRESHOLD_DEFAULT = 10
CONTAINER_CPU_THRESHOLD_MIN = 1
CONTAINER_CPU_THRESHOLD_MAX = 100

# 内存高低差阈值（M），范围 [0.0, 100000.0]，保留两位小数
MEM_DIFF_THRESHOLD_DEFAULT = 1.0
MEM_DIFF_THRESHOLD_MIN = 0.0
MEM_DIFF_THRESHOLD_MAX = 100000.0

# 存储磁盘（本地下载目录）默认值
STORAGE_DISK_DEFAULT = "D:\\ift_log"

# Web 服务端口，范围 [1, 65535]
WEB_PORT_DEFAULT = 5000
WEB_PORT_MIN = 1
WEB_PORT_MAX = 65535

# 总内存占用越限阈值（%），范围 [1, 99]
MEM_USAGE_THRESHOLD_DEFAULT = 85
MEM_USAGE_THRESHOLD_MIN = 1
MEM_USAGE_THRESHOLD_MAX = 99

# 磁盘占用清理阈值（%），范围 [1, 99]；超过该占用率时清理最旧的压缩日志
DISK_USAGE_THRESHOLD_DEFAULT = 90
DISK_USAGE_THRESHOLD_MIN = 1
DISK_USAGE_THRESHOLD_MAX = 99

# 设备总磁盘使用率越限判定（%），范围 [1, 99]；分析结论里「总磁盘 采集过程中消耗越限」
DEVICE_DISK_USAGE_THRESHOLD_DEFAULT = 90
DEVICE_DISK_USAGE_THRESHOLD_MIN = 1
DEVICE_DISK_USAGE_THRESHOLD_MAX = 99

# 设备磁盘始终消耗增长判定（%），范围 [1, 99]；首末采样使用率差值超过该值即出结论
DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT = 5
DEVICE_DISK_GROWTH_THRESHOLD_MIN = 1
DEVICE_DISK_GROWTH_THRESHOLD_MAX = 99

# 设备磁盘连续满盘轮数判定，范围 [1, 总采集轮次]
DEVICE_DISK_FULL_ROUNDS_DEFAULT = 2
DEVICE_DISK_FULL_ROUNDS_MIN = 1
# 总轮次缺失/非法时的兜底上限（只用于钳位，不参与业务判断）
DEVICE_DISK_FULL_ROUNDS_MAX = 100000


def get_concurrency(cfg):
    """读取统一并发数配置，越界自动钳位到 [CONCURRENCY_MIN, CONCURRENCY_MAX]。

    新键 concurrency 缺失时回退旧键 download_concurrency（兼容旧配置文件），
    两者都缺失或取值非法时用默认值。实际并发度取 min(设备数, 本值)。
    """
    raw = cfg.get("concurrency")
    if raw is None:
        raw = cfg.get("download_concurrency", CONCURRENCY_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = CONCURRENCY_DEFAULT
    return max(CONCURRENCY_MIN, min(CONCURRENCY_MAX, value))


def get_mem_push_limit(cfg):
    """读取「内存越限」告警每日推送额度（每台设备每天），越界自动钳位到 [1, 10]。

    取值非法时用默认值。额度按设备独立计数，见 notify.take_mem_push_quota。
    """
    raw = cfg.get("mem_push_daily_limit", MEM_PUSH_LIMIT_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = MEM_PUSH_LIMIT_DEFAULT
    return max(MEM_PUSH_LIMIT_MIN, min(MEM_PUSH_LIMIT_MAX, value))


def get_log_download_interval_hours(cfg):
    """读取压缩日志下载周期（小时），越界自动钳位到 [1, 24]。

    旧配置没有该键时用默认值 3 小时（等价于原先写死的 10800 秒）。
    取值非法（非数字、None）时同样回退默认值。
    """
    raw = cfg.get("log_download_interval_hours", LOG_DOWNLOAD_INTERVAL_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = LOG_DOWNLOAD_INTERVAL_DEFAULT
    return max(LOG_DOWNLOAD_INTERVAL_MIN, min(LOG_DOWNLOAD_INTERVAL_MAX, value))


def get_collect_interval_minutes(cfg):
    """读取采集间隔（分钟），越界自动钳位到 [1, 60]。

    旧配置可能存过更大的值（历史版本允许 1~720），这里统一钳到上限并沿用，
    避免因为一个越界值直接中断采集。
    """
    raw = cfg.get("collect_interval_min", COLLECT_INTERVAL_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = COLLECT_INTERVAL_DEFAULT
    return max(COLLECT_INTERVAL_MIN, min(COLLECT_INTERVAL_MAX, value))


def get_mem_usage_threshold(cfg):
    """读取总内存占用越限阈值（%，整数），越界自动钳位到 [1, 99]。

    采集告警推送（run.py）与分析结论（app/analysis.py）共用这一个口径。
    """
    raw = cfg.get("mem_usage_threshold", MEM_USAGE_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = MEM_USAGE_THRESHOLD_DEFAULT
    return max(MEM_USAGE_THRESHOLD_MIN, min(MEM_USAGE_THRESHOLD_MAX, value))


def get_disk_usage_threshold(cfg):
    """读取磁盘占用清理阈值（%，整数），越界自动钳位到 [1, 99]。

    采集每轮调用 disk_cleaner.clean_old_logs_when_disk_full 时使用，
    占用率超过该值即从最旧的压缩日志开始删除。取值非法时回退默认值 90。
    """
    raw = cfg.get("disk_usage_threshold", DISK_USAGE_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DISK_USAGE_THRESHOLD_DEFAULT
    return max(DISK_USAGE_THRESHOLD_MIN, min(DISK_USAGE_THRESHOLD_MAX, value))


def get_device_disk_usage_threshold(cfg):
    """读取设备总磁盘使用率越限判定（%，整数），越界自动钳位到 [1, 99]。

    仅影响分析结论（app/analysis.py 的「总磁盘 采集过程中消耗越限」），
    与本地下载盘的清理阈值 disk_usage_threshold 无关。
    """
    raw = cfg.get("device_disk_usage_threshold", DEVICE_DISK_USAGE_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEVICE_DISK_USAGE_THRESHOLD_DEFAULT
    return max(DEVICE_DISK_USAGE_THRESHOLD_MIN, min(DEVICE_DISK_USAGE_THRESHOLD_MAX, value))


def get_device_disk_growth_threshold(cfg):
    """读取设备磁盘始终消耗增长判定（%，整数），越界自动钳位到 [1, 99]。

    分析时比较各分区首末采样的使用率差值，超过该值即输出「始终消耗增加」结论。
    """
    raw = cfg.get("device_disk_growth_threshold", DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEVICE_DISK_GROWTH_THRESHOLD_DEFAULT
    return max(DEVICE_DISK_GROWTH_THRESHOLD_MIN,
               min(DEVICE_DISK_GROWTH_THRESHOLD_MAX, value))


def get_total_rounds(cfg):
    """读取总采集轮次，越界自动钳位到 [1, 100000]。

    旧配置缺该键时用默认值 288（原先 run.py 直接下标取值，缺键会 KeyError）。
    """
    raw = cfg.get("total_rounds", TOTAL_ROUNDS_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = TOTAL_ROUNDS_DEFAULT
    return max(TOTAL_ROUNDS_MIN, min(TOTAL_ROUNDS_MAX, value))


def get_device_disk_full_rounds(cfg):
    """读取设备磁盘连续满盘轮数判定，钳位到 [1, 总采集轮次]。

    上限取配置里的 total_rounds：连续轮数超过总轮次永远不可能达成，允许填更大
    只会让人误以为判定失效。total_rounds 缺失/非法时按其默认值（288）兜底。
    """
    raw = cfg.get("device_disk_full_rounds", DEVICE_DISK_FULL_ROUNDS_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEVICE_DISK_FULL_ROUNDS_DEFAULT
    upper = max(DEVICE_DISK_FULL_ROUNDS_MIN,
                min(DEVICE_DISK_FULL_ROUNDS_MAX, get_total_rounds(cfg)))
    return max(DEVICE_DISK_FULL_ROUNDS_MIN, min(upper, value))


def get_cpu_threshold(cfg):
    """读取 APP CPU 越限阈值（%，整数），越界自动钳位到 [1, 100]"""
    raw = cfg.get("cpu_warning_threshold", CPU_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = CPU_THRESHOLD_DEFAULT
    return max(CPU_THRESHOLD_MIN, min(CPU_THRESHOLD_MAX, value))


def get_container_cpu_threshold(cfg):
    """读取容器 CPU 越限阈值（%，整数），越界自动钳位到 [1, 100]"""
    raw = cfg.get("container_cpu_warning_threshold", CONTAINER_CPU_THRESHOLD_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = CONTAINER_CPU_THRESHOLD_DEFAULT
    return max(CONTAINER_CPU_THRESHOLD_MIN, min(CONTAINER_CPU_THRESHOLD_MAX, value))


def get_mem_diff_threshold(cfg):
    """读取内存高低差阈值（M，最多两位小数），越界自动钳位到 [0.0, 100000.0]"""
    raw = cfg.get("mem_diff_threshold", MEM_DIFF_THRESHOLD_DEFAULT)
    try:
        value = round(float(raw), 2)
    except (TypeError, ValueError):
        value = MEM_DIFF_THRESHOLD_DEFAULT
    return max(MEM_DIFF_THRESHOLD_MIN, min(MEM_DIFF_THRESHOLD_MAX, value))


def get_storage_disk(cfg):
    """读取存储磁盘（本地下载目录）；缺键/空白时用默认值"""
    raw = cfg.get("storage_disk")
    text = str(raw).strip() if raw is not None else ""
    return text or STORAGE_DISK_DEFAULT


def get_web_port(cfg):
    """读取 Web 服务端口（整数），越界自动钳位到 [1, 65535]"""
    raw = cfg.get("web_port", WEB_PORT_DEFAULT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = WEB_PORT_DEFAULT
    return max(WEB_PORT_MIN, min(WEB_PORT_MAX, value))


def load_config(path=None):
    """严格读取配置文件；文件缺失或格式错误时抛出异常。

    适用于必须拿到完整配置的场景（采集、报告生成）。
    """
    path = path or CONFIG_FILE
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_config_or_default(path=None):
    """读取配置；文件不存在时返回默认值副本（GUI 首次启动用）"""
    path = path or CONFIG_FILE
    if not os.path.exists(path):
        return copy.deepcopy(DEFAULT_CONFIG)
    return load_config(path)


def save_config(cfg, path=None):
    """保存完整配置（保留缩进，便于人工查看与 diff）"""
    path = path or CONFIG_FILE
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=4)


def update_config(path=None, **changes):
    """按字段更新配置并落盘，返回更新后的配置对象"""
    cfg = load_config_or_default(path)
    cfg.update(changes)
    save_config(cfg, path)
    return cfg
