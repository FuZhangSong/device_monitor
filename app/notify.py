#!/usr/bin/env python3
"""企业微信群机器人（webhook）推送。

监控每轮采集结束后，把内存越限 / 整机重启 / APP 重启告警按企业微信 text
消息格式推送到群（mentioned_list: ["@all"] 提醒所有人）。所有推送的第一行
固定为「【长稳监控告警】」（PUSH_TITLE），便于在群里快速识别来源。

webhook 地址取 config.json 的 webhook_url。该参数刻意不做成显式按钮：GUI 的
「配置信息」区有一个锁图标，600ms 内连点 3 次才打开设置窗口（掩码显示 + 测试发送 +
二次确认），避免现场随手改错推送目标。未配置（缺失或为空）时不启用消息推送。

两条限制：
  1. content 上限 2048 字节，超长按换行符边界拆成多条消息发送（不会从
     一行文字中间截断）；
  2. 「内存越限」类告警按设备独立限次：每台设备每天最多推送
     mem_push_daily_limit 次（配置参数，默认 3、范围 1-10），过日清零
     （计数持久化到 data/notify_state.json，监控进程重启也不会绕过限制）。
"""

import json
import os
import time
import urllib.error
import urllib.request

from app.config import get_mem_push_limit, load_config
from app.paths import NOTIFY_STATE_FILE

# 推送超时（秒）：失败只记日志，不影响采集流程
SEND_TIMEOUT = 10
# 企业微信 text 消息 content 的最大长度（字节）
MAX_CONTENT_BYTES = 2048
# 所有推送的第一行固定标题：群里一眼能认出是本工具的告警
PUSH_TITLE = "【长稳监控告警】"


def _with_title(content):
    """给推送内容补上固定标题行；已带标题时不重复添加"""
    text = str(content or "").strip("\n")
    if text.startswith(PUSH_TITLE):
        return text
    return f"{PUSH_TITLE}\n{text}" if text else PUSH_TITLE


def _split_with_title(content):
    """把正文按企业微信字节上限拆分，并给每一段都补上固定标题行。

    拆分预算按「标题行 + 换行」扣减，保证加上标题后每段仍不超过 MAX_CONTENT_BYTES；
    超长拆成多条时每条都带标题，群里每条消息都能一眼看出是本工具的告警。
    """
    body = str(content or "").strip("\n")
    if body.startswith(PUSH_TITLE):
        body = body[len(PUSH_TITLE):].lstrip("\n")   # 避免重复标题
    if not body:
        return [PUSH_TITLE]

    budget = max(1, MAX_CONTENT_BYTES - len(PUSH_TITLE.encode("utf-8")) - 1)
    return [f"{PUSH_TITLE}\n{part}" for part in _split_content(body, budget)]


def _split_content(content, max_bytes=MAX_CONTENT_BYTES):
    """按换行符边界把 content 拆成多段，每段 UTF-8 字节数不超过 max_bytes。

    拆分点只落在换行符处，段内行与行之间保持 \\n，避免文字被从中间截断；
    单行本身超长（极端场景）时按字符硬切兜底。
    """
    parts = []
    current = ""
    for line in content.split("\n"):
        # 极端兜底：单行超限时按字符硬切，保证每段都不超长
        chunks = []
        chunk = ""
        for ch in line:
            if chunk and len((chunk + ch).encode("utf-8")) > max_bytes:
                chunks.append(chunk)
                chunk = ch
            else:
                chunk += ch
        chunks.append(chunk)
        for piece in chunks:
            candidate = piece if not current else current + "\n" + piece
            if len(candidate.encode("utf-8")) <= max_bytes:
                current = candidate
            else:
                if current:
                    parts.append(current)
                current = piece
    if current:
        parts.append(current)
    return parts


def _post_wecom(webhook, content):
    """向企业微信 webhook 发送一条 text 消息（@all），返回是否成功"""
    payload = {
        "msgtype": "text",
        "text": {
            "content": content,
            "mentioned_list": ["@all"],
        },
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=SEND_TIMEOUT) as response:
            body = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"[告警推送] 企业微信推送失败：{e}")
        return False

    try:
        result = json.loads(body)
    except ValueError:
        print(f"[告警推送] 企业微信响应异常：{body}")
        return False
    if result.get("errcode") == 0:
        return True
    print(f"[告警推送] 企业微信推送被拒绝：{body}")
    return False


def get_webhook_url():
    """读取 webhook 地址；未配置（缺失或空字符串）时返回 ""，表示不启用消息推送"""
    try:
        config = load_config()
    except Exception:
        return ""
    return str(config.get("webhook_url") or "").strip()


def webhook_tail(url=None, keep=4):
    """取 webhook 地址里 key 的尾号（默认后 4 位），用于界面与日志展示。

    url 传 None 表示读当前配置。地址里没有 key= 参数时退化为整段地址末尾若干字符。
    """
    if url is None:
        url = get_webhook_url()
    text = str(url or "").strip()
    if not text:
        return ""
    if "key=" in text:
        token = text.split("key=", 1)[1].split("&", 1)[0]
    else:
        token = text.rsplit("/", 1)[-1]
    return token[-keep:] if token else ""


def mask_webhook_url(url=None, keep=4):
    """把 webhook 地址掩码成 ``https://host/path?key=****abcd`` 形式（界面展示用）"""
    if url is None:
        url = get_webhook_url()
    text = str(url or "").strip()
    if not text:
        return ""
    tail = webhook_tail(text, keep)
    base = text.split("?", 1)[0]
    return f"{base}?key=****{tail}"


def send_test_message(webhook=None):
    """向指定 webhook（缺省为当前配置）发送一条测试消息（@all），返回是否成功。

    GUI 的「推送设置」用它验证地址是否可用：与正式告警走同一条发送路径
    （_post_wecom 会 @all），但内容是固定的测试文案，不含任何采集数据。
    """
    target = str(webhook if webhook is not None else get_webhook_url() or "").strip()
    if not target:
        return False
    return _post_wecom(target, _with_title(
        "【设备监控工具】告警推送测试：收到这条消息说明 webhook 可用。"))


def send_wecom_text(content):
    """推送企业微信群 text 消息（@all）；content 超长时按换行符边界拆成多条发送。

    未配置 webhook_url 时不启用推送（不发任何请求）。返回是否全部发送成功。
    """
    webhook = get_webhook_url()
    if not webhook:
        print("[告警推送] 未配置 webhook_url，消息推送未启用")
        return False

    # 超长拆分时每条都补固定标题；拆分预算已扣除标题占用，保证单条不超限
    parts = _split_with_title(content)
    if len(parts) > 1:
        print(f"[告警推送] 消息超出 {MAX_CONTENT_BYTES} 字节，"
              f"按换行符边界拆分为 {len(parts)} 条推送")
    ok = True
    for part in parts:
        if not _post_wecom(webhook, part):
            ok = False
    if ok:
        print(f"[告警推送] 企业微信推送成功（{len(parts)} 条）")
    return ok


def _load_notify_state():
    try:
        with open(NOTIFY_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_notify_state(state):
    try:
        os.makedirs(os.path.dirname(NOTIFY_STATE_FILE), exist_ok=True)
        with open(NOTIFY_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def take_mem_push_quota(ip):
    """占用一次指定设备的「内存越限」告警推送额度（按设备独立计数）。

    每台设备每天最多推送 mem_push_daily_limit 次（配置参数，默认 3、
    范围 1-10）、过日自动清零。额度在占用时即计数，当次推送失败不回退
    （避免企业微信异常时反复重试刷屏）。
    返回 True=额度可用（已占用一次），False=该设备今日额度已用完。
    """
    try:
        limit = get_mem_push_limit(load_config())
    except Exception:
        limit = get_mem_push_limit({})
    today = time.strftime("%Y-%m-%d")
    state = _load_notify_state()
    counts = state.get("mem_push_counts") or {} if state.get("date") == today else {}
    used = counts.get(ip, 0)
    if used >= limit:
        return False
    counts[ip] = used + 1
    state["date"] = today
    state["mem_push_counts"] = counts
    _save_notify_state(state)
    return True
