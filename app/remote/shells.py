#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Author : 小魔王
"""设备侧（Linux）只读命令集中管理。

与 ``app/sql/sqls.py`` 对称：SQL 全部集中在 ``DatabaseOperations``，会被 SSH
执行到设备上的命令全部集中在 ``ShellCommands``。此前 run.py 与 ana.py 各写了
一份，靠注释「与 run.py 采集保持一致」人工同步，实际已经漂移（tail 行数、
日志标题格式、解码方式）。

约定：
1. **有解析函数的命令，命令与解析函数必须成对维护**。改分隔符 / 列序 / 行数
   时，同步改对应解析函数（见每条命令上方的「输出」注释）。
2. 这里只放**只读**命令（cat / ps / top / free / df / du / find / grep / test），
   采集过程不在设备上留下任何文件。需要写设备的命令（tar 打包下载、rm 清理
   日志）留在各自的调用模块里，避免误执行造成残留。
"""

import shlex


class ShellCommands:
    """设备上执行的只读命令，参数统一经 ``shlex.quote`` 转义。"""

    # ---------------- 远程路径与环境契约（换机型/版本只改这里） ----------------
    # Exception 日志的搜索根目录：/data/app 下是应用异常，/log/app 下是日志异常
    EXCEPTION_ROOTS = ("/data/app", "/log/app")
    # dbCenter 超时日志及其关键字
    TIMEOUT_LOG = "/run/log/dbCenter/timeout.log"
    TIMEOUT_KEYWORD = "TO sec"
    # 每个 Exception 文件取多少行、超时日志取多少行（采集与分析共用同一取值）
    EXCEPTION_TAIL_LINES = 6
    TIMEOUT_TAIL_LINES = 8

    # ---------------- 系统总量 ----------------
    # 输出：单个浮点数（系统已运行秒数）→ run.parse_uptime
    UPTIME = "cat /proc/uptime|awk NR==1'{print $1}'"

    # 输出：top -b -n 1 原文
    # → run.parse_top_output / parse_cpu_total / parse_load_total / parse_container_processes
    TOP = "top -b -n 1"

    # 输出：Mem: total used free shared buff/cache available
    # → run.parse_mem_total
    MEM_TOTAL = "free | awk 'NR==2'"

    # 输出：Filesystem Size Used Avail Use% Mounted on（表头已去掉）
    # → run.parse_disk_total
    DISK_TOTAL = "df -h|awk 'NR!=1'"

    # 输出：stat pid ppid comm，仅保留 Z（僵尸）/ D（不可中断）状态
    # → 原文整体入库（device_issue.issue_type = pidstat）
    PIDSTAT = "ps -eo stat,pid,ppid,comm | awk '$1 ~ /^[ZD]/'"

    # ---------------- Exception 日志 ----------------
    # 输出：每行一个 Exception 文件路径（用于「重新监控」前清理旧异常日志）
    EXCEPTION_FIND = "find {roots} -name 'Exception*' 2>/dev/null".format(
        roots=" ".join(EXCEPTION_ROOTS))
    # 输出：文件路径 + 该文件最新 N 行原文（无标题行），入库给 Web 原样展示
    EXCEPTION_TAIL_RAW = (
        EXCEPTION_FIND
        + ' | while read -r f; do echo "$f"; tail -n {lines} "$f" 2>/dev/null; done'
    ).format(lines=EXCEPTION_TAIL_LINES)
    # 输出：同上，但每个文件带「***** 路径 *****」标题和空行，给 stat.log / 报告阅读
    EXCEPTION_TAIL_MARKED = (
        EXCEPTION_FIND
        + ' | while read -r f; do echo "***** $f *****"; tail -n {lines} "$f" 2>/dev/null; echo; done'
    ).format(lines=EXCEPTION_TAIL_LINES)

    # ---------------- dbCenter 超时日志 ----------------
    @staticmethod
    def timeout_file_exists(path=None):
        """输出：EXISTS 或 NOT_FOUND"""
        return "test -f {path} && echo EXISTS || echo NOT_FOUND".format(
            path=shlex.quote(path or ShellCommands.TIMEOUT_LOG))

    @staticmethod
    def timeout_tail(lines=None, path=None):
        """输出：匹配关键字的最近 N 行，最新的在最上面（tac 倒序）"""
        return "grep {kw} {path} 2>/dev/null | tail -n {lines} | tac".format(
            kw=shlex.quote(ShellCommands.TIMEOUT_KEYWORD),
            path=shlex.quote(path or ShellCommands.TIMEOUT_LOG),
            lines=lines or ShellCommands.TIMEOUT_TAIL_LINES)

    @staticmethod
    def timeout_count(path=None):
        """输出：匹配关键字的行数（文件不存在时输出 0）"""
        return "grep -c {kw} {path} 2>/dev/null || echo 0".format(
            kw=shlex.quote(ShellCommands.TIMEOUT_KEYWORD),
            path=shlex.quote(path or ShellCommands.TIMEOUT_LOG))

    # ---------------- 批量 APP 采集 ----------------
    @staticmethod
    def batch_app_basic(app_names):
        """一次拿所有 APP 的 pid / 运行时长 / 内存 / fd。

        输出格式（``|`` 分隔 6 段）::

            APP|名称|pid|etime|vmrss_kb|fd

        pid 取不到（进程未运行）时后 4 段为空 → run._parse_batch_app_basic；
        pidof 返回多个 pid（同名进程）时取第一个。
        """
        names = " ".join(shlex.quote(name) for name in app_names)
        cmd = '''for a in __NAMES__; do
  p=$(pidof $a);
  p=${p%% *};
  case "$p" in
    ''|*[!0-9]*)
      echo "APP|$a||||";;
    *)
      echo "APP|$a|$p|$(ps -eo pid,etime,comm 2>/dev/null | awk -v p="$p" '$1==p{print $2}')|$(cat /proc/$p/status 2>/dev/null | grep VmRSS | awk 'NR==1{print $2}')|$(ls /proc/$p/fd/ 2>/dev/null | wc -l)";;
  esac;
done'''
        return cmd.replace("__NAMES__", names)

    @staticmethod
    def batch_app_size(app_names):
        """一次拿所有 APP 的日志目录大小。

        输出格式（``|`` 分隔 4 段）::

            SIZE|名称|run_log_kb|log_log_kb

        目录不存在时对应段为空 → run._parse_batch_app_size
        """
        names = " ".join(shlex.quote(name) for name in app_names)
        cmd = '''for a in __NAMES__; do
  echo "SIZE|$a|$(du /run/log/$a/ -sk 2>/dev/null | awk '{print $1}')|$(du /log/app/$a/ -sk 2>/dev/null | awk '{print $1}')";
done'''
        return cmd.replace("__NAMES__", names)
