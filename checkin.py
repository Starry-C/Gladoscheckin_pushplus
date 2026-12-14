# -*- coding: utf-8 -*-
"""
GLaDOS 只读签到状态检查
安全规则：
1. 只向 GLaDOS API 发送 GET 请求。
2. 不获取 challenge，不计算 proof，不调用签到提交接口。
3. 未发现签到记录时只通知，不补签。
4. 状态无法确认时停止并通知，不尝试签到。
5. Server酱通知使用独立服务地址，不属于 GLaDOS 签到请求。
"""

import os
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DOMAINS = [
    "glados.cloud",
    "glados.network",
    "glados.rocks",
    "glados.one",
    "glados.space",
    "glados.vip",
    "glados-facility.com",
]
LOCAL_TZ = ZoneInfo("Asia/Shanghai")

USER_AGENT = os.getenv("GLADOS_USER_AGENT", "").strip() or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

def get_cookie():
    cookie = (
        os.environ.get("GLADOS_COOKIE", "").strip()
        or os.environ.get("GLADOS_COOKIES", "").strip()
        or os.environ.get("COOKIES", "").strip()
    )
    if not cookie:
        print("❌ 没有读取到 Cookie Secret")
    return cookie

def build_session():
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=1,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

SESSION = build_session()

def get_json(domain, path, cookie):
    # 安全闸门：此函数只允许 GET，不提供 POST 参数或分支。
    if not path.startswith("/api/user/"):
        raise ValueError("拒绝访问非用户查询接口")
    url = f"https://{domain}{path}"
    headers = {
        "Cookie": cookie,
        "Origin": f"https://{domain}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        response = SESSION.get(url, headers=headers, timeout=25)
        print(f"[{domain}] GET {path} -> HTTP {response.status_code}")
        if response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except (requests.RequestException, ValueError) as exc:
        print(f"[{domain}] 查询异常：{type(exc).__name__}")
        return None

def find_valid_domain(cookie):
    print("🔍 检查 GLaDOS 登录状态")
    for domain in DOMAINS:
        result = get_json(domain, "/api/user/status", cookie)
        data = result.get("data") if isinstance(result, dict) else None
        if (
            isinstance(result, dict)
            and result.get("code") == 0
            and isinstance(data, dict)
            and data.get("email")
        ):
            print(f"✅ 登录状态有效，识别域名：{domain}")
            print(f"会员剩余：{data.get('leftDays', '未知')} 天")
            return domain
    return None

def parse_local_date(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 10**12:
                number /= 1000.0
            return datetime.fromtimestamp(number, tz=timezone.utc).astimezone(LOCAL_TZ).date()
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d{10,13}", text):
            number = float(text)
            if len(text) >= 13:
                number /= 1000.0
            return datetime.fromtimestamp(number, tz=timezone.utc).astimezone(LOCAL_TZ).date()
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=LOCAL_TZ)
        else:
            parsed = parsed.astimezone(LOCAL_TZ)
        return parsed.date()
    except (ValueError, TypeError, OverflowError, OSError):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(str(value).strip(), fmt).date()
            except ValueError:
                pass
    return None

def inspect_today(domain, cookie):
    result = get_json(domain, "/api/user/points", cookie)
    if not isinstance(result, dict) or result.get("code") not in (0, None):
        return "unknown", "积分流水接口不可用或返回异常"

    history = result.get("history")
    if not isinstance(history, list) or not history:
        return "unknown", "积分流水为空或格式异常，无法可靠判断"

    today = datetime.now(LOCAL_TZ).date()
    unparsed = []
    for item in history:
        if not isinstance(item, dict):
            continue
        business = str(item.get("business", "")).strip().lower()
        if business not in ("system:checkin", "system_checkin", "checkin"):
            continue
        raw_time = item.get(
            "time",
            item.get("createdAt", item.get("created_at", item.get("timestamp")))
        )
        entry_date = parse_local_date(raw_time)
        if entry_date == today:
            return "already", f"积分流水中发现今天的签到记录：{raw_time}"
        if entry_date is None:
            unparsed.append(item)

    if unparsed:
        return "unknown", "发现签到流水但无法识别日期，不能排除今天已签到"

    return "not_found", f"已检查 {len(history)} 条积分流水，未发现今天的签到记录"

def notify(title, content):
    sendkey = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    if not sendkey:
        print("ℹ️ 未配置 SERVERCHAN_SENDKEY，跳过推送")
        return

    if sendkey.startswith("sctp"):
        match = re.match(r"^sctp(\d+)t", sendkey)
        if not match:
            print("❌ Server酱 SendKey 格式不正确")
            return
        url = f"https://{match.group(1)}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"

    # 这是 Server酱通知，不是向 GLaDOS 提交签到。
    try:
        response = requests.post(
            url, data={"title": title, "desp": content}, timeout=20
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.ok and str(data.get("code")) == "0":
            print("✅ Server酱推送成功")
        else:
            print("⚠️ Server酱未确认推送成功")
    except requests.RequestException as exc:
        print(f"⚠️ Server酱推送异常：{type(exc).__name__}")

def main():
    cookie = get_cookie()
    if not cookie:
        notify("GLaDOS检查：Cookie缺失", "没有读取到 Cookie Secret，本次未访问 GLaDOS。")
        return 1

    domain = find_valid_domain(cookie)
    if not domain:
        message = "未能验证 Cookie 登录状态。本次没有执行签到，请检查账号登录状态和 Cookie。"
        print("❌ " + message)
        notify("GLaDOS检查：登录状态异常", message)
        return 1

    state, detail = inspect_today(domain, cookie)
    print(f"🔎 今日签到检查：{detail}")

    if state == "already":
        notify("GLaDOS检查：今日已签到", detail + "\n本程序只进行查询，没有提交签到。")
        return 0

    if state == "not_found":
        message = detail + "\n目前未发现今日签到记录。按照安全设置，本程序不会自动补签，请手动打开官网核实。"
        notify("GLaDOS检查：未发现今日签到记录", message)
        return 0

    message = detail + "\n无法确认今日签到状态。为避免扣分或重复操作，本程序不会提交签到。"
    notify("GLaDOS检查：状态无法确认", message)
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
