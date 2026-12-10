import os
import sys
import pathlib
import glob
from dotenv import load_dotenv

load_dotenv()


def get_products_to_extract():
    from utils.task_scope import current_task_products
    products = current_task_products()
    return list(products) if products is not None else list(PRODUCTS_TO_EXTRACT)

BASE_DIR = pathlib.Path(__file__).resolve().parent

# ── 浏览器 ───────────────────────────────────────────────────
HEADLESS = os.getenv("HEADLESS", "false").lower() == "true"
SLOW_MO  = int(os.getenv("SLOW_MO", "20"))
TIMEOUT  = int(os.getenv("TIMEOUT", "60000"))
ENABLE_SAVE_DATA = os.getenv("ENABLE_SAVE_DATA", "true").lower() == "true"

# 代理（用于 Azure 认证浏览器）
# 格式: socks5://user:pass@host:port  或  http://host:port
PROXY = os.getenv("PROXY", "").strip() or None

# VLESS 前置代理（国内无法直连 SOCKS5 时使用）
VLESS_PROXY = os.getenv("VLESS_PROXY", "").strip() or None

_PROXY_SCHEME_ALIASES = {
    "http": "http",
    "https": "https",
    "socks": "socks5",
    "socks4": "socks4",
    "socks4a": "socks4",
    "socks5": "socks5",
    "socks5h": "socks5",
}


def _is_valid_port(value: str) -> bool:
    return value.isdigit() and 1 <= int(value) <= 65535


def _is_valid_host(value: str) -> bool:
    if not value or any(ch in value for ch in " \t\r\n/?#@"):
        return False
    if value.startswith("[") and value.endswith("]"):
        return len(value) > 2
    return ":" not in value


def _split_host_port(hostport: str) -> tuple[str, str] | None:
    if hostport.startswith("["):
        end_idx = hostport.find("]")
        if end_idx == -1 or end_idx + 1 >= len(hostport) or hostport[end_idx + 1] != ":":
            return None
        host = hostport[: end_idx + 1]
        port = hostport[end_idx + 2 :]
        return (host, port) if _is_valid_host(host) and _is_valid_port(port) else None
    if ":" not in hostport:
        return None
    host, port = hostport.rsplit(":", 1)
    return (host, port) if _is_valid_host(host) and _is_valid_port(port) else None


def _build_proxy_url(scheme: str, host: str, port: str, user: str = "", pwd: str = "") -> str:
    from urllib.parse import quote, unquote

    if user or pwd:
        enc_user = quote(unquote(user), safe="")
        enc_pwd = quote(unquote(pwd), safe="")
        return f"{scheme}://{enc_user}:{enc_pwd}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


def _normalize_proxy_token(raw: str) -> str:
    """自动识别并标准化多种代理格式；无法识别的非法格式原样返回供上层校验拦截。"""
    import re

    token = raw.strip().strip("\"'")
    if not token:
        return ""

    # 处理空白分隔的单条代理（如 "1.2.3.4 8080 user pass" 或 "socks5 1.2.3.4:1080"）
    if re.search(r"\s", token):
        ws_parts = token.split()
        if ws_parts and ws_parts[0].lower() in _PROXY_SCHEME_ALIASES and len(ws_parts) >= 2:
            scheme = _PROXY_SCHEME_ALIASES[ws_parts[0].lower()]
            rest = ws_parts[1:]
            if len(rest) == 1:
                return _normalize_proxy_token(f"{scheme}://{rest[0]}")
            if len(rest) == 2 and _is_valid_host(rest[0]) and _is_valid_port(rest[1]):
                return _build_proxy_url(scheme, rest[0], rest[1])
            if len(rest) == 3 and _is_valid_host(rest[0]) and _is_valid_port(rest[1]):
                return _build_proxy_url(scheme, rest[0], rest[1], rest[2], "")
            if len(rest) == 4 and _is_valid_host(rest[0]) and _is_valid_port(rest[1]):
                return _build_proxy_url(scheme, rest[0], rest[1], rest[2], rest[3])
        elif len(ws_parts) == 2 and _is_valid_host(ws_parts[0]) and _is_valid_port(ws_parts[1]):
            return _build_proxy_url("http", ws_parts[0], ws_parts[1])
        elif len(ws_parts) == 4 and _is_valid_host(ws_parts[0]) and _is_valid_port(ws_parts[1]):
            return _build_proxy_url("http", ws_parts[0], ws_parts[1], ws_parts[2], ws_parts[3])
        elif len(ws_parts) == 4 and _is_valid_host(ws_parts[2]) and _is_valid_port(ws_parts[3]):
            return _build_proxy_url("http", ws_parts[2], ws_parts[3], ws_parts[0], ws_parts[1])
        return token

    scheme = "http"
    body = token

    scheme_match = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://(.*)$", token)
    if scheme_match:
        raw_scheme = scheme_match.group(1).lower()
        if raw_scheme not in _PROXY_SCHEME_ALIASES:
            return token  # 保留非代理协议（如 file://），交由校验器拒绝
        scheme = _PROXY_SCHEME_ALIASES[raw_scheme]
        body = scheme_match.group(2)
        if not body:
            return f"{scheme}://"
    else:
        # 兼容 "socks5:1.2.3.4:1080" 或 "http:1.2.3.4:8080:user:pass" 写法
        colon_scheme = re.match(r"^(https?|socks5h?|socks4a?|socks):([^/].*)$", token, re.IGNORECASE)
        if colon_scheme:
            scheme = _PROXY_SCHEME_ALIASES[colon_scheme.group(1).lower()]
            body = colon_scheme.group(2)

    # 1) 管道分隔: ip|port[|user|pass] 或 user|pass|ip|port
    if "|" in body:
        parts = body.split("|")
        if len(parts) == 2 and _is_valid_host(parts[0]) and _is_valid_port(parts[1]):
            return _build_proxy_url(scheme, parts[0], parts[1])
        if len(parts) == 4:
            if _is_valid_host(parts[0]) and _is_valid_port(parts[1]):
                return _build_proxy_url(scheme, parts[0], parts[1], parts[2], parts[3])
            if _is_valid_host(parts[2]) and _is_valid_port(parts[3]):
                return _build_proxy_url(scheme, parts[2], parts[3], parts[0], parts[1])

    # 2) 包含 @ 的认证格式: user:pass@host:port（按最后一个 @ 切分，兼容密码含 @/#/？）
    if "@" in body:
        auth_part, host_part = body.rsplit("@", 1)
        if host_part.endswith("/"):
            host_part = host_part[:-1]
        hp = _split_host_port(host_part)
        if hp:
            user, pwd = auth_part.split(":", 1) if ":" in auth_part else (auth_part, "")
            return _build_proxy_url(scheme, hp[0], hp[1], user, pwd)
        return f"{scheme}://{body}"

    # 3) 冒号分隔四段式: ip:port:user:pass 或 user:pass:ip:port（兼容密码含冒号/#/？）
    colon_parts = body.split(":", 3)
    if len(colon_parts) == 4:
        p0, p1, p2, p3 = colon_parts
        if _is_valid_host(p0) and _is_valid_port(p1):
            return _build_proxy_url(scheme, p0, p1, p2, p3)
        if _is_valid_host(p2) and _is_valid_port(p3):
            return _build_proxy_url(scheme, p2, p3, p0, p1)

    # 4) 仅允许末尾单个 "/"，若包含非空路径、查询串或片段则原样返回以供校验拒绝
    if body.endswith("/"):
        body = body[:-1]
    if any(ch in body for ch in ("/", "?", "#")):
        return f"{scheme}://{body}"

    # 5) 标准 host:port 或 [ipv6]:port
    hp = _split_host_port(body)
    if hp:
        return _build_proxy_url(scheme, hp[0], hp[1])

    return f"{scheme}://{body}" if scheme_match or "://" in token else f"http://{body}"


def _parse_json_proxy_list(text: str) -> list[str] | None:
    import json

    stripped = text.strip()
    if not (stripped.startswith("[") or stripped.startswith("{")):
        return None
    try:
        data = json.loads(stripped)
    except Exception:
        return None

    items = data if isinstance(data, list) else [data]
    results = []
    for entry in items:
        if isinstance(entry, str):
            norm = _normalize_proxy_token(entry)
            if norm:
                results.append(norm)
        elif isinstance(entry, dict):
            raw_scheme = str(entry.get("type") or entry.get("protocol") or entry.get("scheme") or "http").lower()
            scheme = _PROXY_SCHEME_ALIASES.get(raw_scheme, raw_scheme)
            host = str(entry.get("host") or entry.get("ip") or entry.get("server") or "").strip()
            port = str(entry.get("port") or "").strip()
            user = str(entry.get("username") or entry.get("user") or "").strip()
            pwd = str(entry.get("password") or entry.get("pass") or "").strip()
            if host and _is_valid_port(port):
                results.append(_build_proxy_url(scheme, host, port, user, pwd))
            elif host or port:
                results.append(f"{scheme}://{host}:{port}")
    return results


def parse_proxy_list(proxy_input: str | None) -> list[str]:
    """智能解析代理池文本，自动识别多种常见格式并标准化为代理 URL 列表。
    支持：
    - 标准 URL (http/https/socks4/socks4a/socks5/socks5h/socks，含认证、IPv6)
    - 无协议头 host:port、user:pass@host:port
    - 四段式 ip:port:user:pass、user:pass:ip:port、ip|port|user|pass、空格/制表符分隔
    - 协议前缀写法 (socks5:ip:port、socks5 ip port user pass)
    - JSON 数组/对象格式、带序号/注释行，以及换行/逗号/分号分隔
    """
    if not proxy_input or not isinstance(proxy_input, str):
        return []
    import re

    json_parsed = _parse_json_proxy_list(proxy_input)
    if json_parsed is not None:
        return json_parsed

    result = []
    # 先按换行、逗号、分号切分大块，保留行内空格以便识别 "ip port user pass" 格式
    for raw_chunk in re.split(r"[\r\n,;]+", proxy_input):
        chunk = raw_chunk.strip()
        if not chunk or chunk.startswith("#") or chunk.startswith("//"):
            continue
        # 去除行尾注释与列表序号前缀 (如 "1. ", "1) ", "- ")
        chunk = re.sub(r"\s+(?:#|//).*$", "", chunk).strip()
        chunk = re.sub(r"^(?:\d+[.)]\s+|-\s+)", "", chunk).strip()
        if not chunk:
            continue

        ws_tokens = chunk.split()
        # 如果一行包含多个独立代理（每个 token 都带冒号或 ://），则拆成多条
        if len(ws_tokens) > 1 and all(("://" in t or ":" in t or "|" in t) for t in ws_tokens):
            for t in ws_tokens:
                norm = _normalize_proxy_token(t)
                if norm:
                    result.append(norm)
        else:
            norm = _normalize_proxy_token(chunk)
            if norm:
                result.append(norm)
    return result

# ── Chromium 路径自动检测 ─────────────────────────────────────
def _find_dedicated_chromium() -> str | None:
    """专门检索 Playwright 的 Dedicated Chromium 浏览器实例（非系统自带的 Edge/Chrome）。"""
    home = pathlib.Path.home()
    search_bases = []
    pw_env = os.getenv("PLAYWRIGHT_BROWSERS_PATH")
    if pw_env:
        search_bases.append(pathlib.Path(pw_env))
    search_bases.append(BASE_DIR / "ms-playwright")
    
    if sys.platform == "win32":
        search_bases.append(home / "AppData" / "Local" / "ms-playwright")
        for base in search_bases:
            if not base.exists():
                continue
            pattern = str(base / "chromium-*" / "chrome-win*" / "chrome.exe")
            candidates = sorted(glob.glob(pattern), reverse=True)
            if candidates:
                return candidates[0]
    else:
        search_bases.extend([
            home / ".cache" / "ms-playwright",
            home / "Library" / "Caches" / "ms-playwright"
        ])
        for base in search_bases:
            if not base.exists():
                continue
            for pattern in [
                str(base / "chromium-*" / "chrome-linux*" / "chrome"),
                str(base / "chromium-*" / "chrome-mac" / "Chromium.app" / "Contents" / "MacOS" / "Chromium"),
            ]:
                candidates = sorted(glob.glob(pattern), reverse=True)
                if candidates:
                    return candidates[0]
    return None


def _find_chromium() -> str | None:
    dedicated = _find_dedicated_chromium()
    if dedicated:
        return dedicated

    home = pathlib.Path.home()
    if sys.platform == "win32":
        alt_paths = [
            # Google Chrome（只匹配 Google Chrome，绝不上退回系统的 Edge）
            home / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe",
            pathlib.Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            pathlib.Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ]
        for p in alt_paths:
            if p.exists():
                return str(p)
    else:
        for p in ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"]:
            if os.path.exists(p):
                return p
    return None


def get_chromium_path() -> str | None:
    env_path = os.getenv("CHROMIUM_PATH", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path
    return _find_chromium()


def ensure_chromium_installed() -> str | None:
    """自动检测 Playwright Chromium 浏览器，若未检测到则在后台秒级全自动补全下载。"""
    found = get_chromium_path()
    if found:
        return found

    print("[提示] 未检测到 Playwright Chromium 独立浏览器，正在启动全自动触发下载补全...")
    import subprocess
    target_dir = BASE_DIR / "ms-playwright"
    target_dir.mkdir(parents=True, exist_ok=True)
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(target_dir)

    try:
        if sys.platform != "win32":
            subprocess.run([sys.executable, "-m", "playwright", "install-deps", "chromium"], check=False)
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
        print("[OK] Playwright Chromium 浏览器全自动下载并补全成功！")
    except Exception as e:
        print(f"[警告] 自动下载 Chromium 过程中出现提示: {e}")

    return _find_chromium()


CHROMIUM_PATH = ensure_chromium_installed()


# ── Azure 相关 URL ────────────────────────────────────────────
# 第一步：直接打开 Azure for Students 学生认证入口
AZURE_SIGNUP_URL = "https://signup.azure.com/studentverification?offerType=1"
# Azure 登录后端直连入口（直接 302 毫秒级重定向至微软 OAuth 登录页）
AZURE_SIGNUP_LOGIN_URL = (
    "https://signup.azure.com/api/user/login"
    "?returnUrl=https%3A%2F%2Fsignup.azure.com%2Fstudentverification%3FofferType%3D1"
)

# 第二步：Azure Education Software 页面（提取 key）
# 注意：portal 是 SPA，# 后面是前端路由，需先加载 portal 再导航
AZURE_EDU_SOFTWARE_URL = (
    "https://portal.azure.com/#view/Microsoft_Azure_Education"
    "/EducationMenuBlade/~/software"
)

# ── 要提取 key 的产品列表（精确名称匹配）────────────────────
PRODUCTS_TO_EXTRACT = [
    "Visio Professional 2021",
    "Project Professional 2021 - DVD",
    "Project Professional 2019",
    "Windows Server 2025 Standard",
    "Windows Server 2022 Standard (updated July 2023)",
    "Windows Server 2019 Standard (updated Mar 2023)",
    "Windows Server 2025 Datacenter",
    "Windows Server 2022 Datacenter",
    "Windows Server 2019 Datacenter",
    "Windows 11 Education, version 25H2",
]

# ── 并发 ─────────────────────────────────────────────────────
CONCURRENCY = int(os.getenv("CONCURRENCY", "1"))

# ── 超时 ─────────────────────────────────────────────────────
PAGE_LOAD_TIMEOUT  = int(os.getenv("PAGE_LOAD_TIMEOUT", "45000"))   # 页面初始加载超时（优化至 45 秒，拒绝长死等）
ELEMENT_TIMEOUT    = int(os.getenv("ELEMENT_TIMEOUT", "25000"))     # 元素查找超时（优化至 25 秒）
PORTAL_WAIT        = int(os.getenv("PORTAL_WAIT", "45"))            # 等待 portal 加载最大秒数（设为 45 秒，配合 30 秒重载机制）

# ── 批次运行与自动重启 ─────────────────────────────────────────
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "0"))  # 批次大小（默认 0 表示不分批一次性连续跑完；若 >0 则按批次划分）
AUTO_RESTART_ON_BATCH = os.getenv("AUTO_RESTART_ON_BATCH", "false").lower() == "true"  # 批次完成自动强制重启（默认已关闭）
AUTO_RESTART_ON_COMPLETE = os.getenv("AUTO_RESTART_ON_COMPLETE", "false").lower() == "true"  # 全部完成自动强制重启（默认关闭，避免产生多余僵尸后台 Python 进程）

# ── 网络与代理重试 ─────────────────────────────────────────
NETWORK_PROXY_RETRIES = int(os.getenv("NETWORK_PROXY_RETRIES", "3"))  # 页面加载卡顿/代理中断/提Key失败时换代理重试的最大次数（默认 3 次，充分发挥代理池冗余）


