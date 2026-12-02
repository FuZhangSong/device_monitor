# 设备监控工具

对设备做 SSH 采集，生成统计分析、折线图服务和测试报告（HTML + PDF）。

## 目录结构

```
dvice_monitor/
├── gui_tool.py        # GUI 主程序（双击入口 / exe 打包入口）
├── run.py             # 监控采集主循环（由 GUI 以子进程启动）
├── ana.py             # 统计分析
├── web.py             # 折线图 Web 服务（Flask）
├── report.py          # 测试报告：HTML + PDF
├── report_export.py   # 无头浏览器打印 PDF + JPEG 压缩
├── pre_process.py     # 设备前置处理（修改 sysMaintain.ini 等）
├── app/               # 公共包（各脚本共用）
│   ├── config.py      # config.json 读写（唯一入口）
│   ├── paths.py       # 全项目路径常量（源码/打包统一）
│   ├── dispatch.py    # 打包后 exe 的子任务分发（--task）
│   ├── report_export.py  # 无头浏览器打印 PDF + JPEG 压缩
│   ├── sql/           # SQL 常量（sqls.py）
│   ├── storage/       # 采集辅助：磁盘清理、日志压缩下载
│   ├── assets/        # 离线图表库 chart.umd.min.js
│   └── templates/     # web.py 的页面模板
├── scripts/build/     # PyInstaller 打包配置（.spec）
├── config.json        # 运行配置（含明文密码，不提交版本库）
├── config.example.json# 配置示例
├── requirements.txt
└── pyproject.toml     # ruff 配置（依赖见 requirements.txt）
```

运行期产物统一收在 **`data/`** 下（整个目录可删除、可迁移，不提交版本库）：

```
data/
├── db/                 # 各设备 sqlite（<ip>_data.db）
├── log/                # 工具自身日志：run_YYYYMMDD.log、stat.log、loop_reboot_*.log
├── history/            # 「重新监控-备份」产生的历史库快照
├── device_log_files/   # 设备日志压缩包 run_*.tar.gz / log_*.tar.gz（固定目录）
└── report/
    ├── html/           # index.html、<ip>.html
    └── pdf/            # <ip>.pdf
```

设备日志压缩包（`run_*.tar.gz` / `log_*.tar.gz`）固定下载到 `data/device_log_files/`；
界面「编辑配置」中「设备日志存放路径」只读显示相对路径 `data/device_log_files`，不可修改，
不再需要配置盘符（单盘机器也能正常使用）。

每个设备库里除了业务表，还有一张 **`collect_status`**（每轮一行）记录采集状态：
`0` = 采集成功，`1` = 采集失败，列名与采集项对应（`connected_status` /
`uptime_status` / `ps_status` / `top_status` / `size_status` / `mem_status` /
`disk_status` / `pidstat_status` / `exception_status` / `timeout_status`），
失败项会汇总到 `fail_reason`。筛数据时可用：

```sql
-- 只看「设备连上且内存采集成功」的轮次
SELECT m.* FROM mem_total m
JOIN collect_status s ON s.round = m.round
WHERE s.connected_status = 0 AND s.mem_status = 0;
```

## 环境要求

- Windows + Python 3.8（32 位实测通过）
- 依赖安装：

```bash
python -m pip install -r requirements.txt
```

## 使用

**图形界面（推荐）**

```bash
python gui_tool.py
```

界面包含：设备管理、配置信息（可点击「编辑配置」修改常用参数）、监控/分析/折线图/测试报告按钮，
以及按任务分页的运行日志。

「操作」栏另有 **CPU 加压** 按钮：弹窗选择加压模式（加压全逻辑核 / 加压4核，二选一），
设置时长（默认 60s，最低 10s）、间隔（默认 60s，最低 10s）、轮次（默认 1 次），
确认后对 `config.json` 里的**全部设备并发**加压：每台设备一个线程、一条 SSH 连接，
远端执行 `stress --cpu <核数> --timeout <时长>s` 并按轮次循环。
输出到独立的「CPU加压」日志页（每行带设备 IP），该页与「停止全部」都可以中止
（当前一轮结束后退出并清理远端 stress 进程）。

**命令行**

```bash
python run.py                     # 监控采集（交互：0 重新监控 / 1 接续监控）
python run.py --db-dir db         # 同上，跳过交互
python ana.py                     # 统计分析（含跨设备内存透视表）
python ana.py --no-pivot          # 同上，跳过透视表（更快）
python web.py                     # 折线图服务，浏览器访问 http://127.0.0.1:<web_port>
python report.py --db-dir db      # 生成报告（HTML + PDF）
python report.py --db-dir db --no-pdf        # 只出 HTML
python report.py --pdf-quality 85            # 提高图表清晰度（体积随之变大）
python report.py --no-compress               # 不压缩 PDF
```

报告输出：`report/html/index.html`（索引）、`report/html/<ip>.html`、`report/pdf/<ip>.pdf`。

## 配置说明（config.json）

关键项：`disk_usage_threshold`（设备日志目录清理阈值 %，1~99，默认 90）、
`collect_interval_min`（采集间隔分钟，1~60，默认 15）、
`log_download_interval_hours`（压缩日志下载周期，小时，1~24，默认 3）、
`total_rounds`（总轮次）、`history_rounds`、`cpu_warning_threshold`、
`container_cpu_warning_threshold`（容器 CPU 越限阈值，独立于 APP）、
`mem_usage_threshold`（总内存越限阈值 %，1~99，默认 85，告警推送与分析结论共用）、
`web_port`、`devices`（SSH 设备列表）、`apps`（被监控应用列表）。

首次使用请复制示例后填写：

```bash
copy config.example.json config.json
```

## 打包 exe

```bash
pyinstaller --noconfirm --clean scripts/build/设备监控工具.spec
```

产物是单文件 `dist/设备监控工具.exe`，可单独分发：

- 图表库、页面模板随 exe 一起打包，运行时解包到临时目录，由 `app/paths.py` 定位；
- 监控/分析/折线图/报告不再依赖本机 Python —— GUI 以 `--task <任务名>` 重新调用 exe 自身，
  由 `app/dispatch.py` 分发到对应脚本入口；源码运行时仍用当前解释器执行 `<脚本>.py`；
- `config.json` 与运行期 `data/` 目录跟着 exe 走（放在 exe 同目录）：首次启动界面用内置默认值，
  点「编辑配置」保存后即在 exe 旁生成 `config.json`。

## 常见问题

- **熄屏后没有继续采集**：Windows 进入睡眠会挂起所有进程，需在电源设置里把「睡眠」设为「从不」（关闭显示器不影响）。
- **PDF 很大**：报告里的图表是位图，体积与像素面积成正比。程序默认把画布压到 1020 宽并用 JPEG 重编码；
  仍嫌大可用 `--pdf-quality 65`，或 `--no-pdf` 只发 HTML（体积小得多）。
- **手动停止后日志立刻结束**：看到「任务已停止（退出码: 0）」表示脚本已自行收尾并关闭当天日志；
  退出码非 0 表示 6 秒内未退出被强制结束。
