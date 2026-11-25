"""临时基准：对比「逐 app commit」与「每轮集中 commit」的入库耗时。

只测数据库写入部分（不含 SSH 采集），用真实设备库的副本跑，
每轮写入行的数量/表分布与 run.collect_device 的现有逻辑一致：
42 个 app 行 + uptime + cpu_total + load_total + mem_total + 8 条 disk + 6 条 container + 3 条 device_issue
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.sql.sqls import DatabaseOperations as D

SRC = os.path.join(ROOT, "data", "db", "192.168.81.101_data.db")
APPS = 42
DISKS = 8
CONTAINERS = 6
ISSUES = 3
ROUNDS = 20


DDL = [
    D.CREATE_APP_MONITOR, D.CREATE_CPU_TOTAL, D.CREATE_MEM_TOTAL, D.CREATE_LOAD_TOTAL,
    D.CREATE_DISK_TOTAL, D.CREATE_UPTIME, D.CREATE_DEVICE_ISSUE, D.CREATE_CONTAINER_MONITOR,
    D.CREATE_IDX_APP_MONITOR_APP_TIME, D.CREATE_IDX_MEM_TOTAL_TIME,
    D.CREATE_IDX_APP_MONITOR_TYPE_TIME_LOG, D.CREATE_IDX_DISK_TOTAL_SEQ_COLLECT,
    D.CREATE_IDX_MEM_TOTAL_AVAILABLE, D.CREATE_IDX_DEVICE_ISSUE_IP_TIME,
    D.CREATE_IDX_CONTAINER_MONITOR_PID_TIME,
]


def fresh_db(tag):
    tmp = tempfile.mkdtemp(prefix=f"bench_{tag}_")
    dst = os.path.join(tmp, "x_data.db")
    shutil.copy2(SRC, dst)
    # 老库副本可能缺新表，先补齐表结构（不计入计时）
    c = sqlite3.connect(dst)
    for stmt in DDL:
        c.execute(stmt)
    c.commit()
    c.close()
    return dst


def write_round(conn, cur, rnd, mode):
    """mode: each=逐行 commit / block=按块 commit(9 次) / once=整轮一次"""
    ct = "2026-11-07 10:00:00"
    cur.execute(D.INSERT_UPTIME, (ct, rnd, 12345.0))
    if mode != "once":
        conn.commit()
    for i in range(APPS):
        cur.execute(D.INSERT_APP_MONITOR,
                    (f"APP{i}", "配电", rnd, ct, f"10{i}", 1.2, 8000, 12, 100, 200, "01:00:00", "01:00:00"))
        if mode == "each":
            conn.commit()
    if mode != "once":
        conn.commit()

    cur.execute(D.INSERT_CPU_TOTAL, (ct, rnd, 1, 2, 3, 90, 1, 0, 1))
    cur.execute(D.INSERT_LOAD_TOTAL, (ct, rnd, 0.5, 0.4, 0.3, 300, 5))
    if mode != "once":
        conn.commit()

    cur.execute(D.INSERT_MEM_TOTAL, (ct, rnd, 1000, 500, 300, 10, 100, 700))
    if mode != "once":
        conn.commit()

    for i in range(DISKS):
        cur.execute(D.INSERT_DISK_TOTAL, (ct, rnd, i, f"/dev/sd{i}", "10G", "5G", "5G", "50%", f"/mnt{i}"))
        if mode == "each":
            conn.commit()
    if mode != "once":
        conn.commit()

    for i in range(CONTAINERS):
        cur.execute(D.INSERT_CONTAINER_MONITOR, (rnd, ct, f"20{i}", f"appm_docker{i}", 0.5, 100000, 1.0))
    if mode != "once":
        conn.commit()

    for i in range(ISSUES):
        cur.execute(D.INSERT_DEVICE_ISSUE, ("1.1.1.1", ct, rnd, f"type{i}", "{}"))
        if mode != "once":
            conn.commit()

    if mode == "once":
        conn.commit()


def bench(tag, mode, pragmas):
    db = fresh_db(tag)
    conn = sqlite3.connect(db, check_same_thread=False)
    for p in pragmas:
        conn.execute(p)
    cur = conn.cursor()
    t0 = time.perf_counter()
    for r in range(1, ROUNDS + 1):
        write_round(conn, cur, r, mode)
    total = time.perf_counter() - t0
    conn.close()
    shutil.rmtree(os.path.dirname(db), ignore_errors=True)
    return total / ROUNDS * 1000


def bench_init_db():
    """测 init_device_db 里「建表+建索引」每次都跑的开销（不含 conn.commit 之前的 PRAGMA）。"""
    db = fresh_db("init")
    conn = sqlite3.connect(db)
    cur = conn.cursor()
    n = 20
    t0 = time.perf_counter()
    for _ in range(n):
        for stmt in DDL:
            cur.execute(stmt)
        conn.commit()
    dt = (time.perf_counter() - t0) / n * 1000
    conn.close()
    shutil.rmtree(os.path.dirname(db), ignore_errors=True)
    return dt


WAL = ("PRAGMA journal_mode=WAL",)
FULL = WAL + ("PRAGMA synchronous=FULL",)
NORMAL = WAL + ("PRAGMA busy_timeout=5000", "PRAGMA synchronous=NORMAL")

print(f"app 行/轮={APPS}  磁盘={DISKS}  容器={CONTAINERS}  问题={ISSUES}  轮数={ROUNDS}")
print(f"{'方案':<34}{'每轮入库耗时(ms)'}")
a = bench("each_full", "each", FULL)
print(f"{'A 逐 app commit(50次), FULL  [改前]':<34}{a:.2f}")
b = bench("each_normal", "each", NORMAL)
print(f"{'B 逐 app commit(50次), NORMAL':<34}{b:.2f}")
e = bench("block_normal", "block", NORMAL)
print(f"{'E 按块 commit(9次), NORMAL  [改后]':<34}{e:.2f}")
c = bench("once_normal", "once", NORMAL)
print(f"{'C 每轮一次 commit, NORMAL':<34}{c:.2f}")
d = bench("once_full", "once", FULL)
print(f"{'D 每轮一次 commit, FULL':<34}{d:.2f}")
print(f"{'init_device_db(建表+7个索引)':<34}{bench_init_db():.2f}")
