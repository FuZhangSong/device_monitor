#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IP 规范化工具：把前导零等差异统一成标准形式，便于判重。"""

import ipaddress


def normalize_ip(ip):
    """把 IP 统一成规范字符串，用于判重。

    - IPv4：按四段整数归一化，兼容前导零（192.168.001.001 -> 192.168.1.1）；
    - IPv6：用 ipaddress 归一化（压缩/展开成标准形式）；
    - 其它（主机名等）：strip 后原样返回。
    """
    ip = str(ip).strip()
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        try:
            return ".".join(str(int(p)) for p in parts)
        except ValueError:
            pass
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return ip
