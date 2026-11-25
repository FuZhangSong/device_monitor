from flask import Flask, render_template, jsonify, send_from_directory, redirect
import argparse
import sqlite3
import os
from app.config import (get_cpu_threshold, get_web_port, load_config)
from app.paths import (ASSETS_DIR as CHART_JS_DIR, DB_DIR as DB_ROOT, HISTORY_DIR, LOG_DIR,
                       TEMPLATES_DIR, ensure_dir, list_db_folders)
from app.sql.sqls import DatabaseOperations

# 模板已随 app 包分发，显式指定模板目录（打包成 exe 后也能找到）
app = Flask(__name__, template_folder=TEMPLATES_DIR)

# 本地图表库：避免依赖外网 CDN，弱网/离线环境也能正常出图
CHART_JS_NAME = "chart.umd.min.js"

# 运行期配置：在 main() 里经 _init_config() 加载（统一走 app/config.py）。
# import 阶段不读配置——配置缺失/损坏时子进程会在 import 时就抛栈，
# GUI 日志窗口只剩 traceback；改为入口里判空并给出可读提示。
apps = []
devices = []
cpu_threshold = 10
web_port = 5000


def _init_config():
    """加载 config.json 并填充运行期参数；失败返回可读错误文本（成功返回 None）"""
    global apps, devices, cpu_threshold, web_port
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
    web_port = get_web_port(config)
    return None

# 数据源目录：默认使用当前 db 目录，启动时可切换为 history 下的历史库
DB_DIR = DB_ROOT


# 已确认建过索引的库（进程内缓存）
_INDEX_READY = set()


def ensure_indexes(db_path):
    """确保 app_monitor 有 (app_name, collect_time) 复合索引，同一个库在进程内只做一次

    索引在建库时（run.py init_device_db）就已创建，这里只是兜底历史库；
    不能放在每个 /data 请求里——DDL 需要写锁，会和采集端的写事务排队，
    是切页签偶发卡顿的来源之一。
    """
    if db_path in _INDEX_READY:
        return
    _INDEX_READY.add(db_path)
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            conn.execute(DatabaseOperations.CREATE_IDX_APP_MONITOR_APP_TIME)
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass  # 索引已存在或库忙：不影响查询正确性，下次启动再兜底


def count_restarts(rows):
    """按 collect_time 顺序统计 APP 重启次数（与统计 SQL 的窗口函数口径一致）

    规则：pid 变化，或 run_time 回退，即记一次；pid 为空的行跳过。
    数据已经由 QUERY_APP_CHART_DATA 取到，这里直接算，省掉统计 SQL 里
    再对同一段数据做一次 LAG 窗口计算。
    """
    count = 0
    prev_pid = None
    prev_run = None
    for row in rows:
        pid = row["pid"]
        if pid in (None, ""):
            continue
        run_time = _to_int(row["run_time"])
        if prev_pid is not None:
            if pid != prev_pid or (
                    run_time is not None and prev_run is not None and run_time < prev_run):
                count += 1
        prev_pid, prev_run = pid, run_time
    return count


def _to_int(val):
    """宽松转 int：失败返回 None（run_time 可能为空串/文本）"""
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


# 首页
@app.route("/")
def index():
    return render_template("index.html", devices=devices, apps=apps)


# 本地图表库（report_assets/chart.umd.min.js），缺失时回退 CDN
@app.route("/chart.umd.min.js")
def chart_umd_js():
    local_path = os.path.join(CHART_JS_DIR, CHART_JS_NAME)
    if os.path.exists(local_path):
        return send_from_directory(CHART_JS_DIR, CHART_JS_NAME, mimetype="application/javascript")
    print("提示：未找到 report_assets/chart.umd.min.js，图表库将回退 CDN，弱网可能出图失败")
    return redirect("https://cdn.jsdelivr.net/npm/chart.js")


# 获取APP数据
@app.route("/data/<ip>/<app_name>")
def get_app_data(ip, app_name):
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return jsonify({"data": [], "stats": {}})

    ensure_indexes(db_path)

    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
        # ====================== 【总 CPU】======================
        if app_name == "总CPU":
            cursor.execute(DatabaseOperations.QUERY_CPU_TOTAL)
            rows = cursor.fetchall()
            data = []
            for r in rows:
                data.append({
                    "time": r[0],
                    "usr": r[1],
                    "sys": r[2],
                    "nic": r[3],
                    "idle": r[4],
                    "io": r[5],
                    "irq": r[6],
                    "sirq": r[7]
                })
            conn.close()
            return jsonify({
                "data": data,
                "stats": {"desc": "总CPU占用（%）：usr/sys/nic/idle/io/irq/sirq"},
                "type": "cpu_total"
            })

        # ====================== 【总 MEM available】======================
        elif app_name == "总MEM":
            cursor.execute(DatabaseOperations.QUERY_MEM_USED)
            rows = cursor.fetchall()
            data = []
            for r in rows:
                data.append({
                    "time": r[0],
                    "used": r[1]
                })
            conn.close()
            return jsonify({
                "data": data,
                "stats": {"desc": "总内存占用(%)"},
                "type": "mem_total"
            })
        # ====================== 【总 负载】======================
        elif app_name == "总LOAD":
            cursor.execute(DatabaseOperations.QUERY_LOAD_TOTAL)
            rows = cursor.fetchall()
            data = []
            for r in rows:
                data.append({
                    "time": r[0],
                    "one_min": r[1],
                    "five_min": r[2],
                    "fifteen_min": r[3]
                })
            conn.close()
            return jsonify({
                "data": data,
                "stats": {"desc": "总负载"},
                "type": "load_total"
            })
        # ====================== 【总 磁盘】======================
        elif app_name == "总DISK":
            # 1. 查询该设备所有磁盘的挂载点信息（动态获取磁盘数量）
            cursor.execute(DatabaseOperations.QUERY_DISK_MOUNTED_INFO)
            disk_info = [{"seq": row["sequence_number"], "mount": row["mounted_on"]} for row in cursor.fetchall()]

            # 2. 查询所有磁盘时间序列数据
            cursor.execute(DatabaseOperations.QUERY_DISK_TIME_SERIES)
            rows = cursor.fetchall()

            # 3. 按 collect_time 分组，动态构建数据（不依赖硬编码数量）
            time_map = {}
            for r in rows:
                t = r["collect_time"]
                seq = r["sequence_number"]
                used = r["use_persent"]
                key = f"disk_{seq}"
                if t not in time_map:
                    time_map[t] = {"time": t}
                time_map[t][key] = used

            data = list(time_map.values())
            conn.close()
            return jsonify({
                "data": data,
                "disks": disk_info,
                "stats": {"desc": "总磁盘"},
                "type": "disk_total"
            })
        # ====================== 【总 UPTIME】======================
        elif app_name == "总UPTIME":
            number_english = {"1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
                                 "10": "ten", "11": "eleven", "12": "twelve", "13": "thirteen", "14": "fourteen", "15": "fifteen"}
            cursor.execute(DatabaseOperations.QUERY_DISK_TOTAL)
            rows = cursor.fetchall()
            data = []
            for r in rows:
                single_data = {"time": r[0]}
                disk_data = r[1].split(",")
                n = len(disk_data)
                for i in range(n):
                    single_data[number_english[str(i + 1)]] = disk_data[i]
                data.append(single_data)
            conn.close()
            return jsonify({
                "data": data,
                "stats": {"desc": "总磁盘"},
                "type": "disk_total"
            })

        # ====================== 【APP 逻辑】======================
        else:
            # ============= 1. 只取前端绘图需要的原始数据 =============
            cursor.execute(DatabaseOperations.QUERY_APP_CHART_DATA, (app_name,))
            rows = cursor.fetchall()

            # 数据格式化（极简）
            data = []
            for r in rows:
                data.append({
                    "time": r["collect_time"],
                    "cpu": float(r["cpu"]) if r["cpu"] not in (None, "") else None,
                    "mem": int(r["mem_kb"]) if r["mem_kb"] not in (None, "") else None,
                    "fd": int(r["fd_count"]) if r["fd_count"] not in (None, "") else None,
                    "run": int(r["run_log_kb"]) if r["run_log_kb"] not in (None, "") else None,
                    "log": int(r["log_log_kb"]) if r["log_log_kb"] not in (None, "") else None,
                    "pid": r["pid"] or None
                })

            # ============= 2. 统计（CPU/内存首末最大最小均值 + 越限次数）=============
            # 重启次数不再放进 SQL：原始行已取到 pid/run_time，在 Python 侧算比再扫一遍快
            cursor.execute(DatabaseOperations.QUERY_APP_CHART_STATS,
                           (app_name, app_name, cpu_threshold, app_name, app_name, app_name))
            stats_raw = cursor.fetchone()
            restart_count = count_restarts(rows)

    except sqlite3.Error as e:
        return jsonify({"error": f"数据库错误：{str(e)}", "data": [], "stats": {}})

    def round_safe(val, dec=2):
        try:
            return round(float(val), dec) if val is not None else None
        except:
            return None

    def int_safe(val):
        try:
            return int(val) if val is not None else None
        except:
            return None

    pid_count = restart_count
    cpu_over = stats_raw["cpu_over"] or 0
    cpu_first = round_safe(stats_raw["cpu_first"])
    cpu_last = round_safe(stats_raw["cpu_last"])
    cpu_max = round_safe(stats_raw["cpu_max"])
    cpu_min = round_safe(stats_raw["cpu_min"])
    cpu_avg = round_safe(stats_raw["cpu_avg"])
    mem_first = int_safe(stats_raw["mem_first"])
    mem_last = int_safe(stats_raw["mem_last"])
    mem_max = int_safe(stats_raw["mem_max"])
    mem_min = int_safe(stats_raw["mem_min"])
    mem_diff = (int_safe(stats_raw["mem_max"]) or 0) - (int_safe(stats_raw["mem_min"]) or 0)
    mem_avg = int_safe(stats_raw["mem_avg"])
    mem_add = (mem_last - mem_first) if (mem_last is not None and mem_first is not None) else None
    stats = {
        "pid_count": f"警告：重启{pid_count}次！" if pid_count > 0 else "无",
        "cpu_over": cpu_over,
        "cpu_first": cpu_first,
        "cpu_last": cpu_last,
        "cpu_max": cpu_max,
        "cpu_min": cpu_min,
        "cpu_avg": cpu_avg,
        "mem_first": mem_first,
        "mem_last": mem_last,
        "mem_max": mem_max,
        "mem_min": mem_min,
        "mem_avg": mem_avg,
        "mem_diff": mem_diff,
        "mem_add": mem_add
    }
    conn.close()
    return jsonify({"data": data, "stats": stats, "type": "app"})


# 按设备返回实际采集到的 APP 列表（仅 pid 非空，即真正运行过的 APP）
@app.route("/apps/<ip>")
def get_device_apps(ip):
    db_path = os.path.join(DB_DIR, f"{ip}_data.db")
    if not os.path.exists(db_path):
        return jsonify({"apps": []})

    try:
        conn = sqlite3.connect(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(DatabaseOperations.QUERY_DISTINCT_APPS)
            names = {r[0] for r in cursor.fetchall()}
        finally:
            conn.close()
    except sqlite3.Error as e:
        return jsonify({"apps": [], "error": f"数据库错误：{str(e)}"})

    # 按配置文件顺序返回（保留 name/type），前端据此渲染 APP 图标
    device_apps = [a for a in apps if a["name"] in names]
    return jsonify({"apps": device_apps})


def main():
    """Web 服务入口：确定数据源后启动 Flask（GUI 用 --db-dir 指定数据源）"""
    global DB_DIR

    # 配置在入口处加载：缺失/损坏时给出可读提示，而不是在 import 阶段抛栈
    error = _init_config()
    if error:
        print(f"{error}（请先在界面「编辑配置」保存，或参考 config.example.json 生成 config.json）")
        raise SystemExit(2)

    ensure_dir(DB_ROOT)
    ensure_dir(LOG_DIR)

    # ========== 数据源选择：命令行参数优先（供 GUI 调用），未传参才交互输入 ==========
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-dir", default=None,
                        help="数据源目录，留空/不传表示当前 db，可指定 history 下的历史库目录")
    args = parser.parse_args()

    if args.db_dir:
        DB_DIR = args.db_dir
        print(f"已切换数据源为：{DB_DIR}")
    else:
        use_history = input("是否使用历史数据作为数据源？（1使用、0不使用）：").strip()
        while use_history not in ("0", "1"):
            use_history = input("输入错误！请输入 1(使用历史数据) 或 0(使用当前数据)：").strip()

        if use_history == "1":
            db_folders = list_db_folders()
            if db_folders:
                folder_name = input("请输入要使用的历史 db 文件夹名称：").strip()
                # 兼容用户输入不带 db_ 前缀的情况
                if folder_name not in db_folders and f"db_{folder_name}" in db_folders:
                    folder_name = f"db_{folder_name}"
                while folder_name not in db_folders:
                    folder_name = input("文件夹不存在或输入错误，请重新输入：").strip()
                    if folder_name not in db_folders and f"db_{folder_name}" in db_folders:
                        folder_name = f"db_{folder_name}"
                DB_DIR = os.path.join(HISTORY_DIR, folder_name)
                print(f"已切换数据源为历史库：{DB_DIR}")
            else:
                print("无可用历史库，将使用当前 db 目录作为数据源。")

    # 启动时一次性给数据源下的库补齐索引（请求路径里不再做 DDL）
    try:
        for name in os.listdir(DB_DIR):
            if name.endswith("_data.db"):
                ensure_indexes(os.path.join(DB_DIR, name))
    except OSError:
        pass

    app.run(host="0.0.0.0", port=web_port, debug=False)


if __name__ == "__main__":
    main()
