"""Steam storefront free-games and paid-discount sources.

SteamSource handles *free* games with the keyless ``featuredcategories`` endpoint.
SteamDiscountSource reads paid sales from Steam's public search results; neither
source needs an ITAD API key.

Two kinds of freebie are recognised:
  * 100%-off promos  -> keepable (``is_temporary=False``).
  * free weekends    -> temporary (``is_temporary=True``), detected by name, since
    the storefront feed exposes no explicit free-weekend flag.
"""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests
from src.models import Deal
from src.sources.base import DealSource

logger = logging.getLogger(__name__)

STEAM_FEATURED_URL = "https://store.steampowered.com/api/featuredcategories"
STEAM_SEARCH_URL = "https://store.steampowered.com/search/results/"
_APP_PAGE = "https://store.steampowered.com/app/{appid}"


def _money(text: str) -> tuple[float | None, str | None]:
    """Parse Steam's localized price text without assuming a currency format."""
    text = re.sub(r"\s+", " ", text).strip()
    numeric_text = re.sub(r"(?<=\d)\s+(?=\d)", "", text)
    match = re.search(r"(\d[\d.,]*)", numeric_text)
    if not match:
        return None, None
    number = match.group(1)
    if "," in number and "." in number:
        number = number.replace(".", "").replace(",", ".")
    elif "," in number:
        number = number.replace(",", ".")
    try:
        amount = float(number)
    except ValueError:
        return None, None
    currency_match = re.search(r"(₽|€|£|\$|¥|\b[A-Z]{3}\b|руб\.?|р\.)", text, re.I)
    currency = currency_match.group(1) if currency_match else None
    currency_map = {"₽": "RUB", "руб": "RUB", "р.": "RUB", "€": "EUR", "£": "GBP", "$": "USD"}
    normalized_currency = currency.lower().rstrip(".") if currency else None
    mapped_currency = currency_map.get(normalized_currency) if normalized_currency else None
    return amount, mapped_currency or (currency.upper() if currency else None)


class _SteamSearchParser(HTMLParser):
    """Read sale rows from Steam's ``results_html`` response."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self.row: dict | None = None
        self.capture: str | None = None
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = set((a.get("class") or "").split())
        if tag == "a" and "search_result_row" in classes:
            appid = (a.get("data-ds-appid") or a.get("data-ds-bundleid") or "").split(",")[0]
            self.row = {"appid": appid, "url": a.get("href", ""), "image": None, "fields": {}}
        if self.row is None:
            return
        if tag == "img" and self.row["image"] is None:
            self.row["image"] = a.get("src") or a.get("data-src")
        field_names = (
            "title", "search_discount", "discount_final_price", "discount_original_price",
            "search_price", "search_released",
        )
        field = next((name for name in field_names if name in classes), None)
        if field:
            self.capture = field
            self.parts = []
        if "search_review_summary" in classes:
            self.row["review_tooltip"] = a.get("data-tooltip-html", "")

    def handle_data(self, data: str) -> None:
        if self.row is not None and self.capture:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.row is None:
            return
        if self.capture and tag in {"span", "div"}:
            value = " ".join(" ".join(self.parts).split())
            if value:
                self.row["fields"][self.capture] = value
            self.capture = None
            self.parts = []
        if tag == "a":
            self.items.append(self.row)
            self.row = None
            self.capture = None


class SteamSource(DealSource):
    name = "steam"

    def fetch(self) -> list[Deal]:
        params = {"cc": self.settings.region, "l": "en"}
        try:
            data = self._get_json(STEAM_FEATURED_URL, params=params)
        except requests.exceptions.RequestException as exc:  # noqa: BLE001 - network errors
            logger.warning("steam: fetch/parse failed (%s)", type(exc).__name__)
            return []

        items = (data.get("specials") or {}).get("items") if isinstance(data, dict) else None
        if not items:
            return []

        deals: list[Deal] = []
        for item in items:
            try:
                deal = self._parse_item(item)
            except Exception as exc:  # noqa: BLE001
                logger.warning("steam: skipping item (%s)", type(exc).__name__)
                continue
            if deal is not None:
                deals.append(deal)
        logger.info("steam: fetched %d deals", len(deals))
        return deals

    def _parse_item(self, item: dict) -> Deal | None:
        appid = item.get("id")
        if appid is None:
            return None

        name = item.get("name", "Unknown")
        discount = int(item.get("discount_percent") or 0)
        original = item.get("original_price")
        final = item.get("final_price")

        is_free_weekend = "free weekend" in name.lower()
        keepable_free = discount == 100 or (final == 0 and (original or 0) > 0)
        if not is_free_weekend and not keepable_free:
            return None  # paid discounts are handled by SteamDiscountSource

        price_old = round(original / 100, 2) if isinstance(original, int | float) else None
        return Deal(
            title=name,
            store="Steam",
            url=_APP_PAGE.format(appid=appid),
            source=self.name,
            source_game_id=str(appid),
            image_url=item.get("header_image"),
            price_old=price_old,
            price_new=0.0,
            currency=item.get("currency") or self.settings.currency,
            discount_pct=100,
            is_free=True,
            is_temporary=is_free_weekend,
            ends_at=None,
            steam_appid=int(appid),
        )


class SteamDiscountSource(DealSource):
    """Keyless paid-discount feed, read from Steam's public search results."""

    name = "steam-discounts"
    PAGE_SIZE = 50

    def fetch(self) -> list[Deal]:
        cap = self.settings.feed_max_deals
        deals: list[Deal] = []
        for start in range(0, cap, self.PAGE_SIZE):
            page_count = min(self.PAGE_SIZE, cap - start)
            params = {
                "query": "", "start": start, "count": page_count,
                "specials": 1, "category1": 998, "l": "en", "cc": self.settings.region,
                "infinite": 1, "ajax": 1, "sort_by": "Discount_DESC",
            }
            try:
                data = self._get_json(STEAM_SEARCH_URL, params=params)
                html = data.get("results_html") if isinstance(data, dict) else None
                if not isinstance(html, str) or not html:
                    break
                parser = _SteamSearchParser()
                parser.feed(html)
            except Exception as exc:  # noqa: BLE001 - source must never raise
                logger.warning(
                    "steam-discounts: fetch/parse failed at %d (%s)",
                    start,
                    type(exc).__name__,
                )
                break
            if not parser.items:
                break
            for item in parser.items:
                try:
                    deal = self._parse_item(item)
                except Exception as exc:  # noqa: BLE001 - malformed row is isolated
                    logger.warning("steam-discounts: skipping item (%s)", type(exc).__name__)
                    continue
                if deal is not None:
                    deals.append(deal)
                    if len(deals) >= cap:
                        break
            if len(parser.items) < page_count or len(deals) >= cap:
                break
        logger.info("steam-discounts: fetched %d deals", len(deals))
        return deals

    def _parse_item(self, item: dict) -> Deal | None:
        try:
            appid = int(item.get("appid", ""))
        except (TypeError, ValueError):
            return None
        fields = item.get("fields") or {}
        title = fields.get("title", "").strip()
        if not title:
            return None
        discount_text = fields.get("search_discount", "")
        pct_match = re.search(r"(\d{1,3})\s*%", discount_text)
        price_old, old_currency = _money(fields.get("discount_original_price", ""))
        price_new, new_currency = _money(fields.get("discount_final_price", ""))
        if price_new is None:
            # Steam can omit the dedicated final-price span; fallback to row text.
            price_new, fallback_currency = _money(fields.get("search_price", ""))
            new_currency = new_currency or fallback_currency
        if (
            price_old is None or price_new is None
            or price_old <= 0 or price_new <= 0
        ):
            return None
        discount = (
            int(pct_match.group(1))
            if pct_match
            else round((1 - price_new / price_old) * 100)
        )
        if discount < self.settings.fetch_discount_pct or discount > 100:
            return None
        url = item.get("url") or _APP_PAGE.format(appid=appid)
        if url.startswith("/"):
            url = urljoin("https://store.steampowered.com", url)
        tooltip = re.sub(r"<[^>]+>", " ", item.get("review_tooltip", ""))
        review_match = re.search(r"([\d,.]+)\s*(?:user\s+)?reviews?", tooltip, re.I)
        review_count = None
        if review_match:
            try:
                review_count = int(re.sub(r"\D", "", review_match.group(1)))
            except ValueError:
                pass
        return Deal(
            title=title, store="Steam", url=url, source=self.name,
            source_game_id=str(appid), image_url=item.get("image"),
            price_old=price_old, price_new=price_new,
            currency=new_currency or old_currency or self.settings.currency,
            discount_pct=discount, steam_appid=appid,
            review_count=review_count,
        )
