"""
WooCommerce -> JwelLog sync.

Products that are PUBLISHED in WooCommerce and have a SKU are created in JwelLog.

Rules (kept deliberately conservative, because this writes into your JwelLog):
  - Matching is by SKU. A SKU that already exists in JwelLog is never touched.
  - Products that came FROM JwelLog (they carry the 'jewlog_id' meta) are skipped.
  - Only simple products, only with a SKU and a price above zero.
  - STOCK IS NOT SENT. JwelLog's API ignores stock on create and on update (tested),
    so new products arrive in JwelLog with stock 0: enter opening stock in JwelLog.
  - Images are not sent (the API only stores a file name).

DRY_RUN=true (default) only prints what it would do.
QUIET=true prints totals only (no SKUs, names or prices) - used for public GitHub logs.

Env vars: JEWLOG_USER, JEWLOG_PASS, WC_KEY, WC_SECRET   (WC key needs Read/Write)
Optional: DRY_RUN, QUIET, JEWLOG_BASE, WP_SITE,
          JEWLOG_UNIT_ID (1136 = Pieces), JEWLOG_CATEGORY_ID (13637 = ARTIFICIAL),
          JEWLOG_TAX_ID (1444 = GST, empty for none), JEWLOG_MIN_GAP
"""
import html
import os
import re
import sys
import time

import requests

JEWLOG_BASE = os.getenv("JEWLOG_BASE", "https://jwellog.com")
WP_SITE = os.getenv("WP_SITE", "https://parnijewellers.com")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
QUIET = os.getenv("QUIET", "false").lower() == "true"

UNIT_ID = int(os.getenv("JEWLOG_UNIT_ID", "1136"))
CATEGORY_ID = int(os.getenv("JEWLOG_CATEGORY_ID", "13637"))
TAX_ID = os.getenv("JEWLOG_TAX_ID", "1444").strip()
MIN_GAP = float(os.getenv("JEWLOG_MIN_GAP", "1.2"))   # seconds between JwelLog calls

WC_API = f"{WP_SITE}/wp-json/wc/v3"
WC_AUTH = (os.getenv("WC_KEY"), os.getenv("WC_SECRET"))

stats = {"created": 0, "already_in_jewlog": 0, "from_jewlog": 0,
         "no_sku": 0, "no_price": 0, "not_simple": 0, "failed": 0}
_last_call = 0.0


def log(msg):
    if not QUIET:
        print(msg)


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def plain_text(s, limit=500):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()[:limit]


# ---------- JwelLog ----------
def jewlog_login():
    r = requests.post(
        f"{JEWLOG_BASE}/api/login",
        json={"username": os.getenv("JEWLOG_USER"), "password": os.getenv("JEWLOG_PASS")},
        headers={"Accept": "application/json"}, timeout=30)
    r.raise_for_status()
    d = r.json()
    return d.get("token") or d.get("access_token")


def jewlog(method, token, path, **kw):
    """Call JwelLog politely: space calls out and retry on 'too many requests'."""
    global _last_call
    for _ in range(6):
        wait = MIN_GAP - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
        r = requests.request(
            method, f"{JEWLOG_BASE}{path}", timeout=60,
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"}, **kw)
        if r.status_code == 429:
            pause = int(r.headers.get("Retry-After", 30))
            print(f"JwelLog says slow down (429), waiting {pause}s ...")
            time.sleep(pause)
            continue
        if r.status_code >= 400 and not QUIET:
            print(f"JwelLog error {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"JwelLog kept returning 429 for {path}")


# ---------- WooCommerce ----------
def wc_products():
    page = 1
    while True:
        r = requests.get(f"{WC_API}/products", auth=WC_AUTH, timeout=60,
                         params={"per_page": 100, "page": page, "status": "publish"})
        r.raise_for_status()
        rows = r.json()
        yield from rows
        if len(rows) < 100:
            break
        page += 1


def has_meta(p, key):
    return any(m.get("key") == key and m.get("value") not in (None, "", "0")
               for m in p.get("meta_data", []))


def build_jewlog_body(p, sku, price):
    body = {
        "name": p.get("name") or sku,
        "sku": sku,
        "type": "single",
        "pricing_mode": "retail",
        "unit_id": UNIT_ID,
        "category_id": CATEGORY_ID,
        "tax_type": "exclusive",
        "enable_stock": 1,
        "mrp": price,
        "customer_mrp": price,
        "total": price,
        "product_description": plain_text(p.get("description") or p.get("short_description")),
        "is_inactive": 0,
        "not_for_selling": 0,
    }
    if TAX_ID:
        body["tax"] = int(TAX_ID)
    return body


def sync(p, token, jewlog_skus):
    if p.get("type") != "simple":
        stats["not_simple"] += 1
        return
    if has_meta(p, "jewlog_id"):
        stats["from_jewlog"] += 1
        return
    sku = (p.get("sku") or "").strip()
    if not sku:
        stats["no_sku"] += 1
        log(f"skip (no SKU): {p.get('name')}")
        return
    if sku.lower() in jewlog_skus:
        stats["already_in_jewlog"] += 1
        return
    price = num(p.get("price") or p.get("regular_price"))
    if price <= 0:
        stats["no_price"] += 1
        log(f"skip (no price): {sku}")
        return

    body = build_jewlog_body(p, sku, price)
    tag = "[dry] " if DRY_RUN else ""
    log(f"{tag}create in JwelLog: {sku} ({body['name']}) price={price}")
    if DRY_RUN:
        stats["created"] += 1
        return

    res = jewlog("POST", token, "/api/products", json=body)
    if not res.get("success", True):
        raise RuntimeError(res.get("message", "JwelLog refused the product"))
    stats["created"] += 1
    jewlog_skus.add(sku.lower())
    new_id = (res.get("product") or {}).get("id")
    if new_id:   # remember the link on the website product
        requests.put(f"{WC_API}/products/{p['id']}", auth=WC_AUTH, timeout=30,
                     json={"meta_data": [{"key": "jewlog_id", "value": str(new_id)}]}
                     ).raise_for_status()


if __name__ == "__main__":
    print(f"DRY_RUN={DRY_RUN} QUIET={QUIET}")
    tok = jewlog_login()
    listing = jewlog("GET", tok, "/api/products").get("products", [])
    skus = {(x.get("sku") or "").strip().lower() for x in listing}
    for prod in wc_products():
        try:
            sync(prod, tok, skus)
        except Exception as e:
            stats["failed"] += 1
            if QUIET:
                code = getattr(getattr(e, "response", None), "status_code", "")
                print(f"a product failed ({type(e).__name__} {code})")
            else:
                print(f"failed {prod.get('sku')}: {e}")
    print("done: " + " ".join(f"{k}={v}" for k, v in stats.items()))
    if stats["failed"]:
        sys.exit(1)
