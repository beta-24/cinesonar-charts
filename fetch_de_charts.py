#!/usr/bin/env python3
"""
CineSonar – Automatischer Abruf der deutschen Wochenend-Kinocharts
Sortierung: Ausschliesslich absteigend nach dem deutschen Wochenend-Einspielergebnis.
Quelle: Box Office Mojo (Germany Weekend) + optionaler EZB-Wechselkurs (USD -> EUR).
Keine externen Python-Pakete erforderlich (reine Python-Standardbibliothek).
Ausgabe: de_charts.json
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin
from urllib.request import Request, urlopen

BASE_URL = "https://www.boxofficemojo.com"
OUTPUT_FILE = "de_charts.json"
MAX_ENTRIES = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
}

EN_TO_DE_MONTH = {
    "Jan": "Jan.",
    "Feb": "Feb.",
    "Mar": "März",
    "Apr": "Apr.",
    "May": "Mai",
    "Jun": "Juni",
    "Jul": "Juli",
    "Aug": "Aug.",
    "Sep": "Sep.",
    "Oct": "Okt.",
    "Nov": "Nov.",
    "Dec": "Dez.",
}


class LinkCollector(HTMLParser):
    """Sammelt alle <a href="...">Text</a>-Eintraege aus einem HTML-Dokument."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            if attr_map.get("href"):
                self._href = str(attr_map["href"])
                self._buf = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self.links.append((self._href, text))
            self._href = None
            self._buf = []


class TableParser(HTMLParser):
    """Extrahiert Tabellenzeilen inkl. Zellen-Text, CSS-Klassen und ersten Links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict[str, Any]]]] = []
        self._in_table = False
        self._cur_table: list[list[dict[str, Any]]] = []
        self._cur_row: list[dict[str, Any]] | None = None
        self._cur_cell: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = dict(attrs)
        if t == "table" and not self._in_table:
            self._in_table = True
            self._cur_table = []
        elif self._in_table and t == "tr":
            self._cur_row = []
        elif self._in_table and self._cur_row is not None and t in ("td", "th"):
            self._cur_cell = {
                "tag": t,
                "cls": str(attr_map.get("class") or ""),
                "text_parts": [],
                "href": "",
            }
        elif self._cur_cell is not None and t == "a" and not self._cur_cell["href"]:
            if attr_map.get("href"):
                self._cur_cell["href"] = str(attr_map["href"])

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell["text_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_cell["text"] = re.sub(r"\s+", " ", "".join(self._cur_cell["text_parts"])).strip()
            del self._cur_cell["text_parts"]
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None:
            if self._cur_row:
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._in_table = False
            self._cur_table = []


def fetch_url_text(url: str, retries: int = 3, timeout: int = 25, extra_headers: dict[str, str] | None = None) -> str:
    last_err: Exception | None = None
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    for attempt in range(1, retries + 1):
        try:
            req = Request(url, headers=hdrs)
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Abruf fehlgeschlagen ({url}): {last_err}")


def fetch_usd_to_eur_rate() -> float | None:
    """Holt den offiziellen EZB-Referenzkurs USD -> EUR ueber api.frankfurter.app."""
    try:
        raw = fetch_url_text(
            "https://api.frankfurter.app/latest?from=USD&to=EUR",
            retries=2,
            timeout=12,
            extra_headers={"Accept": "application/json"},
        )
        data = json.loads(raw)
        rate = float(data.get("rates", {}).get("EUR", 0))
        if 0.5 <= rate <= 1.5:
            return round(rate, 4)
    except Exception as exc:
        print(f"[Hinweis] EZB-Wechselkurs nicht abrufbar, nutze USD-Werte: {exc}", file=sys.stderr)
    return None


def parse_money(raw: str) -> int | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^0-9]", "", raw)
    if not cleaned:
        return None
    val = int(cleaned)
    return val if val > 0 else None


def parse_int(raw: str) -> int | None:
    if not raw:
        return None
    m = re.search(r"\d+", raw.replace(",", "").replace(".", ""))
    return int(m.group(0)) if m else None


def format_amount_de(value: int | None, currency_symbol: str) -> str:
    if not value or value <= 0:
        return ""
    if value >= 1_000_000:
        mio = value / 1_000_000
        num_str = f"{mio:.2f}".replace(".", ",") if mio < 10 else f"{mio:.1f}".replace(".", ",")
        return f"{num_str} Mio. {currency_symbol}" if currency_symbol == "€" else f"{currency_symbol}{num_str} Mio."
    if value >= 1_000:
        tsd = round(value / 1_000)
        return f"{tsd} Tsd. {currency_symbol}" if currency_symbol == "€" else f"{currency_symbol}{tsd} Tsd."
    formatted = f"{value:,}".replace(",", ".")
    return f"{formatted} {currency_symbol}" if currency_symbol == "€" else f"{currency_symbol}{formatted}"


def translate_weekend_label(raw_label: str, fallback_year: int) -> str:
    text = re.sub(r"\s+", " ", (raw_label or "")).strip()
    if not text:
        return f"Wochenende {fallback_year}"
    for en, de in EN_TO_DE_MONTH.items():
        text = re.sub(rf"\b{en}\b", de, text)
    if str(fallback_year) not in text and not re.search(r"\b20\d{2}\b", text):
        text = f"{text} {fallback_year}"
    return text


def find_weekend_links(year: int) -> list[dict[str, Any]]:
    url = f"{BASE_URL}/weekend/by-year/{year}/?area=DE"
    html = fetch_url_text(url)
    collector = LinkCollector()
    collector.feed(html)

    weekends: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for href, raw_text in collector.links:
        m = re.search(r"/weekend/(\d{4}W\d{2})/", href)
        if not m:
            continue
        weekend_id = m.group(1)
        if weekend_id in seen_ids:
            continue
        seen_ids.add(weekend_id)
        weekends.append(
            {
                "weekendId": weekend_id,
                "label": translate_weekend_label(raw_text, int(weekend_id[:4])),
                "url": f"{BASE_URL}/weekend/{weekend_id}/?area=DE",
            }
        )

    weekends.sort(key=lambda w: w["weekendId"], reverse=True)
    return weekends


def parse_weekend_page(
    html: str,
    weekend_id: str,
    weekend_label: str,
    usd_to_eur: float | None,
) -> list[dict[str, Any]]:
    tp = TableParser()
    tp.feed(html)
    if not tp.tables:
        return []

    # Groesste Tabelle der Seite auswaehlen
    rows = max(tp.tables, key=len)
    if len(rows) < 2:
        return []

    headers = [c["text"].lower() for c in rows[0]]
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        if h in ("release", "film", "title"):
            col_map["release"] = idx
        elif h in ("gross", "weekend", "weekend gross"):
            col_map["gross"] = idx
        elif "total" in h and "gross" in h:
            col_map["total_gross"] = idx
        elif h in ("lw", "last week"):
            col_map["lw"] = idx
        elif h in ("weeks", "wks"):
            col_map["weeks"] = idx
        elif h in ("distributor", "studio"):
            col_map["distributor"] = idx

    weekend_year = int(weekend_id[:4]) if weekend_id[:4].isdigit() else datetime.now(timezone.utc).year
    parsed: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    for cells in rows[1:]:
        if len(cells) < 4:
            continue

        rel_cell = next((c for c in cells if "mojo-field-type-release" in c["cls"]), None)
        if rel_cell is None and "release" in col_map and col_map["release"] < len(cells):
            rel_cell = cells[col_map["release"]]
        if rel_cell is None:
            continue

        title = rel_cell["text"].strip()
        if not title:
            continue
        title_key = re.sub(r"[^a-z0-9]", "", title.lower())
        if not title_key or title_key in seen_titles:
            continue

        # Wochenend-Einspielergebnis (USD)
        gross_usd = None
        if "gross" in col_map and col_map["gross"] < len(cells):
            gross_usd = parse_money(cells[col_map["gross"]]["text"])
        if gross_usd is None:
            money_cells = [c for c in cells if "mojo-field-type-money" in c["cls"]]
            if money_cells:
                gross_usd = parse_money(money_cells[0]["text"])
        if not gross_usd or gross_usd <= 0:
            continue

        # Gesamt-Einspielergebnis DE (USD)
        total_gross_usd = None
        if "total_gross" in col_map and col_map["total_gross"] < len(cells):
            total_gross_usd = parse_money(cells[col_map["total_gross"]]["text"])
        if total_gross_usd is None:
            money_cells = [c for c in cells if "mojo-field-type-money" in c["cls"]]
            if len(money_cells) >= 2:
                total_gross_usd = parse_money(money_cells[-1]["text"])

        prev_rank = parse_int(cells[col_map["lw"]]["text"]) if ("lw" in col_map and col_map["lw"] < len(cells)) else None
        weeks = parse_int(cells[col_map["weeks"]]["text"]) if ("weeks" in col_map and col_map["weeks"] < len(cells)) else None
        distributor = ""
        if "distributor" in col_map and col_map["distributor"] < len(cells):
            distributor = cells[col_map["distributor"]]["text"].strip()
            if distributor == "-":
                distributor = ""

        release_url = urljoin(BASE_URL, rel_cell["href"]) if rel_cell["href"] else ""
        gross_eur = round(gross_usd * usd_to_eur) if usd_to_eur else None
        total_eur = round(total_gross_usd * usd_to_eur) if (usd_to_eur and total_gross_usd) else None

        currency_sym = "€" if gross_eur else "$"
        display_weekend = format_amount_de(gross_eur if gross_eur else gross_usd, currency_sym)
        display_total = (
            format_amount_de(total_eur if total_eur else total_gross_usd, currency_sym)
            if (total_eur or total_gross_usd)
            else ""
        )

        seen_titles.add(title_key)
        parsed.append(
            {
                "title": title,
                "originalTitle": title,
                "year": weekend_year,
                "weekendGross": gross_eur if gross_eur else gross_usd,
                "weekendGrossUsd": gross_usd,
                "weekendGrossEur": gross_eur,
                "weekendGrossFormatted": display_weekend,
                "totalGrossUsd": total_gross_usd,
                "totalGrossEur": total_eur,
                "totalGrossFormatted": display_total,
                "prevRank": prev_rank,
                "weeks": weeks,
                "distributor": distributor,
                "releaseUrl": release_url,
            }
        )

    # Strikte Sortierung: ausschliesslich absteigend nach dem deutschen Wochenend-Einspielergebnis
    parsed.sort(key=lambda item: (item["weekendGrossUsd"], item["totalGrossUsd"] or 0), reverse=True)

    top_entries = parsed[:MAX_ENTRIES]
    for rank, item in enumerate(top_entries, start=1):
        item["rank"] = rank
    return top_entries


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    years_to_check = [now_utc.year, now_utc.year - 1]
    usd_to_eur = fetch_usd_to_eur_rate()

    chosen_weekend: dict[str, Any] | None = None
    chosen_entries: list[dict[str, Any]] = []

    for year in years_to_check:
        try:
            weekends = find_weekend_links(year)
        except Exception as exc:
            print(f"[Warnung] Jahresuebersicht {year} fehlgeschlagen: {exc}", file=sys.stderr)
            continue

        for wk in weekends[:6]:
            try:
                wk_html = fetch_url_text(wk["url"])
                entries = parse_weekend_page(wk_html, wk["weekendId"], wk["label"], usd_to_eur)
                if len(entries) >= 5:
                    chosen_weekend = wk
                    chosen_entries = entries
                    break
            except Exception as exc:
                print(f"[Warnung] Wochenende {wk['weekendId']} uebersprungen: {exc}", file=sys.stderr)
                continue

        if chosen_entries:
            break

    if not chosen_weekend or not chosen_entries:
        if os.path.exists(OUTPUT_FILE):
            print("[Warnung] Keine neuen Daten gefunden – bestehende de_charts.json bleibt unveraendert.", file=sys.stderr)
            return 0
        print("[Fehler] Keine deutschen Wochenend-Einspielergebnisse abrufbar.", file=sys.stderr)
        return 1

    payload = {
        "schemaVersion": 1,
        "country": "DE",
        "sortMetric": "weekend_box_office_gross",
        "source": "Box Office Mojo (Germany Weekend)",
        "sourceUrl": chosen_weekend["url"],
        "weekendId": chosen_weekend["weekendId"],
        "weekendLabel": chosen_weekend["label"],
        "currency": "EUR" if usd_to_eur else "USD",
        "usdToEurRate": usd_to_eur,
        "updatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtDe": now_utc.strftime("%d.%m.%Y, %H:%M UTC"),
        "count": len(chosen_entries),
        "entries": chosen_entries,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(
        f"OK: {len(chosen_entries)} Filme fuer {chosen_weekend['label']} "
        f"({chosen_weekend['weekendId']}) in {OUTPUT_FILE} gespeichert."
    )
    for e in chosen_entries[:5]:
        print(f"  #{e['rank']} {e['title']} – {e['weekendGrossFormatted']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
