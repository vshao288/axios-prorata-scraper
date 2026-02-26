"""
scraper_weekly.py
-----------------
Targeted Axios Pro Rata scraper for Vivian Shao / SGE sourcing dashboard.

Fetches VC deals from the week exactly 9 months prior to the current week.

Show-more stopping: checks raw page text for the EARLIEST weekday date
string ("May 19, 2025") — keeps clicking until Monday of the target week
is visible, ensuring all 5 newsletters are loaded. No DOM traversal, no
URL date parsing. Simple and reliable regardless of URL format.

Newsletter selection: uses page.evaluate() (JavaScript TreeWalker) in the
live Playwright browser after full React hydration. Finds text nodes that
match a target date, then climbs the DOM to the first ancestor that has
exactly one unique /newsletters/ link — that is the card. No link-text
guessing, no BeautifulSoup, works regardless of URL format.

Newsletter visiting: navigates to each target URL and runs parse_vc_deals.

Reuses all parsing logic from the existing scaper.py.
"""

import asyncio
import calendar
import re
from datetime import date, timedelta

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from scaper import (
    extract_newsletter_date,
    parse_vc_deals,
    wait_for_cloudflare,
)

# ---------------------------------------------------------------------------
# Month helpers
# ---------------------------------------------------------------------------

_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_DATE_TEXT_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"\.?\s+(\d{1,2}),?\s+(20\d{2})\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def get_target_week():
    """
    Return (week_start, week_end) for the week exactly 9 months before today.

    Example: today = 2026-02-23  →  Mon 2025-05-19 … Sun 2025-05-25
    """
    today = date.today()
    month = today.month - 9
    year = today.year
    if month <= 0:
        month += 12
        year -= 1
    max_day = calendar.monthrange(year, month)[1]
    target_date = date(year, month, min(today.day, max_day))
    week_start = target_date - timedelta(days=target_date.weekday())  # Monday
    week_end = week_start + timedelta(days=6)                          # Sunday
    return week_start, week_end


def fmt_date(d: date) -> str:
    """Format date without a leading zero in the day (cross-platform)."""
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def parse_text_date(text: str):
    """
    Find 'Month DD, YYYY' pattern in text. Returns first match as date or None.
    """
    m = _DATE_TEXT_RE.search(text)
    if not m:
        return None
    month_key = m.group(1).lower()
    if month_key not in _MONTH_MAP:
        month_key = month_key[:3]
    month_num = _MONTH_MAP.get(month_key)
    if not month_num:
        return None
    try:
        return date(int(m.group(3)), month_num, int(m.group(2)))
    except ValueError:
        return None


def build_target_date_strings(week_start: date) -> list:
    """
    Return plain-text date strings for Mon–Fri of the target week.
    e.g. ["May 19, 2025", "May 20, 2025", "May 21, 2025",
          "May 22, 2025", "May 23, 2025"]
    """
    return [fmt_date(week_start + timedelta(days=i)) for i in range(5)]


# ---------------------------------------------------------------------------
# JS-based newsletter link finder (runs in the live Playwright browser)
# ---------------------------------------------------------------------------

async def find_target_newsletter_urls(page, target_date_strings: list) -> list:
    """
    Find newsletter URLs for the target week by evaluating JavaScript in the
    live Playwright page (after full React hydration).

    Strategy:
      - TreeWalker iterates every text node in the rendered DOM.
      - When trimmed text matches a target-week date string, climb the DOM
        until reaching the first ancestor with exactly ONE unique /newsletters/
        link — that is the card element.
      - Return deduplicated list of hrefs.

    More reliable than BeautifulSoup: runs after full JS hydration, never
    depends on link text like "Go deeper", and handles UUID-based URLs.
    """
    pairs = await page.evaluate(
        """
        (targetDates) => {
            const results = [];
            const seen = new Set();
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            while (walker.nextNode()) {
                const text = walker.currentNode.textContent.trim();
                // Accept exact match or date with short trailing text ("May 19, 2025 ·")
                const matched = targetDates.find(
                    d => text === d || (text.startsWith(d) && text.length < d.length + 20)
                );
                if (!matched) continue;

                // Climb to the card: first ancestor with exactly 1 unique /newsletters/ link
                let el = walker.currentNode.parentElement;
                for (let i = 0; i < 20; i++) {
                    if (!el || el.tagName === 'BODY') break;
                    const links = [...el.querySelectorAll('a[href*="/newsletters/"]')];
                    const hrefs = [...new Set(links.map(l => l.href))];
                    if (hrefs.length === 1) {
                        if (!seen.has(hrefs[0])) {
                            seen.add(hrefs[0]);
                            results.push([matched, hrefs[0]]);
                        }
                        break;
                    }
                    if (hrefs.length > 1) break;  // overshot — too many links at this level
                    el = el.parentElement;
                }
            }
            return results;
        }
        """,
        target_date_strings,
    )

    if not pairs:
        n_links = await page.evaluate(
            "() => document.querySelectorAll('a[href*=\"/newsletters/\"]').length"
        )
        print(
            f"[scraper]   WARNING: 0 newsletter URLs found for target dates. "
            f"Total /newsletters/ links on page: {n_links}"
        )

    target_urls = []
    for date_str, url in pairs:
        print(f"[scraper]   Date '{date_str}' → {url}")
        target_urls.append(url)

    return target_urls


# ---------------------------------------------------------------------------
# Main scraper
# ---------------------------------------------------------------------------

async def scrape_target_week(status_callback=None):
    """
    Scrape Axios Pro Rata VC deals from the week exactly 9 months ago.

    Returns: (deals: list[dict], week_start: date, week_end: date)
    """
    week_start, week_end = get_target_week()
    target_date_strings = build_target_date_strings(week_start)

    def _update(msg: str, progress: int, **extra):
        print(f"[scraper] {msg}")
        if status_callback:
            status_callback({
                "running": True,
                "message": msg,
                "progress": progress,
                "week_start": str(week_start),
                "week_end": str(week_end),
                **extra,
            })

    _update(
        f"Target week: {fmt_date(week_start)} → {fmt_date(week_end)}  "
        f"(looking for: {target_date_strings})",
        2,
    )

    all_deals = []

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir="./browser_data",
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else await context.new_page()

        # ── Step 1: Load author page ─────────────────────────────────────────
        _update("Loading Dan Primack's author page…", 5)
        await page.goto(
            "https://www.axios.com/authors/danprimack",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await wait_for_cloudflare(page)

        try:
            await page.wait_for_selector("text=Newsletter editions", timeout=30000)
        except Exception:
            await page.wait_for_timeout(15000)

        # ── Step 2: Click "Show more" until the EARLIEST target date appears ────
        # Stop condition: the Monday date string (e.g. "May 19, 2025") is present
        # in the page's raw text. Newsletters load newest-first, so we must wait
        # until Monday is visible to ensure all 5 newsletters are loaded.
        # No DOM traversal — one page.evaluate() call per iteration.
        earliest_date_str = target_date_strings[0]  # Monday of target week
        _update(
            f"Scrolling back to {fmt_date(week_start)}… "
            f"(will stop when '{earliest_date_str}' appears)",
            8,
        )

        MAX_CLICKS = 80
        clicks_done = 0

        for _ in range(MAX_CLICKS + 1):
            page_text = await page.evaluate(
                "() => document.body.textContent || ''"
            )

            found_dates = [ds for ds in target_date_strings if ds in page_text]

            _update(
                f"{clicks_done} click(s) — "
                f"target dates visible: {found_dates if found_dates else 'none yet'}",
                min(8 + clicks_done, 35),
            )

            # Only stop once the EARLIEST (Monday) date is on the page
            if earliest_date_str in page_text:
                _update(
                    f"Earliest date '{earliest_date_str}' found after "
                    f"{clicks_done} click(s). Stopping Show more.",
                    36,
                )
                break

            # Click "Show more newsletters"
            clicked = False
            for locator in [
                page.locator(
                    "button:has-text('Show more newsletters'), "
                    "button:has-text('Show More Newsletters'), "
                    "a:has-text('Show more newsletters')"
                ).first,
                page.get_by_role("button", name=re.compile(r"show more", re.IGNORECASE)),
            ]:
                try:
                    await locator.scroll_into_view_if_needed(timeout=4000)
                    await locator.click(timeout=4000)
                    await page.wait_for_timeout(2000)
                    clicks_done += 1
                    clicked = True
                    break
                except Exception:
                    pass

            if not clicked:
                _update(
                    f"'Show more' button not found after {clicks_done} clicks.",
                    36,
                )
                break

        # ── Step 3: Select target-week newsletter URLs via JS evaluation ──────
        _update("Parsing page to find target-week newsletter links…", 38)

        target_urls = await find_target_newsletter_urls(page, target_date_strings)

        _update(
            f"Found {len(target_urls)} newsletter(s) for the target week.",
            40,
            newsletter_count=len(target_urls),
        )
        print(f"[scraper] URLs to scrape: {target_urls}")

        if not target_urls:
            _update(
                "No newsletters found for the target week. "
                "Check the terminal — the page may use a different date format.",
                40,
            )
            await context.close()
            return [], week_start, week_end

        # ── Step 4: Visit each newsletter and extract VC deals ───────────────
        for i, url in enumerate(target_urls, 1):
            progress = 40 + int((i / len(target_urls)) * 55)
            _update(f"Scraping newsletter {i}/{len(target_urls)}: {url}", progress)

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)

                if "Just a moment" in await page.title():
                    await wait_for_cloudflare(page, timeout=60000)

                try:
                    await page.wait_for_selector(
                        "article, [data-cy='article-content'], .story-body, main",
                        timeout=10000,
                    )
                except Exception:
                    await page.wait_for_timeout(3000)

                page_html = await page.content()
                soup = BeautifulSoup(page_html, "html.parser")
                newsletter_date = extract_newsletter_date(soup)

                deals = parse_vc_deals(page_html, newsletter_date)
                _update(
                    f"Newsletter {i}/{len(target_urls)}: "
                    f"{len(deals)} VC deal(s)  (date: {newsletter_date})",
                    progress,
                )
                all_deals.extend(deals)

            except Exception as e:
                print(f"[scraper]   ERROR on {url}: {e}")

        await context.close()

    _update(f"Done — {len(all_deals)} total VC deal(s) collected.", 99)
    return all_deals, week_start, week_end
