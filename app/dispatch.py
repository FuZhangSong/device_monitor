#!/usr/bin/env python3
"""单文件 exe 的子任务分发。

打包成单文件 exe 后，目标机器上没有可用的 Python 解释器，也没有散落的
``run.py`` / ``web.py`` 等脚本，GUI 只能重新调用自身来跑子任务：

    设备监控工具.exe --task web --db-dir <路径>
    设备监控工具.exe --task run            # 监控模式/备份选择仍走 stdin

父进程（GUI）负责通过管道喂 stdin、读 stdout，所以这里只需把 ``--task``
解析出来，其余参数原样转交给对应脚本的入口函数。

注意：各入口模块必须在函数里用**静态 import** 引用，
这样 PyInstaller 分析字节码时才会把它们一起打进 exe。
"""

import sys

# 任务名 -> 模块名（同时用于 argparse 的 prog 显示）
MODULES = {
    "run": "run",
    "analyze": "ana",
    "web": "web",
    "report": "report",
    "preprocess": "pre_process",
}


def parse(argv):
    """从命令行中取出任务名与其余参数（找不到任务时任务名为 None）"""
    args = list(argv)
    if "--task" not in args:
        return None, args
    idx = args.index("--task")
    if idx + 1 >= len(args):
        return None, args
    return args[idx + 1], args[:idx] + args[idx + 2:]


def _force_utf8_output():
    """强制 stdout/stderr 使用 UTF-8 编码，并让每一行输出立即刷出去。

    GUI 通过管道按 UTF-8 读取子进程输出，但 PyInstaller windowed exe 的
    标准输出默认沿用系统 GBK 编码，导致中文乱码。这里显式重配置编码解决。

    关键：windowed exe 的 ``PYTHONUNBUFFERED=1`` 不生效，管道 stdout 是块缓冲
    （8KB），``print()`` 的内容一直压在缓冲区里直到进程退出才一次性吐出——
    表现就是「点了前置操作，日志窗口一直空白，像卡死」。所以同时打开
    line_buffering 与 write_through，保证打印一行 GUI 立刻收到一行。
    """
    # run.py 的日志 _Tee 写入的是 sys.__stdout__，故这里四个流都要重配置
    streams = (sys.stdout, sys.stderr,
               getattr(sys, "__stdout__", None),
               getattr(sys, "__stderr__", None))
    for stream in streams:
        try:
            if stream is not None and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace",
                                   line_buffering=True, write_through=True)
        except Exception:
            pass


def _entry_func(task):
    """返回任务对应的入口函数（静态 import，供 PyInstaller 收集依赖）"""
    if task == "run":
        from run import run
        return run
    if task == "analyze":
        from ana import main as analyze_main
        return analyze_main
    if task == "web":
        from web import main as web_main
        return web_main
    if task == "report":
        from report import main as report_main
        return report_main
    if task == "preprocess":
        from pre_process import main as preprocess_main
        return preprocess_main
    return None


def run_task(argv):
    """执行 --task 指定的子任务，返回进程退出码"""
    _force_utf8_output()

    task, rest = parse(argv)
    if task not in MODULES:
        print(f"未知任务：{task!r}，可用任务：{', '.join(MODULES)}")
        return 2

    entry = _entry_func(task)

    # 让各脚本自身的 argparse 只看到业务参数（--task 已被剥离）
    sys.argv = [f"{MODULES[task]}.py"] + rest

    entry()
    return 0
