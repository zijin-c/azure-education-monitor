"""
Key 清单监测专用配置
====================
与 `config.py`（提 Key 流程）解耦：这里只放「盘点 / 快照 / 差异 / 告警」需要的东西，
不改动 config.py 的任何原有行为，提 Key 那条老路照旧能跑。

监测目标（业务口径）：
    只统计「微软 Azure Education Software 页面当前提供哪些产品条目、各属什么类型、共多少个」，
    不点 View Key、不读取密钥值。产品条目的增删与类型变化，就是微软教育授权政策调整的直接体现。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SNAPSHOT_SCHEMA = 3

# ── 数据落盘位置（全部在本目录内，不碰主项目）──────────────────
INVENTORY_DIR = BASE_DIR / "data" / "inventory"
SNAPSHOT_DIR = INVENTORY_DIR / "snapshots"
STATE_DIR = INVENTORY_DIR / "state"
DOM_DUMP_DIR = INVENTORY_DIR / "dom"
EVENTS_FILE = INVENTORY_DIR / "events.jsonl"
REPORT_DIR = BASE_DIR / "results"
DATA_DIR = BASE_DIR / "data"

# ── 盘点行为 ──────────────────────────────────────────────────
MAX_PAGES = int(os.getenv("MONITOR_MAX_PAGES", "30"))
PAGE_DELAY = float(os.getenv("MONITOR_PAGE_DELAY", "0.45"))
SCAN_ROUNDS = int(os.getenv("MONITOR_SCAN_ROUNDS", "3"))
KEY_PROBE_DELAY = float(os.getenv("MONITOR_KEY_PROBE_DELAY", "1.2"))

# 页面上出现这些文案 → 说明还没接受教育软件条款
TERMS_HINTS = (
    "accept the terms here",
    "please accept the terms",
    "couldn't confirm you have accepted",
    "could not confirm you have accepted",
    "terms acceptance",
    "接受条款",
    "请在此处接受条款",
)

# 页面/接口级风控
RISK_HINTS = (
    "unable to validate your access",
    "detecting a problem with your account",
    "sorry but our systems",
    "无法验证您的访问权限",
    "无法验证你的访问权限",
    "检测到您的帐户存在问题",
    "检测到你的帐户存在问题",
)

# 账号没有教育软件授权
NO_SOFTWARE_HINTS = (
    "no software available",
    "no packages available",
    "no software packages",
    "you do not have access to software",
    "无可用软件",
    "没有可用的软件",
    "无软件授权",
)

# 尚未开通学生资格
SIGNUP_HINTS = (
    "sign up for azure for students",
    "sign up now",
    "立即注册",
)

# 这些文本不是产品名（表头 / 按钮 / 菜单 / 提示）
ROW_NOISE = {
    "product", "product name", "name", "products", "software", "description",
    "type", "category", "status", "key", "product key", "view key", "get key",
    "actions", "details", "download", "downloads", "learning", "roles",
    "overview", "education", "need help?", "help", "feedback", "filter",
    "search", "showing", "of", "next", "previous", "page", "loading",
    "product type", "operating system", "architecture", "language", "version",
    "产品", "产品名称", "名称", "软件", "类型", "状态", "密钥", "产品密钥",
    "查看密钥", "获取密钥", "操作", "详情", "下载", "教育", "搜索", "筛选",
    "下一页", "上一页", "第", "页", "共",
}

# 命中即视为「该行有可查看的 key」
KEY_POSITIVE_RE = re.compile(
    r"view\s*key|view\s*product\s*key|get\s*key|generate\s*key|claim\s*key|reveal\s*key"
    r"|查看密钥|查看产品密钥|获取密钥|生成密钥",
    re.IGNORECASE,
)
# 命中即视为「该行明确无 key / 不可用」
KEY_NEGATIVE_RE = re.compile(
    r"not\s*available|unavailable|no\s*key|not\s*eligible|expired|revoked"
    r"|不可用|无密钥|已过期|已撤销|不符合资格",
    re.IGNORECASE,
)

# 页面顶部「可用 key 数」之类的提示（有就顺手记下来，没有不影响结论）
PORTAL_KEY_COUNT_RE = re.compile(
    r"(\d{1,4})\s*(?:product\s*)?keys?\s*(?:are\s*)?(?:available|remaining)"
    r"|可用(?:的)?(?:产品)?密钥[：:\s]*(\d{1,4})",
    re.IGNORECASE,
)

# ── 产品分类规则 ──────────────────────────────────────────────
# 顺序敏感：越具体的规则越靠前。第三条用于兜住所有 Server 变体。
PRODUCT_RULES: list[tuple[str, str, str]] = [
    (r"\bwindows\s+server\s+(?P<year>20\d{2})\s+azure\s+edition\b", "windows-server", "azure-edition"),
    (r"\bwindows\s+server\s+(?P<year>20\d{2})\s+(?P<edition>datacenter)\b", "windows-server", "datacenter"),
    (r"\bwindows\s+server\s+(?P<year>20\d{2})\s+(?P<edition>standard)\b", "windows-server", "standard"),
    (r"\bwindows\s+server\s+(?P<year>20\d{2})\s+(?P<edition>essentials)\b", "windows-server", "essentials"),
    (r"\bhyper-?v\s+server\b", "windows-server", "hyper-v"),
    (r"\bwindows\s+server\b", "windows-server", ""),
    (r"\bwindows\s+(?P<ver>11|10)\s+(?P<edition>pro\s+education|education|enterprise|professional)\b",
     "windows-client", "education"),
    (r"\bwindows\s+(?P<ver>11|10)\b", "windows-client", ""),
    (r"\bvisio\s+(?:professional|standard|plan)\b", "visio", ""),
    (r"\bvisio\b", "visio", ""),
    (r"\bproject\s+(?:professional|standard|plan)\b", "project", ""),
    (r"\bproject\b", "project", ""),
    (r"\bsql\s+server\b", "sql-server", ""),
    (r"\bsystem\s+center\b", "system-center", ""),
    (r"\bvisual\s+studio\b", "visual-studio", ""),
    (r"\bmachine\s+learning\s+server\b|\br\s+server\b", "machine-learning", ""),
    (r"\bskype\s+for\s+business\b", "skype", ""),
    (r"\bexchange\s+server\b|\bexchange\b", "exchange", ""),
    (r"\boffice\b|\bmicrosoft\s*365\b|\bm365\b", "office", ""),
    (r"\bwindows\s+server\s+remote\s+desktop\b", "windows-server", "rds"),
]

CATEGORY_LABELS = {
    "windows-server": "Windows Server",
    "windows-client": "Windows 客户端",
    "visio": "Visio",
    "project": "Project",
    "sql-server": "SQL Server",
    "system-center": "System Center",
    "visual-studio": "Visual Studio",
    "machine-learning": "ML / R Server",
    "skype": "Skype for Business",
    "exchange": "Exchange",
    "office": "Office / M365",
    "other": "其它",
}

# 历史上真正会发 product key 的类别（不探测时的「key 候选」口径）
KEY_ELIGIBLE_CATEGORIES = {"windows-server", "windows-client", "visio", "project", "office"}

# 单独出现就是噪声的词（某行第一格为空时会误抓到旁列）
GENERIC_NAMES = {
    "windows", "server", "software", "products", "product", "office", "microsoft",
    "sql server", "operating system", "system", "tools", "english", "64 bit",
    "32 bit", "windows server", "windows 11", "windows 10", "misc", "other",
}

# ── 已知基线清单（只用于报告脚注，不作为数据源）────────────────
KNOWN_BASELINE_SERVER_ONLY = [
    "Windows Server 2025 Standard",
    "Windows Server 2022 Standard (updated July 2023)",
    "Windows Server 2019 Standard (updated Mar 2023)",
    "Windows Server 2025 Datacenter",
    "Windows Server 2022 Datacenter",
    "Windows Server 2019 Datacenter",
]

KNOWN_BASELINE_WITH_COMPONENTS = KNOWN_BASELINE_SERVER_ONLY + [
    "Visio Professional 2021",
    "Project Professional 2021 - DVD",
    "Project Professional 2019",
    "Windows 11 Education, version 25H2",
]

ACCOUNT_TYPE_LABELS = {
    "server-only": "纯 Server 类",
    "with-components": "带单组件类",
    "auto": "自动判定",
}


# ── 工具函数 ─────────────────────────────────────────────────
_NAME_CLEAN_RE = re.compile(r"[\u00a0\u200b\u200c\u200d\ufeff]+")
_SPACE_RE = re.compile(r"\s+")


def normalize_product_name(name: str) -> str:
    """把产品名压成稳定比对键：去不可见字符、折叠空白、去尾部标点、统一小写。"""
    if not name:
        return ""
    text = _NAME_CLEAN_RE.sub(" ", str(name))
    text = _SPACE_RE.sub(" ", text).strip()
    text = text.strip(" \t\r\n·•-–—|,;:：，。、")
    return text.lower()


def pretty_name(name: str) -> str:
    """展示用：折叠空白、规整全角括号、去尾部噪声。"""
    if not name:
        return ""
    text = _NAME_CLEAN_RE.sub(" ", str(name))
    text = _SPACE_RE.sub(" ", text).strip()
    text = text.replace("（", "(").replace("）", ")").replace("，", ", ")
    return text.strip(" \t\r\n|·•-–—,;:")


def classify_product(name: str) -> dict:
    """给产品名打上 category / subtype / bucket，用于按类型统计数量。"""
    low = normalize_product_name(name)
    category = "other"
    for pattern, cat, _sub in PRODUCT_RULES:
        if re.search(pattern, low):
            category = cat
            break

    subtype = ""
    if category == "windows-server":
        # 版本维度是政策调整最常动的地方（Standard / Datacenter / Azure Edition），单独统计
        for token, sub in (
            ("azure edition", "azure-edition"),
            ("hyper-v", "hyper-v"),
            ("datacenter", "datacenter"),
            ("standard", "standard"),
            ("essentials", "essentials"),
        ):
            if token in low:
                subtype = sub
                break

    bucket = f"{category}:{subtype}" if subtype else category
    return {
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, CATEGORY_LABELS["other"]),
        "subtype": subtype,
        "bucket": bucket,
    }


def build_bucket_label(bucket: str) -> str:
    """`windows-server:datacenter` → `Windows Server / Datacenter`。"""
    if not bucket:
        return "未分类"
    cat, _, sub = bucket.partition(":")
    label = CATEGORY_LABELS.get(cat, cat)
    if sub:
        return f"{label} / {sub.replace('-', ' ').title()}"
    return label


def is_noise_row(text: str) -> bool:
    """判断一段文本是否是表头/按钮/菜单而不是产品名。"""
    low = normalize_product_name(text)
    if not low:
        return True
    if low in ROW_NOISE:
        return True
    if len(low) < 3 or len(low) > 160:
        return True
    if re.fullmatch(r"[\d\s\W_]+", low):
        return True
    return False


# ── 通知配置 ─────────────────────────────────────────────────
DEFAULT_NOTIFY_PATH = BASE_DIR / "notify.json"


def load_notify_config(path: str | os.PathLike | None = None) -> dict:
    """读取通知配置；文件不存在时返回空配置（只走控制台 + 文件）。"""
    target = Path(path) if path else DEFAULT_NOTIFY_PATH
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ensure_dirs() -> None:
    for d in (INVENTORY_DIR, SNAPSHOT_DIR, STATE_DIR, DOM_DUMP_DIR, REPORT_DIR):
        d.mkdir(parents=True, exist_ok=True)
