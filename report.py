"""生成设备监控测试报告（离线可分享的 HTML + 每设备一份 PDF）。

特点：
  1. 一台设备一个 HTML 文件，页面内从上到下排列该设备的全部折线图；
  2. 每个 APP 区块附带统计指标行（重启次数 / CPU / 内存等）；
  3. 额外生成 index.html，汇总所有设备的报告入口；
  4. 图表库优先内嵌本地 report_assets/chart.umd.min.js，保证 U 盘/无网电脑双击可开；
     本地库缺失时回退 CDN 引用并提示（此时离线打开会失败）；
  5. 生成 HTML 后调用本机 Edge/Chrome 无头模式，把每台设备打印成 PDF
     （固定输出到 data/report/pdf），不需要任何服务常驻；PDF 采用 A4 横向、
     每页最多 2 张图，生成后会把图表位图重编码为 JPEG 以压缩体积（--no-compress 可关闭）。
     页面只显示 PDF 生成状态，不提供下载入口：另存由桌面工具在生成前弹窗选目录、
     每生成一份复制一份（--pdf-copy-dir）。

数据源：默认当前 db 目录，可交互切换为 history 下的历史库（与 web.py 一致）。
SQL 复用 sql/sqls.py 的常量，不重复定义查询。

用法：python report.py [--db-dir db] [--out-dir 目录] [--no-pdf]
"""

import argparse
import json
import os
import pathlib
import sqlite3
import threading
from html import escape as html_escape

from app.config import get_cpu_threshold, load_config
from app.paths import (BASE_DIR, CHART_JS_FILE as CHART_JS_LOCAL, DB_DIR, HISTORY_DIR,
                       REPORT_HTML_DIR as HTML_DIR, REPORT_PDF_DIR, list_db_folders)
from app.sql.sqls import DatabaseOperations

CHART_JS_CDN = "https://cdn.jsdelivr.net/npm/chart.js"

# 系统级视图（与 web.py 顶部标签一致）
SYSTEM_VIEWS = ["总CPU", "总MEM", "总LOAD", "总DISK"]

# 复用 web.py 的配色
APP_CHART_COLORS = {
    "cpu": "#dc3545",
    "mem": "#0d6efd",
    "fd": "#6c757d",
    "run": "#28a745",
    "log": "#ffc107",
}
CPU_SERIES_COLORS = {
    "usr": "#dc3545", "sys": "#0d6efd", "nic": "#28a745", "idle": "#6c757d",
    "io": "#fd7e14", "irq": "#20c997", "sirq": "#6610f2",
}
LOAD_SERIES_COLORS = ["#dc3545", "#0d6efd", "#28a745"]
DISK_COLORS = ["#e63946", "#457b9d", "#2a9d8f", "#f4a261", "#9c6644",
               "#800080", "#1d3557", "#ffb703", "#007f5f", "#e07a5f",
               "#6a0dad", "#1982c4", "#bc4749", "#38b000", "#7209b7",
               "#f77f00", "#023e8a", "#06d6a0", "#ef476f", "#118ab2"]


# ====================== 配置与数据源 ======================
# load_config / list_db_folders 已统一到 config.py、paths.py（见文件顶部导入）。

def choose_db_dir(cli_db_dir=None):
    """数据源目录：命令行参数优先（供 GUI 调用），未传参才交互选择"""
    if cli_db_dir:
        return cli_db_dir

    use_history = input("是否使用历史数据作为数据源？（1使用、0不使用）：").strip()
    while use_history not in ("0", "1"):
        use_history = input("输入错误！请输入 1(使用历史数据) 或 0(使用当前数据)：").strip()
    if use_history != "1":
        return DB_DIR

    folders = list_db_folders()
    if not folders:
        print("无可用历史库，将使用当前 db 目录作为数据源。")
        return DB_DIR

    folder_name = input("请输入要使用的历史 db 文件夹名称：").strip()
    if folder_name not in folders and f"db_{folder_name}" in folders:
        folder_name = f"db_{folder_name}"
    while folder_name not in folders:
        folder_name = input("文件夹不存在或输入错误，请重新输入：").strip()
        if folder_name not in folders and f"db_{folder_name}" in folders:
            folder_name = f"db_{folder_name}"
    return os.path.join(HISTORY_DIR, folder_name)


# ====================== 数据查询（复用 sql/sqls.py） ======================

def _num(value, cast=float):
    """把数据库取出的字符串安全转换为数值，空值返回 None"""
    if value in (None, ""):
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def _ensure_index(db_path):
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute(DatabaseOperations.CREATE_IDX_APP_MONITOR_APP_TIME)
            conn.commit()
    except Exception:
        pass  # 索引已存在则忽略


def _cpu_total_section(conn):
    rows = conn.execute(DatabaseOperations.QUERY_CPU_TOTAL).fetchall()
    labels = [r[0] for r in rows]
    datasets = []
    for idx, key in enumerate(["usr", "sys", "nic", "idle", "io", "irq", "sirq"], start=1):
        datasets.append({
            "label": key,
            "data": [_num(r[idx]) for r in rows],
            "color": CPU_SERIES_COLORS[key],
            "fill": False,
        })
    return {
        "app": "总CPU",
        "stats_html": "",
        "charts": [{"title": "总CPU各类占用率 (%)", "labels": labels,
                    "datasets": datasets, "beginAtZero": False}],
    }


def _mem_total_section(conn):
    rows = conn.execute(DatabaseOperations.QUERY_MEM_USED).fetchall()
    return {
        "app": "总MEM",
        "stats_html": "",
        "charts": [{
            "title": "总内存占用(%)",
            "labels": [r[0] for r in rows],
            "datasets": [{"label": "总内存占用(%)", "data": [_num(r[1]) for r in rows],
                          "color": APP_CHART_COLORS["mem"], "fill": True}],
            "beginAtZero": False,
        }],
    }


def _load_total_section(conn):
    rows = conn.execute(DatabaseOperations.QUERY_LOAD_TOTAL).fetchall()
    datasets = []
    for idx, label in enumerate(["1分钟负载", "5分钟负载", "15分钟负载"], start=1):
        datasets.append({
            "label": label,
            "data": [_num(r[idx]) for r in rows],
            "color": LOAD_SERIES_COLORS[idx - 1],
            "fill": False,
        })
    return {
        "app": "总LOAD",
        "stats_html": "",
        "charts": [{"title": "系统总负载（1/5/15分钟）", "labels": [r[0] for r in rows],
                    "datasets": datasets, "beginAtZero": False}],
    }


def _disk_total_section(conn):
    disks = conn.execute(
        "SELECT DISTINCT sequence_number, mounted_on FROM disk_total ORDER BY sequence_number ASC"
    ).fetchall()
    rows = conn.execute(
        "SELECT collect_time, sequence_number, use_persent FROM disk_total "
        "ORDER BY collect_time ASC, sequence_number ASC"
    ).fetchall()

    time_map = {}
    for r in rows:
        t, seq, used = r[0], r[1], r[2]
        if t not in time_map:
            time_map[t] = {"time": t}
        time_map[t][f"disk_{seq}"] = _num(used)
    data = list(time_map.values())

    datasets = []
    for i, (seq, mount) in enumerate(disks):
        datasets.append({
            "label": mount,
            "data": [item.get(f"disk_{seq}") for item in data],
            "color": DISK_COLORS[i % len(DISK_COLORS)],
            "fill": False,
        })
    return {
        "app": "总DISK",
        "stats_html": "",
        "charts": [{"title": "总磁盘", "labels": [item["time"] for item in data],
                    "datasets": datasets, "beginAtZero": False}],
    }


def _app_section(conn, app_name, cpu_threshold):
    rows = conn.execute(DatabaseOperations.QUERY_APP_CHART_DATA, (app_name,)).fetchall()
    labels = [r["collect_time"] for r in rows]

    def col(name, cast):
        return [_num(r[name], cast) for r in rows]

    charts = [
        {"title": "CPU 占用率 (%)", "key": "cpu", "column": "cpu", "cast": float, "beginAtZero": True},
        {"title": "内存占用 (KB)", "key": "mem", "column": "mem_kb", "cast": int, "beginAtZero": False},
        {"title": "句柄数量", "key": "fd", "column": "fd_count", "cast": int, "beginAtZero": False},
        {"title": "Run日志大小 (KB)", "key": "run", "column": "run_log_kb", "cast": int, "beginAtZero": True},
        {"title": "Log日志大小 (KB)", "key": "log", "column": "log_log_kb", "cast": int, "beginAtZero": False},
    ]
    chart_specs = []
    for c in charts:
        chart_specs.append({
            "title": c["title"],
            "labels": labels,
            "datasets": [{"label": c["title"], "data": col(c["column"], c["cast"]),
                          "color": APP_CHART_COLORS[c["key"]], "fill": True}],
            "beginAtZero": c["beginAtZero"],
        })

    # 统计指标（与 web.py 完全一致）
    stats_raw = conn.execute(
        DatabaseOperations.QUERY_ALL_DATA_ANALYZER,
        (app_name, app_name, cpu_threshold, app_name, app_name, app_name, app_name)
    ).fetchone()

    def r2(v):
        return round(float(v), 2) if v is not None else None

    def i_(v):
        return int(v) if v is not None else None

    pid_count = stats_raw["pid_count"] or 0
    mem_first, mem_last = i_(stats_raw["mem_first"]), i_(stats_raw["mem_last"])
    stats = {
        "pid_count": f"警告：重启{pid_count}次！" if pid_count > 0 else "无",
        "cpu_first": r2(stats_raw["cpu_first"]), "cpu_last": r2(stats_raw["cpu_last"]),
        "cpu_max": r2(stats_raw["cpu_max"]), "cpu_min": r2(stats_raw["cpu_min"]),
        "cpu_avg": r2(stats_raw["cpu_avg"]), "cpu_over": stats_raw["cpu_over"] or 0,
        "mem_first": mem_first, "mem_last": mem_last,
        "mem_max": i_(stats_raw["mem_max"]), "mem_min": i_(stats_raw["mem_min"]),
        "mem_avg": i_(stats_raw["mem_avg"]),
        "mem_diff": (i_(stats_raw["mem_max"]) or 0) - (i_(stats_raw["mem_min"]) or 0),
        "mem_add": (mem_last - mem_first) if (mem_last is not None and mem_first is not None) else None,
    }
    stats_html = (
        f"<h4>重启情况：{stats['pid_count']}&nbsp;&nbsp;&nbsp;&nbsp;"
        f"CPU：初始 {stats['cpu_first'] or '-'} | 结束 {stats['cpu_last'] or '-'} | "
        f"最大 {stats['cpu_max'] or '-'} | 最小 {stats['cpu_min'] or '-'} | "
        f"平均 {stats['cpu_avg'] or '-'} | 超标点数 {stats['cpu_over']}&nbsp;&nbsp;&nbsp;&nbsp;"
        f"内存：初始 {stats['mem_first'] or '-'} | 结束 {stats['mem_last'] or '-'} | "
        f"最大 {stats['mem_max'] or '-'} | 最小 {stats['mem_min'] or '-'} | "
        f"平均 {stats['mem_avg'] or '-'} | 高低差 {stats['mem_diff']} | "
        f"始终增长 {stats['mem_add'] if stats['mem_add'] is not None else '-'}</h4>"
    )
    return {"app": app_name, "stats_html": stats_html, "charts": chart_specs}


def build_device_sections(db_path, apps, cpu_threshold):
    """构建单台设备的全部图表区块"""
    _ensure_index(db_path)
    sections = []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sections.append(_cpu_total_section(conn))
        sections.append(_mem_total_section(conn))
        sections.append(_load_total_section(conn))
        sections.append(_disk_total_section(conn))

        # 与 web.py 的 /apps/<ip> 口径一致：只渲染该设备真正采集到的 APP（pid 非空）
        try:
            collected = {r["app_name"] for r in conn.execute(DatabaseOperations.QUERY_DISTINCT_APPS)}
        except sqlite3.Error as e:
            print(f"    读取 APP 列表失败，将不生成 APP 区块：{e}")
            collected = set()

        skipped = []
        for app in apps:
            name = app["name"] if isinstance(app, dict) else app
            if name not in collected:
                skipped.append(name)
                continue
            try:
                sections.append(_app_section(conn, name, cpu_threshold))
            except sqlite3.Error as e:
                print(f"    APP [{name}] 查询失败，跳过：{e}")
        if skipped:
            print(f"    该设备未采集到以下 APP，跳过：{', '.join(skipped)}")
    finally:
        conn.close()
    return sections


# ====================== HTML 渲染 ======================

def _load_chart_js():
    """优先读取本地图表库用于内嵌；缺失时回退 CDN 引用"""
    if os.path.exists(CHART_JS_LOCAL):
        with open(CHART_JS_LOCAL, "r", encoding="utf-8") as f:
            return f"<script>{f.read()}</script>", True
    print("  提示：未找到 report_assets/chart.umd.min.js，报告将引用 CDN；"
          "离线电脑打开会失败。放入该文件后可完全离线。")
    return f'<script src="{CHART_JS_CDN}"></script>', False


def _json_for_html(obj):
    """转成可安全嵌入 <script> 的 JSON 字符串"""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def render_device_html(ip, sections, chart_js_tag, db_label, pdf_path):
    sections_json = _json_for_html(sections)
    # 文本节点要按 HTML 转义；进 JS 字符串的必须走 JSON 编码。
    # 数据源是 Windows 绝对路径（如 C:\Users\xl\...），直接拼进 "..." 会把 \x、\U
    # 当成转义序列，导致整段脚本 SyntaxError、页面只剩头部、所有图表消失
    ip_html = html_escape(str(ip))
    db_label_html = html_escape(str(db_label))
    meta_js = _json_for_html(
        f"设备监控测试报告：{ip} ｜ 数据源：{db_label} ｜ 生成时间：__GENERATED_AT__")
    # PDF 另存由桌面工具的目录选择弹窗完成，页面只保留一行状态提示，不再提供下载按钮；
    # 提示里的路径给绝对路径，方便直接照着去文件夹里找
    if pdf_path:
        pdf_status = f'<span class="status">PDF 已随报告生成：{html_escape(pdf_path)}</span>'
    else:
        pdf_status = ('<span class="status">PDF 未生成：未找到 Edge/Chrome，'
                      '或导出失败（详见生成日志）</span>')
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>设备监控测试报告 - {ip_html}</title>
<style>
  body {{ font-family: "Microsoft YaHei", Arial, sans-serif; margin: 0; background: #f5f6f8; }}
  .header {{ background: #0d6efd; color: #fff; padding: 16px 24px; }}
  .header h1 {{ margin: 0; font-size: 20px; }}
  .header a {{ color: #cfe2ff; font-size: 13px; text-decoration: none; }}
  .toolbar {{ position: sticky; top: 0; z-index: 9; background: #fff; border-bottom: 1px solid #e3e6ea;
              padding: 8px 24px; display: flex; gap: 10px; align-items: center; }}
  .toolbar .status {{ font-size: 12px; color: #666; }}
  .section {{ background: #fff; margin: 16px 24px; padding: 12px 16px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  .section h2 {{ font-size: 16px; margin: 4px 0 12px; color: #0d6efd; border-left: 4px solid #0d6efd; padding-left: 8px; }}
  .stats {{ background: #f8f9fa; border-radius: 6px; padding: 8px 12px; margin-bottom: 12px; }}
  .stats h4 {{ margin: 0; font-size: 13px; font-weight: normal; line-height: 1.8; color: #333; }}
  .chart {{ height: 320px; margin: 12px 0; }}
  /* ===== 导出模式（?export=1，供无头浏览器打印 PDF）：A4 横向、每页最多 2 张图 ===== */
  /* A4 横向 297x210mm，去掉 10mm 页边距后内容区约 1047x718 CSS 像素；
     页面块 1040x712px 留出余量，避免亚像素取整把内容挤到下一页 */
  body.export-mode .chart {{ height: auto; margin: 6px 0; }}
  body.export-mode .chart canvas {{ display: block; max-width: 100%; margin: 0 auto; }}
  body.export-mode .page {{ width: 1040px; height: 712px; padding: 2px 8px; overflow: hidden;
                            box-sizing: border-box; background: #fff;
                            break-after: page; page-break-after: always; }}
  body.export-mode .page:last-child {{ break-after: auto; page-break-after: auto; }}
  body.export-mode .page h2 {{ font-size: 16px; margin: 4px 0 12px; color: #0d6efd;
                               border-left: 4px solid #0d6efd; padding-left: 8px; }}
  body.export-mode .pmeta {{ font-size: 12px; color: #333; margin: 2px 0 8px; }}
  /* A4 页面高度更紧，统计行略收紧，保证「标题 + 统计 + 两张图」不越界被裁 */
  body.export-mode .stats {{ padding: 4px 8px; margin-bottom: 6px; }}
  body.export-mode .stats h4 {{ font-size: 12px; line-height: 1.6; }}
  @page {{ size: A4 landscape; margin: 10mm; }}
  @media print {{
    body {{ background: #fff; }}
    .toolbar {{ display: none; }}
    .header {{ padding: 0 0 8px; color: #0d6efd; background: none; }}
    .header a {{ display: none; }}
    /* 导出模式：报告元信息由页面内 pmeta 承担，隐藏页头避免占据首屏高度导致分页错位 */
    body.export-mode .header {{ display: none; }}
    .section {{ margin: 0; padding: 0; border-radius: 0; box-shadow: none;
                break-inside: avoid; page-break-inside: avoid;
                break-after: page; page-break-after: always; }}
    /* 导出模式下 canvas 已按固定尺寸绘制，这里不能再限制高度，否则会与相邻区块重叠 */
    .chart {{ height: auto; margin: 4px 0; }}
    .chart canvas {{ display: block; max-width: 100%; }}
    .stats {{ padding: 4px 8px; margin-bottom: 6px; }}
  }}
</style>
</head>
<body>
<div class="header">
  <h1>设备监控测试报告：{ip_html}</h1>
  <div>数据源：{db_label_html} ｜ 生成时间：__GENERATED_AT__ ｜ <a href="index.html">返回索引</a></div>
</div>
<div class="toolbar">
  {pdf_status}
</div>
<div id="root"></div>
<script>
// 脚本一旦出现语法/运行错误，浏览器默认只是"页面空白"，无从排查；
// 这里先把错误原因显示在页面上，省得靠 F12 猜
window.addEventListener("error", function (e) {{
  var box = document.getElementById("js-error");
  if (!box) {{
    box = document.createElement("div");
    box.id = "js-error";
    box.style.cssText = "margin:16px 24px;padding:10px 14px;border:1px solid #dc3545;"
      + "background:#fff5f5;color:#b02a37;font-size:13px;line-height:1.6;"
      + "white-space:pre-wrap;border-radius:6px";
    document.body.insertBefore(box, document.body.firstChild);
  }}
  box.textContent = "页面脚本出错，图表无法绘制：" + (e.message || e.error)
    + (e.lineno ? "（第 " + e.lineno + " 行）" : "");
}});
</script>
{chart_js_tag}
<script>
const SECTIONS = {sections_json};
// PDF 导出模式：关闭懒渲染与动画，保证所有图表完整绘制后再打印
const EXPORT_MODE = location.search.indexOf("export=1") !== -1;
if (EXPORT_MODE) document.body.classList.add("export-mode");
// 导出时使用固定像素画布：不依赖响应式重算（打印发生在重算完成前会导致图表尺寸错乱、互相重叠）
const PAGE_CHART_WIDTH = 1020;    // 画布宽度：A4 横向页块内宽 1024px，图表略留边
const PAGE_CHART_H_PAIR = 270;    // 一页两图时的画布高度（含区块标题/统计行仍不溢出）
const PAGE_CHART_H_SINGLE = 540;  // 一页一图（区块末尾余数图 / 系统单图区块）

function buildChart(canvas, spec, fixedHeight) {{
  if (fixedHeight) {{
    canvas.width = PAGE_CHART_WIDTH;
    canvas.height = fixedHeight;
    canvas.style.width = PAGE_CHART_WIDTH + "px";
    canvas.style.height = fixedHeight + "px";
  }}
  return new Chart(canvas.getContext("2d"), {{
    type: "line",
    data: {{
      labels: spec.labels,
      datasets: spec.datasets.map(d => ({{
        label: d.label,
        data: d.data,
        borderColor: d.color,
        backgroundColor: d.fill ? d.color + "22" : undefined,
        fill: !!d.fill,
        tension: 0.2,
        borderWidth: 1.5,
        pointRadius: 0,
        pointHitRadius: 6
      }}))
    }},
    options: {{
      // 导出模式固定画布尺寸，关闭响应式，避免打印时尺寸未重算完成而重叠
      responsive: !fixedHeight,
      maintainAspectRatio: false,
      animation: false,
      plugins: {{ title: {{ display: true, text: spec.title }} }},
      scales: {{
        x: {{ ticks: {{ maxRotation: 45, minRotation: 45, autoSkip: true, maxTicksLimit: 12, font: {{ size: 10 }} }} }},
        y: {{ beginAtZero: !!spec.beginAtZero, ticks: {{ autoSkip: true }} }}
      }}
    }}
  }});
}}

// 构建页面结构
const root = document.getElementById("root");

// 图表库没加载成功（内嵌脚本被截断、浏览器过旧）时给出明确提示，而不是静默白页
if (typeof Chart === "undefined") {{
  throw new Error("图表库 Chart.js 未加载成功，图表无法绘制");
}}

if (EXPORT_MODE) {{
  // 导出模式：按「每页最多 2 张图」重组 DOM（图表只在同一区块内拼页，不跨区块），
  // 区块标题/统计行挂在区块首页，全部图表一次性以固定尺寸渲染
  const META = {meta_js};
  let firstPage = true;
  SECTIONS.forEach((sec, si) => {{
    for (let i = 0; i < sec.charts.length; i += 2) {{
      const pair = sec.charts.slice(i, i + 2);
      const page = document.createElement("div");
      page.className = "page";
      let html = "";
      if (firstPage) {{ html += `<div class="pmeta">${{META}}</div>`; firstPage = false; }}
      if (i === 0) {{
        html += `<h2>${{sec.app}}</h2>`;
        if (sec.stats_html) html += `<div class="stats">${{sec.stats_html}}</div>`;
      }}
      pair.forEach((_, ci) => {{ html += `<div class="chart"><canvas id="c_${{si}}_${{i + ci}}"></canvas></div>`; }});
      page.innerHTML = html;
      root.appendChild(page);
      const h = pair.length === 1 ? PAGE_CHART_H_SINGLE : PAGE_CHART_H_PAIR;
      pair.forEach((spec, ci) => {{
        buildChart(document.getElementById(`c_${{si}}_${{i + ci}}`), spec, h);
      }});
    }}
  }});
}} else {{
  // 屏幕模式：区块流式布局 + 懒渲染
  const pending = [];
  SECTIONS.forEach((sec, si) => {{
    const div = document.createElement("div");
    div.className = "section";
    let html = `<h2>${{sec.app}}</h2>`;
    if (sec.stats_html) html += `<div class="stats">${{sec.stats_html}}</div>`;
    sec.charts.forEach((_, ci) => {{ html += `<div class="chart"><canvas id="c_${{si}}_${{ci}}"></canvas></div>`; }});
    div.innerHTML = html;
    root.appendChild(div);
    sec.charts.forEach((spec, ci) => pending.push({{ id: `c_${{si}}_${{ci}}`, spec }}));
  }});

  // 老浏览器没有 IntersectionObserver：退化为一次性全部渲染，保证图表能出来
  if (typeof IntersectionObserver !== "function") {{
    pending.forEach(p => {{
      const el = document.getElementById(p.id);
      if (el) buildChart(el, p.spec);
    }});
  }} else {{
    const observer = new IntersectionObserver((entries) => {{
      entries.forEach(entry => {{
        if (!entry.isIntersecting) return;
        const item = pending.find(p => p.id === entry.target.id);
        if (item) buildChart(entry.target, item.spec);
        observer.unobserve(entry.target);
      }});
    }}, {{ rootMargin: "200px" }});

    pending.forEach(p => {{
      const el = document.getElementById(p.id);
      if (el) observer.observe(el);
    }});
  }}
}}
</script>
</body>
</html>
"""


def render_index_html(device_ips, offline, pdf_links):
    links = "\n".join(
        f'      <li><a href="{ip}.html">{ip}</a></li>' for ip in device_ips)
    lib_note = ("图表库已内嵌，可在无网络电脑直接打开" if offline
                else "图表库引用自 CDN，离线电脑打开会失败")
    # PDF 另存已改到桌面工具里（生成后弹窗选目录复制），页面不再提供下载入口
    pdf_note = ("PDF 已随 HTML 一并生成，保存在报告目录的 pdf 子目录下" if pdf_links
                else "未生成 PDF：未找到 Edge/Chrome，或导出失败（详见生成日志）")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>设备监控测试报告 - 索引</title>
<style>
  body {{ font-family: "Microsoft YaHei", Arial, sans-serif; background:#f5f6f8; margin:0; }}
  .header {{ background:#0d6efd; color:#fff; padding:16px 24px; }}
  .header h1 {{ margin:0; font-size:20px; }}
  .box {{ background:#fff; margin:16px 24px; padding:16px 24px; border-radius:8px; }}
  li {{ line-height:2; font-size:15px; }}
  a {{ color:#0d6efd; }}
  .note {{ color:#666; font-size:13px; }}
</style>
</head>
<body>
<div class="header"><h1>设备监控测试报告索引</h1><div class="note">__GENERATED_AT__</div></div>
<div class="box">
  <p class="note">{lib_note}</p>
  <p class="note">{pdf_note}</p>
  <ul>
{links}
  </ul>
</div>
</body>
</html>
"""


# ====================== 主流程 ======================

def main():
    from datetime import datetime

    parser = argparse.ArgumentParser(description="生成设备监控测试报告（HTML + PDF）")
    parser.add_argument("--db-dir", default=None,
                        help="数据源目录，不传表示当前 db，可指定 history 下的历史库目录")
    parser.add_argument("--out-dir", default=None,
                        help="PDF 输出目录，默认 data/report/pdf")
    parser.add_argument("--pdf", action="store_true",
                        help="强制导出 PDF（不经确认，供 GUI 在弹窗中选择生成时使用）")
    parser.add_argument("--no-pdf", action="store_true", help="只生成 HTML，不导出 PDF")
    parser.add_argument("--no-compress", dest="compress", action="store_false",
                        help="不压缩 PDF（默认会把图表位图转成 JPEG 以减小体积）")
    parser.add_argument("--pdf-quality", type=int, default=75, metavar="N",
                        help="PDF 图表 JPEG 质量 1-95，默认 75；越大越清晰、体积越大")
    parser.add_argument("--pdf-copy-dir", default=None, metavar="DIR",
                        help="PDF 另存目录：每生成一份就复制一份过去，"
                             "原报告仍保留在 report 目录（GUI 另存弹窗传入）")
    parser.set_defaults(compress=True)
    args = parser.parse_args()

    # 是否导出 PDF：--pdf 强制生成、--no-pdf 跳过；
    # 两者都未指定时（命令行独立运行）交互确认一次
    pdf_choice = False
    if args.pdf:
        pdf_choice = True
    elif not args.no_pdf:
        ans = input("是否额外生成 pdf 报告？(y/N)：").strip().lower()
        pdf_choice = ans in ("y", "yes", "是", "1")

    config = load_config()
    apps = config.get("apps", [])
    devices = config.get("devices", [])
    cpu_threshold = get_cpu_threshold(config)
    pdf_dir = args.out_dir or REPORT_PDF_DIR

    # PDF 另存目录：生成一份复制一份，原始报告不动；不指定则不复制
    copy_dir = None
    if args.pdf_copy_dir:
        copy_dir = os.path.abspath(args.pdf_copy_dir)
        try:
            os.makedirs(copy_dir, exist_ok=True)
        except OSError as e:
            print(f"另存目录不可用，跳过另存：{copy_dir}（{e}）")
            copy_dir = None

    db_dir = choose_db_dir(args.db_dir)
    db_root = db_dir if os.path.isabs(db_dir) else os.path.join(BASE_DIR, db_dir)

    gen_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    chart_js_tag, offline = _load_chart_js()

    # HTML 与 PDF 分目录存放：data/report/html/*.html、data/report/pdf/*.pdf
    out_dir = HTML_DIR
    os.makedirs(out_dir, exist_ok=True)

    browser = None
    print_base = None
    srv = None
    if pdf_choice:
        from app import report_export
        browser = report_export.find_browser()
        if browser:
            print(f"PDF 导出使用浏览器：{browser}")
            print(f"PDF 输出目录：{pdf_dir}")
            # 通过本机临时 HTTP 服务提供打印页面：HTML 刚写完时会被杀毒软件
            # 实时扫描，Edge 走 file:// 直读会与扫描产生竞态，导致打印失败
            # 或纸张/分页错乱；改走 localhost 让 Edge 读取已写完的文件规避竞态，
            # 生成结束即关闭服务，不会有任何常驻进程
            try:
                from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

                class _PrintHandler(SimpleHTTPRequestHandler):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, directory=out_dir, **kwargs)

                    def log_message(self, *args):
                        pass  # 静默访问日志

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _PrintHandler)
                threading.Thread(target=srv.serve_forever, daemon=True,
                                 name="report-print").start()
                print_base = f"http://127.0.0.1:{srv.server_address[1]}"
            except OSError as e:
                print(f"本机打印服务启动失败，回退 file:// 方式：{e}")
        else:
            print("未找到 Edge / Chrome，跳过 PDF 生成")

    pdf_links = {}
    generated = []
    copied_count = 0
    for device in devices:
        ip = device["ip"]
        db_path = os.path.join(db_root, f"{ip}_data.db")
        print(f"正在生成设备 [{ip}] 报告...")
        if not os.path.exists(db_path):
            print(f"  数据库不存在，跳过：{db_path}")
            continue

        sections = build_device_sections(db_path, apps, cpu_threshold)
        out_path = os.path.join(out_dir, f"{ip}.html")
        # 一律用绝对路径：页面提示要显示完整路径，--out-dir 传相对路径时也成立
        pdf_path = os.path.abspath(os.path.join(pdf_dir, f"{ip}.pdf"))

        def write_html(path):
            html = render_device_html(ip, sections, chart_js_tag, db_dir, path)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(html.replace("__GENERATED_AT__", gen_time))

        # 先写 HTML，再由无头浏览器把该页打印成 PDF（不需要任何服务常驻）。
        # 只有实际导出 PDF（浏览器可用）时才在页面顶部显示 PDF 路径；
        # 否则传 None，避免页面宣称"已生成"一份并不存在的 PDF
        write_html(pdf_path if browser else None)
        print(f"  已生成 HTML：{out_path}")

        if browser:
            print(f"  正在导出 PDF...")
            url = (f"{print_base}/{ip}.html?export=1" if print_base
                   else pathlib.Path(out_path).as_uri() + "?export=1")
            ok, placed, msg = report_export.export_pdf(url, pdf_path, browser)
            if ok:
                # 压缩：把 PDF 内的图表位图转成 JPEG（体积通常降到 40% 左右）
                final_note = ""
                if args.compress:
                    ok_c, _before, after, cmsg = report_export.compress_pdf(
                        placed, quality=args.pdf_quality)
                    print(f"  {cmsg}")
                    if ok_c:
                        final_note = f"，压缩后 {after / 1048576:.1f} MB"
                pdf_links[ip] = placed
                # 落位路径可能因文件被占用而变成带时间戳的备用名，重写页面提示，
                # 保证显示的绝对路径与实际文件一致
                write_html(placed)
                # 另存：每生成一份就复制一份到用户选的目录，原报告保持不动
                copy_note = ""
                if copy_dir:
                    copied, cnote = report_export.copy_pdf_to(placed, copy_dir)
                    if copied:
                        copy_note = f"，已另存到 {copied}"
                        if cnote:
                            copy_note += f"（{cnote}）"
                        copied_count += 1
                    else:
                        copy_note = f"，另存失败：{cnote}"
                print(f"  已生成 PDF：{placed}（{msg}{final_note}{copy_note}）")
            else:
                # 导出失败时重写 HTML，把下载按钮置为不可用状态
                write_html(None)
                print(f"  PDF 导出失败：{msg}")

        generated.append(ip)

    if srv:
        srv.shutdown()

    index_html = render_index_html(generated, offline, pdf_links).replace("__GENERATED_AT__", gen_time)
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html)

    print(f"\n报告生成完成，共 {len(generated)} 台设备，输出目录：{out_dir}")
    if pdf_links:
        print(f"PDF 共 {len(pdf_links)} 份，输出目录：{pdf_dir}")
        if copy_dir:
            print(f"已另存 {copied_count} 份到：{copy_dir}")
    print("将 data/report 目录整体拷贝到 U 盘，双击 html/index.html 即可查看。")


if __name__ == "__main__":
    main()
