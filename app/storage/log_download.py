"""设备日志压缩与下载：通过SSH压缩远程日志目录并SFTP下载到本地。

采用有界并发：所有设备共用固定数量的 worker，避免设备过多时并发下载
互相抢占本机带宽与磁盘IO。
"""

import os
import queue
import threading
from datetime import datetime

import paramiko

# 远程临时压缩包路径
REMOTE_RUN_FILE_PATH = "/data/run.tar.gz"
REMOTE_LOG_FILE_PATH = "/data/log.tar.gz"


class LogDownloader:
    """有界并发的日志压缩下载器。

    删除策略：仅删除远程压缩包（无论下载成功与否），
    设备上的源日志目录 /run/log、/log/app 一律保留，保证源文件完整性。
    """

    def __init__(self, zip_log_path, concurrency=3, shutdown_flag=None):
        self.zip_log_path = zip_log_path
        self.concurrency = max(1, int(concurrency))
        self.shutdown_flag = shutdown_flag or threading.Event()
        self._queue = queue.Queue()
        self._workers_lock = threading.Lock()
        self._workers_started = False

    def enqueue(self, ip, user, pwd, port):
        """提交一台设备的日志压缩下载任务，由 worker 有界并发消费"""
        self._start_workers()
        self._queue.put((ip, user, pwd, port))

    def cleanup_remote_archives(self, devices):
        """启动采集前，串行清理各设备上残留的压缩包。

        用于防止程序被手动中断时，已压缩好但尚未走到清理逻辑而留下的
        /data/run.tar.gz、/data/log.tar.gz 残留。
        :param devices: config 中的设备列表，每项含 ip/port/username/password
        """
        if not devices:
            return
        print(f"[启动清理] 开始清理 {len(devices)} 台设备的压缩日志残留...")
        for dev in devices:
            ip = dev.get("ip")
            ssh = None
            try:
                ssh = paramiko.SSHClient()
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                ssh.connect(
                    ip,
                    port=dev.get("port", 22),
                    username=dev.get("username"),
                    password=dev.get("password"),
                    timeout=15
                )
                self._remote_rm(ssh, REMOTE_RUN_FILE_PATH)
                self._remote_rm(ssh, REMOTE_LOG_FILE_PATH)
                print(f"[启动清理] [{ip}] 压缩日志残留清理完成")
            except Exception as e:
                print(f"[启动清理] [{ip}] 清理失败: {e}")
            finally:
                if ssh:
                    try:
                        ssh.close()
                    except Exception:
                        pass

    def _start_workers(self):
        """惰性启动固定数量的下载 worker（全进程只启动一次）"""
        with self._workers_lock:
            if self._workers_started:
                return
            for i in range(self.concurrency):
                threading.Thread(
                    target=self._worker,
                    name=f"log-download-{i}",
                    daemon=True
                ).start()
            self._workers_started = True
            print(f"[下载队列] 已启动 {self.concurrency} 个下载 worker（有界并发）")

    def _worker(self):
        """下载 worker：循环从队列取任务执行"""
        while not self.shutdown_flag.is_set():
            try:
                task = self._queue.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self._compress_and_download_logs(*task)
            except Exception as e:
                print(f"[{task[0]}] 下载任务异常: {e}")
            finally:
                self._queue.task_done()

    @staticmethod
    def _remote_rm(ssh, path):
        """删除远程文件，读取输出以确保命令真正执行"""
        try:
            _, stdout, stderr = ssh.exec_command(f"rm -f {path}")
            stdout.read()
            stderr.read()
        except Exception:
            pass

    @staticmethod
    def _download_with_verify(sftp, remote_path, local_path, ip):
        """SFTP下载到 .part 临时文件并校验大小，通过后原子改名为正式文件，返回是否成功。

        采用 .part 后缀：下载中的文件不在磁盘清理的匹配范围内（只匹配 .tar.gz/.tgz），
        因此不会出现"清理任务删除正在下载的文件"的竞态；同时避免出现残缺的正式文件。
        """
        part_path = local_path + ".part"
        try:
            sftp.get(remote_path, part_path)
            remote_size = sftp.stat(remote_path).st_size
            part_size = os.path.getsize(part_path)
            if remote_size == part_size:
                os.replace(part_path, local_path)
                return True
            print(f"[{ip}] 大小校验失败: {os.path.basename(local_path)} 本地{part_size} != 远程{remote_size}")
        except Exception as e:
            print(f"[{ip}] 下载 {os.path.basename(local_path)} 失败: {e}")
        # 失败：清理本地半成品文件（.part）
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
        return False

    def _compress_and_download_logs(self, ip, user, pwd, port):
        """压缩并下载 run/log 两包（独立SSH连接，不阻塞主采集流程）"""
        ssh = None
        try:
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(ip, port=port, username=user, password=pwd, timeout=15)

            # 压缩 /run/log —— 先读stdout/stderr再取退出状态，避免缓冲区死锁
            _, stdout, stderr = ssh.exec_command(
                f"tar --warning=no-file-changed -cPf {REMOTE_RUN_FILE_PATH} /run/log",
                timeout=300
            )
            stdout.read()
            run_error = stderr.read().decode("GB2312", errors="replace")
            run_exit_status = stdout.channel.recv_exit_status()

            # 压缩 /log/app
            _, stdout, stderr = ssh.exec_command(
                f"tar --warning=no-file-changed -cPf {REMOTE_LOG_FILE_PATH} /log/app",
                timeout=300
            )
            stdout.read()
            log_error = stderr.read().decode("GB2312", errors="replace")
            log_exit_status = stdout.channel.recv_exit_status()

            os.makedirs(self.zip_log_path, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
            ip_tag = ip.replace('.', '_')

            sftp = None
            try:
                sftp = ssh.open_sftp()

                # ---- run 包 ----
                if run_exit_status > 1:
                    print(f"[{ip}] run压缩失败，退出状态: {run_exit_status}，错误: {run_error}")
                    self._remote_rm(ssh, REMOTE_RUN_FILE_PATH)
                else:
                    local_run_path = os.path.join(self.zip_log_path, f"run_{ip_tag}_{timestamp}.tar.gz")
                    self._download_with_verify(sftp, REMOTE_RUN_FILE_PATH, local_run_path, ip)
                    # 无论下载成功与否都删除远程压缩包；/run/log 源目录不在清理范围内
                    self._remote_rm(ssh, REMOTE_RUN_FILE_PATH)

                # ---- log 包 ----
                if log_exit_status > 1:
                    print(f"[{ip}] log压缩失败，退出状态: {log_exit_status}，错误: {log_error}")
                else:
                    local_log_path = os.path.join(self.zip_log_path, f"log_{ip_tag}_{timestamp}.tar.gz")
                    self._download_with_verify(sftp, REMOTE_LOG_FILE_PATH, local_log_path, ip)
                # 仅删除远程压缩包，保留设备上的源目录
                self._remote_rm(ssh, REMOTE_LOG_FILE_PATH)
            except Exception as e:
                print(f"[{ip}] SFTP下载失败: {e}")
            finally:
                if sftp:
                    sftp.close()
        except Exception as e:
            print(f"[{ip}] 后台日志压缩下载异常: {e}")
        finally:
            if ssh:
                ssh.close()
