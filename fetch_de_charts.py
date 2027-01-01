#!/usr/bin/env python3
"""
CineSonar – Vollautomatischer Abruf der deutschen Wochenend-Kinocharts
Primaerquelle: InsideKino (https://www.insidekino.de/) – Ranking ausschliesslich nach dem
deutschen Wochenend-Einspielergebnis (EUR; Fallback auf InsideKino WE-Besucher, falls auf einer
Seite keine EUR-Spalte ausgewiesen ist; Notfall-Fallback auf Box Office Mojo DE).
Anreicherung: Exakte IMDb-ID, Rotten Tomatoes (Tomatometer + Popcornmeter + Kritiken-Anzahl +
Direktlink) sowie IMDb-Backup-Wertung.
Keine externen Python-Pakete erforderlich (reine Python-Standardbibliothek).
Ausgabe: de_charts.json
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urljoin
from urllib.request import Request, urlopen

INSIDEKINO_BASE = "https://www.insidekino.de/"
BOM_BASE = "https://www.boxofficemojo.com"
RT_BASE = "https://www.rottentomatoes.com"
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

INSIDEKINO_MONTHS = {
    1: ("JAN",),
    2: ("FEB",),
    3: ("MAE", "MAR", "MRZ"),
    4: ("APR",),
    5: ("MAI",),
    6: ("JUN",),
    7: ("JUL",),
    8: ("AUG",),
    9: ("SEP",),
    10: ("OKT",),
    11: ("NOV",),
    12: ("DEZ",),
}

IK_MONTH_TO_NUM = {
    "JAN": 1, "FEB": 2, "MAE": 3, "MAR": 3, "MRZ": 3, "APR": 4,
    "MAI": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9,
    "OKT": 10, "NOV": 11, "DEZ": 12,
}

MONTH_DE_SHORT = {
    1: "Jan.", 2: "Feb.", 3: "März", 4: "Apr.", 5: "Mai", 6: "Juni",
    7: "Juli", 8: "Aug.", 9: "Sep.", 10: "Okt.", 11: "Nov.", 12: "Dez.",
}

EN_TO_DE_MONTH = {
    "Jan": "Jan.", "Feb": "Feb.", "Mar": "März", "Apr": "Apr.",
    "May": "Mai", "Jun": "Juni", "Jul": "Juli", "Aug": "Aug.",
    "Sep": "Sep.", "Oct": "Okt.", "Nov": "Nov.", "Dec": "Dez.",
}


# =============================================================================
# HTML-PARSER (REINE STANDARD-BIBLIOTHEK)
# =============================================================================
class LinkAndFrameCollector(HTMLParser):
    """Sammelt <a href>, <frame src> und <iframe src> aus einem HTML-Dokument."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.frames: list[str] = []
        self._href: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        if t == "a" and attr_map.get("href"):
            self._href = str(attr_map["href"])
            self._buf = []
        elif t in ("frame", "iframe") and attr_map.get("src"):
            self.frames.append(str(attr_map["src"]))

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
    """Extrahiert alle Tabellen (inkl. verschachtelter Tabellen) sauber mit Text, Klasse und Links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict[str, Any]]]] = []
        self._stack: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        if t == "table":
            self._stack.append({"rows": [], "row": None, "cell": None})
        elif self._stack:
            cur = self._stack[-1]
            if t == "tr":
                cur["row"] = []
            elif t in ("td", "th") and cur["row"] is not None:
                try:
                    colspan = max(1, int(attr_map.get("colspan") or 1))
                except ValueError:
                    colspan = 1
                cur["cell"] = {
                    "tag": t,
                    "cls": str(attr_map.get("class") or ""),
                    "colspan": colspan,
                    "text_parts": [],
                    "href": "",
                }
            elif t == "a" and cur["cell"] is not None and not cur["cell"]["href"]:
                if attr_map.get("href"):
                    cur["cell"]["href"] = str(attr_map["href"])
            elif t == "br" and cur["cell"] is not None:
                cur["cell"]["text_parts"].append(" ")

    def handle_data(self, data: str) -> None:
        if self._stack and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"]["text_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self._stack:
            return
        cur = self._stack[-1]
        if t in ("td", "th") and cur["cell"] is not None and cur["row"] is not None:
            cell = cur["cell"]
            cell["text"] = re.sub(r"\s+", " ", "".join(cell["text_parts"])).strip()
            del cell["text_parts"]
            cur["row"].append(cell)
            cur["cell"] = None
        elif t == "tr" and cur["row"] is not None:
            if cur["row"]:
                cur["rows"].append(cur["row"])
            cur["row"] = None
        elif t == "table":
            finished = self._stack.pop()
            if finished["rows"]:
                self.tables.append(finished["rows"])


# =============================================================================
# NETZWERK- & FORMATIERUNGS-HELFER
# =============================================================================
def decode_html_bytes(raw: bytes, header_charset: str | None = None) -> str:
    """Dekodiert HTML zuverlaessig (UTF-8 sowie Windows-1252/ISO-8859-1 inkl. Euro-Zeichen)."""
    head_ascii = raw[:2048].decode("ascii", errors="ignore").lower()
    declared = (header_charset or "").lower()
    m_meta = re.search(r"charset\s*=\s*['\"]?([a-z0-9_-]+)", head_ascii)
    if m_meta:
        declared = m_meta.group(1).lower()

    if "utf-8" in declared or "utf8" in declared:
        return raw.decode("utf-8", errors="replace")
    if any(enc in declared for enc in ("iso-8859-1", "latin1", "latin-1", "windows-1252", "cp1252")):
        # cp1252 ist eine Obermenge von iso-8859-1 und dekodiert 0x80 korrekt als Euro-Zeichen
        return raw.decode("cp1252", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def fetch_url_text(
    url: str,
    retries: int = 3,
    timeout: int = 20,
    extra_headers: dict[str, str] | None = None,
) -> str:
    last_err: Exception | None = None
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    for attempt in range(1, retries + 1):
        try:
            req = Request(url, headers=hdrs)
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset()
                return decode_html_bytes(raw, charset)
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"Abruf fehlgeschlagen ({url}): {last_err}")


def fetch_usd_to_eur_rate() -> float | None:
    """Holt den offiziellen EZB-Referenzkurs USD -> EUR ueber api.frankfurter.app."""
    try:
        raw = fetch_url_text(
            "https://api.frankfurter.app/latest?from=USD&to=EUR",
            retries=2,
            timeout=10,
            extra_headers={"Accept": "application/json"},
        )
        data = json.loads(raw)
        rate = float(data.get("rates", {}).get("EUR", 0))
        if 0.5 <= rate <= 1.5:
            return round(rate, 4)
    except Exception as exc:
        print(f"[Hinweis] EZB-Wechselkurs nicht abrufbar: {exc}", file=sys.stderr)
    return None


def norm_title_key(title: str) -> str:
    s = (title or "").lower().replace("ß", "ss")
    s = re.sub(r"\(\s*\d{4}\s*\)", "", s)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]", "", s)


def parse_german_number(raw: str) -> int | None:
    """Parst deutsche Ganzzahlen & Betraege (z. B. '2.265.430 €', '2,35 Mio. €', '480 Tsd.')."""
    if not raw:
        return None
    text = raw.strip()
    if not text or text in ("-", "–", "—", "k.A.", "n.a.", "neu", "NEU", "RE"):
        return None

    m_mio = re.search(r"(\d+(?:[.,]\d+)?)\s*mio", text, re.I)
    if m_mio:
        val = float(m_mio.group(1).replace(",", ".")) * 1_000_000
        return round(val) if val > 0 else None

    m_tsd = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:tsd|t€|k\b)", text, re.I)
    if m_tsd:
        val = float(m_tsd.group(1).replace(",", ".")) * 1_000
        return round(val) if val > 0 else None

    # Standard-Betrag / Besucherzahl (Punkte/Kommas/Leerzeichen als Tausendertrenner)
    # Dezimalstellen nach Komma wie ",00" oder ",50" abschneiden
    cleaned = re.sub(r",\d{2}\b", "", text)
    cleaned = re.sub(r"[^0-9]", "", cleaned)
    if not cleaned:
        return None
    val_int = int(cleaned)
    return val_int if val_int > 0 else None


def parse_small_int(raw: str) -> int | None:
    if not raw:
        return None
    t = raw.strip()
    if t.lower() in ("neu", "new", "-", "–", "—", "re", "vw"):
        return None
    m = re.search(r"\b(\d{1,3})\b", t)
    return int(m.group(1)) if m else None


def format_amount_de(value: int | None, currency_symbol: str = "€") -> str:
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


def format_admissions_de(value: int | None) -> str:
    if not value or value <= 0:
        return ""
    return f"{value:,}".replace(",", ".") + " Bes."


def format_weekend_range_de(thursday: datetime) -> str:
    sunday = thursday + timedelta(days=3)
    if thursday.month == sunday.month:
        return f"{thursday.day}.–{sunday.day}. {MONTH_DE_SHORT[sunday.month]} {sunday.year}"
    if thursday.year == sunday.year:
        return f"{thursday.day}. {MONTH_DE_SHORT[thursday.month]}–{sunday.day}. {MONTH_DE_SHORT[sunday.month]} {sunday.year}"
    return (
        f"{thursday.day}. {MONTH_DE_SHORT[thursday.month]} {thursday.year}–"
        f"{sunday.day}. {MONTH_DE_SHORT[sunday.month]} {sunday.year}"
    )


# =============================================================================
# 1. INSIDEKINO (PRIMAERQUELLE FUER DEUTSCHE WOCHENEND-KINOCHARTS)
# =============================================================================
IK_LINK_RE = re.compile(
    r"DTop(\d{2})(JAN|FEB|MAE|MAR|MRZ|APR|MAI|JUN|JUL|AUG|SEP|OKT|NOV|DEZ)(\d{2})\.htm",
    re.I,
)


def parse_insidekino_url_date(url: str) -> datetime | None:
    m = IK_LINK_RE.search(url)
    if not m:
        return None
    yy = int(m.group(1))
    mon = IK_MONTH_TO_NUM.get(m.group(2).upper())
    dd = int(m.group(3))
    if not mon:
        return None
    try:
        return datetime(2000 + yy, mon, dd, tzinfo=timezone.utc)
    except ValueError:
        return None


def discover_insidekino_weekends(now_utc: datetime) -> list[dict[str, Any]]:
    """Findet die aktuellsten deutschen InsideKino-Wochenend-Seiten (Index-Links + Donnerstags-Probe)."""
    found: dict[str, dict[str, Any]] = {}

    def register_url(full_url: str) -> None:
        dt = parse_insidekino_url_date(full_url)
        if not dt:
            return
        # Keine Zukunftstermine weit voraus beruecksichtigen
        if dt > now_utc + timedelta(days=2):
            return
        iso_key = dt.strftime("%Y-%m-%d")
        if iso_key not in found:
            iso_year, iso_week, _ = dt.isocalendar()
            found[iso_key] = {
                "date": dt,
                "weekendId": f"{iso_year}W{iso_week:02d}",
                "label": format_weekend_range_de(dt),
                "url": full_url,
                "fromIndex": True,
            }

    yy_now = now_utc.year % 100
    yy_prev = (now_utc.year - 1) % 100
    seed_urls = [
        INSIDEKINO_BASE,
        f"{INSIDEKINO_BASE}DTop10.htm",
        f"{INSIDEKINO_BASE}DTop10/DTop10.htm",
        f"{INSIDEKINO_BASE}DTop10/{yy_now:02d}/DTop{yy_now:02d}.htm",
        f"{INSIDEKINO_BASE}DTop10/{yy_prev:02d}/DTop{yy_prev:02d}.htm",
    ]
    visited: set[str] = set()
    queue = list(seed_urls)

    while queue and len(visited) < 12:
        u = queue.pop(0)
        if u in visited:
            continue
        visited.add(u)
        try:
            html = fetch_url_text(u, retries=2, timeout=15)
        except Exception:
            continue
        collector = LinkAndFrameCollector()
        collector.feed(html)
        for href, _ in collector.links:
            full = urljoin(u, href)
            if IK_LINK_RE.search(full):
                register_url(full)
        # Framesets auf der Startseite einmalig verfolgen
        if u == INSIDEKINO_BASE:
            for fsrc in collector.frames[:4]:
                full_f = urljoin(u, fsrc)
                if full_f.startswith(INSIDEKINO_BASE) and full_f not in visited:
                    queue.append(full_f)

    # Zusaetzlich die letzten 8 Donnerstage als direkte URL-Kandidaten ergaenzen
    days_since_thu = (now_utc.weekday() - 3) % 7
    last_thu = (now_utc - timedelta(days=days_since_thu)).replace(hour=0, minute=0, second=0, microsecond=0)
    probed: list[dict[str, Any]] = []
    for weeks_back in range(0, 8):
        dt = last_thu - timedelta(days=7 * weeks_back)
        iso_key = dt.strftime("%Y-%m-%d")
        if iso_key in found:
            continue
        yy = dt.year % 100
        iso_year, iso_week, _ = dt.isocalendar()
        for mon_code in INSIDEKINO_MONTHS[dt.month]:
            cand_url = f"{INSIDEKINO_BASE}DTop10/{yy:02d}/DTop{yy:02d}{mon_code}{dt.day:02d}.htm"
            probed.append(
                {
                    "date": dt,
                    "weekendId": f"{iso_year}W{iso_week:02d}",
                    "label": format_weekend_range_de(dt),
                    "url": cand_url,
                    "fromIndex": False,
                }
            )

    all_cands = list(found.values()) + probed
    all_cands.sort(key=lambda item: (item["date"], 1 if item["fromIndex"] else 0), reverse=True)
    return all_cands


def expand_table_row(cells: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for c in cells:
        txt = c.get("text", "")
        span = max(1, int(c.get("colspan") or 1))
        for _ in range(span):
            out.append(txt)
    return out


def is_summary_or_junk_title(title: str) -> bool:
    low = title.strip().lower()
    if len(low) < 2:
        return True
    if re.fullmatch(r"[\d.,€$%+\-\s/]+", low):
        return True
    blocked_prefixes = (
        "gesamt", "summe", "top 10", "top 20", "top 30", "alle filme",
        "durchschnitt", "marktanteil", "quelle", "stand:", "titel", "film",
        "neustarts", "previews", "sondervorstellungen", "woche ", "kinocharts",
    )
    return any(low.startswith(p) for p in blocked_prefixes) or low in ("gesamt", "summe", "titel", "film")


def clean_insidekino_title(raw_title: str) -> tuple[str, str]:
    """Bereinigt InsideKino-Filmtitel (trennt ggf. Verleih in Klammern oder Fussnoten ab)."""
    t = re.sub(r"\s+", " ", (raw_title or "")).strip()
    # Fussnotenzeichen am Ende entfernen (z. B. "*", "**", "(3D)")
    t = re.sub(r"\s*\*+$", "", t).strip()
    distributor = ""
    # Falls der Verleih als kurzes Kuerzel am Ende in Klammern steht, z. B. "Film (DIS)"
    m_dist = re.search(r"\s+\(([A-ZÄÖÜ0-9/&-]{2,10})\)$", t)
    if m_dist and m_dist.group(1) not in ("3D", "IMAX", "OV", "DF", "2025", "2026", "2027"):
        distributor = m_dist.group(1)
        t = t[: m_dist.start()].strip()
    return t, distributor


def parse_insidekino_page(
    html: str,
    weekend_dt: datetime,
    weekend_label: str,
) -> tuple[list[dict[str, Any]], str]:
    """
    Parst die deutsche Top-20-Tabelle von InsideKino.
    Gibt (entries, metric) zurueck, wobei metric 'weekend_euro' oder 'weekend_admissions' ist.
    """
    tp = TableParser()
    tp.feed(html)
    if not tp.tables:
        return [], ""

    best_entries: list[dict[str, Any]] = []
    best_metric = ""
    best_score = -1

    for rows in tp.tables:
        if len(rows) < 6:
            continue

        # Kopfzeile(n) suchen (erste bis zu 4 Zeilen pruefen)
        header_idx = -1
        col_headers: list[str] = []
        for r_idx in range(min(4, len(rows))):
            expanded = expand_table_row(rows[r_idx])
            joined = " ".join(expanded).lower()
            if any(k in joined for k in ("titel", "film")) and any(
                k in joined for k in ("we", "woche", "besucher", "umsatz", "boxoffice", "€", "eur", "gesamt")
            ):
                header_idx = r_idx
                col_headers = [c.lower() for c in expanded]
                # Pruefen, ob die naechste Zeile eine zweite Unter-Kopfzeile ist (z. B. WE / Gesamt)
                if r_idx + 1 < len(rows):
                    next_exp = expand_table_row(rows[r_idx + 1])
                    next_joined = " ".join(next_exp).lower()
                    if any(k in next_joined for k in ("we", "gesamt", "woche", "+/-", "schnitt")) and not re.match(
                        r"^\s*1\.?\s*$", next_exp[0] if next_exp else ""
                    ):
                        max_len = max(len(col_headers), len(next_exp))
                        merged = []
                        for ci in range(max_len):
                            h1 = col_headers[ci] if ci < len(col_headers) else ""
                            h2 = next_exp[ci].lower() if ci < len(next_exp) else ""
                            merged.append(f"{h1} {h2}".strip())
                        col_headers = merged
                        header_idx = r_idx + 1
                break

        if header_idx == -1:
            continue

        # Spaltenindizes ueber Header bestimmen
        col_map: dict[str, int] = {}
        euro_cols: list[int] = []
        adm_cols: list[int] = []

        for idx, h in enumerate(col_headers):
            if ("titel" in h or "film" in h) and "title" not in col_map:
                col_map["title"] = idx
            elif any(k in h for k in ("verleih", "verl")) and "distributor" not in col_map:
                col_map["distributor"] = idx
            elif re.search(r"\b(vw|vorw|lw)\b", h) and "prev_rank" not in col_map:
                col_map["prev_rank"] = idx
            elif re.search(r"\b(wo\.?|woche|wochen|wks)\b", h) and "we" not in h and "weeks" not in col_map:
                col_map["weeks"] = idx
            elif any(k in h for k in ("€", "eur", "umsatz", "boxoffice", "einspiel")):
                euro_cols.append(idx)
                if any(k in h for k in ("we", "wochenende", "do-so", "do.-so.")) and "euro_we" not in col_map:
                    col_map["euro_we"] = idx
                elif any(k in h for k in ("ges", "total")) and "euro_total" not in col_map:
                    col_map["euro_total"] = idx
            elif any(k in h for k in ("besucher", "bes.", "tickets", "we", "wochenende", "do-so", "ges")):
                if any(k in h for k in ("schnitt", "kopie", "kino", "+/-", "%", "trend")):
                    continue
                adm_cols.append(idx)
                if any(k in h for k in ("we", "wochenende", "do-so", "do.-so.")) and "adm_we" not in col_map:
                    col_map["adm_we"] = idx
                elif any(k in h for k in ("ges", "total")) and "adm_total" not in col_map:
                    col_map["adm_total"] = idx

        if "title" not in col_map:
            continue

        # Falls euro_cols erkannt wurden, aber nicht eindeutig als WE/Gesamt benannt waren:
        if "euro_we" not in col_map and euro_cols:
            col_map["euro_we"] = euro_cols[0]
            if len(euro_cols) >= 2 and "euro_total" not in col_map:
                col_map["euro_total"] = euro_cols[1]

        if "adm_we" not in col_map and adm_cols:
            col_map["adm_we"] = adm_cols[0]
            if len(adm_cols) >= 2 and "adm_total" not in col_map:
                col_map["adm_total"] = adm_cols[1]

        data_rows = rows[header_idx + 1 :]
        # Zusaetzliche Inhaltserkennung: Spalten mit "€" in den Datenzeilen finden, falls Header kein € enthielt
        if "euro_we" not in col_map:
            euro_cell_hits: dict[int, int] = {}
            for r in data_rows[:12]:
                exp = expand_table_row(r)
                for ci, val in enumerate(exp):
                    if "€" in val or "eur" in val.lower():
                        euro_cell_hits[ci] = euro_cell_hits.get(ci, 0) + 1
            detected_euro = [ci for ci, cnt in sorted(euro_cell_hits.items()) if cnt >= 3]
            if detected_euro:
                col_map["euro_we"] = detected_euro[0]
                if len(detected_euro) >= 2:
                    col_map["euro_total"] = detected_euro[1]

        parsed: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        weekend_year = weekend_dt.year

        for r in data_rows:
            exp = expand_table_row(r)
            if col_map["title"] >= len(exp):
                continue

            raw_title = exp[col_map["title"]]
            title, dist_in_title = clean_insidekino_title(raw_title)
            if is_summary_or_junk_title(title):
                continue

            tkey = norm_title_key(title)
            if not tkey or tkey in seen_keys:
                continue

            # Erste Spalte pruefen: echte Chart-Zeile hat meist einen Rang 1..50 oder wenigstens Zahlen
            euro_we = parse_german_number(exp[col_map["euro_we"]]) if ("euro_we" in col_map and col_map["euro_we"] < len(exp)) else None
            euro_total = parse_german_number(exp[col_map["euro_total"]]) if ("euro_total" in col_map and col_map["euro_total"] < len(exp)) else None
            adm_we = parse_german_number(exp[col_map["adm_we"]]) if ("adm_we" in col_map and col_map["adm_we"] < len(exp)) else None
            adm_total = parse_german_number(exp[col_map["adm_total"]]) if ("adm_total" in col_map and col_map["adm_total"] < len(exp)) else None

            if not euro_we and not adm_we:
                continue

            prev_rank = parse_small_int(exp[col_map["prev_rank"]]) if ("prev_rank" in col_map and col_map["prev_rank"] < len(exp)) else None
            weeks = parse_small_int(exp[col_map["weeks"]]) if ("weeks" in col_map and col_map["weeks"] < len(exp)) else None
            distributor = dist_in_title
            if "distributor" in col_map and col_map["distributor"] < len(exp):
                d_val = exp[col_map["distributor"]].strip()
                if d_val and d_val not in ("-", "–"):
                    distributor = d_val

            seen_keys.add(tkey)
            parsed.append(
                {
                    "title": title,
                    "originalTitle": "",
                    "year": weekend_year,
                    "weekendGross": euro_we if euro_we else None,
                    "weekendGrossEur": euro_we,
                    "weekendGrossUsd": None,
                    "weekendGrossFormatted": format_amount_de(euro_we, "€") if euro_we else "",
                    "totalGrossEur": euro_total,
                    "totalGrossUsd": None,
                    "totalGrossFormatted": format_amount_de(euro_total, "€") if euro_total else "",
                    "weekendAdmissions": adm_we,
                    "weekendAdmissionsFormatted": format_admissions_de(adm_we) if adm_we else "",
                    "totalAdmissions": adm_total,
                    "prevRank": prev_rank,
                    "weeks": weeks,
                    "distributor": distributor,
                    "imdbId": "",
                    "releaseUrl": "",
                }
            )

        if len(parsed) < 5:
            continue

        has_euro_count = sum(1 for p in parsed if p["weekendGrossEur"])
        metric = "weekend_euro" if has_euro_count >= max(5, len(parsed) // 2) else "weekend_admissions"
        table_score = len(parsed) + (1000 if metric == "weekend_euro" else 0)
        if table_score > best_score:
            best_score = table_score
            best_metric = metric
            best_entries = parsed

    if not best_entries:
        return [], ""

    # Strikte Sortierung: ausschliesslich absteigend nach dem InsideKino-Wochenendergebnis!
    if best_metric == "weekend_euro":
        best_entries.sort(
            key=lambda x: (x["weekendGrossEur"] or 0, x["weekendAdmissions"] or 0, x["totalGrossEur"] or 0),
            reverse=True,
        )
    else:
        best_entries.sort(
            key=lambda x: (x["weekendAdmissions"] or 0, x["weekendGrossEur"] or 0, x["totalAdmissions"] or 0),
            reverse=True,
        )

    top_entries = best_entries[:MAX_ENTRIES]
    for rank, item in enumerate(top_entries, start=1):
        item["rank"] = rank
    return top_entries, best_metric


def fetch_insidekino_charts(now_utc: datetime) -> dict[str, Any] | None:
    candidates = discover_insidekino_weekends(now_utc)
    seen_urls: set[str] = set()
    for wk in candidates[:12]:
        url = wk["url"]
        if url in seen_urls:
            continue
        seen_urls.add(url)
        try:
            html = fetch_url_text(url, retries=2, timeout=15)
        except Exception:
            continue
        entries, metric = parse_insidekino_page(html, wk["date"], wk["label"])
        if len(entries) >= 5:
            return {
                "source": "InsideKino DE (Wochenend-Einspielergebnis)"
                if metric == "weekend_euro"
                else "InsideKino DE (Wochenend-Besucher)",
                "sourceKey": "insidekino",
                "sortMetric": "insidekino_weekend_eur" if metric == "weekend_euro" else "insidekino_weekend_admissions",
                "sourceUrl": url,
                "weekendId": wk["weekendId"],
                "weekendLabel": wk["label"],
                "entries": entries,
            }
    return None


# =============================================================================
# 2. BOX OFFICE MOJO DE (CROSS-REFERENCE FUER EUR/IMDB-ID & NOTFALL-FALLBACK)
# =============================================================================
def translate_weekend_label_en(raw_label: str, fallback_year: int) -> str:
    text = re.sub(r"\s+", " ", (raw_label or "")).strip()
    if not text:
        return f"Wochenende {fallback_year}"
    for en, de in EN_TO_DE_MONTH.items():
        text = re.sub(rf"\b{en}\b", de, text)
    if str(fallback_year) not in text and not re.search(r"\b20\d{2}\b", text):
        text = f"{text} {fallback_year}"
    return text


def parse_bom_weekend_page(
    html: str,
    weekend_id: str,
    usd_to_eur: float | None,
) -> list[dict[str, Any]]:
    tp = TableParser()
    tp.feed(html)
    if not tp.tables:
        return []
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
        tkey = norm_title_key(title)
        if not tkey or tkey in seen_titles:
            continue

        gross_usd = None
        if "gross" in col_map and col_map["gross"] < len(cells):
            gross_usd = parse_german_number(cells[col_map["gross"]]["text"])
        if gross_usd is None:
            money_cells = [c for c in cells if "mojo-field-type-money" in c["cls"]]
            if money_cells:
                gross_usd = parse_german_number(money_cells[0]["text"])
        if not gross_usd or gross_usd <= 0:
            continue

        total_usd = None
        if "total_gross" in col_map and col_map["total_gross"] < len(cells):
            total_usd = parse_german_number(cells[col_map["total_gross"]]["text"])
        if total_usd is None:
            money_cells = [c for c in cells if "mojo-field-type-money" in c["cls"]]
            if len(money_cells) >= 2:
                total_usd = parse_german_number(money_cells[-1]["text"])

        prev_rank = parse_small_int(cells[col_map["lw"]]["text"]) if ("lw" in col_map and col_map["lw"] < len(cells)) else None
        weeks = parse_small_int(cells[col_map["weeks"]]["text"]) if ("weeks" in col_map and col_map["weeks"] < len(cells)) else None
        distributor = ""
        if "distributor" in col_map and col_map["distributor"] < len(cells):
            distributor = cells[col_map["distributor"]]["text"].strip()
            if distributor == "-":
                distributor = ""

        release_url = urljoin(BOM_BASE, rel_cell["href"]) if rel_cell["href"] else ""
        gross_eur = round(gross_usd * usd_to_eur) if usd_to_eur else None
        total_eur = round(total_usd * usd_to_eur) if (usd_to_eur and total_usd) else None
        sym = "€" if gross_eur else "$"

        seen_titles.add(tkey)
        parsed.append(
            {
                "title": title,
                "originalTitle": title,
                "year": weekend_year,
                "weekendGross": gross_eur if gross_eur else gross_usd,
                "weekendGrossEur": gross_eur,
                "weekendGrossUsd": gross_usd,
                "weekendGrossFormatted": format_amount_de(gross_eur if gross_eur else gross_usd, sym),
                "totalGrossEur": total_eur,
                "totalGrossUsd": total_usd,
                "totalGrossFormatted": format_amount_de(total_eur if total_eur else total_usd, sym) if (total_eur or total_usd) else "",
                "weekendAdmissions": None,
                "weekendAdmissionsFormatted": "",
                "totalAdmissions": None,
                "prevRank": prev_rank,
                "weeks": weeks,
                "distributor": distributor,
                "imdbId": "",
                "releaseUrl": release_url,
            }
        )

    parsed.sort(key=lambda item: (item["weekendGrossUsd"] or 0, item["totalGrossUsd"] or 0), reverse=True)
    top_entries = parsed[:MAX_ENTRIES]
    for rank, item in enumerate(top_entries, start=1):
        item["rank"] = rank
    return top_entries


def fetch_bom_charts(now_utc: datetime, usd_to_eur: float | None) -> dict[str, Any] | None:
    for year in (now_utc.year, now_utc.year - 1):
        try:
            idx_html = fetch_url_text(f"{BOM_BASE}/weekend/by-year/{year}/?area=DE", retries=2, timeout=20)
        except Exception:
            continue
        collector = LinkAndFrameCollector()
        collector.feed(idx_html)
        weekends: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for href, text in collector.links:
            m = re.search(r"/weekend/(\d{4}W\d{2})/", href)
            if not m or m.group(1) in seen_ids:
                continue
            wid = m.group(1)
            seen_ids.add(wid)
            weekends.append(
                {
                    "weekendId": wid,
                    "label": translate_weekend_label_en(text, int(wid[:4])),
                    "url": f"{BOM_BASE}/weekend/{wid}/?area=DE",
                }
            )
        weekends.sort(key=lambda w: w["weekendId"], reverse=True)
        for wk in weekends[:5]:
            try:
                wk_html = fetch_url_text(wk["url"], retries=2, timeout=20)
                entries = parse_bom_weekend_page(wk_html, wk["weekendId"], usd_to_eur)
                if len(entries) >= 5:
                    return {
                        "source": "Box Office Mojo DE (Fallback)",
                        "sourceKey": "boxofficemojo",
                        "sortMetric": "weekend_box_office_gross",
                        "sourceUrl": wk["url"],
                        "weekendId": wk["weekendId"],
                        "weekendLabel": wk["label"],
                        "entries": entries,
                    }
            except Exception:
                continue
    return None


# =============================================================================
# 3. ANREICHERUNG: IMDb-ID, IMDb-BACKUP & ROTTEN TOMATOES (CRITICS + AUDIENCE)
# =============================================================================
def extract_imdb_id_from_bom_release(release_url: str) -> str:
    if not release_url:
        return ""
    try:
        html = fetch_url_text(release_url, retries=1, timeout=12)
        m = re.search(r"imdb\.com/title/(tt\d{6,10})", html)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def lookup_imdb_suggestion(title: str, target_year: int) -> dict[str, Any] | None:
    """Nutzt die oeffentliche IMDb-Suggest-JSON-API fuer exakte IMDb-ID & englischen Originaltitel."""
    base_title = re.split(r"\s*[–—:]\s*|\s+-\s+", (title or "").strip())[0].strip()
    queries = list(dict.fromkeys(q for q in (title.strip(), base_title) if len(q) >= 2))

    for q in queries:
        try:
            url = f"https://v3.sg.media-imdb.com/suggestion/x/{quote(q)}.json"
            raw = fetch_url_text(url, retries=1, timeout=10, extra_headers={"Accept": "application/json"})
            data = json.loads(raw)
            items = data.get("d") if isinstance(data, dict) else []
            if not isinstance(items, list):
                continue

            q_norm = norm_title_key(q)
            best_hit = None
            best_score = -1

            for item in items:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or "")
                if not re.fullmatch(r"tt\d{6,10}", iid):
                    continue
                qid = str(item.get("qid") or "").lower()
                if qid and qid not in ("movie", "short", "tvmovie"):
                    continue
                cand_year = int(item.get("y") or 0)
                if cand_year and target_year and abs(cand_year - target_year) > 3:
                    continue

                cand_title = str(item.get("l") or "").strip()
                c_norm = norm_title_key(cand_title)
                score = 0
                if c_norm == q_norm:
                    score += 100
                elif q_norm in c_norm or c_norm in q_norm:
                    score += 55
                else:
                    score += 20
                if cand_year and target_year:
                    diff = abs(cand_year - target_year)
                    if diff == 0:
                        score += 45
                    elif diff == 1:
                        score += 30
                    elif diff == 2:
                        score += 10
                rank_val = item.get("rank")
                if isinstance(rank_val, int) and rank_val > 0:
                    score += max(0, 25 - min(25, rank_val // 500))

                if score > best_score:
                    best_score = score
                    best_hit = {
                        "imdbId": iid,
                        "originalTitle": cand_title,
                        "year": cand_year or target_year,
                    }

            if best_hit and best_score >= 55:
                return best_hit
        except Exception:
            continue
    return None


def parse_imdb_json_ld(html: str) -> dict[str, Any]:
    """Liest Originaltitel, IMDb-Wertung & Stimmenanzahl aus JSON-LD einer IMDb-Seite."""
    out: dict[str, Any] = {}
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            obj = json.loads(m.group(1).strip())
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("@type") != "Movie":
            continue
        if obj.get("name"):
            out["originalTitle"] = str(obj["name"]).strip()
        agg = obj.get("aggregateRating")
        if isinstance(agg, dict):
            try:
                rv = float(str(agg.get("ratingValue") or "").replace(",", "."))
                if 1.0 <= rv <= 10.0:
                    out["imdb"] = round(rv, 1)
            except ValueError:
                pass
            try:
                rc = int(agg.get("ratingCount") or 0)
                if rc > 0:
                    out["imdbVotes"] = rc
            except (TypeError, ValueError):
                pass
        break
    return out


def fetch_imdb_metadata(imdb_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"tt\d{6,10}", imdb_id or ""):
        return {}
    try:
        html = fetch_url_text(f"https://www.imdb.com/title/{imdb_id}/", retries=1, timeout=12)
        return parse_imdb_json_ld(html)
    except Exception:
        return {}


def slugify_rt(title: str) -> str:
    s = (title or "").lower().replace("&", " and ").replace("ß", "ss")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def parse_rt_movie_html(html: str, expected_year: int) -> dict[str, Any] | None:
    """Extrahiert Tomatometer (Critics), Popcornmeter (Audience) & Review-Anzahl mit Jahrgangspruefung."""
    found_years: set[int] = set()
    rt_critic: int | None = None
    rt_critic_count: int | None = None
    rt_user: int | None = None
    rt_user_count: str = ""

    # 1. media-scorecard-json (neues Rotten-Tomatoes-Format mit Critics & Audience Scores)
    m_sc = re.search(
        r'<script[^>]+id=["\']media-scorecard-json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    )
    if m_sc:
        try:
            sc = json.loads(m_sc.group(1).strip())
            if isinstance(sc, dict):
                cs = sc.get("criticsScore") or {}
                if isinstance(cs, dict):
                    s_val = cs.get("score") or cs.get("scorePercent")
                    if s_val is not None:
                        s_int = parse_small_int(str(s_val))
                        if s_int and 1 <= s_int <= 100:
                            rt_critic = s_int
                    rc = cs.get("reviewCount")
                    if isinstance(rc, int) and rc > 0:
                        rt_critic_count = rc
                aus = sc.get("audienceScore") or {}
                if isinstance(aus, dict):
                    a_val = aus.get("score") or aus.get("scorePercent")
                    if a_val is not None:
                        a_int = parse_small_int(str(a_val))
                        if a_int and 1 <= a_int <= 100:
                            rt_user = a_int
                    ac = aus.get("bandedRatingCount") or aus.get("reviewCount")
                    if ac:
                        rt_user_count = str(ac).strip()
        except Exception:
            pass

    # 2. JSON-LD Block (liefert ebenfalls Tomatometer, Review-Anzahl & Erscheinungsjahr)
    for m_ld in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            obj = json.loads(m_ld.group(1).strip())
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("@type") != "Movie":
            continue
        for date_field in ("dateCreated", "datePublished", "releaseDate"):
            val = str(obj.get(date_field) or "")
            m_y = re.search(r"\b(19\d{2}|20\d{2})\b", val)
            if m_y:
                found_years.add(int(m_y.group(1)))
        agg = obj.get("aggregateRating")
        if isinstance(agg, dict):
            if rt_critic is None and agg.get("ratingValue") is not None:
                c_int = parse_small_int(str(agg.get("ratingValue")))
                if c_int and 1 <= c_int <= 100:
                    rt_critic = c_int
            if rt_critic_count is None and agg.get("ratingCount"):
                try:
                    cnt = int(agg.get("ratingCount"))
                    if cnt > 0:
                        rt_critic_count = cnt
                except (TypeError, ValueError):
                    pass

    # Weitere Jahresangaben aus Meta/Titel fuer zuverlaessige Remake-Pruefung
    m_title = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if m_title:
        for m_y in re.finditer(r"\((19\d{2}|20\d{2})\)", m_title.group(1)):
            found_years.add(int(m_y.group(1)))

    # Jahrgangs-Plausibilitaetspruefung: niemals alte Remakes zuordnen
    if expected_year and found_years:
        if not any(abs(y - expected_year) <= 2 for y in found_years):
            return None

    if rt_critic is None and rt_user is None:
        return None

    return {
        "rtCritic": rt_critic,
        "rtCriticCount": rt_critic_count,
        "rtUser": rt_user,
        "rtUserCount": rt_user_count,
    }


def fetch_rotten_tomatoes_scores(title: str, original_title: str, year: int) -> dict[str, Any]:
    """Ermittelt Rotten-Tomatoes-Werte (Tomatometer + Popcornmeter) ueber Slug-Kandidaten."""
    raw_candidates = [original_title, title]
    base_orig = re.split(r"\s*[–—:]\s*|\s+-\s+", (original_title or "").strip())[0].strip()
    if base_orig:
        raw_candidates.append(base_orig)

    slugs: list[str] = []
    for cand in raw_candidates:
        sl = slugify_rt(cand)
        if not sl or len(sl) < 2:
            continue
        # Bei sehr neuen Filmen erst den direkten Slug, dann Slug + Jahr pruefen
        for variant in (sl, f"{sl}_{year}", f"{sl}_{year - 1}"):
            if variant not in slugs:
                slugs.append(variant)

    for sl in slugs[:5]:
        url = f"{RT_BASE}/m/{sl}"
        try:
            html = fetch_url_text(url, retries=1, timeout=10)
            parsed = parse_rt_movie_html(html, year)
            if parsed:
                parsed["rtUrl"] = url
                return parsed
        except Exception:
            continue
    return {}


def match_bom_entry(ik_entry: dict[str, Any], bom_entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not bom_entries:
        return None
    keys = {
        norm_title_key(ik_entry.get("title", "")),
        norm_title_key(ik_entry.get("originalTitle", "")),
    }
    keys.discard("")
    for bom in bom_entries:
        bkey = norm_title_key(bom.get("title", ""))
        if not bkey:
            continue
        if bkey in keys:
            return bom
        for k in keys:
            if len(k) >= 6 and len(bkey) >= 6 and (k in bkey or bkey in k):
                return bom
    return None


def enrich_entries(
    entries: list[dict[str, Any]],
    bom_entries: list[dict[str, Any]],
    target_year: int,
) -> None:
    """Reichert Top-15-Charts mit IMDb-ID, Originaltitel, IMDb-Backup & Rotten-Tomatoes-Werten an."""
    for entry in entries:
        # 1. IMDb-ID & englischen Originaltitel ermitteln
        imdb_id = entry.get("imdbId") or ""
        orig_title = entry.get("originalTitle") or ""

        bom_match = match_bom_entry(entry, bom_entries)
        if bom_match:
            if not orig_title and bom_match.get("title"):
                orig_title = bom_match["title"]
            if not entry.get("releaseUrl") and bom_match.get("releaseUrl"):
                entry["releaseUrl"] = bom_match["releaseUrl"]
            # Falls InsideKino keine EUR-Spalte hatte, BOM-Umsatz als zusaetzliche Anzeige-Info ergaenzen
            if not entry.get("weekendGrossEur") and bom_match.get("weekendGrossEur"):
                entry["weekendGrossEur"] = bom_match["weekendGrossEur"]
                entry["weekendGrossUsd"] = bom_match.get("weekendGrossUsd")
                entry["weekendGrossFormatted"] = bom_match.get("weekendGrossFormatted", "")
            if not entry.get("totalGrossFormatted") and bom_match.get("totalGrossFormatted"):
                entry["totalGrossFormatted"] = bom_match["totalGrossFormatted"]
            if not imdb_id and bom_match.get("releaseUrl"):
                imdb_id = extract_imdb_id_from_bom_release(bom_match["releaseUrl"])

        if not imdb_id:
            sug = lookup_imdb_suggestion(orig_title or entry["title"], entry.get("year") or target_year)
            if sug:
                imdb_id = sug["imdbId"]
                if not orig_title and sug.get("originalTitle"):
                    orig_title = sug["originalTitle"]
                if sug.get("year"):
                    entry["year"] = sug["year"]

        if imdb_id:
            entry["imdbId"] = imdb_id
            imdb_meta = fetch_imdb_metadata(imdb_id)
            if imdb_meta.get("originalTitle") and not orig_title:
                orig_title = imdb_meta["originalTitle"]
            if imdb_meta.get("imdb"):
                entry["imdb"] = imdb_meta["imdb"]
            if imdb_meta.get("imdbVotes"):
                entry["imdbVotes"] = imdb_meta["imdbVotes"]

        entry["originalTitle"] = orig_title or entry["title"]

        # 2. Rotten Tomatoes (Tomatometer + Popcornmeter + Kritiken-Anzahl + Direktlink)
        rt = fetch_rotten_tomatoes_scores(entry["title"], entry["originalTitle"], entry.get("year") or target_year)
        if rt:
            if rt.get("rtCritic") is not None:
                entry["rtCritic"] = rt["rtCritic"]
            if rt.get("rtCriticCount") is not None:
                entry["rtCriticCount"] = rt["rtCriticCount"]
            if rt.get("rtUser") is not None:
                entry["rtUser"] = rt["rtUser"]
            if rt.get("rtUserCount"):
                entry["rtUserCount"] = rt["rtUserCount"]
            if rt.get("rtUrl"):
                entry["rtUrl"] = rt["rtUrl"]

        # Schonender Takt gegen Rate-Limits
        time.sleep(0.25)


# =============================================================================
# HAUPTPROGRAMM
# =============================================================================
def main() -> int:
    now_utc = datetime.now(timezone.utc)
    usd_to_eur = fetch_usd_to_eur_rate()

    # Primaerquelle: InsideKino Deutschland
    chart_data = fetch_insidekino_charts(now_utc)
    bom_data = fetch_bom_charts(now_utc, usd_to_eur)
    bom_entries = bom_data["entries"] if bom_data else []

    if not chart_data:
        print("[Warnung] InsideKino war nicht auslesbar – nutze Box Office Mojo DE als Fallback.", file=sys.stderr)
        chart_data = bom_data

    if not chart_data or not chart_data.get("entries"):
        if os.path.exists(OUTPUT_FILE):
            print("[Warnung] Keine neuen Daten gefunden – bestehende de_charts.json bleibt unveraendert.", file=sys.stderr)
            return 0
        print("[Fehler] Weder InsideKino noch Box Office Mojo lieferten Daten.", file=sys.stderr)
        return 1

    entries = chart_data["entries"]
    enrich_entries(entries, bom_entries, now_utc.year)

    # Nach der Anreicherung sicherstellen, dass die InsideKino-Sortierreihenfolge 1..15 unveraendert bleibt
    entries.sort(key=lambda x: x["rank"])

    payload = {
        "schemaVersion": 2,
        "country": "DE",
        "sortMetric": chart_data["sortMetric"],
        "source": chart_data["source"],
        "sourceKey": chart_data["sourceKey"],
        "sourceUrl": chart_data["sourceUrl"],
        "weekendId": chart_data["weekendId"],
        "weekendLabel": chart_data["weekendLabel"],
        "currency": "EUR",
        "usdToEurRate": usd_to_eur,
        "updatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtDe": now_utc.strftime("%d.%m.%Y, %H:%M UTC"),
        "count": len(entries),
        "entries": entries,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(
        f"OK [{chart_data['source']}]: {len(entries)} Filme fuer {chart_data['weekendLabel']} "
        f"({chart_data['weekendId']}) in {OUTPUT_FILE} gespeichert."
    )
    for e in entries[:5]:
        rt_info = f" | RT {e['rtCritic']}%" if e.get("rtCritic") else ""
        we_info = e.get("weekendGrossFormatted") or e.get("weekendAdmissionsFormatted") or "-"
        print(f"  #{e['rank']} {e['title']} – {we_info}{rt_info}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
