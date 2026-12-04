#!/usr/bin/env python3
"""项目内所有固定路径的集中定义，外加少量依赖这些路径的目录工具。

两类根目录要区分清楚：

- ``BASE_DIR``：**可写**的部署目录。源码运行时是项目根目录；打包成 exe 后是
  exe 所在目录。config.json 与 data/ 都挂在它下面。
- ``RESOURCE_DIR``：**只读**资源目录。源码运行时同样是项目根目录；打包后是
  PyInstaller 的临时解包目录 ``sys._MEIPASS``，因为静态资源被塞进了 exe。

统一从这两个根推导，避免各模块各自拼路径，也避免依赖当前工作目录。
"""

import os
import sys
from datetime import datetime

# app/ 包的上一级即项目根目录（app/paths.py -> app/ -> 项目根）
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DIR = os.path.dirname(_PACKAGE_DIR)


def _resolve_base_dir():
    """可写根目录：打包后为 exe 所在目录，否则为项目根目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return _PROJECT_DIR


def _resolve_resource_dir():
    """只读资源根目录：打包后为临时解包目录，否则为项目根目录"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", _resolve_base_dir())
    return _PROJECT_DIR


BASE_DIR = _resolve_base_dir()
RESOURCE_DIR = _resolve_resource_dir()

# ---- 配置 ----
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
CONFIG_EXAMPLE_FILE = os.path.join(BASE_DIR, "config.example.json")
STOP_FLAG_FILE = os.path.join(BASE_DIR, "run.stop")

# ---- 运行期数据（统一收在 data/ 下，可整体删除/迁移）----
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_DIR = os.path.join(DATA_DIR, "db")            # 各设备 sqlite
RUN_LOG_DIR = os.path.join(DATA_DIR, "log")      # 工具自身日志：run_YYYYMMDD.log、stat.log、循环重启日志
HISTORY_DIR = os.path.join(DATA_DIR, "history")  # 备份的历史库
# 设备日志压缩包（run_*.tar.gz / log_*.tar.gz）落盘目录，固定不可配置
DEVICE_LOG_DIR = os.path.join(DATA_DIR, "device_log_files")
# 界面展示用的相对路径：相对可写根目录，源码/打包后都显示 data/device_log_files
DEVICE_LOG_DIR_REL = os.path.relpath(DEVICE_LOG_DIR, BASE_DIR).replace(os.sep, "/")
NOTIFY_STATE_FILE = os.path.join(DATA_DIR, "notify_state.json")  # 告警推送状态（每日额度计数）


def run_log_file(when=None):
    """运行日志文件路径：按日期命名，形如 ``data/log/run_20261112.log``

    长时间采集跨天时由写入端（run.py 的滚动日志）自动切到新日期的文件，
    所以这里每次调用都返回"当前日期"对应的路径，不要缓存。
    """
    stamp = (when or datetime.now()).strftime("%Y%m%d")
    return os.path.join(RUN_LOG_DIR, f"run_{stamp}.log")


def device_cmd_log_file(ip, when=None):
    """某台设备的采集命令原始输出日志：``data/log/<设备IP>/cmd_YYYYMMDD.log``

    采集期间在该设备上执行的每条命令（命令文本、退出状态、耗时、stdout/stderr）
    都追加到这里。按设备 IP 分目录、按当天日期分文件，跨天由写入端自动切换。
    """
    stamp = (when or datetime.now()).strftime("%Y%m%d")
    return os.path.join(RUN_LOG_DIR, ip, f"cmd_{stamp}.log")

# ---- 报告产物 ----
REPORT_DIR = os.path.join(DATA_DIR, "report")
REPORT_HTML_DIR = os.path.join(REPORT_DIR, "html")
REPORT_PDF_DIR = os.path.join(REPORT_DIR, "pdf")

# ---- 静态资源（随 app 包分发）----
ASSETS_DIR = os.path.join(RESOURCE_DIR, "app", "assets")
CHART_JS_FILE = os.path.join(ASSETS_DIR, "chart.umd.min.js")
TEMPLATES_DIR = os.path.join(RESOURCE_DIR, "app", "templates")


def ensure_dir(path):
    """目录不存在则创建，返回原路径（便于链式使用）"""
    os.makedirs(path, exist_ok=True)
    return path


def list_db_folders(verbose=True):
    """列出 history 目录下以 ``db`` 开头的备份库文件夹，按名称排序。

    verbose=True 时额外打印序号表格，供命令行交互选择。
    """
    if not os.path.isdir(HISTORY_DIR):
        if verbose:
            print(f"history 目录不存在：{HISTORY_DIR}")
        return []

    folders = sorted(
        item for item in os.listdir(HISTORY_DIR)
        if os.path.isdir(os.path.join(HISTORY_DIR, item)) and item.startswith("db")
    )
    if not folders:
        if verbose:
            print("未找到以 'db' 开头的文件夹。")
        return []

    if verbose:
        print(f"{'序号':<6}{'文件夹名称'}")
        print("-" * 40)
        for idx, name in enumerate(folders, start=1):
            print(f"{idx:<6}{name}")
    return folders
