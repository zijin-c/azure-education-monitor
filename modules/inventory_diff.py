"""
快照差异引擎
============
把「上一次盘点」和「这一次盘点」比出人话结论：多了什么、少了什么、哪一类数量变了、
哪些产品的 key 从可查看变成不可查看（这就是微软政策调整的信号）。
"""

from __future__ import annotations

import monitor_config as mcfg

_KEY_ELIGIBLE = getattr(mcfg, "KEY_ELIGIBLE_CATEGORIES", {"windows-server", "windows-client"})


def _index(products: list[dict]) -> dict[str, dict]:
    out = {}
    for p in products or []:
        norm = p.get("normalized") or mcfg.normalize_product_name(p.get("name", ""))
        if norm:
            out[norm] = p
    return out


def _brief(p: dict) -> dict:
    return {
        "name": p.get("name", ""),
        "normalized": p.get("normalized", ""),
        "category": p.get("category", "other"),
        "bucket": p.get("bucket", "other"),
        "bucket_label": mcfg.build_bucket_label(p.get("bucket", "other")),
        "key_state": p.get("key_state", "unknown"),
    }


def guess_account_type(products: list[dict]) -> str:
    """按出现的产品类型推断账号形态：纯 Server 类 / 带单组件类。"""
    cats = {p.get("category") for p in products or []}
    if cats & {"visio", "project", "windows-client", "office"}:
        return "with-components"
    return "server-only"


def diff_snapshots(prev: dict | None, cur: dict) -> dict:
    cur_products = cur.get("products") or []
    cur_idx = _index(cur_products)
    cur_total = len(cur_idx)

    if not prev:
        return {
            "first_run": True,
            "has_changes": False,
            "severity": "info",
            "total_prev": 0,
            "total_cur": cur_total,
            "total_delta": cur_total,
            "added": [_brief(p) for p in cur_products],
            "removed": [],
            "key_lost": [],
            "key_gained": [],
            "bucket_changes": [],
            "notes": ["首次盘点，已建立基线；下次运行起开始比对变动。"],
            "headline": f"建立基线：{cur_total} 个产品条目",
        }

    prev_products = prev.get("products") or []
    prev_idx = _index(prev_products)
    prev_total = len(prev_idx)

    added = [_brief(cur_idx[k]) for k in cur_idx if k not in prev_idx]
    removed = [_brief(prev_idx[k]) for k in prev_idx if k not in cur_idx]

    key_lost, key_gained, key_flip_notes = [], [], []
    for norm, p in cur_idx.items():
        old = prev_idx.get(norm)
        if not old:
            continue
        old_state = old.get("key_state", "unknown")
        new_state = p.get("key_state", "unknown")
        if old_state == new_state:
            continue
        if old_state == "available" and new_state == "unavailable":
            key_lost.append(_brief(p))
        elif old_state == "unavailable" and new_state == "available":
            key_gained.append(_brief(p))
        elif new_state != "unknown" and old_state != "unknown":
            key_flip_notes.append(f"{p.get('name')}: key 状态 {old_state} → {new_state}")

    prev_bucket = (prev.get("summary") or {}).get("by_bucket") or {}
    cur_bucket = (cur.get("summary") or {}).get("by_bucket") or {}
    bucket_changes = []
    for bucket in sorted(set(prev_bucket) | set(cur_bucket)):
        before = int(prev_bucket.get(bucket, 0))
        after = int(cur_bucket.get(bucket, 0))
        if before != after:
            bucket_changes.append({
                "bucket": bucket,
                "label": mcfg.build_bucket_label(bucket),
                "prev": before,
                "cur": after,
                "delta": after - before,
            })

    total_delta = cur_total - prev_total
    has_changes = bool(added or removed or key_lost or key_gained or bucket_changes)

    notes = list(key_flip_notes)
    signals = cur.get("signals") or {}
    if signals.get("terms_required"):
        notes.append("本次登录卡在条款页，采集结果可能不完整。")
    if signals.get("ready_timeout"):
        notes.append("页面列表就绪超时，采集结果可能不完整，建议人工核对。")
    if signals.get("empty_list"):
        notes.append("本次读到的软件目录为空，请确认账号授权状态。")
    if signals.get("type_mismatch"):
        notes.append(signals["type_mismatch"])
    if cur.get("account_type_guess") == "server-only" and any(
        b["bucket"].startswith(("visio", "project", "windows-client")) for b in bucket_changes
    ):
        notes.append("该账号历史上属纯 Server 类，却出现了单组件条目变动，值得重点核对。")
    if total_delta < 0 and not removed:
        notes.append("总数下降但没有具体消失条目，可能是解析漏行（建议加 --dump-dom 复核）。")

    severity = "info"
    if removed or key_lost or total_delta < 0:
        severity = "critical"
    elif added or key_gained or bucket_changes:
        severity = "warn"

    parts = []
    if added:
        parts.append(f"新增 {len(added)}")
    if removed:
        parts.append(f"消失 {len(removed)}")
    if key_lost:
        parts.append(f"key 失效 {len(key_lost)}")
    if key_gained:
        parts.append(f"key 恢复 {len(key_gained)}")
    if total_delta and not (added or removed):
        parts.append(f"总数 {total_delta:+d}")
    headline = "、".join(parts) if parts else "与上次一致"

    return {
        "first_run": False,
        "has_changes": has_changes,
        "severity": severity,
        "total_prev": prev_total,
        "total_cur": cur_total,
        "total_delta": total_delta,
        "added": added,
        "removed": removed,
        "key_lost": key_lost,
        "key_gained": key_gained,
        "bucket_changes": bucket_changes,
        "notes": notes,
        "headline": headline,
    }


# ══════════════════════════════════════════════════════════════
# 文案
# ══════════════════════════════════════════════════════════════
_SEVERITY_ICON = {"critical": "🔴", "warn": "🟡", "info": "🔵"}
_SEVERITY_LABEL = {"critical": "关键变动", "warn": "有变动", "info": "信息"}


def format_markdown(account: str, label: str, cur: dict, diff: dict) -> str:
    """告警正文（Markdown，企业微信/钉钉/Slack/邮件都吃这套）。"""
    icon = _SEVERITY_ICON.get(diff["severity"], "🔵")
    lines = [
        f"{icon} **Azure 软件目录变动 · {_SEVERITY_LABEL.get(diff['severity'], '')}**",
        f"- 账号：`{account}`" + (f"（{label}）" if label else ""),
        f"- 结论：{diff['headline']}",
        f"- 产品条目：{diff['total_prev']} → {diff['total_cur']}（{diff['total_delta']:+d}）",
        f"- 采集时间：{cur.get('captured_at', '')}",
    ]

    summary = cur.get("summary") or {}
    if summary.get("key_candidates") is not None:
        lines.append(f"- key 候选条目：{summary.get('key_candidates')}")
    states = summary.get("key_states") or {}
    if sum(states.values()):
        lines.append(
            f"- key 状态：可查看 {states.get('available', 0)} / 不可用 {states.get('unavailable', 0)}"
            f" / 未探测 {states.get('unknown', 0)}"
        )
    if summary.get("by_bucket"):
        lines.append("- 类型分布：")
        for bucket, count in summary["by_bucket"].items():
            lines.append(f"  - {mcfg.build_bucket_label(bucket)}：{count}")

    if diff.get("added"):
        lines.append("- ➕ 新增条目：")
        for p in diff["added"]:
            lines.append(f"  - {p['name']}  `[{p['bucket_label']}]`")
    if diff.get("removed"):
        lines.append("- ➖ 消失条目：")
        for p in diff["removed"]:
            lines.append(f"  - {p['name']}  `[{p['bucket_label']}]`")
    if diff.get("key_lost"):
        lines.append("- ⛔ key 变为不可用：")
        for p in diff["key_lost"]:
            lines.append(f"  - {p['name']}")
    if diff.get("key_gained"):
        lines.append("- 🔓 key 恢复可用：")
        for p in diff["key_gained"]:
            lines.append(f"  - {p['name']}")
    if diff.get("bucket_changes"):
        lines.append("- 📊 类型数量变化：")
        for b in diff["bucket_changes"]:
            lines.append(f"  - {b['label']}：{b['prev']} → {b['cur']}（{b['delta']:+d}）")
    if diff.get("notes"):
        lines.append("- 📝 备注：")
        for n in diff["notes"]:
            lines.append(f"  - {n}")

    return "\n".join(lines)


def format_console(account: str, label: str, cur: dict, diff: dict) -> str:
    """终端版：短、可扫。"""
    icon = _SEVERITY_ICON.get(diff["severity"], "🔵")
    rows = [f"{icon} [{account}{'/' + label if label else ''}] {diff['headline']}"
            f"  ({diff['total_prev']}→{diff['total_cur']})"]
    for p in diff.get("added") or []:
        rows.append(f"    + {p['name']}")
    for p in diff.get("removed") or []:
        rows.append(f"    - {p['name']}")
    for p in diff.get("key_lost") or []:
        rows.append(f"    ⛔ key 不可用: {p['name']}")
    for p in diff.get("key_gained") or []:
        rows.append(f"    🔓 key 恢复: {p['name']}")
    for b in diff.get("bucket_changes") or []:
        rows.append(f"    ~ {b['label']}: {b['prev']} → {b['cur']}")
    for n in diff.get("notes") or []:
        rows.append(f"    ! {n}")
    return "\n".join(rows)


def format_full_table(cur: dict) -> str:
    """完整清单（用于报告和终端明细）。"""
    products = cur.get("products") or []
    if not products:
        return "（未采集到任何产品条目）"
    lines = ["类型                              产品条目", "-" * 78]
    for p in products:
        lines.append(f"{mcfg.build_bucket_label(p['bucket']):<32} {p['name']}")
    return "\n".join(lines)
