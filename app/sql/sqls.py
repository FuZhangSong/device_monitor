#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Author : 小魔王
# db/queries.py

# 设备库结构版本号，存在每库的 PRAGMA user_version 里。
# 采集启动时会用它与库里的值比对：相等则跳过建表建索引（快速路径），
# 不等才跑一遍 DDL 并把版本写回。以后增删表/索引时把这里的数字 +1 即可，
# 老库会在下次启动时自动补建（CREATE ... IF NOT EXISTS 幂等）。
DB_SCHEMA_VERSION = 2

# 采集状态约定（collect_status 表各 *_status 列）：0 = 采集成功，1 = 采集失败。
# 全项目统一引用这两个常量，避免在 SQL/代码里手写 0/1 时把语义写反。
COLLECT_OK = 0
COLLECT_FAIL = 1

# APP 重启时刻（collect_time - run_time 反推）必须落在「上一轮采样 ~ 本轮采样」之间，
# 否则说明 run_time 与 pid 不匹配（例如 pidof 采到短命同名进程），不能算真重启。
# 下界允许早于上一轮采样这么多秒，用于容忍设备与监控机之间的时钟偏差。
APP_RESTART_TIME_TOLERANCE_SECONDS = 300


class DatabaseOperations:
    CREATE_APP_MONITOR = """
        CREATE TABLE IF NOT EXISTS app_monitor (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_name TEXT,
            app_type TEXT,
            round INTEGER,
            collect_time TEXT,
            pid TEXT,
            cpu REAL,
            mem_kb INTEGER,
            fd_count INTEGER,
            run_log_kb INTEGER,
            log_log_kb INTEGER,
            original_runtime TEXT,
            run_time INTEGER
        )
    """
    CREATE_CPU_TOTAL = """
        CREATE TABLE IF NOT EXISTS cpu_total (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            round INTEGER,
            usr REAL,
            sys REAL,
            nic REAL,
            idle REAL,
            io REAL,
            irq REAL,
            sirq REAL
        )
    """
    CREATE_MEM_TOTAL = """
        CREATE TABLE IF NOT EXISTS mem_total (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            round INTEGER,
            total INTEGER,
            used INTEGER,
            free INTEGER,
            shared INTEGER,
            buff_cache INTEGER,
            available INTEGER
        )
    """
    CREATE_LOAD_TOTAL = """
        CREATE TABLE IF NOT EXISTS load_total (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            round INTEGER,
            one_min REAL,
            five_min REAL,
            fifteen_min REAL,
            task_num TEXT,
            recently_process INTEGER
        )
    """
    CREATE_DISK_TOTAL = """
        CREATE TABLE IF NOT EXISTS disk_total (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            round INTEGER,
            sequence_number INTEGER,
            filesystem TEXT,
            size TEXT,
            used TEXT,
            avail TEXT,
            use_persent REAL,
            mounted_on TEXT
        )
    """
    CREATE_UPTIME = """
        CREATE TABLE IF NOT EXISTS uptime (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            round INTEGER,
            uptime REAL
        )
    """
    # 设备问题记录（基本数据采集之后检测并入库）：
    # 用 issue_type 区分不同问题类型（dbcentertimeout / exceptionlog），
    # issue_data 存检测命令的原文输出（设备 IP 冗余存储，便于按设备关联）
    CREATE_DEVICE_ISSUE = """
        CREATE TABLE IF NOT EXISTS device_issue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip TEXT,
            collect_time TEXT,
            round INTEGER,
            issue_type TEXT,
            issue_data TEXT
        )
    """
    # 容器监控（容器数据唯一存储位置，每轮入库，不写日志文件）：
    # 一行 = 某一轮某个容器进程的采样，pid 为容器主进程号（重启后会变化），
    # name 为进程命令行（如 /opt/appm_docker），cpu 取 top 输出的 %CPU 列
    CREATE_CONTAINER_MONITOR = """
        CREATE TABLE IF NOT EXISTS container_monitor (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round INTEGER,
            collect_time TEXT,
            pid TEXT,
            name TEXT,
            cpu REAL,
            mem_kb INTEGER,
            mem_persent REAL
        )
    """
    # 循环重启：重启前/后的 APP PID 快照。
    # 单独建表而不用 app_monitor，避免「非采集轮次」的假数据混进监控轮次统计；
    # phase 取值 before（重启前）/ after（重启后），一行 = 一个 APP 的一次快照。
    CREATE_LOOP_REBOOT_PID = """
        CREATE TABLE IF NOT EXISTS loop_reboot_pid (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collect_time TEXT,
            phase TEXT,
            app_name TEXT,
            pid TEXT
        )
    """

    # 列值约定（见模块常量 COLLECT_OK / COLLECT_FAIL）：0 = 采集成功，1 = 采集失败；
    # 默认值全部为 1（失败）——写入时"成功才置 0"，这样中途异常中断的项也会被标成失败，
    # 不会出现"没跑到却显示成功"的假象。
    # connected_status 单独标记设备是否连上：为 1 时其余列没有意义（一轮什么都没采到）。
    CREATE_COLLECT_STATUS = """
        CREATE TABLE IF NOT EXISTS collect_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round INTEGER NOT NULL,
            collect_time TEXT NOT NULL,
            connected_status INTEGER NOT NULL DEFAULT 1,
            uptime_status INTEGER NOT NULL DEFAULT 1,
            ps_status INTEGER NOT NULL DEFAULT 1,
            top_status INTEGER NOT NULL DEFAULT 1,
            size_status INTEGER NOT NULL DEFAULT 1,
            mem_status INTEGER NOT NULL DEFAULT 1,
            disk_status INTEGER NOT NULL DEFAULT 1,
            pidstat_status INTEGER NOT NULL DEFAULT 1,
            exception_status INTEGER NOT NULL DEFAULT 1,
            timeout_status INTEGER NOT NULL DEFAULT 1,
            fail_reason TEXT
        )
    """
    # round 唯一：重复采同一轮时用 INSERT OR REPLACE 覆盖，不会产生两行状态
    CREATE_IDX_COLLECT_STATUS_ROUND = """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_collect_status_round ON collect_status(round)
    """
    CREATE_IDX_CONTAINER_MONITOR_PID_TIME = """
        CREATE INDEX IF NOT EXISTS idx_container_monitor_pid_time ON container_monitor(pid, collect_time)
    """
    CREATE_IDX_APP_MONITOR_APP_TIME = """
        CREATE INDEX IF NOT EXISTS idx_app_monitor_app_time ON app_monitor(app_name, collect_time)
    """
    CREATE_IDX_MEM_TOTAL_TIME = """
        CREATE INDEX IF NOT EXISTS idx_mem_total_time ON mem_total (collect_time)
    """
    CREATE_IDX_APP_MONITOR_TYPE_TIME_LOG = """
    CREATE INDEX IF NOT EXISTS idx_app_monitor_type_time_log ON app_monitor(app_type, collect_time, log_log_kb);
    """
    CREATE_IDX_DISK_TOTAL_SEQ_COLLECT = """
    CREATE INDEX IF NOT EXISTS idx_disk_total_seq_collect ON disk_total(sequence_number, collect_time, use_persent);
    """
    CREATE_IDX_MEM_TOTAL_AVAILABLE = """
    CREATE INDEX IF NOT EXISTS idx_mem_total_available ON mem_total(available, total);
    """
    CREATE_IDX_DEVICE_ISSUE_IP_TIME = """
    CREATE INDEX IF NOT EXISTS idx_device_issue_ip_time ON device_issue(ip, collect_time);
    """
    INSERT_UPTIME = """
        INSERT INTO uptime (collect_time, round, uptime)
        VALUES (?, ?, ?)
    """
    INSERT_APP_MONITOR = """
        INSERT INTO app_monitor (app_name, app_type, round, collect_time, pid, cpu, mem_kb, fd_count, run_log_kb, log_log_kb, original_runtime, run_time)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    INSERT_LOOP_REBOOT_PID = """
        INSERT INTO loop_reboot_pid (collect_time, phase, app_name, pid)
        VALUES (?, ?, ?, ?)
    """
    INSERT_CPU_TOTAL = """
        INSERT INTO cpu_total (collect_time, round, usr, sys, nic, idle, io, irq, sirq)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    INSERT_MEM_TOTAL = """
        INSERT INTO mem_total (collect_time, round, total, used, free, shared, buff_cache, available)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    INSERT_LOAD_TOTAL = """
        INSERT INTO load_total (collect_time, round, one_min, five_min, fifteen_min, task_num, recently_process)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    INSERT_DISK_TOTAL = """
        INSERT INTO disk_total (collect_time, round, sequence_number,filesystem, size, used, avail, use_persent, mounted_on)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    INSERT_DEVICE_ISSUE = """
        INSERT INTO device_issue (ip, collect_time, round, issue_type, issue_data)
        VALUES (?, ?, ?, ?, ?)
    """
    # 压力测试记录（issue_type = cpustress）先插入、结束后回填结果
    UPDATE_DEVICE_ISSUE_DATA = """
        UPDATE device_issue SET issue_data = ? WHERE id = ?
    """
    INSERT_CONTAINER_MONITOR = """
        INSERT INTO container_monitor (round, collect_time, pid, name, cpu, mem_kb, mem_persent)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    # 采集状态：每设备每轮一行，round 上有唯一索引，重复采同一轮时覆盖旧记录
    INSERT_COLLECT_STATUS = """
        INSERT OR REPLACE INTO collect_status
            (round, collect_time, connected_status, uptime_status, ps_status, top_status,
             size_status, mem_status, disk_status, pidstat_status, exception_status,
             timeout_status, fail_reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    # 指定轮次的采集状态（0 成功 / 1 失败）
    QUERY_COLLECT_STATUS_BY_ROUND = """
        SELECT * FROM collect_status WHERE round = ?
    """
    # 所有存在采集失败的轮次：connected_status = 1 表示整轮没采到，其余列按采集项标记
    QUERY_COLLECT_FAILED_ROUNDS = """
        SELECT round, collect_time, connected_status, uptime_status, ps_status, top_status,
               size_status, mem_status, disk_status, pidstat_status, exception_status,
               timeout_status, fail_reason
        FROM collect_status
        WHERE connected_status = 1 OR uptime_status = 1 OR ps_status = 1 OR top_status = 1
           OR size_status = 1 OR mem_status = 1 OR disk_status = 1
           OR pidstat_status = 1 OR exception_status = 1 OR timeout_status = 1
        ORDER BY round ASC
    """
    # 采集轮次总体情况：总轮次 / 设备未连上的轮次 / 完全成功的轮次
    QUERY_COLLECT_STATUS_SUMMARY = """
        SELECT COUNT(*) AS total_rounds,
               SUM(CASE WHEN connected_status = 1 THEN 1 ELSE 0 END) AS offline_rounds,
               SUM(CASE WHEN connected_status = 0
                         AND uptime_status = 0 AND ps_status = 0 AND top_status = 0
                         AND size_status = 0 AND mem_status = 0 AND disk_status = 0
                         AND pidstat_status = 0 AND exception_status = 0
                         AND timeout_status = 0
                        THEN 1 ELSE 0 END) AS clean_rounds
        FROM collect_status
    """
    # 「容器CPU」按容器（主进程 pid）统计越限情况；基准轮次用该容器自身的采样数，
    # 因为容器重启后 pid 会变、采样点天然是不连续的一段
    QUERY_CONTAINER_CPU_ANALYZER = """
        SELECT pid,
               MAX(name) AS name,
               COUNT(*) AS samples,
               COUNT(CASE WHEN cpu IS NOT NULL AND cpu > ? THEN 1 END) AS cpu_over,
               MAX(cpu) AS cpu_max,
               MIN(cpu) AS cpu_min,
               AVG(cpu) AS cpu_avg,
               MAX(collect_time) AS last_time
        FROM container_monitor
        GROUP BY pid
        ORDER BY cpu_over DESC, pid ASC
    """
    QUERY_DEVICE_RESTART_POINTS = """
        SELECT t.collect_time,
               datetime(t.boot_epoch, 'unixepoch') AS restart_time
        FROM (
            SELECT collect_time,
                   CAST(strftime('%s', collect_time) AS INTEGER) - CAST(uptime * 60 AS INTEGER) AS boot_epoch,
                   LAG(CAST(strftime('%s', collect_time) AS INTEGER) - CAST(uptime * 60 AS INTEGER))
                       OVER (ORDER BY collect_time) AS prev_boot_epoch,
                   LAG(CAST(strftime('%s', collect_time) AS INTEGER))
                       OVER (ORDER BY collect_time) AS prev_collect_epoch
            FROM uptime
            WHERE uptime IS NOT NULL AND uptime != ''
        ) t
        WHERE t.prev_boot_epoch IS NOT NULL
          AND t.boot_epoch - t.prev_boot_epoch > ?
          -- 启动时刻不能早于上一次采样（留 60s 容差）：否则只是采集时间/精度抖动
          -- 让“早就存在的启动时刻”算偏了，并不是本次采样区间内真的重启
          AND t.boot_epoch > t.prev_collect_epoch - 60
        ORDER BY t.collect_time ASC
    """
    # 当前轮次告警推送用：该轮最后一次总内存采样的占用率（口径与 QUERY_MEM_USED 一致）
    QUERY_ROUND_MEM_OVER = """
        SELECT collect_time,
               ROUND((total - available) * 100.0 / total, 1) AS used
        FROM mem_total
        WHERE round = ? AND total > 0 AND available > 0
        ORDER BY collect_time DESC
        LIMIT 1
    """
    # 当前轮次告警推送用：限定轮次的整机重启点（与 QUERY_DEVICE_RESTART_POINTS 同口径）
    QUERY_ROUND_RESTART_POINTS = """
        SELECT t.collect_time,
               datetime(t.boot_epoch, 'unixepoch') AS restart_time
        FROM (
            SELECT collect_time, round,
                   CAST(strftime('%s', collect_time) AS INTEGER) - CAST(uptime * 60 AS INTEGER) AS boot_epoch,
                   LAG(CAST(strftime('%s', collect_time) AS INTEGER) - CAST(uptime * 60 AS INTEGER))
                       OVER (ORDER BY collect_time) AS prev_boot_epoch,
                   LAG(CAST(strftime('%s', collect_time) AS INTEGER))
                       OVER (ORDER BY collect_time) AS prev_collect_epoch
            FROM uptime
            WHERE uptime IS NOT NULL AND uptime != ''
        ) t
        WHERE t.round = ?
          AND t.prev_boot_epoch IS NOT NULL
          AND t.boot_epoch - t.prev_boot_epoch > ?
          -- 与 QUERY_DEVICE_RESTART_POINTS 同口径：启动时刻必须落在本次采样区间内
          AND t.boot_epoch > t.prev_collect_epoch - 60
        ORDER BY t.collect_time ASC
    """
    QUERY_CPU_TOTAL = """
        SELECT collect_time, usr, sys, nic, idle, io, irq, sirq FROM cpu_total ORDER BY collect_time ASC
    """
    QUERY_MEM_USED = """
        SELECT collect_time, round((total - available) * 100.0 / total, 1) as used FROM mem_total ORDER BY collect_time ASC
    """
    QUERY_LOAD_TOTAL = """
        SELECT collect_time, one_min, five_min,fifteen_min FROM load_total ORDER BY collect_time ASC
    """
    QUERY_DISK_TOTAL = """
            select collect_time, GROUP_CONCAT(use_persent) as used from disk_total group by round
    """
    # 折线图「总DISK」：动态获取该设备所有磁盘挂载点（不硬编码磁盘数量）
    QUERY_DISK_MOUNTED_INFO = """
        SELECT DISTINCT sequence_number, mounted_on FROM disk_total ORDER BY sequence_number ASC
    """
    # 折线图「总DISK」：全部磁盘使用率时间序列
    QUERY_DISK_TIME_SERIES = """
        SELECT collect_time, sequence_number, use_persent FROM disk_total
        ORDER BY collect_time ASC, sequence_number ASC
    """
    # 折线图 APP 原始数据：多带一列 run_time，供调用方在 Python 侧直接算重启次数
    # （避免统计 SQL 里的窗口函数再把同一段数据扫一遍）
    QUERY_APP_CHART_DATA = """
        SELECT collect_time, cpu, mem_kb, fd_count,run_log_kb, log_log_kb, pid, run_time
        FROM app_monitor WHERE app_name=? ORDER BY collect_time ASC
    """
    # 折线图按设备返回实际采集到的 APP 列表（pid 非空 = 至少某一轮真正运行过）
    QUERY_DISTINCT_APPS = """
        SELECT DISTINCT app_name FROM app_monitor WHERE pid != ''
    """
    # 折线图统计（不含重启次数）：5 个标量子查询 + 外层聚合，共 6 次索引命中。
    # 重启次数由调用方用 QUERY_APP_CHART_DATA 拿到的 pid/run_time 在 Python 侧计算。
    QUERY_APP_CHART_STATS = """
        SELECT
            (SELECT cpu FROM app_monitor WHERE app_name=? AND cpu!='' ORDER BY collect_time ASC LIMIT 1) AS cpu_first,
            (SELECT cpu FROM app_monitor WHERE app_name=? AND cpu!='' ORDER BY collect_time DESC LIMIT 1) AS cpu_last,
            MAX(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_max,
            MIN(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_min,
            AVG(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_avg,
            COUNT(CASE WHEN cpu!='' AND CAST(cpu AS REAL)>? THEN 1 END) AS cpu_over,
            (SELECT mem_kb FROM app_monitor WHERE app_name=? AND mem_kb!='' ORDER BY collect_time ASC LIMIT 1) AS mem_first,
            (SELECT mem_kb FROM app_monitor WHERE app_name=? AND mem_kb!='' ORDER BY collect_time DESC LIMIT 1) AS mem_last,
            MAX(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_max,
            MIN(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_min,
            AVG(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_avg
        FROM app_monitor
        WHERE app_name=?
    """
    QUERY_ALL_DATA_ANALYZER = """
        SELECT
            -- CPU 统计
            (SELECT cpu FROM app_monitor WHERE app_name=? AND cpu!='' ORDER BY collect_time ASC LIMIT 1) AS cpu_first,
            (SELECT cpu FROM app_monitor WHERE app_name=? AND cpu!='' ORDER BY collect_time DESC LIMIT 1) AS cpu_last,
            MAX(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_max,
            MIN(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_min,
            AVG(CASE WHEN cpu!='' THEN CAST(cpu AS REAL) END) AS cpu_avg,
            COUNT(CASE WHEN cpu!='' AND CAST(cpu AS REAL)>? THEN 1 END) AS cpu_over,

            -- 内存统计
            (SELECT mem_kb FROM app_monitor WHERE app_name=? AND mem_kb!='' ORDER BY collect_time ASC LIMIT 1) AS mem_first,
            (SELECT mem_kb FROM app_monitor WHERE app_name=? AND mem_kb!='' ORDER BY collect_time DESC LIMIT 1) AS mem_last,
            MAX(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_max,
            MIN(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_min,
            AVG(CASE WHEN mem_kb!='' THEN CAST(mem_kb AS INTEGER) END) AS mem_avg,

            -- PID 重启统计
            (SELECT COUNT( * ) AS restart_count FROM ( SELECT id, collect_time, pid, run_time, LAG(pid) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_pid, LAG(run_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_run_time FROM app_monitor WHERE app_name = ? AND pid != '' ) t WHERE (pid != prev_pid OR run_time < prev_run_time)) AS pid_count
        FROM app_monitor
        WHERE app_name=?
    """
    QUERY_TOTAL_MEM_USED = """
        SELECT 
            (t_first.available - t_last.available) AS t_mem_diff,
            t_last.mem_over AS t_mem_over,
            t_min.max_used AS t_max_used,
            t_min.min_time AS t_min_time
        FROM
            (SELECT available FROM mem_total ORDER BY collect_time ASC LIMIT 1) AS t_first,
            (SELECT 
                available, 
                ROUND((total - available) * 100.0 / total, 1) AS mem_over 
                 FROM mem_total WHERE total > 0 AND available > 0
                 ORDER BY collect_time DESC 
                 LIMIT 1) AS t_last,
            (SELECT 
                ROUND((total - available) * 100.0 / total, 1)  AS max_used, 
                collect_time AS min_time 
             FROM mem_total  WHERE total > 0 AND available > 0
             ORDER BY available ASC 
             LIMIT 1) AS t_min
    """
    # 「始终消耗增加」判定：阈值由调用方传入（config: device_disk_growth_threshold）
    QUERY_TOTAL_DISK_DIFF = """
       SELECT t1.sequence_number, t_last.use_persent AS disk_last, t_first.use_persent AS disk_first, (t_last.use_persent - t_first.use_persent) AS disk_diff 
       FROM (SELECT DISTINCT sequence_number FROM disk_total) t1 JOIN disk_total t_first ON t1.sequence_number = t_first.sequence_number AND t_first.collect_time = ( SELECT MIN(collect_time) FROM disk_total WHERE sequence_number = t1.sequence_number ) JOIN disk_total t_last ON t1.sequence_number = t_last.sequence_number AND t_last.collect_time = ( SELECT MAX(collect_time) FROM disk_total 
       WHERE sequence_number = t1.sequence_number ) where disk_diff >= ?;
    """
    # 总磁盘使用率越限：阈值由调用方传入（config: device_disk_usage_threshold）
    QUERY_TOTAL_DISK_OVER = """
        SELECT
            DISTINCT mounted_on
        FROM disk_total
        WHERE use_persent >= ?
    """
    QUERY_DISK_MOUNTED_BY_SEQUENCE = """
        SELECT
            DISTINCT mounted_on
        FROM disk_total
        WHERE sequence_number = ?
    """
    # 「总磁盘」连续满盘检测：先取出所有 100% 采样点，轮次连续性由调用方判断
    QUERY_DISK_FULL_POINTS = """
        SELECT sequence_number, mounted_on, round, collect_time, use_persent
        FROM disk_total
        WHERE use_persent >= 100
        ORDER BY sequence_number ASC, round ASC, collect_time ASC
    """
    QUERY_TOTAL_PEIDIAN_LOG_SIZE = """
        select count(sum_log_size) as log_over from (select sum(log_log_kb) as sum_log_size from app_monitor where app_type = '配电' group by collect_time having sum(log_log_kb) >204800)
    """
    # 单设备已监控轮次：uptime 每轮开头必写一条（见 run.py collect_device），
    # 接续监控时轮次在同一库里连续编号，故 MAX(round) 即累计监控轮次
    QUERY_MONITORED_ROUNDS = """
        SELECT MAX(round) AS total_rounds FROM uptime
    """
    QUERY_APP_ALL_DATA_ANALYZER = """
        SELECT
            COUNT(CASE WHEN cpu != '' AND CAST(cpu AS REAL) > ? THEN 1 END) AS cpu_over,
            MAX(CASE WHEN cpu != '' THEN CAST(cpu AS REAL) END) AS cpu_max,
            MIN(CASE WHEN cpu != '' THEN CAST(cpu AS REAL) END) AS cpu_min,
            AVG(CASE WHEN cpu != '' THEN CAST(cpu AS REAL) END) AS cpu_avg,
            (SELECT mem_last - mem_first
                FROM (SELECT mem_kb AS mem_first FROM app_monitor WHERE app_name = ? AND mem_kb != '' ORDER BY collect_time ASC LIMIT 1
                ) AS mem_first,
                (SELECT mem_kb AS mem_last FROM app_monitor WHERE app_name = ? AND mem_kb != '' ORDER BY collect_time DESC LIMIT 1
                ) AS mem_last
            ) AS mem_add,
            MAX(CASE WHEN mem_kb != '' THEN CAST(mem_kb AS INTEGER) END) AS mem_max,
            MIN(CASE WHEN mem_kb != '' THEN CAST(mem_kb AS INTEGER) END) AS mem_min,
            AVG(CASE WHEN mem_kb != '' THEN CAST(mem_kb AS INTEGER) END) AS mem_avg,
            (SELECT fd_last - fd_first
                FROM (SELECT fd_count AS fd_first FROM app_monitor WHERE app_name = ? ORDER BY collect_time ASC LIMIT 1
                ) AS fd_first,
                (SELECT fd_count AS fd_last FROM app_monitor WHERE app_name = ? ORDER BY collect_time DESC LIMIT 1
                ) AS fd_last
            ) AS fd_add,
            MAX(CASE WHEN fd_count != '' THEN CAST(fd_count AS INTEGER) END) AS fd_max,
            MIN(CASE WHEN fd_count != '' THEN CAST(fd_count AS INTEGER) END) AS fd_min,
            (SELECT COUNT( * ) AS restart_count FROM ( SELECT id, collect_time, pid, run_time, LAG(pid) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_pid, LAG(run_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_run_time FROM app_monitor WHERE app_name = ? AND pid != '' ) t WHERE (pid != prev_pid OR run_time < prev_run_time)) AS pid_count
        FROM app_monitor
        WHERE app_name = ?
    """
    # 报告/分析侧：每个 APP 的历史重启启动时刻。
    # 与推送侧 QUERY_ROUND_APP_RESTARTS 同口径：反推出的启动时刻必须落在
    # 「上一个有 pid 的采样 ~ 本次采样」之间，否则说明 run_time 与 pid 对不上
    # （pidof 采到短命同名进程），不能算重启。
    #
    # 与推送侧的唯一区别：这里不要求 prev_round = round - 1。
    # 分析要覆盖全部历史，中间断档后重新出现的 APP 也要能统计到。
    QUERY_APP_RESTART_START_TIMES = """
        SELECT t.collect_time,
               datetime(CAST(strftime('%s', t.collect_time) AS INTEGER) - CAST(t.run_time AS INTEGER), 'unixepoch') AS app_start_time
        FROM (
            SELECT collect_time, pid, run_time,
                   LAG(pid) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_pid,
                   LAG(run_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_run_time,
                   LAG(collect_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_collect_time
            FROM app_monitor
            WHERE app_name = ? AND pid IS NOT NULL AND pid != ''
        ) t
        WHERE t.prev_pid IS NOT NULL
          AND (t.pid != t.prev_pid
               OR (t.run_time IS NOT NULL AND t.run_time != ''
                   AND t.prev_run_time IS NOT NULL AND t.prev_run_time != ''
                   AND CAST(t.run_time AS INTEGER) < CAST(t.prev_run_time AS INTEGER)))
          AND t.run_time IS NOT NULL
          AND TRIM(t.run_time) <> ''
          AND CAST(t.run_time AS INTEGER) > 0
          AND datetime(CAST(strftime('%s', t.collect_time) AS INTEGER)
                       - CAST(t.run_time AS INTEGER), 'unixepoch')
              BETWEEN datetime(CAST(strftime('%s', t.prev_collect_time) AS INTEGER)
                               - {tol}, 'unixepoch')
                  AND t.collect_time
        ORDER BY t.collect_time ASC
    """.format(tol=APP_RESTART_TIME_TOLERANCE_SECONDS)
    # 当前轮次告警推送用：该轮 APP 重启点（pid 变化或 run_time 回退即重启，
    # 与 QUERY_APP_RESTART_START_TIMES 同口径），限定轮次、覆盖全部 APP；
    # collect_time 为发现时刻，app_start_time 为 collect_time - run_time 反推的重启时刻。
    #
    # 关键约束 prev_round = round - 1：只比较紧邻的上一轮。
    # 中间断档（APP 停了几轮后又起来、或设备整轮没采到）说明"上一轮根本没有该 APP"，
    # 不属于重启 —— 停掉那几轮已经由「APP 未启动」告警覆盖，这里不能再补一条"重启"。
    #
    # 时间有效性校验：反推出的启动时刻必须落在上一轮采样与本轮采样之间。
    # 反推时间明显偏早（例如算出 11-26，而本轮已是 12-04）说明 run_time 与 pid
    # 对不上（pidof 采到短命同名进程），不是真重启，直接不推送。
    QUERY_ROUND_APP_RESTARTS = """
        SELECT t.collect_time,
               t.app_name,
               datetime(CAST(strftime('%s', t.collect_time) AS INTEGER) - CAST(t.run_time AS INTEGER), 'unixepoch') AS app_start_time
        FROM (
            SELECT collect_time, round, app_name, pid, run_time,
                   LAG(pid) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_pid,
                   LAG(run_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_run_time,
                   LAG(collect_time) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_collect_time,
                   LAG(round) OVER (PARTITION BY app_name ORDER BY collect_time) AS prev_round
            FROM app_monitor
            WHERE pid IS NOT NULL AND pid != ''
        ) t
        WHERE t.round = ?
          AND t.prev_pid IS NOT NULL
          AND t.prev_round = t.round - 1
          AND (t.pid != t.prev_pid
               OR (t.run_time IS NOT NULL AND t.run_time != ''
                   AND t.prev_run_time IS NOT NULL AND t.prev_run_time != ''
                   AND CAST(t.run_time AS INTEGER) < CAST(t.prev_run_time AS INTEGER)))
          AND t.run_time IS NOT NULL
          AND TRIM(t.run_time) <> ''
          AND CAST(t.run_time AS INTEGER) > 0
          AND datetime(CAST(strftime('%s', t.collect_time) AS INTEGER)
                       - CAST(t.run_time AS INTEGER), 'unixepoch')
              BETWEEN datetime(CAST(strftime('%s', t.prev_collect_time) AS INTEGER)
                               - {tol}, 'unixepoch')
                  AND t.collect_time
        ORDER BY t.app_name ASC, t.collect_time ASC
    """.format(tol=APP_RESTART_TIME_TOLERANCE_SECONDS)
    # 本轮该设备的采集时间（APP 未启动告警的时间点）。
    # 同时可用来判断"本轮有没有采到数据"：返回 NULL 表示该设备本轮无任何 APP 记录。
    QUERY_ROUND_COLLECT_TIME = """
        SELECT MAX(collect_time) AS collect_time
        FROM app_monitor
        WHERE round = ?
    """
    # 指定轮次里每个 APP 是否有 pid（1=运行中，0=未运行）。
    # 进程不存在时采集写入的是空串，故用 TRIM(pid) <> '' 判定；同轮多行时任一有 pid 即算运行中。
    QUERY_ROUND_APP_PID_STATE = """
        SELECT app_name,
               MAX(CASE WHEN pid IS NOT NULL AND TRIM(pid) <> '' THEN 1 ELSE 0 END) AS has_pid,
               MAX(collect_time) AS collect_time
        FROM app_monitor
        WHERE round = ?
        GROUP BY app_name
    """
    # 每个 APP 在全部采集轮次里是否曾经有过 pid。
    # 从未有过 pid 说明设备上根本没有这个 APP，判断"未启动"时直接忽略。
    QUERY_APP_EVER_HAD_PID = """
        SELECT app_name,
               MAX(CASE WHEN pid IS NOT NULL AND TRIM(pid) <> '' THEN 1 ELSE 0 END) AS ever_pid
        FROM app_monitor
        GROUP BY app_name
    """
    QUERY_AVG_MEM_BY_DEV = """
        select app_name, AVG(mem_kb) as max_mem from app_monitor group by app_name
    """
    QUERY_MEM_LIMIT_BY_DEV = """
        SELECT app_name, CASE WHEN AVG(mem_kb)< 102400 THEN ROUND((AVG(mem_kb)+2560) / 1024.0, 2) ELSE ROUND((AVG(mem_kb)*1.25) / 1024.0, 2) END AS adjusted_avg_mem_mb FROM app_monitor WHERE pid != '' GROUP BY app_name;
    """
    # 每台设备每种问题类型只取最新一条（采集时间/轮次/问题原文）
    QUERY_LATEST_DEVICE_ISSUE = """
        SELECT ip, collect_time, round, issue_data
        FROM device_issue
        WHERE ip = ? AND issue_type = ?
        ORDER BY id DESC
        LIMIT 1
    """
