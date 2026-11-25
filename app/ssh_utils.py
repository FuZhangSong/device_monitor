#!/usr/bin/env python3
"""SSH 命令执行的统一入口。

此前 run.py / ana.py / pre_process.py 各自实现了一份 exec_ssh，
超时、解码方式、异常处理互不一致，现统一到本模块：

- ``exec_ssh``        返回 (stdout, stderr, 退出状态)，异常时返回 ("", 错误信息, -1)，
                      不向外抛异常，通道始终被正确关闭；
- ``exec_ssh_output`` 便捷版，只返回 stdout，失败/异常/有 stderr 时返回空字符串
                      （采集场景的既有约定）；
- ``prewarm_codecs``  打包态下开线程前预热 idna 等编解码器，规避并发导入竞态。

注意：必须先读完 stdout/stderr 再取 ``recv_exit_status()``，
远程输出较大时颠倒顺序会死锁。
"""

import codecs

# 各脚本沿用的默认超时（秒）
DEFAULT_TIMEOUT = 30


def prewarm_codecs(encodings=("idna", "ascii", "utf-8")):
    """预热网络相关的编解码器（必须在开并发线程前、由单线程调用一次）。

    打包成 exe（PyInstaller onefile）后，多线程各自首次触发 socket 的主机名编码时，
    ``encodings.idna`` 的并发导入存在竞态：部分线程拿不到编解码器，抛
    ``LookupError: unknown encoding: idna``，表现就是“SSH 连接失败：unknown encoding: idna”。
    先在本线程查一次，让 ``encodings.idna`` 进入 ``sys.modules``，后续线程直接命中缓存。
    """
    for enc in encodings:
        try:
            codecs.lookup(enc)
        except Exception:
            pass


def exec_ssh(ssh, cmd, timeout=DEFAULT_TIMEOUT, encoding="utf-8"):
    """执行远程命令，返回 (stdout, stderr, 退出状态)。

    异常时返回 ("", 错误信息, -1)，不向外抛出；无论成败都关闭三个通道，
    避免 SSH 服务器在未请求的通道上发送数据产生告警。
    """
    stdin = stdout = stderr = None
    try:
        stdin, stdout, stderr = ssh.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode(encoding, errors="replace").strip()
        err = stderr.read().decode(encoding, errors="replace").strip()
        status = stdout.channel.recv_exit_status()
        return out, err, status
    except Exception as e:
        return "", str(e), -1
    finally:
        for stream in (stdin, stdout, stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def exec_ssh_output(ssh, cmd, timeout=DEFAULT_TIMEOUT, encoding="utf-8"):
    """便捷版：只返回 stdout；命令失败、有 stderr 或发生异常时返回空字符串"""
    out, err, _status = exec_ssh(ssh, cmd, timeout=timeout, encoding=encoding)
    return out if out and not err else ""


def exec_ssh_output_auto(ssh, cmd, timeout=DEFAULT_TIMEOUT, encodings=("utf-8", "gb2312")):
    """执行远程命令，stdout 按给定编码顺序尝试严格解码。

    用于日志类文件采集：这类文件编码只有 utf-8 / gb2312 两种，且无法事先得知，
    所以优先按 utf-8 解码，失败再退回 gb2312，避免 GBK/GB2312 中文被按 utf-8
    解码成乱码。命令失败、有 stderr 或异常时返回空字符串。
    """
    stdin = stdout = stderr = None
    try:
        stdin, stdout, stderr = ssh.exec_command(cmd, timeout=timeout)
        raw = stdout.read()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        status = stdout.channel.recv_exit_status()
        if err:
            return ""
        text = None
        for enc in encodings:
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = raw.decode("utf-8", errors="replace")
        return text.strip()
    except Exception:
        return ""
    finally:
        for stream in (stdin, stdout, stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
