#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
设备监控可视化工具
- 管理设备SSH信息（直接保存到 config.json）
- 按钮：开始监控 / 接续监控 / 全部分析 / 数据趋势 / 测试报告 / CPU加压 / 前置操作 / 循环重启
- 监控可与「分析」「数据趋势」并行运行；「测试报告」为独占任务
- 运行日志按任务分标签页：监控 / 分析 / 数据趋势 / 测试报告 / CPU加压 / 前置操作 / 循环重启，各自独立停止
- 数据源选择：留空使用当前 db，填写则使用 history 下对应的历史库
- 可打包为 exe（PyInstaller）
"""

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog
from typing import Any
import os
import pathlib
import sys
import subprocess
import threading
import queue
import socket
import webbrowser
import gc
import atexit
import json
import random
import sqlite3
import time
from datetime import datetime

from app.config import (DEFAULT_CONFIG, get_collect_interval_minutes, get_concurrency,
                        get_container_cpu_threshold, get_cpu_threshold,
                        get_device_disk_full_rounds, get_device_disk_growth_threshold,
                        get_device_disk_usage_threshold, get_disk_usage_threshold,
                        get_log_download_interval_hours, get_mem_diff_threshold,
                        get_mem_push_limit, get_mem_usage_threshold, get_storage_disk,
                        get_total_rounds, get_web_port, load_config_or_default as load_config,
                        save_config)
from app.notify import mask_webhook_url, send_test_message, send_wecom_text, webhook_tail
from app.paths import (BASE_DIR, CONFIG_FILE, DATA_DIR, DB_DIR, HISTORY_DIR, LOG_DIR,
                   REPORT_HTML_DIR, STOP_FLAG_FILE, ensure_dir)
from app.iputil import normalize_ip
from app.sql.sqls import DatabaseOperations
from app.ssh_utils import prewarm_codecs

# ===================== 路径处理 =====================
# BASE_DIR 由 paths.py 统一提供（含 PyInstaller 冻结态判断）。
# 保留 chdir：保证子进程（run / ana / web / report）的工作目录为可写根目录，
# 与历史行为一致。脚本内部的数据路径已统一由 paths.py 提供绝对路径。
os.chdir(BASE_DIR)

# 冻结核下多线程首次创建 socket 时 idna 编解码器存在导入竞态，
# 会在日志里表现为“SSH 连接失败：unknown encoding: idna”；启动时先预热一次
prewarm_codecs()


# 源码模式下「任务名 -> 实际脚本名」的例外：任务名必须与 app/dispatch.py 的 MODULES 键一致，
# 但脚本文件名不同（analyze 对应 ana.py，preprocess 对应 pre_process.py）
SOURCE_SCRIPTS = {"analyze": "ana", "preprocess": "pre_process"}


def _task_command(name, extra_args=()):
    """构造子任务命令。

    - 源码运行：用当前 Python 解释器执行对应脚本 ``<脚本名>.py``；
    - 打包成 exe 后没有解释器与脚本文件，改为重新调用 exe 自身，
      由 ``app/dispatch.py`` 按 ``--task <name>`` 分发到对应脚本入口。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--task", name] + list(extra_args)
    script = SOURCE_SCRIPTS.get(name, name)
    return [sys.executable, os.path.join(BASE_DIR, f"{script}.py")] + list(extra_args)


def _ssh_connect(device):
    """建立设备 SSH 连接，返回 (ssh, 错误信息)

    打包成 exe 后多线程并发首次建连偶发 ``unknown encoding: idna``（编码器导入竞态），
    这里先预热编码器再连；真碰上该错误时按同一方式重试一次。
    """
    import paramiko

    ip = device.get("ip", "")
    port = device.get("port", 22)
    prewarm_codecs()
    last_error = None
    for attempt in range(2):
        ssh = paramiko.SSHClient()
        try:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(ip, port=port, username=device.get("username", ""),
                        password=device.get("password", ""), timeout=15)
            return ssh, None
        except Exception as e:
            last_error = e
            try:
                ssh.close()
            except Exception:
                pass
            if attempt == 0 and "idna" in str(e):
                prewarm_codecs()
                continue
            return None, last_error
    return None, last_error


# ===================== 外观主题（浅色卡片风） =====================
def _enable_dpi_awareness():
    """Windows 高分屏下启用 DPI 感知，避免界面字体发虚"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

FONT_FAMILY = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

# 设备列表：固定每行高度与最多可见行数（超出靠滚动条滚动查看）
DEVICE_ROW_HEIGHT = 36
DEVICE_VISIBLE_ROWS = 5

# 实时趋势折线配色（CPU 各分量与 web 端「总CPU」折线保持一致）
CPU_SERIES_COLORS = {
    "usr": "#dc3545",
    "sys": "#0d6efd",
    "nic": "#28a745",
    "idle": "#6c757d",
    "io": "#fd7e14",
    "irq": "#20c997",
    "sirq": "#6610f2",
}
MEM_LINE_COLOR = "#38bdf8"  # 内存折线：天蓝色

# 界面配色：浅灰底 + 白色卡片 + 蓝色主色
THEME = {
    "bg": "#f5f7fa",
    "card": "#ffffff",
    "border": "#e5e7eb",
    "primary": "#2563eb",
    "primary_hover": "#1d4ed8",
    "primary_press": "#1e40af",
    # 分析 / 数据趋势 / 测试报告：薄荷绿
    "success": "#9be3c0",
    "success_hover": "#7ad7a4",
    "success_press": "#5ecb8f",
    "success_text": "#14503a",
    # 清除日志：奶油粉橙
    "warn": "#ffb59a",
    "warn_hover": "#ff9d7a",
    "warn_text": "#7c2d12",
    # 停止类按钮：柔和的淡红 + 深红字
    "danger": "#ffc4c4",
    "danger_hover": "#ffabab",
    "danger_press": "#ff9090",
    "danger_text": "#8c1c1c",
    "text": "#1f2937",
    "muted": "#6b7280",
    # 顶部品牌条 / 监控按钮：浅蓝紫
    "blue_purple": "#bccbf5",
    "blue_purple_hover": "#9fb3ef",
    "blue_purple_press": "#8298e6",
    "blue_purple_text": "#2a3b6e",
    "head_bg": "#bccbf5",
    "head_fg": "#2a3b6e",
    "head_sub": "#3f5596",
    "tree_head_bg": "#374151",
    "row_alt": "#f9fafb",
    # 设备列表选中行：淡蓝色底 + 深蓝字
    "row_selected": "#dbeafe",
    "row_selected_fg": "#1e40af",
    "disabled_bg": "#e5e7eb",
    "disabled_fg": "#9ca3af",
    # 统一勾选控件（CheckIcon）配色：选中用淡主色底，避免整块主色太刺眼
    "check_fill": "#dbeafe",      # 选中时的方框底色
    "check_border": "#9ca3af",    # 未选中 / 选中的方框描边
    "check_disabled": "#d1d5db",  # 禁用态描边与对勾
}

# 文件夹图标配色（存储磁盘选择按钮，自绘避免依赖 emoji/图片资源）
FOLDER_FILL = "#f4b942"
FOLDER_EDGE = "#d99b23"

# 日志区配色（保持深色，便于长时间盯屏）
LOG_THEME = {
    "bg": "#1e1e1e",
    "fg": "#d4d4d4",
    "system": "#6ba6ff",
    "success": "#4ade80",
    "warn": "#fbbf24",
    "error": "#f87171",
}


def setup_style(root):
    """全局样式：以 clam 为基底（唯一能完整定制按钮底色的内置主题）+ 自定义配色"""
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    bg, card, border = THEME["bg"], THEME["card"], THEME["border"]
    root.configure(bg=bg)

    # ---- 全局默认 ----
    style.configure(".", background=bg, foreground=THEME["text"],
                    font=(FONT_FAMILY, 9), borderwidth=0, focuscolor=THEME["primary"])
    style.configure("TFrame", background=bg)
    style.configure("Card.TFrame", background=card)
    style.configure("TSeparator", background=border)
    style.configure("TPanedwindow", background=bg)

    # ---- 卡片分组 ----
    style.configure("Card.TLabelframe", background=card, bordercolor=border,
                    lightcolor=card, darkcolor=card, borderwidth=1,
                    relief="solid", padding=10)
    style.configure("Card.TLabelframe.Label", background=card, foreground=THEME["primary"],
                    font=(FONT_FAMILY, 10, "bold"), anchor="w")

    # ---- 文字 ----
    style.configure("TLabel", background=bg, foreground=THEME["text"])
    style.configure("Card.TLabel", background=card, foreground=THEME["text"])
    style.configure("Muted.TLabel", background=card, foreground=THEME["muted"],
                    font=(FONT_FAMILY, 8))
    style.configure("Status.TLabel", background=card, foreground=THEME["muted"],
                    font=(FONT_FAMILY, 9))

    # ---- 按钮：默认(次要) / 主色 / 成功 / 警告 / 危险，active 态即 hover 效果 ----
    # focuscolor 与各自底色一致：去掉按钮获得焦点时的虚线边框
    style.configure("TButton", background=card, foreground=THEME["text"],
                    bordercolor=border, borderwidth=1, relief="solid",
                    padding=(2, 6), font=(FONT_FAMILY, 9), focuscolor=card)
    style.map("TButton",
              background=[("disabled", THEME["disabled_bg"]), ("active", "#f3f4f6")],
              foreground=[("disabled", THEME["disabled_fg"]), ("active", THEME["text"])],
              bordercolor=[("active", THEME["primary"])],
              focuscolor=[("disabled", THEME["disabled_bg"]), ("active", "#f3f4f6")])

    # 接续监控 / 重新监控：与顶部品牌条同款浅蓝紫，配深靛蓝文字保证可读
    style.configure("Primary.TButton", background=THEME["blue_purple"],
                    foreground=THEME["blue_purple_text"],
                    borderwidth=0, padding=(2, 6), font=(FONT_FAMILY, 9, "bold"),
                    focuscolor=THEME["blue_purple"])
    style.map("Primary.TButton",
              background=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["blue_purple_press"]),
                          ("active", THEME["blue_purple_hover"])],
              foreground=[("disabled", THEME["disabled_fg"]),
                          ("active", THEME["blue_purple_text"])],
              focuscolor=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["blue_purple_press"]),
                          ("active", THEME["blue_purple_hover"])])

    # 分析 / 数据趋势 / 测试报告：薄荷绿 + 深绿字
    style.configure("Success.TButton", background=THEME["success"],
                    foreground=THEME["success_text"],
                    borderwidth=0, padding=(2, 6), font=(FONT_FAMILY, 9, "bold"),
                    focuscolor=THEME["success"])
    style.map("Success.TButton",
              background=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["success_press"]),
                          ("active", THEME["success_hover"])],
              foreground=[("disabled", THEME["disabled_fg"]), ("active", THEME["success_text"])],
              focuscolor=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["success_press"]),
                          ("active", THEME["success_hover"])])

    # 清除日志：奶油粉橙 + 深棕字
    style.configure("Warn.TButton", background=THEME["warn"], foreground=THEME["warn_text"],
                    borderwidth=0, padding=(2, 6), font=(FONT_FAMILY, 9, "bold"),
                    focuscolor=THEME["warn"])
    style.map("Warn.TButton",
              background=[("disabled", THEME["disabled_bg"]), ("active", THEME["warn_hover"])],
              foreground=[("disabled", THEME["disabled_fg"]), ("active", THEME["warn_text"])],
              focuscolor=[("disabled", THEME["disabled_bg"]), ("active", THEME["warn_hover"])])

    # 停止全部 / 停止监控等：柔和淡红 + 深红字
    style.configure("Danger.TButton", background=THEME["danger"], foreground=THEME["danger_text"],
                    borderwidth=0, padding=(2, 6), font=(FONT_FAMILY, 9, "bold"),
                    focuscolor=THEME["danger"])
    style.map("Danger.TButton",
              background=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["danger_press"]),
                          ("active", THEME["danger_hover"])],
              foreground=[("disabled", THEME["disabled_fg"]), ("active", THEME["danger_text"])],
              focuscolor=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["danger_press"]),
                          ("active", THEME["danger_hover"])])

    # 日志页停止按钮：紧凑内边距 + 更宽文本区，容纳“停止测试报告”等 6 字标题
    style.configure("DangerCompact.TButton", background=THEME["danger"],
                    foreground=THEME["danger_text"],
                    borderwidth=0, padding=(2, 6), font=(FONT_FAMILY, 9, "bold"),
                    focuscolor=THEME["danger"])
    style.map("DangerCompact.TButton",
              background=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["danger_press"]),
                          ("active", THEME["danger_hover"])],
              foreground=[("disabled", THEME["disabled_fg"]), ("active", THEME["danger_text"])],
              focuscolor=[("disabled", THEME["disabled_bg"]),
                          ("pressed", THEME["danger_press"]),
                          ("active", THEME["danger_hover"])])

    # ---- 设备列表 ----
    style.configure("Treeview", background=card, fieldbackground=card,
                    bordercolor=border, borderwidth=1, relief="solid",
                    rowheight=26, font=(FONT_FAMILY, 9))
    style.configure("Treeview.Heading", background=THEME["tree_head_bg"], foreground="#ffffff",
                    font=(FONT_FAMILY, 9, "bold"), borderwidth=0, relief="flat", padding=(6, 6))
    style.map("Treeview",
              background=[("selected", THEME["row_selected"])],
              foreground=[("selected", THEME["row_selected_fg"])])

    # ---- 下拉框 / 复选框 ----
    style.configure("TCombobox", fieldbackground=card, background=card,
                    bordercolor=border, arrowcolor=THEME["muted"],
                    relief="solid", borderwidth=1, padding=(6, 4))
    style.map("TCombobox",
              fieldbackground=[("readonly", card)],
              bordercolor=[("focus", THEME["primary"])],
              arrowcolor=[("active", THEME["primary"])])
    style.configure("TCheckbutton", background=card, foreground=THEME["text"])
    style.map("TCheckbutton", background=[("active", card)])

    # ---- 日志标签页 ----
    # 选中页：浅蓝底 + 主色大号加粗字（字号差让选中页明显更大）；
    # 未选中页：无边框灰字小号，弱化为次要项
    style.configure("TNotebook", background=card, borderwidth=0, tabmargins=(2, 4, 2, 0))
    style.configure("TNotebook.Tab", background=card, foreground=THEME["muted"],
                    bordercolor=card, lightcolor=card, darkcolor=card,
                    borderwidth=0, padding=(10, 4), font=(FONT_FAMILY, 9))
    style.map("TNotebook.Tab",
              background=[("selected", "#dbeafe"), ("active", "#eff6ff")],
              foreground=[("selected", THEME["primary"]), ("active", THEME["primary"])],
              font=[("selected", (FONT_FAMILY, 11, "bold"))],
              bordercolor=[("selected", "#dbeafe"), ("active", "#eff6ff")],
              lightcolor=[("selected", "#dbeafe"), ("active", "#eff6ff")],
              darkcolor=[("selected", "#dbeafe"), ("active", "#eff6ff")])


# ===================== 配置管理 =====================
# 读写实现已统一到 config.py（load_config / save_config 由文件顶部导入）。


# ===================== 子进程管理 =====================
class ProcessManager:
    """管理单个子进程，防止内存泄漏

    每个任务一个实例：监控、分析、数据趋势可各自持有一个实例并行运行。
    """

    # 发送停止标志文件后，等待脚本自行收尾的最长时间（秒）
    GRACE_TIMEOUT = 6

    def __init__(self, log_callback, on_finished=None, stop_flag_path=None):
        self._proc = None
        self._reader_thread = None
        self._log_queue = queue.Queue()
        self._log_callback = log_callback
        self._on_finished = on_finished
        self._stop_flag_path = stop_flag_path
        self._running = False
        self._stop_flag = threading.Event()
        self._gui = None

    def set_gui(self, gui):
        self._gui = gui

    def _read_output(self, pipe):
        """后台线程读取子进程输出，过滤无关警告"""
        # 需要过滤的噪音行关键词
        _NOISE_KEYWORDS = (
            "CryptographyDeprecationWarning",
            "TripleDES has been moved",
            "cryptography on a 32-bit Python",
            "from cryptography.hazmat",
        )
        try:
            for line in iter(pipe.readline, ""):
                if line:
                    stripped = line.rstrip()
                    # 跳过 paramiko/cryptography 的噪音警告
                    if not any(kw in stripped for kw in _NOISE_KEYWORDS):
                        self._log_queue.put(stripped)
        except (ValueError, OSError):
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass
            self._log_queue.put(None)  # EOF 信号

    def _poll_log_queue(self):
        """定时轮询日志队列，更新 GUI"""
        try:
            while True:
                line = self._log_queue.get_nowait()
                if line is None:
                    self._on_process_end()
                    return
                self._log_callback(line)
        except queue.Empty:
            pass
        if self._running:
            if self._gui:
                self._gui.after(100, self._poll_log_queue)

    def start(self, cmd, input_str=None, env=None):
        """启动子进程"""
        if self._running:
            return False

        self._stop_flag.clear()
        self._running = True
        self._clear_stop_flag()  # 清掉上次残留的停止标志，避免新任务一开始就退出

        try:
            # 强制子进程使用 UTF-8 模式，解决 Windows 下中文/emoji 乱码
            # -X utf8: Python 3.7+ 命令行参数，优先级最高
            # PYTHONIOENCODING: 环境变量兜底
            proc_env = os.environ.copy()
            proc_env["PYTHONIOENCODING"] = "utf-8"
            proc_env["PYTHONUTF8"] = "1"
            proc_env["PYTHONUNBUFFERED"] = "1"  # 禁用输出缓冲，实时显示日志
            if env:
                proc_env.update(env)

            # 源码模式：在解释器后插入 -u(无缓冲) + -X utf8(UTF-8模式)；
            # exe 模式子进程是 exe 自身，靠上面的 PYTHONUNBUFFERED/PYTHONUTF8 生效
            if not getattr(sys, "frozen", False) and len(cmd) >= 2:
                cmd = [cmd[0], "-u", "-X", "utf8"] + cmd[1:]

            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if input_str else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=BASE_DIR,
                env=proc_env,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )

            if input_str:
                self._proc.stdin.write(input_str)
                self._proc.stdin.flush()
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass

            self._reader_thread = threading.Thread(
                target=self._read_output,
                args=(self._proc.stdout,),
                daemon=True,
            )
            self._reader_thread.start()

            if self._gui:
                self._gui.after(100, self._poll_log_queue)
            return True
        except Exception as e:
            self._running = False
            self._log_callback(f"[错误] 启动进程失败: {e}")
            return False

    def _write_stop_flag(self):
        """写入停止标志文件，支持该机制的脚本（run.py）会自行收尾并退出"""
        if not self._stop_flag_path:
            return
        try:
            with open(self._stop_flag_path, "w", encoding="utf-8") as f:
                f.write("stop")
        except Exception:
            pass

    def _clear_stop_flag(self):
        if not self._stop_flag_path:
            return
        try:
            if os.path.exists(self._stop_flag_path):
                os.remove(self._stop_flag_path)
        except Exception:
            pass

    def stop(self):
        """停止子进程：先请求脚本优雅退出（关闭 run.log 等），超时再强制结束

        返回子进程退出码：0 表示脚本正常退出，其它值表示被强制结束。
        """
        if not self._running or self._proc is None:
            return None

        self._stop_flag.set()

        # 先给脚本自己收尾的机会，避免中断到一半、日志文件被占用
        if self._stop_flag_path:
            self._write_stop_flag()
            try:
                self._proc.wait(timeout=self.GRACE_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            self._clear_stop_flag()

        if self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass

        returncode = self._proc.returncode if self._proc is not None else None

        # 等读取线程把子进程最后的收尾输出读完（最多 2 秒），避免末尾日志被丢弃
        thread = self._reader_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

        self._flush_queue()  # 停止过程中堆积的日志立即推送到界面
        self._cleanup()
        return returncode

    def _flush_queue(self):
        """把队列中剩余的日志立即推送给界面（进程停止/结束时调用，防止末尾日志丢失）"""
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            if line is not None:
                self._log_callback(line)

    def _on_process_end(self):
        """子进程自然结束后的清理"""
        returncode = self._proc.poll() if self._proc is not None else None
        self._cleanup()
        if returncode is None:
            self._log_callback("\n[系统] 进程已结束")
        else:
            self._log_callback(f"\n[系统] 进程已结束（退出码: {returncode}）")
        if self._on_finished:
            try:
                self._on_finished()
            except Exception:
                pass

    def _cleanup(self):
        """清理资源，防止内存泄漏"""
        self._running = False
        if self._proc:
            try:
                if self._proc.stdout:
                    self._proc.stdout.close()
            except Exception:
                pass
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            self._proc = None

        # 清空队列
        while not self._log_queue.empty():
            try:
                self._log_queue.get_nowait()
            except queue.Empty:
                break

        self._reader_thread = None
        gc.collect()

    def is_running(self):
        return self._running


# ===================== 设备编辑对话框 =====================
# ===================== 统一勾选控件 =====================
# 桌面工具里所有复选框都用这个自绘控件：尺寸与配色不受系统主题 / DPI 影响，
# 与锁图标、文件夹图标、「显示原文」对勾共用同一套画法。
CHECK_ICON_SIZE = 16


class CheckIcon(tk.Frame):
    """自绘勾选框（可带文字），语义对齐 tk.Checkbutton 的常用部分

    - variable：tk.BooleanVar；被程序改动（如「全选」联动）也会自动重绘；
    - command：点击后回调，调用前变量已翻转（与 Checkbutton 一致）；
    - configure(bg=/fg=/state=)：跟随父容器配色，state=DISABLED 时灰显且不响应点击；
    - 键盘：Tab 聚焦后按空格切换。
    """

    def __init__(self, parent, text="", variable=None, command=None,
                 bg=THEME["bg"], fg=THEME["text"], size=CHECK_ICON_SIZE,
                 font=None, bold=False, state=tk.NORMAL):
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0)
        self._var = variable if variable is not None else tk.BooleanVar(value=False)
        self._cmd = command
        self._state = state
        self._bg = bg
        self._fg = fg
        self._size = size
        self._hover = False

        self._canvas = tk.Canvas(self, width=size, height=size, bg=bg,
                                 highlightthickness=0, bd=0, cursor="hand2")
        self._canvas.pack(side=tk.LEFT)
        self._label = None
        if text:
            self._label = tk.Label(self, text=text, bg=bg, fg=fg, cursor="hand2",
                                   font=font or (FONT_FAMILY, 10, "bold" if bold else "normal"))
            self._label.pack(side=tk.LEFT, padx=(6, 0))

        for widget in (self._canvas, self._label):
            if widget is None:
                continue
            widget.bind("<Button-1>", self._on_click)
            widget.bind("<Enter>", lambda e: self._set_hover(True))
            widget.bind("<Leave>", lambda e: self._set_hover(False))

        self.configure(takefocus=True)
        self.bind("<space>", self._on_click)
        self.bind("<Destroy>", self._on_destroy)
        self._trace = self._var.trace_add("write", lambda *a: self._paint())
        self._paint()

    def configure(self, **kwargs):
        """支持 bg / fg / state，其余交给 Frame；Checkbutton 的旧选项直接忽略"""
        bg = kwargs.pop("bg", None)
        fg = kwargs.pop("fg", None)
        state = kwargs.pop("state", None)
        kwargs.pop("activebackground", None)
        kwargs.pop("selectcolor", None)

        canvas = getattr(self, "_canvas", None)
        label = getattr(self, "_label", None)
        if bg is not None:
            self._bg = bg
            if canvas is not None:
                canvas.configure(bg=bg)
            if label is not None:
                label.configure(bg=bg)
        if fg is not None:
            self._fg = fg
            if label is not None:
                label.configure(fg=fg)
        if state is not None:
            self._state = state
            cursor = "arrow" if state == tk.DISABLED else "hand2"
            if canvas is not None:
                canvas.configure(cursor=cursor)
            if label is not None:
                label.configure(cursor=cursor)
        tk.Frame.configure(self, bg=self._bg, **kwargs)
        if canvas is not None:
            self._paint()

    config = configure

    def set(self, value):
        self._var.set(bool(value))

    def get(self):
        return bool(self._var.get())

    def invoke(self):
        """切换勾选态并触发回调（禁用时直接返回）"""
        if self._state == tk.DISABLED:
            return
        self._var.set(not self._var.get())
        if self._cmd is not None:
            self._cmd()

    def _on_click(self, event=None):
        self.invoke()

    def _set_hover(self, hover):
        if self._hover == hover:
            return
        self._hover = hover
        self._paint()

    def _paint(self):
        """重绘：未选中为空心细框，选中为淡主色底 + 主色对勾，禁用为灰色"""
        canvas = getattr(self, "_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        checked = bool(self._var.get())
        disabled = self._state == tk.DISABLED

        if disabled:
            border = THEME["check_disabled"]
            mark = THEME["check_disabled"]
            fill = THEME["disabled_bg"] if checked else self._bg
        else:
            border = THEME["primary"] if (self._hover and not checked) else THEME["check_border"]
            mark = THEME["primary"]
            fill = THEME["check_fill"] if checked else self._bg

        x0, y0 = 2, 2
        x1, y1 = self._size - 3, self._size - 3
        canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline=border, width=1)
        if checked:
            canvas.create_line(x0 + 3, y0 + 6, x0 + 5, y0 + 9, x0 + 9, y0 + 3,
                               fill=mark, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)

    def _on_destroy(self, event=None):
        # 只处理自身的销毁事件（子控件销毁也会冒泡到父级）
        if event is not None and event.widget is not self:
            return
        try:
            self._var.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass


class ChoiceIcon(CheckIcon):
    """自绘「多选一」控件：与勾选框同一套尺寸/配色，仅把选择语义换成互斥

    - variable 为 tk.StringVar（或其他类型），value 为本项代表的值；
    - 点击后把 variable 置为本项的值（已选中时点击无动作），再触发 command；
    - 同一 variable 上的多项会互相重绘（变量变化统一走 trace）；
    - shape：``"square"`` 画方框 + 对勾（与设备列表勾选样式完全一致，默认），
      ``"circle"`` 画圆环 + 圆点（传统单选外观）。
    """

    def __init__(self, parent, text="", variable=None, value=None, command=None,
                 bg=THEME["bg"], fg=THEME["text"], size=CHECK_ICON_SIZE,
                 font=None, bold=False, state=tk.NORMAL, shape="square"):
        self._value = value          # 必须在父类 __init__ 之前赋值：父类结尾会调用 _paint
        self._shape = shape
        super().__init__(parent, text=text, variable=variable, command=command,
                         bg=bg, fg=fg, size=size, font=font, bold=bold, state=state)

    def set(self, value):
        """按值赋值（父类的 bool 语义不适用）"""
        self._var.set(value)

    def invoke(self):
        if self._state == tk.DISABLED or self._var.get() == self._value:
            return
        self._var.set(self._value)
        if self._cmd is not None:
            self._cmd()

    def _paint(self):
        """重绘：选中为淡主色底 + 主色标记（方框对勾 / 圆环圆点），禁用为灰色"""
        canvas = getattr(self, "_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        selected = self._var.get() == self._value
        disabled = self._state == tk.DISABLED

        if disabled:
            border = THEME["check_disabled"]
            mark = THEME["check_disabled"]
            fill = THEME["disabled_bg"] if selected else self._bg
        else:
            if self._shape == "square":
                # 与 CheckIcon 取色规则完全一致：勾选后边框保持灰色，仅悬停未选项时高亮
                border = (THEME["primary"] if (self._hover and not selected)
                          else THEME["check_border"])
            else:
                border = (THEME["primary"] if (selected or self._hover)
                          else THEME["check_border"])
            mark = THEME["primary"]
            fill = THEME["check_fill"] if selected else self._bg

        x0, y0 = 2, 2
        x1, y1 = self._size - 3, self._size - 3

        if self._shape == "square":
            canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline=border, width=1)
            if selected:
                canvas.create_line(x0 + 3, y0 + 6, x0 + 5, y0 + 9, x0 + 9, y0 + 3,
                                   fill=mark, width=2, capstyle=tk.ROUND,
                                   joinstyle=tk.ROUND)
            return

        canvas.create_oval(x0, y0, x1, y1, fill=fill, outline=border, width=1)
        if selected:
            center = self._size / 2
            radius = self._size / 4
            canvas.create_oval(center - radius, center - radius,
                               center + radius, center + radius, fill=mark, outline=mark)


# 设备类型可选值（添加/编辑设备时下拉选择）
DEVICE_TYPES = ("IFT", "CCU", "ECU", "ZCU3", "ZCU1")


class DeviceDialog(tk.Toplevel):
    """添加/编辑设备的对话框"""

    def __init__(self, parent, title, device=None, existing_ips=None):
        super().__init__(parent)
        self.title(title)
        self.configure(bg=THEME["bg"])
        self.result = None
        # 已存在的设备 IP（用于去重校验；编辑时不含当前设备自身 IP）
        self._existing_ips = {normalize_ip(ip) for ip in (existing_ips or [])}
        self.geometry("380x280")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        # 居中
        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = 380, 280
        x = px + (pw - w) // 2
        y = py + (ph - h) // 2
        self.geometry(f"{w}x{h}+{x}+{y}")

        frame = ttk.Frame(self, padding=15)
        frame.pack(fill=tk.BOTH, expand=True)

        fields = [
            ("IP 地址:", "ip", ""),
            ("端口:", "port", "8888"),
            ("用户名:", "username", ""),
            ("密码:", "password", ""),
            ("设备类型:", "device_type", "IFT"),
        ]

        self.entries = {}
        for i, (label, key, default) in enumerate(fields):
            ttk.Label(frame, text=label).grid(row=i, column=0, sticky=tk.W, pady=5)
            if key == "device_type":
                # 设备类型固定下拉，只能从预设值中选择
                combo = ttk.Combobox(frame, width=28, state="readonly", values=DEVICE_TYPES)
                combo.grid(row=i, column=1, sticky=tk.EW, pady=5, padx=(10, 0))
                current = str(device[key]) if (device and key in device
                                               and device[key] in DEVICE_TYPES) else default
                combo.set(current)
                self.entries[key] = combo
            else:
                show = "*" if key == "password" else ""
                entry = ttk.Entry(frame, width=30, show=show)
                entry.grid(row=i, column=1, sticky=tk.EW, pady=5, padx=(10, 0))
                if device and key in device:
                    entry.insert(0, str(device[key]))
                else:
                    entry.insert(0, default)
                self.entries[key] = entry

        frame.columnconfigure(1, weight=1)

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=len(fields), column=0, columnspan=2, pady=(15, 0))
        ttk.Button(btn_frame, text="确定", command=self._on_ok, width=10).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="取消", command=self.destroy, width=10).pack(side=tk.LEFT, padx=5)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

    def _on_ok(self):
        try:
            port = int(self.entries["port"].get())
        except ValueError:
            messagebox.showwarning("输入错误", "端口必须为数字", parent=self)
            return

        raw_ip = self.entries["ip"].get().strip()
        if not raw_ip:
            messagebox.showwarning("输入错误", "IP 地址不能为空", parent=self)
            return
        ip = normalize_ip(raw_ip)
        if ip in self._existing_ips:
            messagebox.showwarning("IP重复", "IP重复，请重新输入", parent=self)
            return

        self.result = {
            "ip": ip,
            "port": port,
            "username": self.entries["username"].get().strip(),
            "password": self.entries["password"].get().strip(),
            "device_type": self.entries["device_type"].get().strip(),
        }
        self.destroy()


# ===================== 配置编辑对话框 =====================
class ConfigDialog(tk.Toplevel):
    """编辑配置对话框：只开放常用参数

    - 存储磁盘：只读，只能通过文件夹图标选择目录；
    - 其余项全部手输：整数项按 FIELDS 的 [最小, 最大] 校验，
      内存高低差阈值为小数（最多两位，单位 M）。
    """

    # (显示名, config 键, 最小值, 最大值, 小数位数；0 表示整数)
    # 最大值填 None 表示动态上限，见 _resolve_high（当前仅「连续满盘轮数」以总轮次为上限）
    FIELDS = (
        ("日志存储磁盘清理阈值(%):", "disk_usage_threshold", 1, 99, 0),
        ("采集间隔(分钟):", "collect_interval_min", 1, 60, 0),
        ("日志下载间隔(小时):", "log_download_interval_hours", 1, 24, 0),
        ("总轮次:", "total_rounds", 1, 100000, 0),
        ("并发数:", "concurrency", 2, 6, 0),
        ("每日内存告警次数:", "mem_push_daily_limit", 1, 10, 0),
        ("CPU告警阈值(%):", "cpu_warning_threshold", 1, 100, 0),
        ("容器CPU阈值(%):", "container_cpu_warning_threshold", 1, 100, 0),
        ("总内存越限阈值(%):", "mem_usage_threshold", 1, 99, 0),
        ("内存高低差阈值(M):", "mem_diff_threshold", 0.0, 100000.0, 2),
        ("设备总磁盘使用率越限判定(%):", "device_disk_usage_threshold", 1, 99, 0),
        ("设备磁盘始终消耗增长判定(%):", "device_disk_growth_threshold", 1, 99, 0),
        ("设备磁盘连续满盘轮数判定:", "device_disk_full_rounds", 1, None, 0),
        ("Web端口:", "web_port", 1, 65535, 0),
    )

    # 旧配置缺键时的回填值：用配置模块的 getter 取有效值，避免输入框空白导致无法保存
    FALLBACK_GETTERS = {
        "storage_disk": get_storage_disk,
        "disk_usage_threshold": get_disk_usage_threshold,
        "collect_interval_min": get_collect_interval_minutes,
        "log_download_interval_hours": get_log_download_interval_hours,
        "total_rounds": get_total_rounds,
        "concurrency": get_concurrency,
        "mem_push_daily_limit": get_mem_push_limit,
        "cpu_warning_threshold": get_cpu_threshold,
        "container_cpu_warning_threshold": get_container_cpu_threshold,
        "mem_usage_threshold": get_mem_usage_threshold,
        "mem_diff_threshold": get_mem_diff_threshold,
        "device_disk_usage_threshold": get_device_disk_usage_threshold,
        "device_disk_growth_threshold": get_device_disk_growth_threshold,
        "device_disk_full_rounds": get_device_disk_full_rounds,
        "web_port": get_web_port,
    }

    def __init__(self, parent, config):
        super().__init__(parent)
        # 兼容旧配置：无 concurrency 键时回退旧键 download_concurrency 的值显示
        config = dict(config)
        if config.get("concurrency") is None:
            config["concurrency"] = get_concurrency(config)
        # 「连续满盘轮数」的上限依赖总轮次，这里先记下初始值供校验兜底
        self._total_rounds = config.get("total_rounds")
        self.title("编辑配置")
        self.configure(bg=THEME["bg"])
        self.result = None
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        frame = ttk.Frame(self, padding=15)
        frame.pack(fill=tk.BOTH, expand=True)

        # ---- 存储磁盘：只读 + 文件夹图标选择 ----
        ttk.Label(frame, text="存储磁盘:").grid(row=0, column=0, sticky=tk.W, pady=6)
        disk_row = ttk.Frame(frame)
        disk_row.grid(row=0, column=1, sticky=tk.EW, pady=6, padx=(10, 0))
        self.disk_var = tk.StringVar(value=str(self._initial_text(config, "storage_disk")))
        disk_entry = ttk.Entry(disk_row, textvariable=self.disk_var, width=28,
                               state="readonly")
        disk_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._build_folder_icon(disk_row, self._choose_disk).pack(side=tk.LEFT, padx=(6, 0))

        # ---- 其余参数：全部手输 ----
        self.entries = {}
        for i, (label, key, _lo, _hi, _dec) in enumerate(self.FIELDS, start=1):
            ttk.Label(frame, text=label).grid(row=i, column=0, sticky=tk.W, pady=6)
            entry = ttk.Entry(frame, width=31)
            entry.grid(row=i, column=1, sticky=tk.EW, pady=6, padx=(10, 0))
            entry.insert(0, str(self._initial_text(config, key)))
            self.entries[key] = entry

        frame.columnconfigure(1, weight=1)

        row_hint = len(self.FIELDS) + 1
        ttk.Label(frame,
                  text="存储磁盘请点击右侧文件夹图标选择；采集间隔 1~60 分钟、日志下载间隔 1~24 小时；"
                       "设备磁盘连续满盘轮数不超过总轮次；内存高低差阈值最多两位小数，其余项填写整数。",
                  style="Muted.TLabel").grid(row=row_hint, column=0, columnspan=2,
                                             sticky=tk.W, pady=(12, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=row_hint + 1, column=0, columnspan=2, pady=(14, 0))
        ttk.Button(btn_frame, text="确定", width=10,
                   command=self._on_ok).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_frame, text="取消", width=10,
                   command=self.destroy).pack(side=tk.LEFT)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

        # 居中显示
        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")
        disk_entry.focus_set()

    @staticmethod
    def _build_folder_icon(parent, command):
        """自绘文件夹小图标（24x20 画布，不依赖图片资源）"""
        canvas = tk.Canvas(parent, width=24, height=20, bg=THEME["bg"],
                           highlightthickness=1, highlightbackground=THEME["border"],
                           cursor="hand2")
        # 文件夹：顶部小标签 + 下方主体
        canvas.create_rectangle(4, 6, 11, 9, fill=FOLDER_FILL, outline=FOLDER_FILL)
        canvas.create_rectangle(3, 8, 21, 18, fill=FOLDER_FILL, outline=FOLDER_EDGE)
        canvas.bind("<Button-1>", lambda e: command())
        return canvas

    def _choose_disk(self):
        """选择存储磁盘目录"""
        initial = self.disk_var.get().strip()
        if not initial or not os.path.isdir(initial):
            initial = BASE_DIR
        path = filedialog.askdirectory(parent=self, title="选择存储磁盘目录",
                                       initialdir=initial)
        if path:
            self.disk_var.set(os.path.abspath(path))

    def _on_ok(self):
        disk = self.disk_var.get().strip()
        if not disk:
            messagebox.showwarning("输入错误", "请选择存储磁盘目录", parent=self)
            return
        if not os.path.isdir(disk):
            if not messagebox.askyesno("目录不存在",
                                       f"目录不存在：\n{disk}\n\n仍要保存吗？",
                                       parent=self):
                return

        # 值为 str/int/float 混合的配置字典
        values: dict[str, Any] = {"storage_disk": disk}
        for label, key, low, high, decimals in self.FIELDS:
            text = self.entries[key].get().strip()
            name = label.rstrip(":：")
            if decimals == 0:
                if not text.isdigit():
                    messagebox.showwarning("输入错误", f"「{name}」必须是纯数字", parent=self)
                    return
                value = int(text)
            else:
                # 小数项：必须是数字，且最多 decimals 位小数
                if not self._is_valid_decimal(text, decimals):
                    messagebox.showwarning(
                        "输入错误",
                        f"「{name}」必须是数字，且最多 {decimals} 位小数", parent=self)
                    return
                value = float(text)
            hi = high if high is not None else self._resolve_high(key, values)
            if not (low <= value <= hi):
                messagebox.showwarning("输入错误",
                                       f"「{name}」需在 {low} ~ {hi} 之间", parent=self)
                return
            values[key] = value

        self.result = values
        self.destroy()

    def _resolve_high(self, key, values):
        """动态上限：字段的 high 为 None 时，以其依赖的配置项（总轮次）为上限"""
        if key == "device_disk_full_rounds":
            total = values.get("total_rounds", self._total_rounds)
            if isinstance(total, int) and total > 0:
                return total
        # 兜底：依赖项尚未解析或非法时退回初始配置里的值
        total = self._total_rounds
        return total if isinstance(total, int) and total > 0 else 1

    def _initial_text(self, config, key):
        """输入框初值：配置里有值就用原值，缺键时用 getter 的有效值回填"""
        raw = config.get(key)
        if raw is None:
            getter = self.FALLBACK_GETTERS.get(key)
            if getter is not None:
                try:
                    raw = getter(config)
                except Exception:  # noqa: BLE001  配置异常时退回空白，交给保存校验提示
                    raw = ""
        return "" if raw is None else raw

    @staticmethod
    def _is_valid_decimal(text, max_dec):
        """校验是否为合法小数（非负、整数部分纯数字、小数部分不超过 max_dec 位）"""
        if not text:
            return False
        parts = text.split(".")
        if len(parts) > 2 or not parts[0].isdigit():
            return False
        if len(parts) == 2:
            if not parts[1].isdigit() or len(parts[1]) > max_dec:
                return False
        return True


# ===================== 推送设置（锁图标三连点）=====================
# 入口刻意不做成按钮：锁图标不响应单击，只有 600ms 内连点 3 次才打开设置窗口，
# 避免现场随手改掉告警推送地址（改完立即生效，下一轮告警就会发到新群）。
LOCK_CLICK_TIMES = 3            # 触发所需连点次数
LOCK_CLICK_INTERVAL_MS = 600    # 相邻两次点击的最大间隔，超时清零重算
LOCK_FLASH_MS = 100             # 每次点击的闪烁时长
LOCK_CANVAS_SIZE = 24           # 画布尺寸（含留白）
LOCK_ICON_BOX = (3, 2, 21, 21)  # 锁图形本体范围（含描边）：留白处点击不计数


class WebhookDialog(tk.Toplevel):
    """告警推送（企业微信 webhook）设置窗口

    - 默认掩码显示（``...?key=****abcd``），点亮「显示原文」前的对勾才展开真实地址；
    - 未展开原文时输入框只读，等价于「没有改动」，避免把掩码误存成真实地址；
    - 测试发送在后台线程执行（@all），不阻塞界面；
    - result：None=未修改；""=停用推送；其他=新的 webhook 地址。
    """

    def __init__(self, parent, current=""):
        super().__init__(parent)
        self.configure(bg=THEME["bg"])
        self.result = None
        self._current = str(current or "").strip()
        self._test_queue = queue.Queue()
        self._testing = False

        self.title("推送设置")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        frame = ttk.Frame(self, padding=15)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="企业微信群机器人 webhook 地址（留空表示停用推送）").grid(
            row=0, column=0, columnspan=2, sticky=tk.W)

        self.var = tk.StringVar(value=mask_webhook_url(self._current))
        self.entry = ttk.Entry(frame, textvariable=self.var, width=52, state="readonly")
        self.entry.grid(row=1, column=0, columnspan=2, sticky=tk.EW, pady=(6, 4))

        # 显示原文：统一自绘勾选控件（全项目同一套样式）
        self._reveal_var = tk.BooleanVar(value=False)
        self._reveal_check = CheckIcon(frame, text="显示原文",
                                       variable=self._reveal_var,
                                       command=self._toggle_reveal, bg=THEME["bg"])
        self._reveal_check.grid(row=2, column=0, sticky=tk.W)

        self._state_label = ttk.Label(frame, text=self._status_text(), style="Muted.TLabel")
        self._state_label.grid(row=2, column=1, sticky=tk.E)

        ttk.Label(frame, text="地址形如 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=2, sticky=tk.W,
                                             pady=(8, 0))

        frame.columnconfigure(0, weight=1)

        btn_row = ttk.Frame(frame)
        btn_row.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(14, 0))
        self._test_btn = ttk.Button(btn_row, text="测试发送", command=self._on_test, width=10)
        self._test_btn.pack(side=tk.LEFT)
        ttk.Button(btn_row, text="保存", command=self._on_save, width=10).pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="取消", command=self.destroy, width=10).pack(
            side=tk.RIGHT, padx=(0, 8))
        ttk.Button(btn_row, text="停用推送", command=self._on_clear, width=10).pack(
            side=tk.RIGHT, padx=(0, 8))

        self.bind("<Escape>", lambda e: self.destroy())

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _status_text(self):
        """当前状态：掩码尾号便于核对，不暴露完整 key"""
        if not self._current:
            return "当前：未启用"
        tail = webhook_tail(self._current)
        return f"当前：已启用（key 尾号 {tail}）" if tail else "当前：已启用"

    def _toggle_reveal(self):
        """展开/收起真实地址；收起时恢复只读，防止误改掩码文本"""
        if self._reveal_var.get():
            self.var.set(self._current)
            self.entry.configure(state=tk.NORMAL)
            self.entry.icursor(tk.END)
            self.entry.focus_set()
        else:
            self.var.set(mask_webhook_url(self._current))
            self.entry.configure(state="readonly")

    def _on_test(self):
        """测试发送：后台线程执行，结果经队列回到主线程"""
        if self._testing:
            return
        url = self.var.get().strip() if self._reveal_var.get() else self._current
        if not url:
            messagebox.showwarning("提示", "请先填写 webhook 地址", parent=self)
            return
        if not url.lower().startswith(("http://", "https://")):
            messagebox.showwarning("输入错误", "地址必须以 http:// 或 https:// 开头", parent=self)
            return

        self._testing = True
        self._test_btn.configure(state=tk.DISABLED)

        def worker():
            self._test_queue.put(send_test_message(url))

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, self._poll_test)

    def _poll_test(self):
        if not self.winfo_exists():
            # 测试期间窗口被关掉：不再排下一轮轮询
            return
        try:
            ok = self._test_queue.get_nowait()
        except queue.Empty:
            self.after(100, self._poll_test)
            return
        self._testing = False
        if self.winfo_exists():
            self._test_btn.configure(state=tk.NORMAL)
            if ok:
                messagebox.showinfo("测试结果", "发送成功，请到群里确认是否收到测试消息", parent=self)
            else:
                messagebox.showerror("测试结果", "发送失败：地址无效或网络不通，详见运行日志", parent=self)

    def _on_save(self):
        if not self._reveal_var.get():
            # 没展开原文 = 没有改动
            self.destroy()
            return
        url = self.var.get().strip()
        if url and not url.lower().startswith(("http://", "https://")):
            messagebox.showwarning("输入错误", "地址必须以 http:// 或 https:// 开头", parent=self)
            return
        if url == self._current:
            self.destroy()
            return
        if not messagebox.askyesno(
                "确认修改",
                "修改后旧地址立即作废，下一次告警将发往新地址。\n\n确定保存吗？",
                parent=self):
            return
        self.result = url
        self.destroy()

    def _on_clear(self):
        if not self._current:
            messagebox.showinfo("提示", "当前未配置推送地址", parent=self)
            return
        if not messagebox.askyesno("确认停用",
                                   "停用后不再推送任何告警消息，确定吗？", parent=self):
            return
        self.result = ""
        self.destroy()


# ===================== CPU 加压对话框 =====================
# 加压模式：all=全逻辑核（用设备 nproc），four=4核，two=2核。
# 都是 stress --cpu N —— 只决定起几个 worker，不做核绑定（设备上 stress 1.0.4 无 affinity 参数）。
STRESS_MODE_LABELS = {"all": "全逻辑核", "four": "4核", "two": "2核"}
STRESS_MODE_WORKERS = {"four": 4, "two": 2}


def stress_workers(mode, cores):
    """按模式算并发 worker 数：全逻辑核取设备核数，其余用固定值"""
    return cores if mode == "all" else STRESS_MODE_WORKERS.get(mode, 4)


class CpuStressDialog(tk.Toplevel):
    """CPU 加压参数对话框

    - 两种加压模式互斥：加压全逻辑核 / 加压4核；
    - 时长、间隔、轮次统一作用于所选模式，有最低值限制。
    """

    DEFAULT_DURATION = 60
    DEFAULT_INTERVAL = 60
    DEFAULT_ROUNDS = 1
    MIN_DURATION = 10
    MIN_INTERVAL = 10
    MIN_ROUNDS = 1

    def __init__(self, parent, devices=None):
        super().__init__(parent)
        self.title("CPU 加压")
        self.configure(bg=THEME["bg"])
        self.result = None
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        device_count = len(devices or [])
        width, height = 430, 330
        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"{width}x{height}+{px + (pw - width) // 2}+{py + (ph - height) // 2}")

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)

        # 不选设备：默认对配置里的全部设备加压
        tk.Label(frame, text=f"目标：全部设备（共 {device_count} 台）",
                 bg=THEME["bg"], fg=THEME["text"], font=(FONT_FAMILY, 10, "bold"),
                 anchor=tk.W).grid(row=0, column=0, columnspan=2, sticky=tk.W)

        # 三种模式互斥，但用与设备列表完全相同的方形勾选样式（shape="square"）
        self._var_mode = tk.StringVar(value="all")
        for row, (value, text) in enumerate(
                (("all", "加压全逻辑核"), ("four", "加压4核"), ("two", "加压2核")), start=1):
            ChoiceIcon(frame, text=text, variable=self._var_mode, value=value,
                       bg=THEME["bg"], shape="square").grid(
                row=row, column=0, columnspan=2, sticky=tk.W,
                pady=(12 if row == 1 else 3, 3))

        self._entries = {}
        fields = (
            ("加压时长(s):", "duration", self.DEFAULT_DURATION, self.MIN_DURATION),
            ("加压间隔(s):", "interval", self.DEFAULT_INTERVAL, self.MIN_INTERVAL),
            ("加压轮次:", "rounds", self.DEFAULT_ROUNDS, self.MIN_ROUNDS),
        )
        for row, (label, key, default, _minimum) in enumerate(fields, start=4):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky=tk.W, pady=4)
            entry = ttk.Entry(frame, width=12)
            entry.insert(0, str(default))
            entry.grid(row=row, column=1, sticky=tk.W, pady=4, padx=(10, 0))
            self._entries[key] = entry

        ttk.Label(frame,
                  text="时长、间隔最低 10s，轮次最低 1 次；三种加压模式只能选一个。",
                  style="Muted.TLabel").grid(row=7, column=0, columnspan=2,
                                             sticky=tk.W, pady=(10, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=8, column=0, columnspan=2, pady=(14, 0))
        ttk.Button(btn_frame, text="确认", command=self._on_ok, width=10).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="取消", command=self.destroy, width=10).pack(side=tk.LEFT, padx=5)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

    def _on_ok(self):
        values = {}
        for label, key, _default, minimum in (
                ("加压时长", "duration", self.DEFAULT_DURATION, self.MIN_DURATION),
                ("加压间隔", "interval", self.DEFAULT_INTERVAL, self.MIN_INTERVAL),
                ("加压轮次", "rounds", self.DEFAULT_ROUNDS, self.MIN_ROUNDS)):
            raw = self._entries[key].get().strip()
            try:
                value = int(raw)
            except ValueError:
                messagebox.showwarning("提示", f"{label}必须是整数", parent=self)
                return
            if value < minimum:
                messagebox.showwarning("提示", f"{label}不能小于 {minimum}", parent=self)
                return
            values[key] = value

        self.result = {
            "mode": self._var_mode.get(),
            "duration": values["duration"],
            "interval": values["interval"],
            "rounds": values["rounds"],
        }
        self.destroy()


# ===================== 加压记录（写入设备库 device_issue） =====================
# issue_type = "cpustress"：与采集期的问题记录（pidstat/exceptionlog/dbcentertimeout）共用一张表，
# 便于事后把「压力窗口」和「指标异常」对齐。分析侧按 issue_type 精确取值，新增类型不会影响
# 现有三段展示；round 固定写 0，表示「非采集轮次」。
STRESS_ISSUE_TYPE = "cpustress"


def _now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _stress_record_dumps(record):
    return json.dumps(record, ensure_ascii=False, indent=2)


def stress_record_open(ip, params, cores, workers):
    """加压开始前先落一条记录（即使中途崩溃也能看到压过压）。

    返回 (row_id, record, 提示信息)。设备库不存在时 row_id 为 None（尚未采集过的设备）。
    """
    record = {
        "kind": "cpu",
        "mode": STRESS_MODE_LABELS.get(params["mode"], params["mode"]),
        "cores": cores,
        "workers": workers,
        "duration": params["duration"],
        "interval": params["interval"],
        "rounds": params["rounds"],
        "start": _now_text(),
        "end": "",
        "status": "进行中",
        "rounds_done": 0,
        "rounds_failed": 0,
        "detail": [],
    }
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return None, record, "设备库不存在（该设备还没采集过），本次加压不写记录"
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            # 监控线程可能同时在写同一个库，等锁而不是直接报 database is locked
            conn.execute("PRAGMA busy_timeout=5000")
            cur = conn.execute(DatabaseOperations.INSERT_DEVICE_ISSUE,
                               (ip, record["start"], 0, STRESS_ISSUE_TYPE,
                                _stress_record_dumps(record)))
            conn.commit()
            return cur.lastrowid, record, ""
        finally:
            conn.close()
    except sqlite3.Error as e:
        return None, record, f"写加压记录失败：{e}"


def stress_record_close(ip, row_id, record):
    """加压结束后回填同一条记录（结束时间/状态/每轮结果）"""
    if not row_id:
        return ""
    # 调用方没显式给结果状态时按正常完成处理，避免记录永远停在「进行中」
    if record.get("status", "进行中") == "进行中":
        record["status"] = "完成"
    record["end"] = _now_text()
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(DatabaseOperations.UPDATE_DEVICE_ISSUE_DATA,
                         (_stress_record_dumps(record), row_id))
            conn.commit()
            return ""
        finally:
            conn.close()
    except sqlite3.Error as e:
        return f"回填加压记录失败：{e}"


# ===================== 前置操作对话框 =====================
class PreProcessDialog(tk.Toplevel):
    """前置操作对话框：左侧勾选要执行的操作（可多选、支持全选），右侧填写对应参数。

    确认后由 gui_tool 以子任务（pre_process.py）方式对全部设备执行。
    """

    DEFAULT_SECONDS = 432000
    WIDTH, HEIGHT = 620, 320

    def __init__(self, parent, device_count=0):
        super().__init__(parent)
        self.title("前置操作")
        self.configure(bg=THEME["bg"])
        self.result = None
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}"
                      f"+{px + (pw - self.WIDTH) // 2}+{py + (ph - self.HEIGHT) // 2}")

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(1, weight=1)

        tk.Label(frame, text=f"目标：全部设备（共 {device_count} 台）",
                 bg=THEME["bg"], fg=THEME["text"], font=(FONT_FAMILY, 10, "bold"),
                 anchor=tk.W).grid(row=0, column=0, columnspan=2, sticky=tk.W)

        # ---------- 左：操作项 ----------
        left = ttk.LabelFrame(frame, text="操作项", style="Card.TLabelframe", padding=10)
        left.grid(row=1, column=0, sticky="nsew", pady=(10, 10), padx=(0, 10))

        self._var_nocomm = tk.BooleanVar(value=False)
        self._var_clear = tk.BooleanVar(value=False)
        self._var_all = tk.BooleanVar(value=False)

        CheckIcon(left, text="全选", variable=self._var_all, command=self._on_pick_all,
                  bg=THEME["card"], bold=True).pack(anchor=tk.W, pady=(0, 6))
        ttk.Separator(left, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(0, 6))

        self._cb_nocomm = CheckIcon(
            left, text="无通信复位时长规整", variable=self._var_nocomm,
            command=self._on_pick_op, bg=THEME["card"])
        self._cb_nocomm.pack(anchor=tk.W, pady=3)
        self._cb_clear = CheckIcon(
            left, text="Exception日志清理", variable=self._var_clear,
            command=self._on_pick_op, bg=THEME["card"])
        self._cb_clear.pack(anchor=tk.W, pady=3)

        # ---------- 右：参数 ----------
        right = ttk.LabelFrame(frame, text="参数", style="Card.TLabelframe", padding=10)
        right.grid(row=1, column=1, sticky="nsew", pady=(10, 10))
        right.columnconfigure(1, weight=1)

        tk.Label(right, text="无通信复位时长规整", bg=THEME["card"], fg=THEME["text"],
                 font=(FONT_FAMILY, 10, "bold"), anchor=tk.W).grid(
            row=0, column=0, columnspan=2, sticky=tk.W)
        ttk.Label(right, text="时长(秒):").grid(row=1, column=0, sticky=tk.W, pady=(6, 4))
        self._entry_seconds = ttk.Entry(right, width=14)
        self._entry_seconds.insert(0, str(self.DEFAULT_SECONDS))
        self._entry_seconds.grid(row=1, column=1, sticky=tk.W, padx=(10, 0), pady=(6, 4))
        ttk.Label(right, text="整数，单位为秒；规整后执行 startup_app.sh 使其生效",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=2, sticky=tk.W)

        ttk.Separator(right, orient=tk.HORIZONTAL).grid(
            row=3, column=0, columnspan=2, sticky=tk.EW, pady=12)

        tk.Label(right, text="Exception日志清理", bg=THEME["card"], fg=THEME["text"],
                 font=(FONT_FAMILY, 10, "bold"), anchor=tk.W).grid(
            row=4, column=0, columnspan=2, sticky=tk.W)
        ttk.Label(right, text="无需参数；删除设备 /data/app、/log/app 下的 Exception* 日志文件",
                  style="Muted.TLabel", wraplength=300, justify=tk.LEFT).grid(
            row=5, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))

        # ---------- 底部按钮 ----------
        btns = ttk.Frame(frame)
        btns.grid(row=2, column=0, columnspan=2, pady=(4, 0))
        ttk.Button(btns, text="确认", style="Primary.TButton", width=10,
                   command=self._on_ok).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="取消", width=10, command=self.destroy).pack(side=tk.LEFT)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

        self._sync_state()

    def _on_pick_all(self):
        """全选：一次性勾选/取消所有操作"""
        value = self._var_all.get()
        self._var_nocomm.set(value)
        self._var_clear.set(value)
        self._sync_state()

    def _on_pick_op(self):
        """单项勾选后同步「全选」状态与参数可用性"""
        both = self._var_nocomm.get() and self._var_clear.get()
        self._var_all.set(both)
        self._sync_state()

    def _sync_state(self):
        """未勾选的操作，其参数输入框置灰"""
        self._entry_seconds.configure(
            state=tk.NORMAL if self._var_nocomm.get() else tk.DISABLED)

    def _on_ok(self):
        nocomm = self._var_nocomm.get()
        clear = self._var_clear.get()
        if not nocomm and not clear:
            messagebox.showwarning("提示", "请至少勾选一项操作", parent=self)
            return

        seconds = 0
        if nocomm:
            raw = self._entry_seconds.get().strip()
            try:
                seconds = int(raw)
            except ValueError:
                messagebox.showwarning("提示", "时长必须是整数（单位：秒）", parent=self)
                return
            if seconds <= 0:
                messagebox.showwarning("提示", "时长必须是正整数（单位：秒）", parent=self)
                return

        self.result = {
            "nocommtime": nocomm,
            "clear_exception": clear,
            "seconds": seconds,
        }
        self.destroy()


# ===================== 循环重启对话框 =====================
class LoopRebootDialog(tk.Toplevel):
    """循环重启参数对话框

    每一轮流程：采集全部 APP 的 PID 并入库 → reboot → 等待「重启后等待时间」
              → 重连设备 → 再次采集 PID 并入库 → 与上一次比对
              → 等待「下一轮重启间隔」→ 进入下一轮。

    参数约束：
    - 总轮次：默认 1，范围 1~10000，执行完自动停止；
    - 重启后等待时间：整数秒，默认 150，最小 150，最大 3600，不允许为空；
    - 下一轮重启间隔：固定值 / 随机值二选一
      固定值默认 60，范围 1~3600；
      随机值两个输入框默认 60~120，范围 1~3600，左值必须小于右值。
    """

    DEFAULT_ROUNDS = 1
    MIN_ROUNDS = 1
    MAX_ROUNDS = 10000
    DEFAULT_WAIT = 150
    MIN_WAIT = 150
    MAX_WAIT = 3600
    DEFAULT_FIXED = 60
    DEFAULT_RANDOM_MIN = 60
    DEFAULT_RANDOM_MAX = 120
    MIN_INTERVAL = 1
    MAX_INTERVAL = 3600

    def __init__(self, parent, devices=None):
        super().__init__(parent)
        self.title("循环重启")
        self.configure(bg=THEME["bg"])
        self.result = None
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        device_count = len(devices or [])
        width, height = 470, 405
        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        self.geometry(f"{width}x{height}+{px + (pw - width) // 2}+{py + (ph - height) // 2}")

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)

        tk.Label(frame, text=f"目标：全部设备（共 {device_count} 台）",
                 bg=THEME["bg"], fg=THEME["text"], font=(FONT_FAMILY, 10, "bold"),
                 anchor=tk.W).grid(row=0, column=0, columnspan=3, sticky=tk.W)

        # ---------- 总轮次：执行完自动停止 ----------
        ttk.Label(frame, text="总轮次:").grid(row=1, column=0, sticky=tk.W, pady=(14, 4))
        self._entry_rounds = ttk.Entry(frame, width=12)
        self._entry_rounds.insert(0, str(self.DEFAULT_ROUNDS))
        self._entry_rounds.grid(row=1, column=1, sticky=tk.W, padx=(10, 0), pady=(14, 4))
        ttk.Label(frame, text=f"{self.MIN_ROUNDS}~{self.MAX_ROUNDS}",
                  style="Muted.TLabel").grid(row=1, column=2, sticky=tk.W,
                                             padx=(8, 0), pady=(14, 4))

        # ---------- 重启后等待时间 ----------
        ttk.Label(frame, text="重启后等待时间(s):").grid(
            row=2, column=0, sticky=tk.W, pady=4)
        self._entry_wait = ttk.Entry(frame, width=12)
        self._entry_wait.insert(0, str(self.DEFAULT_WAIT))
        self._entry_wait.grid(row=2, column=1, sticky=tk.W, padx=(10, 0), pady=4)
        ttk.Label(frame, text=f"{self.MIN_WAIT}~{self.MAX_WAIT}",
                  style="Muted.TLabel").grid(row=2, column=2, sticky=tk.W,
                                             padx=(8, 0), pady=4)

        ttk.Separator(frame, orient=tk.HORIZONTAL).grid(
            row=3, column=0, columnspan=3, sticky=tk.EW, pady=12)

        # ---------- 下一轮重启间隔：固定值 / 随机值（单位跟在文字后） ----------
        tk.Label(frame, text="下一轮重启间隔", bg=THEME["bg"], fg=THEME["text"],
                 font=(FONT_FAMILY, 10, "bold"), anchor=tk.W).grid(
            row=4, column=0, columnspan=3, sticky=tk.W)

        self._var_mode = tk.StringVar(value="fixed")
        ChoiceIcon(frame, text="固定值(s)", variable=self._var_mode, value="fixed",
                   bg=THEME["bg"], shape="square", command=self._sync_state).grid(
            row=5, column=0, sticky=tk.W, pady=(10, 4))
        self._entry_fixed = ttk.Entry(frame, width=12)
        self._entry_fixed.insert(0, str(self.DEFAULT_FIXED))
        self._entry_fixed.grid(row=5, column=1, columnspan=2,
                              sticky=tk.W, padx=(10, 0), pady=(10, 4))

        ChoiceIcon(frame, text="随机值(s)", variable=self._var_mode, value="random",
                   bg=THEME["bg"], shape="square", command=self._sync_state).grid(
            row=6, column=0, sticky=tk.W, pady=4)
        rand_wrap = ttk.Frame(frame)
        rand_wrap.grid(row=6, column=1, columnspan=2, sticky=tk.W, padx=(10, 0), pady=4)
        self._entry_rand_min = ttk.Entry(rand_wrap, width=8)
        self._entry_rand_min.insert(0, str(self.DEFAULT_RANDOM_MIN))
        self._entry_rand_min.pack(side=tk.LEFT)
        ttk.Label(rand_wrap, text="~", style="Muted.TLabel").pack(side=tk.LEFT, padx=6)
        self._entry_rand_max = ttk.Entry(rand_wrap, width=8)
        self._entry_rand_max.insert(0, str(self.DEFAULT_RANDOM_MAX))
        self._entry_rand_max.pack(side=tk.LEFT)

        ttk.Label(frame,
                  text=(f"共执行「总轮次」次后自动停止，范围 {self.MIN_ROUNDS}~{self.MAX_ROUNDS}；"
                        f"等待时间 {self.MIN_WAIT}~{self.MAX_WAIT}s；"
                        f"间隔 {self.MIN_INTERVAL}~{self.MAX_INTERVAL}s，"
                        "随机间隔的左值必须小于右值。"),
                  style="Muted.TLabel", wraplength=420, justify=tk.LEFT).grid(
            row=7, column=0, columnspan=3, sticky=tk.W, pady=(10, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=8, column=0, columnspan=3, pady=(14, 0))
        ttk.Button(btn_frame, text="确认", style="Primary.TButton", width=10,
                   command=self._on_ok).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="取消", width=10,
                   command=self.destroy).pack(side=tk.LEFT, padx=5)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

        # ChoiceIcon 点击会写 variable，这里再监听一次，确保两种方式切换都能同步置灰
        self._var_mode.trace_add("write", lambda *a: self._sync_state())
        self._sync_state()

    def _sync_state(self):
        """未选中的那一组间隔输入框置灰"""
        fixed = self._var_mode.get() == "fixed"
        self._entry_fixed.configure(state=tk.NORMAL if fixed else tk.DISABLED)
        rand_state = tk.DISABLED if fixed else tk.NORMAL
        self._entry_rand_min.configure(state=rand_state)
        self._entry_rand_max.configure(state=rand_state)

    @staticmethod
    def _read_int(entry, label, minimum, maximum):
        """读取并校验整数输入；不合法时抛 ValueError（消息直接用于提示）"""
        raw = entry.get().strip()
        if not raw:
            raise ValueError(f"{label}不能为空")
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{label}必须是整数") from None
        if value < minimum:
            raise ValueError(f"{label}不能小于 {minimum}")
        if value > maximum:
            raise ValueError(f"{label}不能大于 {maximum}")
        return value

    def _on_ok(self):
        try:
            rounds = self._read_int(self._entry_rounds, "总轮次",
                                    self.MIN_ROUNDS, self.MAX_ROUNDS)
            wait = self._read_int(self._entry_wait, "重启后等待时间",
                                  self.MIN_WAIT, self.MAX_WAIT)
            if self._var_mode.get() == "fixed":
                fixed = self._read_int(self._entry_fixed, "固定间隔",
                                       self.MIN_INTERVAL, self.MAX_INTERVAL)
                result = {"rounds": rounds, "wait": wait, "mode": "fixed",
                          "interval_fixed": fixed,
                          "interval_min": fixed, "interval_max": fixed}
            else:
                low = self._read_int(self._entry_rand_min, "随机间隔左值",
                                     self.MIN_INTERVAL, self.MAX_INTERVAL)
                high = self._read_int(self._entry_rand_max, "随机间隔右值",
                                      self.MIN_INTERVAL, self.MAX_INTERVAL)
                if low >= high:
                    raise ValueError("随机间隔的左值必须小于右值")
                result = {"rounds": rounds, "wait": wait, "mode": "random",
                          "interval_fixed": None,
                          "interval_min": low, "interval_max": high}
        except ValueError as e:
            messagebox.showwarning("提示", str(e), parent=self)
            return

        self.result = result
        self.destroy()


# ===================== 主界面 =====================
class App(tk.Tk):
    MAX_LOG_LINES = 800

    # 日志标签页：key -> 页标题（每个任务独占一页，互不混排）
    # 「前置操作」与「循环重启」共用一页，统一叫「综合日志」
    LOG_CHANNELS = (
        ("monitor", "监控"),
        ("analyze", "分析"),
        ("web", "数据趋势"),
        ("report", "测试报告"),
        ("stress", "CPU加压"),
        ("preprocess", "综合日志"),
    )
    # 任务 key -> 日志页 key：循环重启没有独立页，输出到「综合日志」
    CHANNEL_ALIASES = {"reboot": "preprocess"}
    # 所有可启动的任务 key（report 与其余任务互斥，但日志自成独立标签页）
    TASK_KEYS = ("monitor", "analyze", "web", "report", "preprocess")
    TASK_TITLES = {
        "monitor": "监控",
        "analyze": "分析",
        "web": "数据趋势",
        "report": "测试报告",
        "preprocess": "前置操作",
    }
    # 测试报告专用日志页（原先与监控共用一页，日志混排且停止按钮互相牵连）
    REPORT_CHANNEL = "report"

    def __init__(self):
        super().__init__()
        self.title("设备监控工具")
        self.geometry("1100x880")
        self.minsize(960, 700)

        setup_style(self)

        # 进程管理器：每个任务一个实例，互不阻塞（监控可与分析/数据趋势并行）
        self._runners = {}
        # 日志标签页控件 / 各页停止按钮
        self._log_widgets = {}
        self._tab_stop_buttons = {}
        self._tab_ids = {}
        self._tick_scheduled = False

        # CPU 加压：后台线程 + 停止事件（直接走 SSH，不经过 ProcessManager）
        self._stress_thread = None
        self._stress_stop = threading.Event()

        # 循环重启：后台线程 + 停止事件（同样直接走 SSH）
        self._reboot_thread = None
        self._reboot_stop = threading.Event()

        # 数据
        self._config = load_config()
        self._devices = self._config.get("devices", [])

        # 报告生成结束后需要自动打开的页面
        self._pending_open = None

        # 上一次选择的 PDF 另存目录（仅本次运行内记忆，用作下次弹窗的默认位置）
        self._last_pdf_copy_dir = None

        # 点击「分析」按钮触发的按需分析：计算期间锁定，避免频繁切换导致错乱
        self._analysis_busy = False
        self._analysis_ip = None
        self._analysis_queue = queue.Queue()
        # 实时内存/CPU 趋势：当前设备、当前指标(mem/cpu)、最近一次数据缓存 (times, series)
        self._realtime_ip = None
        self._realtime_metric = "mem"
        self._realtime_cache = ([], {})
        # 设备列表：勾选集合（批量删除 / 单台编辑）、当前高亮设备、行控件引用
        self._checked_ips = set()
        self._selected_ip = None
        self._row_widgets = {}

        self._build_ui()
        self._refresh_device_list()
        self._refresh_config_display()
        self._refresh_buttons()

        # 关闭窗口时停止子进程
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        atexit.register(self._cleanup_all)

    # ===================== UI 构建 =====================
    def _build_ui(self):
        # 顶部品牌条
        header = tk.Frame(self, bg=THEME["head_bg"])
        header.pack(fill=tk.X)
        header_inner = tk.Frame(header, bg=THEME["head_bg"])
        header_inner.pack(fill=tk.X, padx=16, pady=4)
        tk.Label(header_inner, text="设备监控工具", bg=THEME["head_bg"], fg=THEME["head_fg"],
                 font=(FONT_FAMILY, 15, "bold")).pack(side=tk.LEFT, anchor=tk.S)
        tk.Label(header_inner, text="SSH 采集 · 数据分析 · 数据趋势 · 测试报告",
                 bg=THEME["head_bg"], fg=THEME["head_sub"],
                 font=(FONT_FAMILY, 9)).pack(side=tk.LEFT, anchor=tk.S, padx=(14, 0))

        # 底部状态栏（先占位，保证主区域填满剩余空间）
        ttk.Separator(self, orient=tk.HORIZONTAL).pack(side=tk.BOTTOM, fill=tk.X)
        bottom = tk.Frame(self, bg=THEME["card"], padx=14, pady=6)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        self._status_dot = tk.Label(bottom, text="●", bg=THEME["card"],
                                    fg=THEME["muted"], font=(FONT_FAMILY, 10))
        self._status_dot.pack(side=tk.LEFT)
        self._status_label = ttk.Label(bottom, text="就绪", style="Status.TLabel")
        self._status_label.pack(side=tk.LEFT, padx=(6, 0))

        # 主容器：左右分栏
        main_paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        main_paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self._main_paned = main_paned

        # 最左侧容器：上方实时内存/CPU趋势，下方数据分析结果
        analysis_container = ttk.Frame(main_paned)
        main_paned.add(analysis_container, weight=1)
        analysis_container.rowconfigure(1, weight=1)
        analysis_container.columnconfigure(0, weight=1)
        self._analysis_container = analysis_container

        # ---- 实时内存CPU趋势（底部与「设备管理」栏对齐，见 _align_analysis_panes）----
        realtime_frame = ttk.LabelFrame(analysis_container, text="实时内存CPU趋势",
                                        style="Card.TLabelframe", padding=10)
        realtime_frame.grid(row=0, column=0, sticky="nsew")
        self._realtime_frame = realtime_frame

        self._realtime_dev_label = ttk.Label(realtime_frame, text="未选择设备",
                                             style="Card.TLabel")
        self._realtime_dev_label.pack(anchor=tk.W)

        self._realtime_canvas = tk.Canvas(realtime_frame, bg=THEME["card"],
                                          highlightthickness=1,
                                          highlightbackground=THEME["border"], bd=0,
                                          height=DEVICE_VISIBLE_ROWS * DEVICE_ROW_HEIGHT)
        self._realtime_canvas.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        self._realtime_canvas.bind("<Configure>", self._on_realtime_canvas_resize)

        # 底部：内存 / CPU 左右切换开关（默认内存）
        switch_bar = ttk.Frame(realtime_frame, style="Card.TFrame")
        switch_bar.pack(pady=(8, 0))
        self._btn_metric_mem = tk.Button(switch_bar, text="内存",
                                         command=lambda: self._switch_realtime("mem"))
        self._btn_metric_cpu = tk.Button(switch_bar, text="CPU",
                                         command=lambda: self._switch_realtime("cpu"))
        for _btn in (self._btn_metric_mem, self._btn_metric_cpu):
            _btn.configure(font=(FONT_FAMILY, 9, "bold"), relief=tk.FLAT, bd=0,
                           cursor="hand2", padx=16, pady=3, highlightthickness=0)
        self._btn_metric_mem.pack(side=tk.LEFT)
        self._btn_metric_cpu.pack(side=tk.LEFT)
        self._update_switch_style()

        # ---- 数据分析结果（现有功能，占剩余空间）----
        analysis_frame = ttk.LabelFrame(analysis_container, text="数据分析结果",
                                        style="Card.TLabelframe", padding=10)
        analysis_frame.grid(row=1, column=0, sticky="nsew", pady=(8, 0))

        self._analysis_dev_label = ttk.Label(analysis_frame, text="未选择设备",
                                             style="Card.TLabel")
        self._analysis_dev_label.pack(anchor=tk.W)

        analysis_text_wrap = ttk.Frame(analysis_frame, style="Card.TFrame")
        analysis_text_wrap.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        analysis_text_wrap.rowconfigure(0, weight=1)
        analysis_text_wrap.columnconfigure(0, weight=1)

        self._analysis_text = tk.Text(analysis_text_wrap, state=tk.DISABLED, font=("Consolas", 9),
                                      wrap=tk.WORD, bg=THEME["card"], fg=THEME["text"],
                                      relief=tk.FLAT, padx=8, pady=6,
                                      highlightthickness=1,
                                      highlightbackground=THEME["border"],
                                      highlightcolor=THEME["primary"])
        self._analysis_text.grid(row=0, column=0, sticky="nsew")

        # 垂直滚动条：紧贴文本框右侧（与日志窗口统一为经典 tk 滚动条样式）
        analysis_scroll_v = tk.Scrollbar(analysis_text_wrap, orient=tk.VERTICAL,
                                         command=self._analysis_text.yview)
        analysis_scroll_v.grid(row=0, column=1, sticky="ns")
        self._analysis_text.configure(yscrollcommand=analysis_scroll_v.set)

        # 空状态提示：居中覆盖在文本框上（效果与实时趋势栏「暂无数据」一致），有结果时隐藏
        self._analysis_placeholder = ttk.Label(
            analysis_text_wrap,
            text="点击设备「分析」查看分析结果（当前数据）",
            style="Muted.TLabel", font=(FONT_FAMILY, 9))
        self._analysis_placeholder.place(relx=0.5, rely=0.5, anchor="center")

        # 左侧面板
        left_frame = ttk.Frame(main_paned)
        main_paned.add(left_frame, weight=1)

        # ---- 设备管理 ----
        dev_frame = ttk.LabelFrame(left_frame, text="设备管理 (SSH信息)",
                                   style="Card.TLabelframe", padding=10)
        dev_frame.pack(fill=tk.X, pady=(0, 8))
        self._dev_frame = dev_frame

        # ---- 设备列表：表头与可滚动内容共享同一列宽（滚动条独占右侧列）----
        table_wrap = tk.Frame(dev_frame, bg=THEME["card"])
        table_wrap.pack(fill=tk.X)
        table_wrap.columnconfigure(0, weight=1)
        table_wrap.columnconfigure(1, minsize=16)

        header_frame = tk.Frame(table_wrap, bg=THEME["tree_head_bg"])
        header_frame.grid(row=0, column=0, sticky="ew")
        self._configure_row_columns(header_frame)
        _headers = (("", 0, tk.CENTER), ("IP 地址", 1, tk.W), ("端口", 2, tk.W),
                    ("用户名", 3, tk.W), ("设备类型", 4, tk.W), ("分析", 5, tk.CENTER))
        for text, col, anchor in _headers:
            tk.Label(header_frame, text=text, bg=THEME["tree_head_bg"], fg="#ffffff",
                     font=(FONT_FAMILY, 9, "bold"), anchor=anchor, padx=4, pady=4
                     ).grid(row=0, column=col, sticky="nsew")
        # 表头右侧占位，与滚动条对齐，保持表头视觉完整
        tk.Frame(table_wrap, bg=THEME["tree_head_bg"]).grid(row=0, column=1, sticky="nsew")

        self._dev_canvas = tk.Canvas(table_wrap, bg=THEME["card"], highlightthickness=0, bd=0,
                                     height=DEVICE_VISIBLE_ROWS * DEVICE_ROW_HEIGHT)
        self._dev_canvas.grid(row=1, column=0, sticky="ew")

        dev_scroll = tk.Scrollbar(table_wrap, orient=tk.VERTICAL, command=self._dev_canvas.yview)
        dev_scroll.grid(row=1, column=1, sticky="ns")
        self._dev_canvas.configure(yscrollcommand=dev_scroll.set)

        self._rows_frame = tk.Frame(self._dev_canvas, bg=THEME["card"])
        self._rows_window = self._dev_canvas.create_window((0, 0), window=self._rows_frame, anchor="nw")

        # 行容器宽度跟随画布可视宽度；高度变化时同步滚动区域
        self._dev_canvas.bind("<Configure>",
                              lambda e: self._dev_canvas.itemconfigure(self._rows_window, width=e.width))
        self._rows_frame.bind("<Configure>",
                              lambda e: self._dev_canvas.configure(scrollregion=self._dev_canvas.bbox("all")))
        # 全局滚轮：鼠标悬停在设备列表任意位置（含行内）都能滚动
        self.bind_all("<MouseWheel>", self._on_list_wheel)

        # 设备操作按钮：增/删/改设备的入口，仅当「操作」栏目无任何功能运行时才可用
        # （状态由 _refresh_buttons 统一刷新）
        dev_btn_frame = ttk.Frame(dev_frame, style="Card.TFrame")
        dev_btn_frame.pack(fill=tk.X, pady=(8, 0))
        self._btn_dev_add = ttk.Button(dev_btn_frame, text="添加设备",
                                       command=self._add_device, width=9)
        self._btn_dev_edit = ttk.Button(dev_btn_frame, text="编辑设备",
                                        command=self._edit_device, width=9)
        self._btn_dev_delete = ttk.Button(dev_btn_frame, text="删除设备",
                                          command=self._delete_device, width=9)
        self._btn_dev_clear = ttk.Button(dev_btn_frame, text="清空设备",
                                         command=self._clear_all_devices, width=9)
        for _btn, _padx in ((self._btn_dev_add, (0, 6)), (self._btn_dev_edit, (0, 6)),
                            (self._btn_dev_delete, (0, 6)), (self._btn_dev_clear, (0, 0))):
            _btn.pack(side=tk.LEFT, padx=_padx)

        # ---- 配置信息 / 操作：左右并排（原来上下排列，小屏时下方按钮容易被裁掉）----
        cfg_action_frame = ttk.Frame(left_frame)
        cfg_action_frame.pack(fill=tk.X, pady=(0, 8))
        cfg_action_frame.columnconfigure(0, weight=1, minsize=170, uniform="cfg_action")
        cfg_action_frame.columnconfigure(1, weight=1, minsize=170, uniform="cfg_action")

        cfg_frame = ttk.LabelFrame(cfg_action_frame, text="配置信息 (config.json)",
                                   style="Card.TLabelframe", padding=10)
        cfg_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        # 文本 + 右侧滚动条：配置项多于可视高度，滚动条常显以提示内容可上下滑动
        cfg_text_wrap = tk.Frame(cfg_frame, bg=THEME["card"])
        cfg_text_wrap.pack(fill=tk.BOTH, expand=True)
        self._cfg_text = tk.Text(cfg_text_wrap, height=13, width=20, state=tk.DISABLED,
                                 font=("Consolas", 9),
                                 wrap=tk.WORD, bg=THEME["card"], fg=THEME["text"],
                                 relief=tk.FLAT, padx=8, pady=6,
                                 highlightthickness=1,
                                 highlightbackground=THEME["border"],
                                 highlightcolor=THEME["primary"])
        cfg_scroll = tk.Scrollbar(cfg_text_wrap, orient=tk.VERTICAL,
                                  command=self._cfg_text.yview)
        cfg_scroll.pack(side=tk.RIGHT, fill=tk.Y, padx=(4, 0))
        self._cfg_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._cfg_text.configure(yscrollcommand=cfg_scroll.set)

        # 编辑配置：打开对话框修改常用参数（监控运行期间置灰，避免采集期间改配置）
        cfg_btn_frame = ttk.Frame(cfg_frame, style="Card.TFrame")
        cfg_btn_frame.pack(fill=tk.X, pady=(8, 0))
        self._btn_edit_config = ttk.Button(cfg_btn_frame, text="编辑配置",
                                           command=self._edit_config, width=9)
        self._btn_edit_config.pack(side=tk.LEFT)

        # 推送设置入口：锁图标，单击无反应，600ms 内连点 3 次才弹窗（见 _on_lock_click）
        self._lock_canvas = self._build_lock_icon(cfg_btn_frame)
        self._lock_canvas.pack(side=tk.LEFT, padx=(6, 0))

        # ---- 操作按钮：两列排布，停止全部固定在最后一行且跨满两列 ----
        btn_frame = ttk.LabelFrame(cfg_action_frame, text="操作",
                                   style="Card.TLabelframe", padding=10)
        btn_frame.grid(row=0, column=1, sticky="nsew", padx=(4, 0))

        btn_inner = ttk.Frame(btn_frame, style="Card.TFrame")
        btn_inner.pack(fill=tk.BOTH, expand=True)
        btn_inner.columnconfigure(0, weight=1, minsize=76, uniform="action_btn")
        btn_inner.columnconfigure(1, weight=1, minsize=76, uniform="action_btn")

        self._btn_preprocess = ttk.Button(btn_inner, text="前置操作", style="Warn.TButton",
                                          command=self._run_preprocess, width=9)
        self._btn_continue = ttk.Button(btn_inner, text="接续监控", style="Primary.TButton",
                                        command=lambda: self._run_monitor("1"), width=9)
        self._btn_restart = ttk.Button(btn_inner, text="开始监控", style="Primary.TButton",
                                       command=lambda: self._run_monitor("0"), width=9)
        self._btn_analyze = ttk.Button(btn_inner, text="全部分析", style="Success.TButton",
                                       command=self._run_analyze, width=9)
        self._btn_web = ttk.Button(btn_inner, text="数据趋势", style="Success.TButton",
                                   command=self._run_web, width=9)
        self._btn_report = ttk.Button(btn_inner, text="测试报告", style="Success.TButton",
                                      command=self._run_report, width=9)
        self._btn_stress = ttk.Button(btn_inner, text="CPU加压", style="Warn.TButton",
                                      command=self._run_cpu_stress, width=9)
        self._btn_loop_reboot = ttk.Button(btn_inner, text="循环重启", style="Warn.TButton",
                                           command=self._run_loop_reboot, width=9)
        self._btn_stop = ttk.Button(btn_inner, text="停止全部", style="Danger.TButton",
                                    command=self._stop_all, width=9)

        # 开始监控与接续监控互换位置：开始监控在右上，接续监控在其下方
        for button, (row, col) in zip(
                (self._btn_preprocess, self._btn_continue,
                 self._btn_restart, self._btn_analyze,
                 self._btn_web, self._btn_report,
                 self._btn_stress, self._btn_loop_reboot),
                ((0, 0), (1, 0), (0, 1), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1))):
            button.grid(row=row, column=col, sticky="ew", padx=3, pady=3)
        self._btn_stop.grid(row=4, column=0, columnspan=2, sticky=tk.EW, padx=3, pady=3)
        self._btn_stop.configure(state=tk.DISABLED)

        # 右侧面板：日志（按任务分为 监控 / 分析 / 数据趋势 / 测试报告 等标签页）
        right_frame = ttk.Frame(main_paned)
        main_paned.add(right_frame, weight=1)

        log_frame = ttk.LabelFrame(right_frame, text="运行日志",
                                   style="Card.TLabelframe", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self._log_notebook = ttk.Notebook(log_frame)
        self._log_notebook.pack(fill=tk.BOTH, expand=True)

        for key, title in self.LOG_CHANNELS:
            self._build_log_tab(key, title)

        # 布局完成后对齐左侧两栏与中间栏目的顶部/底部位置
        self.after(150, self._align_analysis_panes)

    def _build_log_tab(self, key, title):
        """构建一个日志标签页：日志区 + 停止该任务 / 清除日志"""
        tab = ttk.Frame(self._log_notebook, style="Card.TFrame", padding=6)
        self._log_notebook.add(tab, text=title)
        self._tab_ids[key] = tab

        widget = scrolledtext.ScrolledText(
            tab, state=tk.DISABLED, font=(FONT_MONO, 9),
            wrap=tk.WORD, bg=LOG_THEME["bg"], fg=LOG_THEME["fg"],
            insertbackground="#ffffff", relief=tk.FLAT,
            highlightthickness=1, highlightbackground=THEME["border"],
            padx=6, pady=6, spacing1=1,
        )
        widget.pack(fill=tk.BOTH, expand=True)
        # 日志分级配色：[系统] / 成功 / 警告 / 错误
        for tag in ("system", "success", "warn", "error"):
            widget.tag_configure(tag, foreground=LOG_THEME[tag])
        self._log_widgets[key] = widget

        bar = ttk.Frame(tab, style="Card.TFrame")
        bar.pack(fill=tk.X, pady=(6, 0))
        stop_btn = ttk.Button(bar, text=f"停止{title}", style="DangerCompact.TButton", width=12,
                              command=lambda k=key: self._stop_channel(k))
        stop_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar, text="清除日志", style="Warn.TButton", width=8,
                   command=lambda k=key: self._clear_log(k)).pack(side=tk.LEFT)
        self._tab_stop_buttons[key] = stop_btn

    @staticmethod
    def _log_tag(line):
        """按内容判断日志级别，用于彩色显示"""
        if "Traceback" in line or "[错误]" in line or "失败" in line or "异常" in line:
            return "error"
        if "[系统]" in line:
            return "system"
        if "警告" in line or "占用" in line:
            return "warn"
        if "完成" in line or "成功" in line:
            return "success"
        return None

    # ===================== 设备管理 =====================
    def _configure_row_columns(self, frame):
        """统一设置表头与每行的列宽（固定列 + 设备类型列弹性）"""
        frame.grid_columnconfigure(0, minsize=44, weight=0)    # 勾选
        frame.grid_columnconfigure(1, minsize=130, weight=0)   # IP
        frame.grid_columnconfigure(2, minsize=60, weight=0)    # 端口
        frame.grid_columnconfigure(3, minsize=100, weight=0)   # 用户名
        frame.grid_columnconfigure(4, minsize=60, weight=1)    # 设备类型（弹性）
        frame.grid_columnconfigure(5, minsize=70, weight=0)    # 分析

    def _refresh_device_list(self):
        # 清空旧行
        for child in self._rows_frame.winfo_children():
            child.destroy()
        self._row_widgets = {}

        # 清理失效的勾选与选中（设备可能被删除或 config 变更）
        valid_ips = {d["ip"] for d in self._devices}
        self._checked_ips &= valid_ips
        if self._selected_ip not in valid_ips:
            self._selected_ip = None

        # 重建行
        for i, d in enumerate(self._devices):
            self._build_device_row(d, i)

        # 应用选中高亮
        self._refresh_row_highlight()

        # 更新滚动区域
        self._rows_frame.update_idletasks()
        self._dev_canvas.configure(scrollregion=self._dev_canvas.bbox("all"))

        # 清空按需分析面板，避免显示已删除设备的陈旧结果
        self._analysis_busy = False
        self._analysis_ip = None
        self._analysis_dev_label.configure(text="未选择设备")
        self._set_analysis_text("")
        # 同步清空实时趋势栏目
        self._realtime_ip = None
        self._realtime_cache = ([], {})
        self._realtime_dev_label.configure(text="未选择设备")
        self._draw_realtime_chart([], {}, self._realtime_metric)

    def _build_device_row(self, device, index):
        """构建单台设备行：勾选框 + 信息列 + 「分析」按钮"""
        ip = device["ip"]
        bg = THEME["row_alt"] if index % 2 else THEME["card"]

        row = tk.Frame(self._rows_frame, bg=bg, height=DEVICE_ROW_HEIGHT)
        row.pack(fill=tk.X)
        row.grid_propagate(False)
        self._configure_row_columns(row)

        # 勾选框（统一自绘控件，跟随行背景）
        check_var = tk.BooleanVar(value=ip in self._checked_ips)
        cb = CheckIcon(
            row, variable=check_var, bg=bg,
            command=lambda ip=ip, var=check_var: self._on_check_toggle(ip, var),
        )
        cb.grid(row=0, column=0, padx=(4, 0))

        # 信息列
        labels = []
        for col, text in ((1, ip), (2, device.get("port", "")),
                          (3, device.get("username", "")), (4, device.get("device_type", ""))):
            lbl = tk.Label(row, text=str(text), bg=bg, fg=THEME["text"],
                           anchor=tk.W, font=(FONT_FAMILY, 9), padx=6)
            lbl.grid(row=0, column=col, sticky="ew")
            labels.append(lbl)

        # 分析按钮（固定在最右）
        btn = tk.Button(
            row, text="分析",
            command=lambda ip=ip: self._start_device_analysis(ip),
            bg=THEME["success"], activebackground=THEME["success_hover"],
            fg=THEME["success_text"], activeforeground=THEME["success_text"],
            font=(FONT_FAMILY, 9, "bold"), relief=tk.FLAT, bd=0,
            cursor="hand2", padx=6, pady=6, highlightthickness=0,
        )
        btn.grid(row=0, column=5, padx=4, pady=2)

        # 行点击选中（勾选框、分析按钮除外）
        for widget in [row] + labels:
            widget.bind("<Button-1>", lambda e, ip=ip: self._select_device(ip))

        self._row_widgets[ip] = {
            "frame": row, "check_var": check_var, "checkbutton": cb,
            "labels": labels, "button": btn, "index": index,
        }

    def _select_device(self, ip):
        """点击行时高亮该行（编辑/删除均以勾选为准，高亮仅作视觉提示）"""
        self._selected_ip = ip
        self._refresh_row_highlight()

    def _refresh_row_highlight(self):
        """按选中态与斑马纹刷新所有行背景"""
        for ip, w in self._row_widgets.items():
            selected = (ip == self._selected_ip)
            bg = (THEME["row_selected"] if selected
                  else (THEME["row_alt"] if w["index"] % 2 else THEME["card"]))
            fg = THEME["row_selected_fg"] if selected else THEME["text"]
            w["frame"].configure(bg=bg)
            for lbl in w["labels"]:
                lbl.configure(bg=bg, fg=fg)
            w["checkbutton"].configure(bg=bg)

    def _on_check_toggle(self, ip, var):
        """勾选框切换：同步到 _checked_ips 集合"""
        if var.get():
            self._checked_ips.add(ip)
        else:
            self._checked_ips.discard(ip)

    def _on_list_wheel(self, event):
        """鼠标滚轮滚动设备列表（仅当鼠标悬停在列表区域内）"""
        widget = self.winfo_containing(event.x_root, event.y_root)
        w = widget
        while w is not None:
            if w is self._dev_canvas:
                break
            w = w.master
        else:
            return  # 鼠标不在设备列表内，忽略
        # 内容未超出一屏时（yview 已处于 0~1）不滚动，修复设备不足 5 行仍可滑动的 BUG
        top, bottom = self._dev_canvas.yview()
        if top <= 0.0 and bottom >= 1.0:
            return
        if getattr(event, "delta", 0):
            self._dev_canvas.yview_scroll(-1 * (event.delta // 120), "units")

    # ===================== 按需分析（点击设备） =====================
    def _set_analysis_text(self, text):
        """向分析结果文本框写入内容（只读模式）；空内容时居中显示提示语"""
        self._analysis_text.configure(state=tk.NORMAL)
        self._analysis_text.delete("1.0", tk.END)
        if text:
            self._analysis_text.insert("1.0", text)
            self._analysis_placeholder.place_forget()
        else:
            self._analysis_placeholder.place(relx=0.5, rely=0.5, anchor="center")
        self._analysis_text.configure(state=tk.DISABLED)

    def _show_stat_log(self):
        """分析任务结束后，把 stat.log 内容显示到左侧分析栏目"""
        stat_log = os.path.join(LOG_DIR, "stat.log")
        if not os.path.exists(stat_log):
            self._analysis_dev_label.configure(text="全设备分析结果（stat.log）")
            self._set_analysis_text("分析完成，但未找到 stat.log 文件。")
            return
        try:
            with open(stat_log, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:  # noqa: BLE001
            content = f"读取 stat.log 失败：{e}"
        if not content.strip():
            content = "分析完成，stat.log 为空（无异常指标或尚未采集到数据）。"
        self._analysis_dev_label.configure(text="全设备分析结果（stat.log）")
        self._set_analysis_text(content)

    def _start_device_analysis(self, ip):
        """点击设备行「分析」按钮后：刷新实时趋势 + 锁定并后台计算该设备分析结果"""
        # 实时内存/CPU 折线图：立即刷新（不受分析忙碌锁影响）
        self._refresh_realtime_chart(ip)
        if self._analysis_busy:
            return

        self._analysis_busy = True
        self._analysis_ip = ip
        self._analysis_dev_label.configure(text=f"设备：{ip}（分析中…）")
        self._set_analysis_text("正在分析，请稍候…")
        threading.Thread(target=self._compute_analysis, args=(ip,), daemon=True).start()
        # 结果经队列回传，由主线程轮询取出（tkinter 只能在主线程改控件）
        self.after(50, self._poll_analysis_result)

    def _compute_analysis(self, ip):
        """后台线程：调用 ana.py 计算单台设备分析结果，结果放入队列"""
        lines = []
        err = None
        try:
            from app.analysis import analyze_device
            apps = list(self._config.get("apps", []))
            cpu_threshold = get_cpu_threshold(self._config)
            mem_diff_threshold = get_mem_diff_threshold(self._config)
            container_cpu_threshold = get_container_cpu_threshold(self._config)
            lines = analyze_device(ip, apps, cpu_threshold, mem_diff_threshold,
                                   container_cpu_threshold,
                                   get_mem_usage_threshold(self._config),
                                   get_device_disk_usage_threshold(self._config),
                                   get_device_disk_growth_threshold(self._config),
                                   get_device_disk_full_rounds(self._config))
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            err = f"设备 {ip} 分析失败：{e}"
        self._analysis_queue.put((ip, lines, err))

    def _poll_analysis_result(self):
        """主线程：轮询分析结果队列并回填"""
        try:
            ip, lines, err = self._analysis_queue.get_nowait()
        except queue.Empty:
            if self._analysis_busy:
                self.after(50, self._poll_analysis_result)
            return
        self._show_analysis(ip, lines, err)

    def _show_analysis(self, ip, lines, err):
        """主线程：回填分析结果，并把错误写到「分析」日志窗口"""
        self._analysis_busy = False
        if err:
            self._analysis_dev_label.configure(text=f"设备：{ip}")
            self._set_analysis_text(f"{err}\n\n请重试。")
            self._append_log("analyze", f"[错误] {err}")
            return
        self._analysis_dev_label.configure(text=f"设备：{ip}")
        if not lines:
            self._set_analysis_text("该设备暂无分析结论（数据正常或尚未采集）")
            return
        self._set_analysis_text("\n".join(lines))

    # ===================== 实时内存/CPU 趋势 =====================
    def _refresh_realtime_chart(self, ip):
        """点击设备「分析」按钮时刷新：读取该设备最新数据并绘制折线图"""
        self._realtime_ip = ip
        self._realtime_dev_label.configure(text=f"设备：{ip}")
        times, series = self._load_realtime_data(ip, self._realtime_metric)
        self._realtime_cache = (times, series)
        self._draw_realtime_chart(times, series, self._realtime_metric)

    def _switch_realtime(self, metric):
        """内存 / CPU 切换：重新读取对应数据并重绘折线图"""
        self._realtime_metric = metric
        self._update_switch_style()
        if self._realtime_ip is None:
            return
        times, series = self._load_realtime_data(self._realtime_ip, metric)
        self._realtime_cache = (times, series)
        self._draw_realtime_chart(times, series, metric)

    def _update_switch_style(self):
        """更新底部切换开关的选中高亮"""
        active = {"bg": "#93c5fd", "fg": "#1e3a8a"}
        idle = {"bg": THEME["card"], "fg": THEME["muted"]}
        mem_style = active if self._realtime_metric == "mem" else idle
        cpu_style = active if self._realtime_metric == "cpu" else idle
        self._btn_metric_mem.configure(bg=mem_style["bg"], fg=mem_style["fg"],
                                       activebackground=mem_style["bg"],
                                       activeforeground=mem_style["fg"])
        self._btn_metric_cpu.configure(bg=cpu_style["bg"], fg=cpu_style["fg"],
                                       activebackground=cpu_style["bg"],
                                       activeforeground=cpu_style["fg"])

    def _load_realtime_data(self, ip, metric):
        """读取设备数据库最新的 96 条数据，返回 (times, series)。

        - 内存：series = {"内存使用率": [...]}（单条）
        - CPU ：series = {"usr": [...], "sys": [...], ..., "sirq": [...]}（多条，
          与 web 端「总CPU」折线一致）
        结果均按时间正序排列。
        """
        import sqlite3
        db_path = os.path.join(DB_DIR, f"{ip}_data.db")
        if not os.path.exists(db_path):
            return [], {}
        try:
            conn = sqlite3.connect(db_path)
            try:
                if metric == "cpu":
                    sql = ("SELECT collect_time, usr, sys, nic, idle, io, irq, sirq "
                           "FROM cpu_total ORDER BY collect_time DESC LIMIT 96")
                else:
                    sql = ("SELECT collect_time, round((total - available) * 100.0 / total, 1) "
                           "FROM mem_total ORDER BY collect_time DESC LIMIT 96")
                rows = conn.execute(sql).fetchall()
            finally:
                conn.close()
        except Exception:
            return [], {}
        rows = list(reversed(rows))  # 倒序取最新 96 条，反转回时间正序
        if not rows:
            return [], {}
        times = [r[0] for r in rows]
        if metric == "cpu":
            labels = ("usr", "sys", "nic", "idle", "io", "irq", "sirq")
            series = {lab: [r[i + 1] for r in rows] for i, lab in enumerate(labels)}
        else:
            series = {"内存使用率": [r[1] for r in rows]}
        return times, series

    def _on_realtime_canvas_resize(self, event):
        """画布尺寸变化时按缓存数据重绘（窗口缩放自适应）"""
        times, series = self._realtime_cache
        self._draw_realtime_chart(times, series, self._realtime_metric)

    def _draw_realtime_chart(self, times, series, metric):
        """绘制总内存(单线)或总CPU(usr/sys/nic/idle/io/irq/sirq 多条)折线图"""
        c = self._realtime_canvas
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        if w <= 1 or h <= 1:
            return
        pad_l, pad_r, pad_t, pad_b = 42, 14, 18, 24
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b
        if plot_w <= 0 or plot_h <= 0:
            return
        n = len(times) if times else 0
        if not n or not series:
            c.create_text(w / 2, h / 2, text="点击设备「分析」查看趋势（96点数据）",
                          fill=THEME["muted"], font=(FONT_FAMILY, 9))
            return

        def y_pos(v):
            try:
                v = float(v)
            except (TypeError, ValueError):
                v = 0.0
            v = max(0.0, min(100.0, v))
            return pad_t + plot_h * (1 - v / 100.0)

        def x_pos(i):
            return pad_l + (plot_w * i / (n - 1) if n > 1 else plot_w / 2)

        # 水平网格与 Y 轴刻度（0~100%）
        for tick in (0, 25, 50, 75, 100):
            y = y_pos(tick)
            c.create_line(pad_l, y, w - pad_r, y, fill=THEME["border"])
            c.create_text(pad_l - 6, y, text=str(tick), anchor="e",
                          fill=THEME["muted"], font=(FONT_FAMILY, 8))

        # 逐条绘制折线：内存为天蓝色单线；CPU 按 web 端总CPU 画多条分量线
        for label, values in series.items():
            color = CPU_SERIES_COLORS.get(label, THEME["primary"]) if metric == "cpu" \
                else MEM_LINE_COLOR
            pts = []
            for i, v in enumerate(values):
                pts.extend([x_pos(i), y_pos(v)])
            if len(pts) >= 4:
                c.create_line(*pts, fill=color, width=2)

        # 图例（右上角逐行）：CPU 显示各分量，内存显示单条名称
        lx = w - pad_r - 4
        ly = pad_t + 2
        for label in series.keys():
            color = CPU_SERIES_COLORS.get(label, THEME["primary"]) if metric == "cpu" \
                else MEM_LINE_COLOR
            c.create_rectangle(lx - 58, ly + 2, lx - 51, ly + 9, fill=color, outline=color)
            c.create_text(lx - 47, ly + 5, text=label, anchor="w",
                          fill=THEME["text"], font=(FONT_FAMILY, 8))
            ly += 12

        # 首尾时间与单位标注
        c.create_text(pad_l, h - pad_b + 8, text=str(times[0])[5:16], anchor="w",
                      fill=THEME["muted"], font=(FONT_FAMILY, 8))
        c.create_text(w - pad_r, h - pad_b + 8, text=str(times[-1])[5:16], anchor="e",
                      fill=THEME["muted"], font=(FONT_FAMILY, 8))
        unit = "内存使用率(%)" if metric == "mem" else "总CPU占用(%)"
        c.create_text(pad_l, 8, text=unit, anchor="w",
                      fill=THEME["muted"], font=(FONT_FAMILY, 8))

    def _align_analysis_panes(self, retry=8):
        """让「实时内存CPU趋势」底部与「设备管理」栏底部对齐，
        从而使「数据分析结果」顶部与「配置信息」栏顶部对齐。"""
        self.update_idletasks()
        try:
            target_h = self._dev_frame.winfo_height()
        except Exception:
            return
        if target_h <= 1 and retry > 0:
            self.after(100, lambda: self._align_analysis_panes(retry - 1))
            return
        if target_h > 1:
            self._analysis_container.rowconfigure(0, minsize=target_h)

        # 三栏初始宽度按 30% / 40% / 30% 分配：中间栏现在并排放置
        # 「配置信息」和「操作」，需要更多横向空间，避免两列按钮被压窄或文字换行
        try:
            w = self._main_paned.winfo_width()
            if w > 300:
                self._main_paned.sashpos(0, int(w * 0.30))
                self._main_paned.sashpos(1, int(w * 0.70))
        except Exception:
            pass

    def _device_edit_blocked(self):
        """「操作」栏目有功能在运行时，禁止改动设备信息；返回 True 表示已拦截"""
        if self._any_running() or self._is_stress_running() or self._is_reboot_running():
            messagebox.showwarning("提示", "「操作」栏目的功能正在运行，"
                                          "请先停止后再添加/编辑/删除设备")
            return True
        return False

    def _add_device(self):
        if self._device_edit_blocked():
            return
        existing_ips = [d["ip"] for d in self._devices]
        dlg = DeviceDialog(self, "添加设备", existing_ips=existing_ips)
        self.wait_window(dlg)
        if dlg.result:
            self._devices.append(dlg.result)
            self._save_and_sync()

    def _edit_device(self):
        if self._device_edit_blocked():
            return
        # 编辑以「勾选」为准：必须且只能勾选一台设备
        checked = sorted(self._checked_ips)
        if not checked:
            messagebox.showinfo("提示", "请先勾选一台设备，再点击「编辑设备」")
            return
        if len(checked) > 1:
            messagebox.showinfo(
                "提示", f"一次只能编辑一台设备，当前已勾选 {len(checked)} 台。\n"
                       "请只保留一台设备的勾选后再试。")
            return
        device = next((d for d in self._devices if d["ip"] == checked[0]), None)
        if device is None:
            messagebox.showinfo("提示", "未找到该设备，请刷新设备列表后重试")
            return
        # 高亮跟随本次要编辑的设备，避免「行的选中态」与「勾选」不一致造成误解
        self._selected_ip = device["ip"]
        self._refresh_row_highlight()
        # 编辑时校验重复，排除当前设备自身的 IP（不改 IP 也能正常保存）
        existing_ips = [d["ip"] for d in self._devices if d["ip"] != device["ip"]]
        dlg = DeviceDialog(self, "编辑设备", device=device, existing_ips=existing_ips)
        self.wait_window(dlg)
        if dlg.result:
            new_ip = dlg.result["ip"]
            for i, d in enumerate(self._devices):
                if d["ip"] == device["ip"]:
                    self._devices[i] = dlg.result
                    break
            if new_ip != device["ip"]:
                # 改了 IP 时把勾选/高亮跟着迁移，否则保存后该行会"丢勾选"
                self._checked_ips.discard(device["ip"])
                self._checked_ips.add(new_ip)
                self._selected_ip = new_ip
            self._save_and_sync()

    def _delete_device(self):
        if self._device_edit_blocked():
            return
        checked = sorted(self._checked_ips)
        if not checked:
            return
        if self._ask_delete_device(checked):
            self._devices = [d for d in self._devices if d["ip"] not in checked]
            self._checked_ips.clear()
            self._save_and_sync()

    def _clear_all_devices(self):
        """清空全部设备（独立于勾选，一键清空）"""
        if self._device_edit_blocked():
            return
        if not self._devices:
            return
        n = len(self._devices)
        if self._ask_delete_device([], f"确认清空全部设备吗？（共 {n} 台）", "清空设备确认"):
            self._devices = []
            self._checked_ips.clear()
            self._save_and_sync()

    def _ask_delete_device(self, ips, prompt="确认删除勾选的设备吗？", title="删除设备确认"):
        """删除/清空设备确认弹窗（样式与其他弹窗一致，红色提示语）

        返回 True 表示确认；关闭窗口或点「取消」返回 False。
        """
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.configure(bg=THEME["bg"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        result = {"ok": False}

        frame = ttk.Frame(dlg, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt,
                  foreground="#dc2626",
                  font=(FONT_FAMILY, 10, "bold")).pack(anchor=tk.W, pady=(0, 6 if ips else 14))
        if ips:
            ttk.Label(frame, text="\n".join(ips),
                      foreground=THEME["text"]).pack(anchor=tk.W, pady=(0, 14))

        def confirm():
            result["ok"] = True
            dlg.destroy()

        def cancel():
            result["ok"] = False
            dlg.destroy()

        btns = ttk.Frame(frame)
        btns.pack()
        ttk.Button(btns, text="确认", width=10,
                   command=confirm).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="取消", style="Primary.TButton", width=10,
                   command=cancel).pack(side=tk.LEFT)

        # 取消为推荐操作：回车 / Esc / 关闭窗口 均为取消，避免误删
        dlg.bind("<Return>", lambda e: cancel())
        dlg.bind("<Escape>", lambda e: cancel())

        dlg.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_rootx(), self.winfo_rooty()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        self.wait_window(dlg)
        return result["ok"]

    def _reload_config_from_disk(self):
        """读取磁盘上的最新配置（GUI 运行期间文件可能被手改或被其他途径更新）。

        保存配置时以此为基础合并，避免用启动时的内存快照整份覆盖磁盘文件，
        导致快照里没有的键（如 webhook_url、手工添加的配置项）被删除。
        读取失败（文件缺失/格式错误）时退回内存快照，保证保存流程不中断。
        """
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return dict(self._config)

    def _save_and_sync(self):
        # 设备列表以内存为准，其余配置项取磁盘最新，避免覆盖运行期间的外部修改
        latest = self._reload_config_from_disk()
        latest["devices"] = self._devices
        self._config = latest
        save_config(self._config)
        self._refresh_device_list()
        self._refresh_config_display()

    # ===================== 配置编辑 =====================
    # config 键 -> 中文名（用于日志提示）
    CONFIG_LABELS = {
        "storage_disk": "存储磁盘",
        "disk_usage_threshold": "日志存储磁盘清理阈值",
        "collect_interval_min": "采集间隔",
        "log_download_interval_hours": "日志下载间隔",
        "total_rounds": "总轮次",
        "concurrency": "并发数",
        "mem_push_daily_limit": "每日内存告警次数",
        "cpu_warning_threshold": "CPU告警阈值",
        "container_cpu_warning_threshold": "容器CPU阈值",
        "mem_usage_threshold": "总内存越限阈值",
        "mem_diff_threshold": "内存高低差阈值",
        "device_disk_usage_threshold": "设备总磁盘使用率越限判定",
        "device_disk_growth_threshold": "设备磁盘始终消耗增长判定",
        "device_disk_full_rounds": "设备磁盘连续满盘轮数判定",
        "web_port": "Web端口",
    }

    def _edit_config(self):
        """打开编辑配置对话框：带入当前配置，保存后刷新显示"""
        # 以磁盘最新配置为基准合并本次修改（避免整份覆盖丢失 webhook_url 等外部修改）
        latest = self._reload_config_from_disk()
        dlg = ConfigDialog(self, latest)
        self.wait_window(dlg)
        if not dlg.result:
            return

        latest.update(dlg.result)
        self._config = latest
        self._devices = self._config.get("devices", self._devices)
        save_config(self._config)
        self._refresh_config_display()

        changed = "，".join(
            f"{self.CONFIG_LABELS.get(k, k)}={v}" for k, v in dlg.result.items()
        )
        # 配置变更属于全局操作，记到「监控」页，不混进测试报告的任务日志
        self._append_log("monitor", f"[系统] 配置已更新：{changed}")

    # ===================== 推送设置（锁图标三连点）=====================
    def _build_lock_icon(self, parent):
        """自绘锁图标（24x24 画布，锁图形居中占 16x16，不依赖图片资源）"""
        canvas = tk.Canvas(parent, width=LOCK_CANVAS_SIZE, height=LOCK_CANVAS_SIZE,
                           bg=THEME["card"], highlightthickness=0, bd=0, cursor="hand2")
        self._lock_canvas = canvas
        self._lock_clicks = []
        self._lock_flash_job = None
        self._lock_dialog = None
        self._lock_enabled = True
        canvas.bind("<Button-1>", self._on_lock_click)
        canvas.bind("<Enter>", lambda e: self._paint_lock(hover=True))
        canvas.bind("<Leave>", lambda e: self._paint_lock(hover=False))
        self._paint_lock()
        return canvas

    def _paint_lock(self, color=None, hover=False):
        """重绘锁图标：锁梁（上半圆）+ 锁体 + 锁孔；未指定颜色时按状态取色"""
        canvas = getattr(self, "_lock_canvas", None)
        if canvas is None:
            return
        if color is None:
            if not getattr(self, "_lock_enabled", True):
                color = THEME["border"]       # 采集期间置灰
            else:
                color = THEME["primary"] if hover else THEME["muted"]
        canvas.delete("all")
        canvas.create_arc(7, 4, 17, 14, start=0, extent=180, style=tk.ARC,
                          outline=color, width=2)
        canvas.create_rectangle(5, 11, 19, 20, outline=color, width=2)
        canvas.create_oval(11, 13, 13, 15, fill=color, outline=color)
        canvas.create_line(12, 15, 12, 18, fill=color, width=2)

    def _flash_lock(self):
        """点击反馈：图标短暂变主色再恢复（不暴露功能含义，但能确认点到了）"""
        self._paint_lock(color=THEME["primary"])
        if self._lock_flash_job is not None:
            try:
                self.after_cancel(self._lock_flash_job)
            except (tk.TclError, ValueError):
                pass
        self._lock_flash_job = self.after(LOCK_FLASH_MS, self._end_lock_flash)

    def _end_lock_flash(self):
        self._lock_flash_job = None
        self._paint_lock()

    def _on_lock_click(self, event):
        """锁图标点击：只有命中锁图形本体才计数，相邻间隔 >600ms 则清零重算"""
        if not getattr(self, "_lock_enabled", True) or self._lock_dialog is not None:
            return
        x0, y0, x1, y1 = LOCK_ICON_BOX
        if not (x0 <= event.x <= x1 and y0 <= event.y <= y1):
            return                      # 图标周围留白不算命中
        self._flash_lock()

        now = time.monotonic()
        if self._lock_clicks and (now - self._lock_clicks[-1]) * 1000 > LOCK_CLICK_INTERVAL_MS:
            self._lock_clicks = []
        self._lock_clicks.append(now)
        if len(self._lock_clicks) >= LOCK_CLICK_TIMES:
            self._lock_clicks = []
            self._open_webhook_dialog()

    def _refresh_lock_state(self):
        """采集期间锁图标置灰且不响应点击（与「编辑配置」同一口径）"""
        if getattr(self, "_lock_canvas", None) is None:
            return
        self._lock_enabled = not self._is_running("monitor")
        if not self._lock_enabled:
            self._lock_clicks = []
        self._paint_lock()

    def _open_webhook_dialog(self):
        """打开推送设置窗口；保存后立即生效（notify.get_webhook_url 每次推送都重读配置）"""
        latest = self._reload_config_from_disk()
        dlg = WebhookDialog(self, latest.get("webhook_url", ""))
        self._lock_dialog = dlg
        self.wait_window(dlg)
        self._lock_dialog = None
        if dlg.result is None:
            return

        old = str(latest.get("webhook_url") or "").strip()
        new = str(dlg.result or "").strip()
        if new == old:
            return

        self._backup_config(latest)
        latest["webhook_url"] = new
        self._config = latest
        save_config(self._config)
        self._refresh_config_display()
        # 日志只记 key 尾号，完整地址（含 key）绝不落日志
        if new:
            self._append_log("monitor", "[系统] 告警推送地址已更新"
                                        f"（key 尾号 {webhook_tail(new)}）")
        else:
            self._append_log("monitor", "[系统] 告警推送已停用"
                                        f"（原 key 尾号 {webhook_tail(old)}）")

    @staticmethod
    def _backup_config(cfg):
        """改动敏感配置前把整份配置备份到 data/config_backup.json（只留最近一次）"""
        try:
            ensure_dir(DATA_DIR)
            with open(os.path.join(DATA_DIR, "config_backup.json"), "w",
                      encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=4)
        except OSError as e:
            print(f"配置备份失败：{e}")

    # ===================== 配置显示 =====================
    @staticmethod
    def _webhook_status_text(cfg):
        """推送状态文案：只显示 key 尾号，便于核对是否改对了群，不暴露完整地址"""
        url = str(cfg.get("webhook_url") or "").strip()
        if not url:
            return "未启用"
        tail = webhook_tail(url)
        return f"已启用（key 尾号 {tail}）" if tail else "已启用"

    def _refresh_config_display(self):
        self._cfg_text.configure(state=tk.NORMAL)
        self._cfg_text.delete("1.0", tk.END)
        cfg = self._config
        lines = [
            f"存储磁盘: {cfg.get('storage_disk', 'N/A')}",
            f"日志存储磁盘清理阈值: {get_disk_usage_threshold(cfg)}%",
            f"采集间隔: {get_collect_interval_minutes(cfg)} 分钟",
            f"日志下载间隔: {get_log_download_interval_hours(cfg)} 小时",
            f"总轮次: {get_total_rounds(cfg)}",
            f"并发数: {get_concurrency(cfg)}",
            f"每日内存告警: {get_mem_push_limit(cfg)} 次/设备",
            f"企业微信推送: {self._webhook_status_text(cfg)}",
            f"SSH重试间隔: {cfg.get('ssh_retry_interval_sec', 'N/A')} 秒",
            f"SSH最大重试: {cfg.get('ssh_max_retry', 'N/A')}",
            f"CPU告警阈值: {get_cpu_threshold(cfg)}%",
            f"容器CPU阈值: {get_container_cpu_threshold(cfg)}%",
            f"总内存越限阈值: {get_mem_usage_threshold(cfg)}%",
            f"内存高低差阈值: {get_mem_diff_threshold(cfg)}M",
            f"设备总磁盘使用率越限判定: {get_device_disk_usage_threshold(cfg)}%",
            f"设备磁盘始终消耗增长判定: {get_device_disk_growth_threshold(cfg)}%",
            f"设备磁盘连续满盘轮数判定: {get_device_disk_full_rounds(cfg)} 轮",
            f"Web端口: {get_web_port(cfg)}",
            f"监控应用数: {len(cfg.get('apps', []))}",
            f"当前设备数: {len(self._devices)}",
        ]
        self._cfg_text.insert("1.0", "\n".join(lines))
        self._cfg_text.configure(state=tk.DISABLED)

    # ===================== 日志 =====================
    def _append_log(self, key, line):
        """向指定标签页追加一行日志（key 支持别名，如 reboot -> preprocess）"""
        widget = self._log_widgets.get(self._channel_of(key))
        if widget is None:
            return
        widget.configure(state=tk.NORMAL)
        tag = self._log_tag(line)
        if tag:
            widget.insert(tk.END, line + "\n", tag)
        else:
            widget.insert(tk.END, line + "\n")
        widget.see(tk.END)

        # 限制最大行数，防止内存泄漏
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > self.MAX_LOG_LINES:
            widget.delete("1.0", f"{lines - self.MAX_LOG_LINES}.0")

        widget.configure(state=tk.DISABLED)

    def _clear_log(self, key):
        """清空指定标签页的日志（key 支持别名，如 reboot -> preprocess）"""
        widget = self._log_widgets.get(self._channel_of(key))
        if widget is None:
            return
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.configure(state=tk.DISABLED)

    # ===================== 任务状态 =====================
    def _channel_of(self, key):
        """任务 key 对应的日志标签页

        循环重启与前置操作共用「综合日志」页（见 CHANNEL_ALIASES），
        其余任务一一对应；没有独立页的 key 落到报告页。
        """
        key = self.CHANNEL_ALIASES.get(key, key)
        return key if key in self._log_widgets else self.REPORT_CHANNEL

    def _is_running(self, key):
        runner = self._runners.get(key)
        return bool(runner and runner.is_running())

    def _any_running(self):
        return any(self._is_running(k) for k in self.TASK_KEYS)

    def _is_stress_running(self):
        """CPU 加压线程是否仍在执行"""
        thread = getattr(self, "_stress_thread", None)
        return bool(thread and thread.is_alive())

    def _is_reboot_running(self):
        """循环重启线程是否仍在执行"""
        thread = getattr(self, "_reboot_thread", None)
        return bool(thread and thread.is_alive())

    def _channel_running(self, channel):
        if channel == "stress":
            return self._is_stress_running()
        if channel == "preprocess":
            # 「综合日志」页同时承载前置操作与循环重启
            return self._is_running("preprocess") or self._is_reboot_running()
        return any(self._is_running(k) for k in self.TASK_KEYS
                   if self._channel_of(k) == channel)

    @staticmethod
    def _state(ok):
        return tk.NORMAL if ok else tk.DISABLED

    def _refresh_buttons(self):
        """按各任务运行状态统一管理按钮与状态栏"""
        report_running = self._is_running("report")
        monitor_running = self._is_running("monitor")
        analyze_running = self._is_running("analyze")
        web_running = self._is_running("web")
        preprocess_running = self._is_running("preprocess")
        stress_running = self._is_stress_running()
        reboot_running = self._is_reboot_running()
        # 「循环重启」与「操作」栏目内任何其他功能互斥：任一功能运行则循环重启置灰，
        # 循环重启运行则其他功能同样置灰
        self._btn_continue.configure(state=self._state(
            not monitor_running and not report_running and not reboot_running))
        self._btn_restart.configure(state=self._state(
            not monitor_running and not report_running and not reboot_running))
        self._btn_analyze.configure(state=self._state(
            not analyze_running and not report_running and not reboot_running))
        self._btn_web.configure(state=self._state(
            not web_running and not report_running and not reboot_running))
        self._btn_report.configure(state=self._state(
            not self._any_running() and not reboot_running))
        self._btn_stress.configure(state=self._state(
            not stress_running and not reboot_running))
        self._btn_loop_reboot.configure(state=self._state(
            not reboot_running and not self._any_running() and not stress_running))
        self._btn_preprocess.configure(state=self._state(
            not preprocess_running and not monitor_running
            and not report_running and not reboot_running))
        self._btn_stop.configure(
            state=self._state(self._any_running() or stress_running or reboot_running))
        # 监控采集期间禁止编辑配置（config.json 变化会影响正在运行的采集）
        self._btn_edit_config.configure(state=self._state(not self._is_running("monitor")))
        # 设备信息的增/删/改：仅当「操作」栏目没有任何功能在运行时才允许，
        # 否则全部置灰（运行中改设备会让任务拿到不一致的设备集合）
        dev_editable = self._state(not self._any_running()
                                   and not stress_running and not reboot_running)
        for btn in (self._btn_dev_add, self._btn_dev_edit,
                    self._btn_dev_delete, self._btn_dev_clear):
            btn.configure(state=dev_editable)
        # 推送设置入口（锁图标）与「编辑配置」同一口径：采集期间置灰、不响应点击
        self._refresh_lock_state()

        for channel, btn in self._tab_stop_buttons.items():
            btn.configure(state=self._state(self._channel_running(channel)))

        running = [self.TASK_TITLES[k] for k in self.TASK_KEYS if self._is_running(k)]
        if stress_running:
            running.append("CPU加压")
        if reboot_running:
            running.append("循环重启")
        if running:
            self._status_label.configure(text="正在运行: " + "、".join(running),
                                         foreground=THEME["primary"])
            self._status_dot.configure(fg=THEME["primary"])
        else:
            self._status_label.configure(text="就绪", foreground=THEME["muted"])
            self._status_dot.configure(fg=THEME["muted"])

    # ---- 数据源：历史库文件夹 ----
    def _list_history_folders(self):
        """扫描 history 目录下以 db 开头的文件夹名称"""
        history_dir = HISTORY_DIR
        if not os.path.isdir(history_dir):
            return []
        return sorted(n for n in os.listdir(history_dir)
                      if os.path.isdir(os.path.join(history_dir, n)) and n.startswith("db"))

    def _ask_db_source(self):
        """选择数据源的弹窗：默认「当前数据」，可下拉选择 history 下的历史库文件夹

        返回数据源目录路径（当前数据为 DB_DIR，历史库为对应文件夹路径）；
        直接关闭弹窗或点「取消」视为取消，返回 None。
        """
        folders = self._list_history_folders()
        options = ["当前数据"] + folders

        dlg = tk.Toplevel(self)
        dlg.title("请选择数据源")
        dlg.configure(bg=THEME["bg"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        result = {"ok": False, "db_dir": None}
        var = tk.StringVar(value="当前数据")

        frame = ttk.Frame(dlg, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)

        combo = ttk.Combobox(frame, textvariable=var, values=options, width=32,
                             state="readonly")
        combo.current(0)
        combo.pack(anchor=tk.W)
        ttk.Label(frame, text="「当前数据」使用当前 db；选择历史文件夹则使用 history 下历史 db",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 14))

        def confirm():
            result["ok"] = True
            name = var.get().strip()
            if not name or name == "当前数据":
                result["db_dir"] = DB_DIR
            else:
                # 兼容只输入编号部分（如 20260101_120000）
                if name not in folders and f"db_{name}" in folders:
                    name = f"db_{name}"
                result["db_dir"] = os.path.join(HISTORY_DIR, name) if name in folders else DB_DIR
            dlg.destroy()

        def cancel():
            result["ok"] = False
            dlg.destroy()

        btns = ttk.Frame(frame)
        btns.pack()
        ttk.Button(btns, text="确认", style="Primary.TButton", width=10,
                   command=confirm).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="取消", width=10, command=cancel).pack(side=tk.LEFT)

        # 回车 = 确认；Esc / 关闭窗口 = 取消
        dlg.bind("<Return>", lambda e: confirm())
        dlg.bind("<Escape>", lambda e: cancel())

        dlg.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_rootx(), self.winfo_rooty()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        self.wait_window(dlg)
        if not result["ok"]:
            return None
        return result["db_dir"]

    # ===================== 任务启动 / 停止 =====================
    def _start_task(self, key, cmd, input_str=None):
        """启动指定任务的子进程（各任务独立实例，可并行）"""
        # 监控任务支持通过标志文件优雅停止，让 run.py 自己收尾（关闭 run.log 等）
        stop_flag = STOP_FLAG_FILE if key == "monitor" else None
        runner = ProcessManager(
            log_callback=lambda line: self._append_log(self._channel_of(key), line),
            on_finished=lambda: self._on_task_end(key),
            stop_flag_path=stop_flag,
        )
        runner.set_gui(self)
        self._runners[key] = runner
        started = runner.start(cmd, input_str=input_str)
        if not started:
            self._runners.pop(key, None)
        else:
            # 仅在点击按钮启动的这一刻切到对应日志页，之后不再自动跳转
            self._focus_log_tab(key)
        self._refresh_buttons()
        self._ui_tick()

    def _focus_log_tab(self, key):
        """把日志窗口切到该任务对应的标签页"""
        tab = self._tab_ids.get(self._channel_of(key))
        if tab:
            self._log_notebook.select(tab)

    def _on_task_end(self, key):
        """任务子进程结束后的收尾"""
        self._runners.pop(key, None)
        self._refresh_buttons()
        # 报告生成完成后自动打开索引页
        if key == "report" and self._pending_open:
            path, self._pending_open = self._pending_open, None
            if os.path.exists(path):
                webbrowser.open(pathlib.Path(path).as_uri())
        # 分析结束后，把 stat.log 内容显示到左侧分析栏目
        if key == "analyze":
            self._show_stat_log()
        gc.collect()

    def _stop_task(self, key):
        """停止单个任务，不影响其它并行任务"""
        runner = self._runners.get(key)
        if runner is None or not runner.is_running():
            return
        channel = self._channel_of(key)
        self._append_log(channel, "[系统] 正在停止任务...")
        # 立即刷新，避免 stop() 阻塞主线程时这行提示迟迟不显示
        self.update_idletasks()

        returncode = runner.stop()
        self._runners.pop(key, None)

        if returncode == 0:
            self._append_log(channel, "[系统] 任务已停止（脚本正常退出，退出码: 0）")
        elif returncode is None:
            self._append_log(channel, "[系统] 任务已停止")
        else:
            self._append_log(channel, f"[系统] 任务已停止（进程已强制结束，退出码: {returncode}）")
        self._refresh_buttons()

    def _stop_channel(self, channel):
        """停止该日志页对应的任务（各任务日志独立成页，互不影响）"""
        if channel == "stress":
            self._stop_cpu_stress()
            return
        if channel == "preprocess":
            # 「综合日志」页同时承载前置操作与循环重启，两者一起停
            self._stop_loop_reboot()
        for key in self.TASK_KEYS:
            if self._channel_of(key) == channel:
                self._stop_task(key)

    # ===================== CPU 加压 =====================
    def _stop_cpu_stress(self):
        """请求停止 CPU 加压（线程检查到事件后退出，并清理远端 stress 进程）"""
        if not self._is_stress_running():
            return
        self._stress_stop.set()
        self._append_log("stress", "[系统] 正在停止 CPU 加压（当前一轮结束后退出）...")
        self.update_idletasks()

    def _run_cpu_stress(self):
        """弹出加压参数对话框，确认后在后台线程执行"""
        if self._is_stress_running():
            messagebox.showwarning("提示", "CPU 加压正在进行，请先停止")
            return
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在运行（设备会反复重启），请先停止")
            return
        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        dlg = CpuStressDialog(self, self._devices)
        self.wait_window(dlg)
        if not dlg.result:
            self._append_log("stress", "[系统] 已取消 CPU 加压")
            return

        self._stress_stop = threading.Event()
        self._stress_thread = threading.Thread(target=self._do_cpu_stress,
                                               args=(dlg.result, self._stress_stop),
                                               daemon=True)
        thread = self._stress_thread
        thread.start()
        tab = self._tab_ids.get("stress")
        if tab:
            self._log_notebook.select(tab)
        self._refresh_buttons()

    def _stress_log(self, line):
        """加压线程写日志：统一回主线程更新控件（多设备并发时不直接操作 Tk）"""
        try:
            self.after(0, lambda: self._append_log("stress", line))
        except Exception:
            pass

    def _do_cpu_stress(self, params, stop_event):
        """对全部设备并发加压：每台设备一个线程，各自按轮次执行"""
        devices = list(self._devices)
        if not devices:
            self._stress_log("[CPU加压] 配置中没有设备，已取消")
            self._finish_stress()
            return

        mode_text = STRESS_MODE_LABELS.get(params["mode"], params["mode"])
        self._stress_log(f"[CPU加压] 共 {len(devices)} 台设备  模式 {mode_text}  "
                         f"时长 {params['duration']}s  间隔 {params['interval']}s  "
                         f"轮次 {params['rounds']}")

        # 开线程前在本线程预热编解码器，避免并发首次建连的 idna 竞态
        prewarm_codecs()
        workers = [threading.Thread(target=self._stress_one_device,
                                    args=(device, params, stop_event), daemon=True)
                   for device in devices]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self._stress_log("[CPU加压] 全部设备加压流程结束")
        self._finish_stress()

    def _stress_one_device(self, device, params, stop_event):
        """单台设备的加压循环：每轮 stress 持续 duration 秒，轮与轮之间等待 interval 秒"""
        ip = device.get("ip", "")
        tag = f"[CPU加压] [{ip}]"
        duration = params["duration"]
        interval = params["interval"]
        rounds = params["rounds"]

        from app.ssh_utils import exec_ssh

        ssh, error = _ssh_connect(device)
        if ssh is None:
            self._stress_log(f"{tag} SSH 连接失败：{error}")
            return

        stopped = False
        row_id = None
        record = None
        rounds_done = 0
        rounds_failed = 0
        result_status = "完成"
        try:
            cores_text, _, _ = exec_ssh(ssh, "nproc 2>/dev/null || grep -c '^processor' /proc/cpuinfo",
                                        timeout=15)
            try:
                cores = int(cores_text.strip().splitlines()[0])
            except (ValueError, IndexError):
                cores = 4
            workers = stress_workers(params["mode"], cores)
            self._stress_log(f"{tag} 已连接，逻辑核 {cores}，并发进程 {workers}")

            # 先落一条「进行中」记录，中途崩溃也能从库里看到这次加压
            row_id, record, warn = stress_record_open(ip, params, cores, workers)
            if warn:
                self._stress_log(f"{tag} {warn}")

            for rnd in range(1, rounds + 1):
                if stop_event.is_set():
                    stopped = True
                    break
                cmd = f"stress --cpu {workers} --timeout {duration}s -q"
                self._stress_log(f"{tag} 第 {rnd}/{rounds} 轮开始：{cmd}")
                out, err, status = exec_ssh(ssh, cmd, timeout=duration + 60)
                if status == 0:
                    rounds_done += 1
                    record["detail"].append(f"第 {rnd} 轮 完成（{duration}s）")
                    self._stress_log(f"{tag} 第 {rnd}/{rounds} 轮完成")
                else:
                    rounds_failed += 1
                    detail_msg = (err or out).strip() or "无输出"
                    record["detail"].append(f"第 {rnd} 轮 失败（退出码 {status}）：{detail_msg}")
                    self._stress_log(f"{tag} 第 {rnd}/{rounds} 轮执行失败（退出码 {status}）：{detail_msg}")
                    if status == 127 or "not found" in detail_msg or "command not found" in detail_msg:
                        result_status = "失败：远端没有 stress 命令"
                        self._stress_log(f"{tag} 远端没有 stress 命令，本设备终止")
                        break

                if rnd >= rounds:
                    break
                self._stress_log(f"{tag} 间隔 {interval}s ...")
                if stop_event.wait(interval):
                    stopped = True
                    break
        except Exception as e:
            result_status = f"异常：{e}"
            self._stress_log(f"{tag} 执行异常：{e}")
        finally:
            if row_id and record is not None:
                record["status"] = "已停止" if (stopped or stop_event.is_set()) else result_status
                record["rounds_done"] = rounds_done
                record["rounds_failed"] = rounds_failed
                warn = stress_record_close(ip, row_id, record)
                if warn:
                    self._stress_log(f"{tag} {warn}")
                else:
                    self._stress_log(f"{tag} 加压记录已写入设备库（{record['status']}，"
                                     f"完成 {rounds_done}/{rounds} 轮）")
            if stopped or stop_event.is_set():
                # 停止时远端 stress 可能还在跑，主动清理，避免设备一直被压着。
                # 匹配式写成 "stress --cpu [0-9]"，避免 pkill 把执行它的这条 shell 也杀掉
                exec_ssh(ssh, 'pkill -f "stress --cpu [0-9]" >/dev/null 2>&1; echo cleaned', timeout=15)
                self._stress_log(f"{tag} 已停止，并清理远端 stress 进程")
            try:
                ssh.close()
            except Exception:
                pass
            self._stress_log(f"{tag} 流程结束")

    def _finish_stress(self):
        """加压线程收尾：清空线程引用并刷新按钮状态"""
        self._stress_thread = None
        try:
            self.after(0, self._refresh_buttons)
        except Exception:
            pass

    # ===================== 循环重启 =====================
    # 每台设备一个 worker 线程，单轮流程：
    #   采集全部 APP 的 PID 并入库 → reboot → 等待 wait 秒 → 重连（最多 3 次）
    #   → 再次采集 PID 并入库 → 比对（上次有 PID、本次没有 ⇒ 推送「APP未启动」）
    #   → 等待下一轮间隔 → 进入下一轮，直到用户停止
    REBOOT_SSH_RETRY = 3
    REBOOT_SSH_ALERT = "设备SSH连接异常"

    def _reboot_log(self, line):
        """循环重启线程写日志：统一回主线程更新控件"""
        try:
            self.after(0, lambda: self._append_log("reboot", line))
        except Exception:
            pass

    def _stop_loop_reboot(self):
        """请求停止循环重启（所有等待都用 Event.wait，可立即打断）"""
        if not self._is_reboot_running():
            return
        self._reboot_stop.set()
        self._append_log("reboot", "[系统] 正在停止循环重启（当前等待会被立即打断）...")
        self.update_idletasks()

    def _finish_loop_reboot(self):
        """循环重启线程收尾：清空线程引用并刷新按钮状态"""
        self._reboot_thread = None
        try:
            self.after(0, self._refresh_buttons)
        except Exception:
            pass

    def _run_loop_reboot(self):
        """弹出参数对话框，确认后在后台线程对全部设备执行循环重启"""
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在进行，请先停止")
            return
        if self._is_running("monitor"):
            messagebox.showwarning("提示", "监控正在运行，不允许执行循环重启，请先停止监控")
            return
        if self._is_running("preprocess"):
            messagebox.showwarning("提示", "前置操作正在运行，请先停止")
            return
        if self._is_stress_running():
            messagebox.showwarning("提示", "CPU 加压正在进行，请先停止")
            return
        if self._is_running("report"):
            messagebox.showwarning("提示", "测试报告正在运行（独占任务），请先停止")
            return
        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        dlg = LoopRebootDialog(self, self._devices)
        self.wait_window(dlg)
        if not dlg.result:
            self._append_log("reboot", "[系统] 已取消循环重启")
            return

        params = dlg.result
        interval_text = (f"固定 {params['interval_fixed']}s" if params["mode"] == "fixed"
                         else f"随机 {params['interval_min']}~{params['interval_max']}s")
        self._clear_log("reboot")
        self._append_log("reboot",
                         f"[系统] 启动循环重启：{len(self._devices)} 台设备  "
                         f"总轮次 {params['rounds']} 轮  重启后等待 {params['wait']}s  "
                         f"下一轮间隔 {interval_text}")
        self._reboot_stop = threading.Event()
        self._reboot_thread = threading.Thread(target=self._do_loop_reboot,
                                               args=(params, self._reboot_stop),
                                               daemon=True)
        self._reboot_thread.start()
        tab = self._tab_ids.get(self._channel_of("reboot"))
        if tab:
            self._log_notebook.select(tab)
        self._refresh_buttons()

    def _do_loop_reboot(self, params, stop_event):
        """对全部设备并发执行循环重启：每台设备一个 worker 线程"""
        devices = list(self._devices)
        if not devices:
            self._reboot_log("[循环重启] 配置中没有设备，已取消")
            self._finish_loop_reboot()
            return

        prewarm_codecs()
        workers = [threading.Thread(target=self._reboot_one_device,
                                    args=(device, params, stop_event), daemon=True)
                   for device in devices]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self._reboot_log("[循环重启] 全部设备流程结束")
        self._finish_loop_reboot()

    def _collect_app_pids(self, ssh, app_names):
        """采集全部 APP 的 PID，返回 {app_name: pid}；采集失败返回 None

        返回 None 与「采集到空 PID」必须区分：前者是命令没跑通，直接比对会误报
        「APP未启动」，所以调用方要整体跳过本轮比对。
        """
        from app.remote.shells import ShellCommands
        from app.ssh_utils import exec_ssh

        if not app_names:
            return {}
        out, _err, status = exec_ssh(ssh, ShellCommands.batch_app_basic(app_names), timeout=60)
        if status != 0 or not (out or "").strip():
            return None
        pids = {}
        for line in (out or "").splitlines():
            parts = line.split("|")
            if len(parts) >= 6 and parts[0] == "APP":
                pids[parts[1]] = (parts[2] or "").strip()
        # 未出现在输出里的 APP 视为本次没有 PID
        return {name: pids.get(name, "") for name in app_names}

    def _save_loop_reboot_pids(self, ip, phase, collect_time, pid_map):
        """把一次 PID 快照写入设备库 loop_reboot_pid，返回错误信息（"" 表示成功）

        单独建表而不是写 app_monitor：循环重启不属于采集轮次，混进去会污染
        轮次统计与后续分析。
        """
        db_path = os.path.join(DB_DIR, f"{ip}_data.db")
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute(DatabaseOperations.CREATE_LOOP_REBOOT_PID)
                conn.executemany(
                    DatabaseOperations.INSERT_LOOP_REBOOT_PID,
                    [(collect_time, phase, name, pid) for name, pid in pid_map.items()])
                conn.commit()
            finally:
                conn.close()
            return ""
        except sqlite3.Error as e:
            return f"写入 PID 快照失败：{e}"

    def _push_reboot_alert(self, ip, text):
        """推送循环重启相关告警，返回是否全部发送成功"""
        ok = send_wecom_text(text)
        self._reboot_log(f"[循环重启] [{ip}] 推送告警：{text}"
                         f"（{'成功' if ok else '失败或未配置 webhook'}）")
        return ok

    def _reboot_connect_with_retry(self, device, tag, attempts, stop_event):
        """重启后重连：最多 attempts 次，返回 (ssh, 是否成功)"""
        try:
            interval = max(0, int(self._config.get("ssh_retry_interval_sec", 30)))
        except (TypeError, ValueError):
            interval = 30
        for attempt in range(1, attempts + 1):
            if stop_event.is_set():
                return None, False
            ssh, error = _ssh_connect(device)
            if ssh is not None:
                self._reboot_log(f"{tag} 第 {attempt}/{attempts} 次重连成功")
                return ssh, True
            self._reboot_log(f"{tag} 第 {attempt}/{attempts} 次重连失败：{error}")
            if attempt < attempts:
                self._reboot_log(f"{tag} {interval}s 后重试")
                if stop_event.wait(interval):
                    return None, False
        return None, False

    def _reboot_one_device(self, device, params, stop_event):
        """单台设备的循环重启主流程

        执行完「总轮次」自动停止；该设备一旦推送过告警（SSH 异常 / APP 未启动），
        立即退出后续轮次。
        """
        from app.ssh_utils import exec_ssh

        ip = device.get("ip", "")
        tag = f"[循环重启] [{ip}]"
        wait_sec = params["wait"]
        total_rounds = max(1, int(params.get("rounds", 1)))
        app_names = [a.get("name") for a in self._config.get("apps", []) if a.get("name")]
        retry_times = self.REBOOT_SSH_RETRY
        done_rounds = 0

        for round_no in range(1, total_rounds + 1):
            if stop_event.is_set():
                break
            self._reboot_log(f"{tag} 第 {round_no}/{total_rounds} 轮开始")

            # 1. 连接设备
            ssh, error = _ssh_connect(device)
            if ssh is None:
                self._reboot_log(f"{tag} SSH 连接失败：{error}")
                self._push_reboot_alert(ip, f"{ip}：【{_now_text()}】{self.REBOOT_SSH_ALERT}！")
                self._reboot_log(f"{tag} 无法连接设备，退出后续轮次"
                                 f"（已完成 {done_rounds}/{total_rounds} 轮）")
                return

            prev_pids = None
            try:
                # 2. 重启前采集全部 APP 的 PID 并入库
                prev_pids = self._collect_app_pids(ssh, app_names)
                if prev_pids is None:
                    self._reboot_log(f"{tag} 重启前 PID 采集失败，本轮跳过 PID 比对")
                else:
                    err = self._save_loop_reboot_pids(ip, "before", _now_text(), prev_pids)
                    if err:
                        self._reboot_log(f"{tag} {err}")
                    detail = "、".join(f"{n}={p}" for n, p in prev_pids.items())
                    self._reboot_log(f"{tag} 重启前 PID：{detail or '（无 APP）'}")

                # 3. 下发 reboot（连接随即断开属正常现象）
                exec_ssh(ssh, "reboot", timeout=15)
                self._reboot_log(f"{tag} 已下发 reboot 命令（连接中断属正常）")
            finally:
                try:
                    ssh.close()
                except Exception:
                    pass

            # 4. 等待设备重启
            self._reboot_log(f"{tag} 等待 {wait_sec}s 后重连")
            if stop_event.wait(wait_sec):
                break

            # 5. 重连（3 次全失败 ⇒ 推送 SSH 异常告警，本设备结束）
            ssh, ok = self._reboot_connect_with_retry(device, tag, retry_times, stop_event)
            if not ok:
                if stop_event.is_set():
                    break
                self._push_reboot_alert(ip, f"{ip}：【{_now_text()}】{self.REBOOT_SSH_ALERT}！")
                self._reboot_log(f"{tag} 连续 {retry_times} 次重连失败，退出后续轮次"
                                 f"（已完成 {done_rounds}/{total_rounds} 轮）")
                return

            try:
                # 6. 重启后再次采集 PID 并入库
                collect_time = _now_text()
                cur_pids = self._collect_app_pids(ssh, app_names)
                if cur_pids is None:
                    self._reboot_log(f"{tag} 重启后 PID 采集失败，本轮跳过比对")
                else:
                    err = self._save_loop_reboot_pids(ip, "after", collect_time, cur_pids)
                    if err:
                        self._reboot_log(f"{tag} {err}")
                    detail = "、".join(f"{n}={p}" for n, p in cur_pids.items())
                    self._reboot_log(f"{tag} 重启后 PID：{detail or '（无 APP）'}")

                    # 7. 比对：上一次有 PID、本次没有 ⇒ APP 未启动（其余情况不纳入）
                    stopped = [name for name, pid in (prev_pids or {}).items()
                               if (pid or "").strip()
                               and not (cur_pids.get(name, "") or "").strip()]
                    if stopped:
                        text = "\n".join(
                            f"{ip}：【{collect_time}】{name}未启动！" for name in stopped)
                        self._push_reboot_alert(ip, text)
                        self._reboot_log(f"{tag} 已推送 APP 未启动告警，退出后续轮次"
                                         f"（已完成 {done_rounds + 1}/{total_rounds} 轮）")
                        return
                    else:
                        self._reboot_log(f"{tag} PID 比对无异常")
            finally:
                try:
                    ssh.close()
                except Exception:
                    pass

            done_rounds = round_no
            # 8. 最后一轮执行完直接结束，不再等待间隔
            if round_no >= total_rounds:
                break
            if params["mode"] == "fixed":
                interval = params["interval_fixed"]
            else:
                interval = random.randint(params["interval_min"], params["interval_max"])
            self._reboot_log(f"{tag} 下一轮重启间隔 {interval}s")
            if stop_event.wait(interval):
                break

        self._reboot_log(f"{tag} 循环结束（完成 {done_rounds}/{total_rounds} 轮）")

    # ===================== 前置操作 =====================
    def _run_preprocess(self):
        """前置操作：勾选要执行的操作后，以子任务方式对全部设备执行"""
        if self._is_running("preprocess"):
            messagebox.showwarning("提示", "前置操作正在执行，请先停止")
            return
        if self._is_running("monitor"):
            messagebox.showwarning("提示", "监控正在运行，不允许执行前置操作，请先停止监控")
            return
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在运行，请先停止后再执行前置操作")
            return
        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        dlg = PreProcessDialog(self, len(self._devices))
        self.wait_window(dlg)
        if not dlg.result:
            self._append_log("preprocess", "[系统] 已取消前置操作")
            return

        res = dlg.result
        ops, names = [], []
        # 先清日志再规整：规整会重启应用并产生新的日志，顺序不能反
        if res["clear_exception"]:
            ops.append("clear")
            names.append("Exception日志清理")
        if res["nocommtime"]:
            ops.append("nocommtime")
            names.append(f"无通信复位时长规整（{res['seconds']} 秒）")

        extra = ["--ops", ",".join(ops)]
        if res["nocommtime"]:
            extra += ["--seconds", str(res["seconds"])]

        self._clear_log("preprocess")
        self._append_log("preprocess",
                         f"[系统] 启动前置操作：{'、'.join(names)}（共 {len(self._devices)} 台设备）")
        self._start_task("preprocess", _task_command("preprocess", extra))

    def _run_monitor(self, choice):
        """运行监控（0=重新监控, 1=接续监控）"""
        if self._is_running("monitor"):
            messagebox.showwarning("提示", "监控任务已在运行，请先停止")
            return
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在运行（设备会反复重启），"
                                          "请先停止后再开始监控")
            return
        if self._is_running("report"):
            messagebox.showwarning("提示", "测试报告正在运行（独占任务），请先停止")
            return

        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        # 重新监控：先弹窗确认备份选项（关闭弹窗或取消 = 取消本次启动）
        backup = "0"
        if choice == "0":
            backup = self._ask_restart_options()
            if backup is None:
                self._append_log("monitor", "[系统] 已取消开始监控")
                return

        self._clear_log("monitor")

        label = "接续监控" if choice == "1" else "开始监控"
        self._append_log("monitor", f"[系统] 启动 {label}...")

        # run.py 依次读取：监控模式；重新监控模式下再读备份选项
        # （Exception 日志清理已移到「前置操作」，不再走这个交互）
        inputs = f"{choice}\n"
        if choice == "0":
            inputs += f"{backup}\n"
            self._append_log("monitor", f"[系统] 是否备份历史数据：{'备份' if backup == '1' else '不备份'}")

        cmd = _task_command("run")
        self._start_task("monitor", cmd, input_str=inputs)

    def _ask_restart_options(self):
        """重新监控前弹窗确认备份选项

        返回 backup（'1'/'0'）；直接关闭弹窗或点「取消」视为取消，返回 None。
        Exception 日志清理已移到「前置操作」按钮，这里不再处理。
        """
        dlg = tk.Toplevel(self)
        dlg.title("请确认开始监控前的处理项")
        dlg.configure(bg=THEME["bg"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        result = {"ok": False, "backup": "0"}
        backup_var = tk.BooleanVar(value=True)      # 默认勾选：备份历史数据

        frame = ttk.Frame(dlg, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        CheckIcon(frame, text="备份历史数据到 history 文件夹",
                  variable=backup_var, bg=THEME["bg"]).pack(anchor=tk.W, pady=(0, 14))

        def confirm():
            result["ok"] = True
            result["backup"] = "1" if backup_var.get() else "0"
            dlg.destroy()

        def cancel():
            result["ok"] = False
            dlg.destroy()

        btns = ttk.Frame(frame)
        btns.pack()
        ttk.Button(btns, text="确认", style="Primary.TButton", width=10,
                   command=confirm).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="取消", width=10, command=cancel).pack(side=tk.LEFT)

        # 回车 = 确认；Esc / 关闭窗口 = 取消
        dlg.bind("<Return>", lambda e: confirm())
        dlg.bind("<Escape>", lambda e: cancel())

        # 在主窗口居中
        dlg.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_rootx(), self.winfo_rooty()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        self.wait_window(dlg)
        if not result["ok"]:
            return None
        return result["backup"]

    def _ask_analyze_options(self):
        """全部分析前弹窗确认是否生成跨设备透视表

        返回 True/False（是否生成透视表）；直接关闭弹窗或点「取消」视为取消本次分析，返回 None。
        默认不勾选：透视表要读全部设备的库并用 pandas 汇总，用不上时纯属拖慢分析。
        """
        dlg = tk.Toplevel(self)
        dlg.title("全部分析选项")
        dlg.configure(bg=THEME["bg"])
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        result = {"ok": False, "pivot": False}
        pivot_var = tk.BooleanVar(value=False)      # 默认不勾选：不生成透视表

        frame = ttk.Frame(dlg, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        CheckIcon(frame, text="生成所有设备的 APP 最大内存透视表",
                  variable=pivot_var, bg=THEME["bg"]).pack(anchor=tk.W)
        ttk.Label(frame,
                  text="不勾选时跳过该表，分析更快；需要跨设备内存对比时再勾选。",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 14))

        def confirm():
            result["ok"] = True
            result["pivot"] = bool(pivot_var.get())
            dlg.destroy()

        def cancel():
            result["ok"] = False
            dlg.destroy()

        btns = ttk.Frame(frame)
        btns.pack()
        ttk.Button(btns, text="开始分析", style="Primary.TButton", width=10,
                   command=confirm).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="取消", width=10, command=cancel).pack(side=tk.LEFT)

        # 回车 = 确认；Esc / 关闭窗口 = 取消
        dlg.bind("<Return>", lambda e: confirm())
        dlg.bind("<Escape>", lambda e: cancel())

        # 在主窗口居中
        dlg.update_idletasks()
        pw, ph = self.winfo_width(), self.winfo_height()
        px, py = self.winfo_rootx(), self.winfo_rooty()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        self.wait_window(dlg)
        if not result["ok"]:
            return None
        return result["pivot"]

    def _run_analyze(self):
        """运行分析（可与监控并行）"""
        if self._is_running("analyze"):
            messagebox.showwarning("提示", "分析任务已在运行，请先停止")
            return
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在运行，请先停止后再执行分析")
            return
        if self._is_running("report"):
            messagebox.showwarning("提示", "测试报告正在运行（独占任务），请先停止")
            return

        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        # 弹窗确认数据源（关闭/取消 = 取消本次分析）
        db_dir = self._ask_db_source()
        if db_dir is None:
            self._append_log("analyze", "[系统] 已取消分析")
            return

        # 弹窗确认是否生成透视表（默认不生成；取消 = 取消本次分析）
        with_pivot = self._ask_analyze_options()
        if with_pivot is None:
            self._append_log("analyze", "[系统] 已取消分析")
            return

        self._clear_log("analyze")
        self._append_log("analyze", f"[系统] 启动数据分析，数据源：{db_dir}")
        self._append_log("analyze", f"[系统] 跨设备透视表：{'生成' if with_pivot else '跳过'}")

        # 任务名必须与 app/dispatch.py 的 MODULES 键一致（analyze 不是 ana）
        args = ["--db-dir", db_dir] + ([] if with_pivot else ["--no-pivot"])
        self._start_task("analyze", _task_command("analyze", args))

    def _run_web(self):
        """运行 Web 数据趋势服务（可与监控并行）"""
        if self._is_running("web"):
            messagebox.showwarning("提示", "数据趋势服务已在运行，请先停止")
            return
        if self._is_reboot_running():
            messagebox.showwarning("提示", "循环重启正在运行，请先停止后再查看数据趋势")
            return
        if self._is_running("report"):
            messagebox.showwarning("提示", "测试报告正在运行（独占任务），请先停止")
            return

        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        # 弹窗确认数据源（关闭/取消 = 取消本次数据趋势）
        db_dir = self._ask_db_source()
        if db_dir is None:
            self._append_log("web", "[系统] 已取消数据趋势")
            return

        port = self._config.get("web_port", 5000)
        if self._port_accepting(port):
            messagebox.showwarning(
                "端口被占用",
                f"端口 {port} 已被占用。\n"
                "通常是上一次的 Web 服务进程未退出残留（关闭 GUI 时子进程可能未同步结束）。\n\n"
                "请先在任务管理器结束残留的 python 进程后重试，"
                "或修改 config.json 中的 web_port。")
            return

        self._clear_log("web")
        self._append_log("web", f"[系统] 启动 Web 数据趋势服务，数据源：{db_dir}")

        cmd = _task_command("web", ["--db-dir", db_dir])
        self._start_task("web", cmd)

        # 轮询等待服务真正可访问后再打开浏览器，避免打开过早导致连接失败
        self._open_browser()

    def _default_copy_dir(self):
        """另存弹窗的默认位置：桌面存在时用桌面，否则退回可写根目录"""
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        return desktop if os.path.isdir(desktop) else BASE_DIR

    def _run_report(self):
        """生成测试报告（HTML + PDF，独占任务）"""
        if self._any_running() or self._is_reboot_running() or self._is_stress_running():
            messagebox.showwarning("提示", "已有任务在运行，请先停止")
            return

        if not self._devices:
            messagebox.showwarning("提示", "请先添加设备")
            return

        # 弹窗确认数据源（关闭/取消 = 取消本次测试报告）
        db_dir = self._ask_db_source()
        if db_dir is None:
            self._append_log(self.REPORT_CHANNEL, "[系统] 已取消测试报告")
            return

        # 测试报告与监控互斥，日志输出到独立的「测试报告」页，
        # 与监控日志分开显示；该页的停止按钮只停测试报告，不会波及监控
        self._append_log(self.REPORT_CHANNEL,
                         f"[系统] 启动测试报告生成，数据源：{db_dir}")

        # 弹窗确认是否额外生成 PDF：是→追加 --pdf 强制导出；否→传 --no-pdf 只生成 HTML
        make_pdf = messagebox.askyesno(
            "测试报告", "是否额外生成 pdf 报告？\n\n点「是」生成 PDF，点「否」只生成 HTML")
        pdf_flag = ["--pdf"] if make_pdf else ["--no-pdf"]

        # 生成 PDF 时紧接着问另存目录：直接关闭/取消视为不另存，
        # 报告 PDF 仍保留在 report 目录下；选了目录则每生成一份就复制一份过去
        copy_dir = ""
        if make_pdf:
            copy_dir = filedialog.askdirectory(
                parent=self, title="选择 PDF 另存目录（取消则不另存）",
                initialdir=self._last_pdf_copy_dir or self._default_copy_dir(),
                mustexist=True)
            if copy_dir:
                self._last_pdf_copy_dir = copy_dir
                self._append_log(self.REPORT_CHANNEL,
                                 f"[系统] PDF 生成后另存到：{copy_dir}（原报告仍保留在 report 目录）")
            else:
                self._append_log(self.REPORT_CHANNEL,
                                 "[系统] 未选择另存目录，PDF 只保存在 report 目录")
            pdf_flag += ["--pdf-copy-dir", copy_dir] if copy_dir else []

        # 生成 HTML 后逐台调用无头浏览器导出 PDF，不需要服务常驻
        cmd = _task_command("report", ["--db-dir", db_dir] + pdf_flag)
        self._pending_open = os.path.join(REPORT_HTML_DIR, "index.html")
        self._start_task("report", cmd)
        if not self._is_running("report"):
            self._pending_open = None

    def _port_accepting(self, port):
        """探测本机端口是否已能建立连接（服务已就绪 / 已被别的进程占用）"""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            return False

    def _open_browser(self, port=None, task="web", tries=0):
        """等待服务可访问后再打开浏览器，最多等 10 秒，避免过早打开出现连接失败"""
        if port is None:
            port = self._config.get("web_port", 5000)
        if not self._is_running(task):
            return
        if self._port_accepting(port) or tries >= 20:
            webbrowser.open(f"http://127.0.0.1:{port}")
            return
        self.after(500, lambda: self._open_browser(port, task, tries + 1))

    def _stop_all(self):
        """停止所有正在运行的任务（含 CPU 加压 / 循环重启）"""
        stress_running = self._is_stress_running()
        reboot_running = self._is_reboot_running()
        if not self._any_running() and not stress_running and not reboot_running:
            return
        if stress_running:
            self._stop_cpu_stress()
        if reboot_running:
            self._stop_loop_reboot()
        for key in list(self._runners.keys()):
            self._stop_task(key)
        self._refresh_buttons()

    def _ui_tick(self):
        """有任务运行时定期刷新按钮/状态（日志由各任务的进程管理器推送）"""
        if self._tick_scheduled:
            return
        self._tick_scheduled = True
        self._tick()

    def _tick(self):
        self._refresh_buttons()
        if self._any_running():
            self.after(500, self._tick)
        else:
            self._tick_scheduled = False
            self._refresh_buttons()
            gc.collect()

    # ===================== 清理 =====================
    def _on_close(self):
        if self._any_running():
            if messagebox.askyesno("确认", "有任务正在运行，确定退出吗？"):
                self._cleanup_all()
                self.destroy()
        else:
            self._cleanup_all()
            self.destroy()

    def _cleanup_all(self):
        # 循环重启是 daemon 线程，退出前先请求停止，避免卡在等待/重连里
        try:
            if self._is_reboot_running():
                self._reboot_stop.set()
        except Exception:
            pass
        for runner in list(self._runners.values()):
            try:
                if runner.is_running():
                    runner.stop()
            except Exception:
                pass
        self._runners.clear()
        gc.collect()


# ===================== 入口 =====================
def main(argv=None):
    """入口：带 --task 时作为子任务运行（打包成 exe 后被自身重新调用），否则启动 GUI"""
    argv = sys.argv[1:] if argv is None else argv
    if "--task" in argv:
        from app.dispatch import run_task
        return run_task(argv)
    App().mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())