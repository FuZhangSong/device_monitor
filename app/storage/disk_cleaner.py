"""本地磁盘清理：当下载目录所在磁盘占用超过阈值时，从最旧的压缩日志开始删除，
直到占用率降到阈值以下，始终保留最新的压缩文件不被清理。

从 run.py 分离出来的独立模块，供 run.py 调用。
"""

import os
import shutil

# 仅清理压缩日志文件，避免误删目录中的其他文件
LOG_FILE_SUFFIXES = (".tar.gz", ".tgz")


def clean_old_logs_when_disk_full(zip_log_path, threshold: float = 90.0):
    """磁盘占用超过阈值时，按“最旧优先”删除压缩日志，直到占用率降到阈值以下。

    清理规则：
      - 仅处理压缩日志文件（.tar.gz/.tgz），跳过目录与其他文件
      - 从最旧的文件开始删除，最新的 1 个文件始终保留
      - 删到仅剩最新文件仍超阈值时停止，并给出提示
    :param zip_log_path: 设备日志目录（data/device_log_files）
    :param threshold: 磁盘占用阈值（百分比）
    """
    # 1. 检查日志目录是否存在，不存在直接返回
    if not os.path.exists(zip_log_path):
        print(f"日志目录不存在：{zip_log_path}，无需清理")
        return

    # 2. 获取目录所在磁盘的使用信息（目录已是绝对路径，直接取所在卷）
    try:
        disk = shutil.disk_usage(os.path.abspath(zip_log_path))
    except Exception as e:
        print(f"获取磁盘信息失败：{str(e)}")
        return

    used_percent = (disk.used / disk.total) * 100
    # 3. 未超过阈值则无需清理
    if used_percent <= threshold:
        return

    print(f"磁盘占用{used_percent:.2f}% 超过阈值{threshold}%，开始清理最旧的压缩日志...")

    # 4. 收集可清理的压缩日志文件，按修改时间从旧到新排序
    files = []
    for file_name in os.listdir(zip_log_path):
        file_full_path = os.path.join(zip_log_path, file_name)
        if not os.path.isfile(file_full_path):
            continue
        if not file_name.lower().endswith(LOG_FILE_SUFFIXES):
            continue
        try:
            files.append((os.path.getmtime(file_full_path), os.path.getsize(file_full_path),
                          file_full_path, file_name))
        except OSError:
            continue
    files.sort()

    # 5. 最新文件始终保留；没有可清理的旧文件时直接退出
    if len(files) <= 1:
        print(f"可清理的压缩日志不足（仅 {len(files)} 个），保留最新文件，停止清理\n")
        return
    candidates = files[:-1]

    # 6. 从最旧开始删除，直到预计占用率降到阈值以下
    threshold_bytes = disk.total * threshold / 100
    freed_bytes = 0
    for _, size, file_full_path, file_name in candidates:
        if disk.used - freed_bytes <= threshold_bytes:
            break
        try:
            os.remove(file_full_path)
            freed_bytes += size
            print(f"已删除压缩日志：{file_name}（释放 {size / 1024 / 1024:.2f} MB）")
        except Exception as e:
            print(f"删除文件{file_name}失败：{str(e)}")

    final_percent = (disk.used - freed_bytes) / disk.total * 100
    if final_percent <= threshold:
        print(f"清理完成，磁盘占用预计降至 {final_percent:.2f}%\n")
    else:
        print(f"清理后磁盘占用预计仍为 {final_percent:.2f}%，已保留最新文件，无法继续清理\n")
