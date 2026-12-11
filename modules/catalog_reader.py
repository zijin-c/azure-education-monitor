"""Read and validate the Azure Education software catalog."""

import asyncio
from collections import Counter
import re
from urllib.parse import urlsplit

import monitor_config as mcfg


class InventoryError(RuntimeError):
    """The catalog is unavailable, incomplete, or linked to a different account."""


class SessionExpired(InventoryError):
    """Azure redirected the catalog browser back to Microsoft sign-in."""


def is_login_page(page):
    url = urlsplit(page.url)
    return url.scheme == "https" and url.hostname in {
        "login.microsoftonline.com", "login.microsoft.com", "login.live.com", "mysignins.microsoft.com",
    }


async def dump_dom(page, path):
    frames = []
    for frame in page.frames:
        frames.append(await frame.content())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n<!-- frame -->\n".join(frames), encoding="utf-8")


async def verify_account(page, email):
    labels = await page.locator('[aria-label*="Currently signed in as" i]:visible').evaluate_all(
        "elements => elements.map(element => element.getAttribute('aria-label'))"
    )
    pattern = re.compile(r"currently signed in as\s+([^,\s]+)", re.IGNORECASE)
    actual = {match.group(1).casefold() for label in labels if (match := pattern.search(label))}
    if actual != {email.casefold()}:
        raise InventoryError("无法核对 Azure 会话的账号邮箱，请确认导入的会话与该账号一致。")

_CATALOG_JS = r"""
(movement) => {
    const visible = el => el.getClientRects().length > 0 &&
        getComputedStyle(el).visibility === 'visible' && !el.closest('[aria-hidden="true"]');
    const grids = [...document.querySelectorAll('[role="grid"][aria-label="Products"], [role="grid"][aria-label="产品"]')];
    const tile = '.ext-tile-list-auto-fit-title';
    const views = [
        ...grids.filter(visible).map(grid => ({el: grid, grid, source: 'grid'})),
        ...[...document.querySelectorAll('.fxc-gallery-wrap')].filter(visible)
            .filter(el => el.querySelector(tile))
            .map(el => {
                const scope = el.closest('.fxs-blade') || document;
                const grid = grids.find(g => scope.contains(g) && Number(g.getAttribute('aria-rowcount')) > 0);
                return {el, grid, source: 'tiles'};
            }),
    ];
    if (movement) {
        const view = views[movement.index];
        if (!view) return false;
        const scope = view.el.closest('.fxs-blade');
        const candidates = [view.el, ...view.el.querySelectorAll('div')];
        for (let el = view.el.parentElement; el && el !== scope && el !== document.body; el = el.parentElement) {
            candidates.push(el);
        }
        const scroller = candidates.find(el => visible(el) && el.clientHeight >= 60 &&
            el.scrollHeight - el.clientHeight > 2 && /auto|scroll/.test(getComputedStyle(el).overflowY));
        if (!scroller) return false;
        const previous = scroller.scrollTop;
        if (movement.reset) scroller.scrollTop = 0;
        else scroller.scrollTop += Math.floor(scroller.clientHeight * 0.75);
        return scroller.scrollTop !== previous;
    }
    return views.map(({el, grid, source}) => {
        const scope = el.closest('.fxs-blade') || el;
        const total = grid?.getAttribute('aria-rowcount');
        const search = [...scope.querySelectorAll('input')].some(i => visible(i) && i.value.trim() &&
            (i.type === 'search' || /search|filter|搜索|筛选/i.test(i.getAttribute('placeholder') || '')));
        const rows = source === 'grid'
            ? [...el.querySelectorAll('[role="row"]')].filter(visible)
                .map(row => row.querySelector('[role="gridcell"]')).filter(Boolean)
            : [...el.querySelectorAll(tile)].filter(visible);
        return {
            names: rows.map(cell => cell.innerText.trim()),
            total: /^[0-9]+$/.test(total ?? '') ? Number(total) : null,
            source,
            blocked: search || Boolean(el.closest('[aria-busy="true"]')),
        };
    });
}
"""


async def collect_products(page, *, timeout: float = 30) -> list[dict]:
    """Accept a catalog once two consecutive reads match the portal count."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    previous = None
    partial = None
    accumulated = {}
    login_since = None
    while True:
        if is_login_page(page):
            now = loop.time()
            if login_since is not None and now - login_since >= 5:
                raise SessionExpired
            login_since = now if login_since is None else login_since
        else:
            login_since = None
        complete = []
        incomplete = []
        last_count = 0
        expected = 0
        for frame in page.frames:
            try:
                views = await frame.evaluate(_CATALOG_JS)
            except Exception:
                continue
            for index, view in enumerate(views):
                names = [mcfg.pretty_name(name) for name in view["names"]]
                total = view["total"] or 0
                expected = max(expected, total)
                last_count = max(last_count, len(names))
                if view["blocked"] or not total or not names or not all(names):
                    continue
                products = {}
                for name in names:
                    normalized = mcfg.normalize_product_name(name)
                    products[normalized] = {
                        "name": name,
                        "normalized": normalized,
                        **mcfg.classify_product(name),
                        "source": view["source"],
                    }
                if len(products) == total:
                    complete.append(products)
                elif len(names) < total:
                    incomplete.append((frame, index, view["source"], total, products))

        if complete and len(complete[0]) == expected and all(
            candidate.keys() == complete[0].keys() for candidate in complete
        ):
            products = complete[0]
            signature = frozenset(products)
            if previous == signature:
                return sorted(products.values(), key=lambda product: (product["category"], product["normalized"]))
            previous = signature
        else:
            if not complete and len(incomplete) == 1 and incomplete[0][3] == expected:
                frame, index, source, total, chunk = incomplete[0]
                key = (frame, index, source, total)
                if key != partial:
                    partial = key
                    accumulated = {}
                    if await frame.evaluate(_CATALOG_JS, {"index": index, "reset": True}):
                        await asyncio.sleep(0.5)
                        continue
                accumulated.update(chunk)
                if len(accumulated) == total:
                    signature = frozenset(accumulated)
                    if previous == signature:
                        return sorted(accumulated.values(), key=lambda product: (product["category"], product["normalized"]))
                    previous = signature
                    accumulated = {}
                    await frame.evaluate(_CATALOG_JS, {"index": index, "reset": True})
                elif len(accumulated) > total:
                    previous = None
                    accumulated = {}
                    await frame.evaluate(_CATALOG_JS, {"index": index, "reset": True})
                else:
                    await frame.evaluate(_CATALOG_JS, {"index": index})
            else:
                partial = None
                accumulated = {}
                previous = None

        if loop.time() >= deadline:
            count = expected or "未显示"
            raise InventoryError(f"无法确认软件目录完整（门户总数 {count}，读到 {last_count} 行）")
        await asyncio.sleep(0.5)


def summarize_products(products: list[dict]) -> dict:
    by_bucket = Counter(product["bucket"] for product in products)
    by_category = Counter(product["category"] for product in products)
    return {
        "total": len(products),
        "by_bucket": dict(sorted(by_bucket.items())),
        "by_category": dict(sorted(by_category.items())),
        "bucket_labels": {bucket: mcfg.build_bucket_label(bucket) for bucket in by_bucket},
    }
