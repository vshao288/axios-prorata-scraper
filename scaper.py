import asyncio
import csv
import re
import sys
from playwright.async_api import async_playwright
from bs4 import BeautifulSoup

# Force unbuffered output
sys.stdout.reconfigure(line_buffering=True)

# Approximate exchange rates to USD (as of early 2025)
CURRENCY_TO_USD = {
    "€": 1.08,
    "£": 1.27,
    "¥": 0.0067,   # JPY
    "₹": 0.012,    # INR
    "C$": 0.74,    # CAD
    "A$": 0.65,    # AUD
    "CHF": 1.13,
    "SEK": 0.096,
    "NOK": 0.094,
    "DKK": 0.145,
    "NZ$": 0.61,
    "R$": 0.20,    # BRL
    "₩": 0.00074,  # KRW
    "S$": 0.75,    # SGD
    "HK$": 0.13,
    "kr": 0.096,   # generic Scandinavian krona
    "$": 1.0,
}

OUTPUT_CSV = "all_vc_deals.csv"


def parse_amount_to_usd(text):
    """Extract a dollar amount from text and convert to USD."""
    # Match patterns like: $15 million, €10M, £5.2 billion, $100m
    pattern = (
        r'(€|£|¥|₹|₩|C\$|A\$|NZ\$|HK\$|S\$|R\$|CHF|SEK|NOK|DKK|kr|\$)'
        r'\s*([\d,.]+)\s*'
        r'(million|billion|m|b|M|B|mn|bn)?'
    )
    match = re.search(pattern, text)
    if not match:
        return ""

    currency_symbol = match.group(1)
    raw_number = match.group(2).replace(",", "")
    multiplier_str = (match.group(3) or "").lower()

    try:
        number = float(raw_number)
    except ValueError:
        return ""

    if multiplier_str in ("million", "m", "mn"):
        number *= 1_000_000
    elif multiplier_str in ("billion", "b", "bn"):
        number *= 1_000_000_000

    usd_rate = CURRENCY_TO_USD.get(currency_symbol, 1.0)
    usd_amount = number * usd_rate

    # Format nicely
    if usd_amount >= 1_000_000_000:
        return f"${usd_amount / 1_000_000_000:.2f}B"
    elif usd_amount >= 1_000_000:
        return f"${usd_amount / 1_000_000:.1f}M"
    elif usd_amount >= 1_000:
        return f"${usd_amount / 1_000:.0f}K"
    else:
        return f"${usd_amount:.0f}"


def parse_round_series(text):
    """Extract the funding round/series from text."""
    # Try most specific patterns first
    pattern = (
        r'(pre-seed|'
        r'Series\s+[A-Z]\d?|'
        r'Series\s+[a-z]\d?|'
        r'growth\s+equity|growth\s+round|'
        r'venture\s+round|'
        r'bridge\s+round|'
        r'(?<![a-zA-Z])seed(?:\s+round)?|'
        r'angel|'
        r'(?<![a-zA-Z])bridge(?![a-zA-Z])|'
        r'extension|'
        r'convertible\s+note)'
    )
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(0).strip() if match else ""


def parse_lead_investors(text):
    """Extract lead investor(s) from text and bold tags."""
    # Strategy: look for "X led" or "led by X" patterns
    leads = []

    # Pattern: "CompanyName led the round" or "CompanyName led,"
    led_pattern = r'([A-Z][\w\s&.\'-]+?)\s+led(?:\s+the\s+round|\s*,|\s*\.|\s+and\s+was)'
    matches = re.findall(led_pattern, text)
    for m in matches:
        name = m.strip().rstrip(",. ")
        if name and len(name) > 1:
            leads.append(name)

    # Pattern: "led by CompanyName" or "led by CompanyName and CompanyName"
    led_by_pattern = r'led\s+by\s+([A-Z][\w\s&.\',/-]+?)(?:\.|,\s*(?:and\s+)?(?:with|joined|along)|$)'
    matches = re.findall(led_by_pattern, text)
    for m in matches:
        # Split on " and " to get multiple leads
        parts = re.split(r'\s+and\s+', m.strip())
        for p in parts:
            name = p.strip().rstrip(",. ")
            if name and len(name) > 1:
                leads.append(name)

    return "; ".join(leads) if leads else ""


def parse_lead_investors_with_html(bullet_html, bullet_text):
    """Extract lead investors using both bold tags and text patterns."""
    soup = BeautifulSoup(bullet_html, "html.parser")
    bold_tags = soup.find_all(["b", "strong"])

    # First try text-based extraction
    text_leads = parse_lead_investors(bullet_text)
    if text_leads:
        return text_leads

    # HTML-based approach: look for bold tags (after the first one which is
    # the company name) that appear near "led" text.
    # On Axios, the pattern is often: <strong>InvestorName</strong>led
    # or <strong>Inv1</strong>and<strong>Inv2</strong>led
    if len(bold_tags) >= 2:
        leads = []
        for tag in bold_tags[1:]:
            tag_text = tag.get_text(strip=True)
            if not tag_text:
                continue

            # Check what comes immediately after this bold tag in the raw HTML
            tag_str = str(tag)
            tag_idx = bullet_html.find(tag_str)
            if tag_idx < 0:
                continue
            after_html = bullet_html[tag_idx + len(tag_str):tag_idx + len(tag_str) + 100]

            # Check if "led" follows this bold tag (directly or after another bold tag)
            if re.search(r'^(?:\s*(?:and\s*)?(?:</?(?:b|strong)[^>]*>\s*\w+\s*</?(?:b|strong)>\s*)?)?led\b', after_html, re.IGNORECASE):
                leads.append(tag_text)
            # Also check: does "led by" precede this tag?
            before_html = bullet_html[max(0, tag_idx - 60):tag_idx]
            if re.search(r'led\s+by\s*$', before_html, re.IGNORECASE):
                leads.append(tag_text)

        if leads:
            return "; ".join(leads)

    return ""


def extract_keywords(text):
    """Extract descriptive keywords/phrases from a deal bullet.

    Pulls from the description between the company name and 'raised',
    e.g. 'a Cambridge, Mass.-based nuclear energy company' yields
    ['nuclear energy', 'energy company'].
    """
    # Isolate the description: text between first comma and 'raised'
    # e.g. ", a Cambridge, Mass.-based nuclear energy company, raised..."
    match = re.search(r',\s*(.*?)\braise[ds]\b', text, re.IGNORECASE)
    if not match:
        return ""
    desc = match.group(1).strip()

    # Remove location prefix like "an SF-based" or "a Cambridge, Mass.-based"
    # Pattern: optional article + optional location + "-based"
    desc = re.sub(r'^(?:an?\s+)?(?:[\w.,\s-]+?)-based\s*', '', desc, flags=re.IGNORECASE).strip()
    # Also handle "an?" without "-based" at start (e.g., "a developer of...")
    desc = re.sub(r'^(?:an?\s+)', '', desc, flags=re.IGNORECASE).strip()

    # Remove trailing punctuation and link artifacts
    desc = re.sub(r'[.,;:]+$', '', desc).strip()

    if not desc:
        return ""

    # Split into meaningful keyword phrases
    keywords = set()

    # --- Generic category descriptors ---
    generic_patterns = [
        r'\bAI[-\s]native\b', r'\bAI\b', r'\bML\b', r'\bmachine learning\b',
        r'\bSaaS\b', r'\bPaaS\b', r'\bIaaS\b', r'\bB2B\b', r'\bB2C\b',
        r'\bsoftware\b', r'\bhardware\b', r'\bplatform\b', r'\bmarketplace\b',
        r'\binfrastructure\b', r'\bservices?\b', r'\bstartup\b', r'\bcompany\b',
        r'\bdeveloper\b', r'\bmaker\b', r'\bbuilder\b', r'\bprovider\b',
        r'\bopen[- ]source\b', r'\bcloud\b', r'\benterprise\b', r'\bconsumer\b',
        r'\bblockchain\b', r'\bcrypto\b', r'\bweb3\b', r'\bDeFi\b',
        r'\bfintech\b', r'\bbiotech\b', r'\bhealthtech\b', r'\bcleantech\b',
        r'\bedtech\b', r'\bproptech\b', r'\binsurtech\b', r'\bagtech\b',
        r'\bautomation\b', r'\brobotics\b', r'\bdrone\b',
    ]
    for pat in generic_patterns:
        m = re.search(pat, desc, re.IGNORECASE)
        if m:
            keywords.add(m.group(0).lower())

    # --- Industry / product phrases: extract noun phrases (2-3 word combos) ---
    # Clean description for phrase extraction
    clean = re.sub(r'["""\'()]', '', desc)
    words = clean.split()

    # Bigrams
    for i in range(len(words) - 1):
        phrase = f"{words[i]} {words[i+1]}"
        # Keep phrases that look like industry/product descriptors
        # Skip if it starts with common stopwords
        if words[i].lower() in ('a', 'an', 'the', 'of', 'for', 'and', 'or',
                                  'in', 'to', 'that', 'with', 'its', 'from'):
            continue
        if words[i+1].lower() in ('a', 'an', 'the', 'of', 'and', 'or', 'in',
                                    'to', 'that', 'its', 'from'):
            continue
        # Skip if contains URLs
        if 'http' in phrase or 'axios' in phrase.lower() or '.link' in phrase:
            continue
        keywords.add(phrase.lower().strip('.,;:'))

    # Trigrams
    for i in range(len(words) - 2):
        mid = words[i+1].lower()
        # Allow "X of Y" or "X for Y" trigrams as valid descriptors
        if mid in ('of', 'for'):
            phrase = f"{words[i]} {words[i+1]} {words[i+2]}"
            if words[i].lower() not in ('a', 'an', 'the') and \
               'http' not in phrase and 'axios' not in phrase.lower():
                keywords.add(phrase.lower().strip('.,;:'))

    # Remove overly generic single-concept duplicates already captured in bigrams
    keywords.discard('')

    return "; ".join(sorted(keywords)) if keywords else ""


def extract_location(text):
    """Extract company location/HQ from deal text.

    Looks for patterns like 'an SF-based', 'a Cambridge, Mass.-based',
    'a London-based', 'an NYC-based'.
    """
    # Anchor after the first comma (start of description after company name)
    comma_idx = text.find(",")
    if comma_idx < 0:
        return ""
    desc = text[comma_idx + 1:].strip()

    # Pattern: optional article + location + "-based"
    match = re.search(
        r'(?:an?\s+)([\w.,\s-]+?)-based',
        desc, re.IGNORECASE,
    )
    if match:
        loc = match.group(1).strip().rstrip(",. ")
        return loc
    return ""


def clean_raw_text(html_str):
    """Convert deal HTML to clean plain text (no bullets, emojis, links, special chars)."""
    soup = BeautifulSoup(html_str, "html.parser")
    # Remove <a> tags but keep their text
    for a in soup.find_all("a"):
        a.replace_with(a.get_text())
    text = soup.get_text(" ", strip=True)
    # Remove bullet characters
    text = re.sub(r'[•·\u2022\u2023\u25E6\u2043\u2219]', '', text)
    # Remove emojis
    text = re.sub(r'[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE00-\uFE0F\u200d]+', '', text)
    # Remove URLs (including axios.link/xxx shortlinks)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'axios\.link/\S+', '', text)
    # Remove special characters but keep basic punctuation (.,;:'-$%/)
    text = re.sub(r'[^\w\s.,;:\'\-$%/()&+]', '', text)
    # Collapse whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def strip_leading_emoji(text):
    """Remove leading emoji/bullet characters from text."""
    # Remove common bullet chars and emojis at the start
    return re.sub(r'^[\s•·\u2022\u2023\u25E6\u2043\u2219\U0001F300-\U0001FAFF\u2600-\u27BF\uFE00-\uFE0F\u200d]+', '', text).strip()


def extract_company_name(bullet_html):
    """Extract company name from the first bold text in a bullet."""
    soup = BeautifulSoup(bullet_html, "html.parser")
    bold = soup.find(["b", "strong"])
    if bold:
        name = bold.get_text(strip=True).rstrip(",.:— -")
        name = strip_leading_emoji(name)
        return name
    # Fallback: first few words
    text = soup.get_text(strip=True)
    text = strip_leading_emoji(text)
    words = text.split()[:3]
    return " ".join(words).rstrip(",.:— -") if words else ""


def extract_newsletter_date(soup):
    """Extract the newsletter date from the page."""
    # Try <time> tag first
    time_tag = soup.find("time")
    if time_tag:
        dt = time_tag.get("datetime", "")
        if dt:
            return dt[:10]
        return time_tag.get_text(strip=True)

    # Fallback: look for date text patterns in the page
    # Full month names and abbreviated
    text = soup.get_text()
    # Try "Month DD, YYYY" or "Mon. DD, YYYY"
    match = re.search(
        r'(January|February|March|April|May|June|July|August|September|October|November|December'
        r'|Jan\.?|Feb\.?|Mar\.?|Apr\.?|May\.?|Jun\.?|Jul\.?|Aug\.?|Sep\.?|Oct\.?|Nov\.?|Dec\.?)'
        r'\s+\d{1,2},?\s+\d{4}',
        text
    )
    return match.group(0) if match else ""


def parse_vc_deals(page_html, newsletter_date):
    """Parse the Venture Capital Deals section from a newsletter page."""
    soup = BeautifulSoup(page_html, "html.parser")
    deals = []

    # Find the "Venture Capital Deals" heading - typically an <h4> on Axios
    vc_heading = None
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        if "venture capital deals" in tag.get_text(strip=True).lower():
            vc_heading = tag
            break

    if not vc_heading:
        return deals

    # The deal bullets are in <p> tags inside the next sibling <div> after the heading
    content_div = vc_heading.find_next_sibling("div")
    if not content_div:
        return deals

    # Each deal is a <p> tag with bullet character (• or emoji) and bold company name
    for p in content_div.find_all("p"):
        text = p.get_text(strip=True)
        if not text or len(text) < 20:
            continue

        # Skip non-deal paragraphs (links, short notes, etc.)
        bolds = p.find_all(["b", "strong"])
        if not bolds:
            continue

        html = str(p)
        company = extract_company_name(html)
        amount = parse_amount_to_usd(text)
        series = parse_round_series(text)
        lead_inv = parse_lead_investors_with_html(html, text)
        keywords = ""  # populated by Claude API after scraping (see claude_keywords.py)
        location = extract_location(text)
        raw_text = clean_raw_text(html)

        # Only add if we got at least a company name and some data
        if company and (amount or series or lead_inv):
            deals.append({
                "company_name": company,
                "location": location,
                "amount_raised_usd": amount,
                "round_series": series,
                "lead_investors": lead_inv,
                "keywords": keywords,
                "newsletter_date": newsletter_date,
                "raw_text": raw_text,
            })

    return deals


async def wait_for_cloudflare(page, timeout=120000):
    """Wait for Cloudflare challenge to resolve. Pauses for manual CAPTCHA if needed."""
    print("  Waiting for Cloudflare challenge to clear...")
    try:
        # Wait until the page no longer shows the challenge page
        await page.wait_for_function(
            """() => {
                return !document.title.includes('Just a moment')
                    && !document.querySelector('#challenge-running');
            }""",
            timeout=timeout,
        )
        # Extra wait for page to fully render after challenge
        await page.wait_for_timeout(3000)
        print("  Cloudflare challenge cleared.")
    except Exception:
        print("  Cloudflare wait timed out - continuing anyway...")


async def main():
    all_deals = []

    async with async_playwright() as p:
        # Use persistent context to preserve Cloudflare cookies across navigations
        context = await p.chromium.launch_persistent_context(
            user_data_dir="./browser_data",
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
            ignore_default_args=["--enable-automation"],
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else await context.new_page()

        # ---- Step 1: Navigate to author page and load all newsletters ----
        print("Navigating to Dan Primack's author page...")
        await page.goto(
            "https://www.axios.com/authors/danprimack",
            wait_until="domcontentloaded",
            timeout=60000,
        )

        # Wait for Cloudflare to clear (user may need to solve CAPTCHA manually)
        await wait_for_cloudflare(page)

        # Wait for the page content to actually render
        print("Waiting for page content to load...")
        try:
            await page.wait_for_selector("text=Newsletter editions", timeout=30000)
            print("  Found 'Newsletter editions' section.")
        except Exception:
            print("  WARNING: Could not find 'Newsletter editions' section.")
            print("  Waiting 15 more seconds for content to load...")
            await page.wait_for_timeout(15000)

        # Scroll down to find the Newsletter editions section and click Show more
        print("Clicking 'Show more newsletters' 100 times...")
        for click_num in range(1, 100):
            try:
                # Try multiple selectors for the button
                btn = page.locator(
                    "button:has-text('Show more newsletters'), "
                    "button:has-text('Show More Newsletters'), "
                    "a:has-text('Show more newsletters')"
                ).first
                await btn.scroll_into_view_if_needed(timeout=5000)
                await btn.click(timeout=5000)
                print(f"  Clicked 'Show more newsletters' ({click_num}/100)")
                # Wait for new content to load
                await page.wait_for_timeout(2000)
            except Exception as e:
                # Try with get_by_role as fallback
                try:
                    btn = page.get_by_role("button", name=re.compile(r"show more", re.IGNORECASE))
                    await btn.scroll_into_view_if_needed(timeout=5000)
                    await btn.click(timeout=5000)
                    print(f"  Clicked via role selector ({click_num}/80)")
                    await page.wait_for_timeout(2000)
                except Exception:
                    print(f"  Button not found at click {click_num}, stopping. ({e})")
                    break

        # ---- Step 2: Collect all "Go deeper" links from newsletter editions ----
        print("\nCollecting 'Go deeper' links...")
        await page.wait_for_timeout(2000)

        # Get all "Go deeper" links - these are within the newsletter section
        go_deeper_links = await page.locator("a:has-text('Go deeper')").all()
        newsletter_urls = []
        for link in go_deeper_links:
            href = await link.get_attribute("href")
            if href:
                if href.startswith("/"):
                    href = "https://www.axios.com" + href
                newsletter_urls.append(href)

        # Deduplicate while preserving order
        seen = set()
        unique_urls = []
        for url in newsletter_urls:
            if url not in seen:
                seen.add(url)
                unique_urls.append(url)
        newsletter_urls = unique_urls

        print(f"Found {len(newsletter_urls)} newsletter links.")

        if not newsletter_urls:
            print("\nNo newsletter links found. Saving page for debugging...")
            debug_html = await page.content()
            with open("debug_author_page_final.html", "w", encoding="utf-8") as f:
                f.write(debug_html)
            print("Saved to debug_author_page_final.html")
            await context.close()
            return

        # ---- Step 3: Visit each newsletter and extract VC deals ----
        for i, url in enumerate(newsletter_urls, 1):
            print(f"\n[{i}/{len(newsletter_urls)}] Visiting: {url}")
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)

                # Handle potential Cloudflare on newsletter pages too
                title = await page.title()
                if "Just a moment" in title:
                    await wait_for_cloudflare(page, timeout=60000)

                await page.wait_for_timeout(2000)

                # Get full page HTML for parsing
                page_html = await page.content()
                page_soup = BeautifulSoup(page_html, "html.parser")

                # Extract the date from the page
                newsletter_date = extract_newsletter_date(page_soup)

                # Parse deals from this page
                deals = parse_vc_deals(page_html, newsletter_date)
                if deals:
                    print(f"  Found {len(deals)} VC deals (date: {newsletter_date})")
                    all_deals.extend(deals)
                else:
                    print(f"  No VC deals section found (date: {newsletter_date})")

                # Write intermediate results every 25 pages
                if i % 25 == 0 and all_deals:
                    print(f"  [Checkpoint] Saving {len(all_deals)} deals so far...")
                    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=[
                            "company_name", "location", "amount_raised_usd", "round_series",
                            "lead_investors", "keywords", "newsletter_date", "raw_text"
                        ])
                        writer.writeheader()
                        writer.writerows(all_deals)

            except Exception as e:
                print(f"  Error processing {url}: {e}")

        await context.close()

    # ---- Step 4: Export to CSV ----
    print(f"\nWriting {len(all_deals)} deals to {OUTPUT_CSV}...")
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "company_name", "location", "amount_raised_usd", "round_series",
            "lead_investors", "keywords", "newsletter_date", "raw_text"
        ])
        writer.writeheader()
        writer.writerows(all_deals)

    print(f"Done! Exported {len(all_deals)} deals to {OUTPUT_CSV}")


if __name__ == "__main__":
    asyncio.run(main())
