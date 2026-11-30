"""Build both Handy Beast feeds from one public US Shopify Storefront response."""

import csv
import json
import re
import time
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


HOST = "handybeast.com"
BASE = f"https://{HOST}"
GOOGLE = "http://base.google.com/ns/1.0"
OUTPUT = Path(__file__).resolve().parent / "feeds"
EXCLUDED_TAGS = {"no-feed", "cart-hidden", "test", "gift-card", "checkout-only"}
QUERY = """
query HandyBeastFeeds @inContext(country: US, language: EN) {
  shop { name primaryDomain { host } }
  localization { country { isoCode currency { isoCode } } }
  products(first: 100) {
    pageInfo { hasNextPage }
    nodes {
      id handle title description vendor tags onlineStoreUrl
      featuredImage { url }
      variants(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          id title availableForSale barcode image { url }
          price { amount currencyCode }
          selectedOptions { name value }
        }
      }
    }
  }
}
"""


def load_catalog():
    request = Request(
        f"{BASE}/api/2026-07/graphql.json",
        data=json.dumps({"query": QUERY}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "HandyBeastCatalog/1.0"},
    )
    for delay in (2, 4, None):
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.load(response)
            break
        except (URLError, TimeoutError) as error:
            if delay is None or isinstance(error, HTTPError) and error.code not in {429, 500, 502, 503, 504}:
                raise
            time.sleep(delay)
    if payload.get("errors"):
        raise ValueError(f"Shopify GraphQL error: {payload['errors']}")
    data = payload["data"]
    country = data["localization"]["country"]
    if data["shop"]["primaryDomain"]["host"] != HOST or country != {"isoCode": "US", "currency": {"isoCode": "USD"}}:
        raise ValueError("Unexpected shop, market or currency")
    return data["products"]


def numeric_id(value, kind):
    prefix = f"gid://shopify/{kind}/"
    if not value.startswith(prefix) or not value[len(prefix):].isdigit():
        raise ValueError(f"Invalid Shopify {kind} ID")
    return value[len(prefix):]


def valid_gtin(value):
    if not value or len(value) not in {8, 12, 13, 14} or not re.fullmatch(r"[0-9]+", value):
        return False
    if value.startswith(("02", "04", "2")) and len(value) in {12, 13}:
        return False
    return sum(int(digit) * (1 if index % 2 == 0 else 3) for index, digit in enumerate(reversed(value))) % 10 == 0


def collect(products):
    if products["pageInfo"]["hasNextPage"]:
        raise ValueError("Shopify returned a truncated product catalog")
    rows = []
    for product in products["nodes"]:
        handle = product["handle"]
        if (
            not handle.startswith("handy-beast-")
            or product["vendor"].casefold() != "handy beast"
            or {tag.strip().lower() for tag in product["tags"]} & EXCLUDED_TAGS
            or re.search(r"(?:^|-)(?:gift-card|priority-processing|shipping-insurance|test|qa)(?:-|$)", handle)
        ):
            continue
        link = product["onlineStoreUrl"]
        if not link or urlsplit(link).hostname != HOST:
            raise ValueError(f"Unexpected storefront URL for {handle}")
        title = " ".join(product["title"].split())
        description = " ".join(product["description"].split())
        variants = product["variants"]
        if variants["pageInfo"]["hasNextPage"] or not variants["nodes"] or not title or not description:
            raise ValueError(f"Incomplete product {handle}")
        for variant in variants["nodes"]:
            vid = numeric_id(variant["id"], "ProductVariant")
            price = Decimal(variant["price"]["amount"])
            image = variant["image"] or product["featuredImage"]
            if (
                not price.is_finite() or price <= 0 or variant["price"]["currencyCode"] != "USD"
                or not image or urlsplit(image["url"]).scheme != "https"
                or type(variant["availableForSale"]) is not bool
            ):
                raise ValueError(f"Incomplete variant {vid} for {handle}")
            options = {o["name"].lower(): o["value"] for o in variant["selectedOptions"]}
            row = {
                "id": f"shopify_US_{numeric_id(product['id'], 'Product')}_{vid}",
                "title": (title if variant["title"] == "Default Title" else f"{title} - {variant['title']}")[:150],
                "description": description[:5000],
                "link": f"{link}?variant={vid}",
                "image_link": image["url"],
                "availability": "in stock" if variant["availableForSale"] else "out of stock",
                "price": f"{price:.2f} USD",
                "condition": "new",
                "brand": "Handy Beast",
            }
            if valid_gtin(variant.get("barcode")):
                row["gtin"] = variant["barcode"]
            if len(variants["nodes"]) > 1:
                row["item_group_id"] = numeric_id(product["id"], "Product")
            if color := options.get("color") or options.get("colour"):
                row["color"] = color
            if size := options.get("size") or options.get("laser range"):
                row["size"] = size
            rows.append(row)
    ids = {row["id"] for row in rows}
    if not rows or len(ids) != len(rows):
        raise ValueError("Empty catalog or duplicate product IDs")
    return sorted(rows, key=lambda row: row["id"])


def write_feeds(rows):
    ET.register_namespace("g", GOOGLE)
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Handy Beast US"
    ET.SubElement(channel, "link").text = BASE
    ET.SubElement(channel, "description").text = "Public US product catalog in USD"
    for row in rows:
        item = ET.SubElement(channel, "item")
        for key, value in row.items():
            ET.SubElement(item, f"{{{GOOGLE}}}{key}").text = value.replace(" ", "_") if key == "availability" else value
        if row["availability"] == "in stock":
            # Google keeps the existing offer ID, while Shopify cart links need the numeric variant ID.
            variant_id = row["id"].rsplit("_", 1)[1]
            ET.SubElement(item, f"{{{GOOGLE}}}checkout_link_template").text = (
                f"{BASE}/cart/{variant_id}:1?storefront=true"
            )
    ET.indent(rss)
    columns = ["id", "title", "description", "link", "image_link", "availability", "price", "condition", "brand", "gtin", "item_group_id", "color", "size"]
    OUTPUT.mkdir(exist_ok=True)
    xml = OUTPUT / "google-us.xml"
    meta = OUTPUT / "meta-us.csv"
    ET.ElementTree(rss).write(xml.with_suffix(".tmp"), encoding="utf-8", xml_declaration=True)
    with meta.with_suffix(".tmp").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    xml.with_suffix(".tmp").replace(xml)
    meta.with_suffix(".tmp").replace(meta)
    print(f"Generated both US feeds: {len(rows)} offers.")


if __name__ == "__main__":
    write_feeds(collect(load_catalog()))
