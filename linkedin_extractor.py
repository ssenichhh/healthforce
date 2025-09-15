import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from dateutil import parser as dtparser
from playwright.async_api import async_playwright, Page, BrowserContext, TimeoutError as PWTimeout


# ----------------------------- Constants -------------------------------------

OUT_DIR = "out"
OUT_FILE = os.path.join(OUT_DIR, "li_posts.json")
LOG_FILE = os.path.join(OUT_DIR, "run.log")

EC = {
    "RUN_START": "RUN_START",
    "SESSION_MISSING": "SESSION_MISSING",
    "BROWSER_START": "BROWSER_START",
    "NAV_START": "NAV_START",
    "NAV_OK": "NAV_OK",
    "NAV_FALLBACK": "NAV_FALLBACK",
    "NAV_FAIL": "NAV_FAIL",
    "SCROLL_STEP": "SCROLL_STEP",
    "POST_FOUND": "POST_FOUND",
    "POST_PARSE_ERR": "POST_PARSE_ERR",
    "EXIT_MIN_REACHED": "EXIT_MIN_REACHED",
    "EXIT_TIMEOUT": "EXIT_TIMEOUT",
    "OUTPUT_SAVED": "OUTPUT_SAVED",
    "RUN_DONE": "RUN_DONE",
    "RATE_WAIT": "RATE_WAIT",
}

# ----------------------------- Utilities -------------------------------------


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_out_dir():
    os.makedirs(OUT_DIR, exist_ok=True)


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def extract_numbers(s: str) -> int:
    """Extract first integer from text like '1,234 reactions'."""
    if not s:
        return 0
    m = re.search(r"(\d[\d,.\s]*)", s)
    if not m:
        return 0
    num = re.sub(r"[^\d]", "", m.group(1))
    try:
        return int(num)
    except Exception:
        return 0


def normalize_datetime(raw: str) -> str:
    """
    Convert LinkedIn relative timestamps ('2h', '1 d', '3w', '5 mo', '1 y') or
    absolute strings ('Jun 4, 2024') to ISO-8601 (UTC).
    """
    if not raw:
        return now_utc_iso()

    raw = clean_text(raw)
    m = re.search(r"(\d+)\s*(h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|month|months|y|yr|yrs|year|years)\b",
                  raw, flags=re.IGNORECASE)
    now = datetime.now(timezone.utc)

    try:
        if m:
            qty = int(m.group(1))
            unit = m.group(2).lower()
            if unit in {"h", "hr", "hrs", "hour", "hours"}:
                return (now - timedelta(hours=qty)).isoformat()
            if unit in {"d", "day", "days"}:
                return (now - timedelta(days=qty)).isoformat()
            if unit in {"w", "wk", "wks", "week", "weeks"}:
                return (now - timedelta(weeks=qty)).isoformat()
            if unit in {"mo", "month", "months"}:
                return (now - timedelta(days=30 * qty)).isoformat()
            if unit in {"y", "yr", "yrs", "year", "years"}:
                return (now - timedelta(days=365 * qty)).isoformat()

        dt = dtparser.parse(raw, fuzzy=True)
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat()
    except Exception:
        return now.isoformat()


def pick_first_text(*locators) -> Optional[str]:
    """Helper placeholder for clarity in parsing (logic happens in PostParser)."""
    return None


# ----------------------------- Logging & Pacing -------------------------------


class JsonLogger:
    """Structured JSON logger that writes to out/run.log + prints concise lines."""

    def __init__(self, run_id: str, log_path: str = LOG_FILE):
        self.run_id = run_id
        self.path = log_path
        ensure_out_dir()

    def log(self, code: str, msg: str, extra: Optional[Dict[str, Any]] = None):
        payload = {
            "ts": now_utc_iso(),
            "run_id": self.run_id,
            "event_code": code,
            "msg": msg,
        }
        if extra:
            payload["extra"] = extra
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        print(f"[{code}] {msg}")

    def info(self, code: str, msg: str, **extra):
        self.log(code, msg, extra or None)


class ActionPacer:
    """
    Enforces ~1 action/second average with jitter between micro-steps.
    - human_jitter(): 100–400 ms small waits (between clicks/scrolls)
    - pace(): ensures at least ~0.9–1.2s between loops (soft)
    """

    def __init__(self, logger: JsonLogger, loop_min: float = 0.9, loop_max: float = 1.2):
        self.logger = logger
        self.loop_min = loop_min
        self.loop_max = loop_max
        self._last = 0.0

    async def human_jitter(self, min_ms=100, max_ms=400):
        await asyncio.sleep(random.uniform(min_ms, max_ms) / 1000.0)

    async def pace(self):
        now = time.time()
        if self._last == 0.0:
            self._last = now
            return
        target = self._last + random.uniform(self.loop_min, self.loop_max)
        delay = max(0.0, target - now)
        if delay > 0:
            self.logger.info(EC["RATE_WAIT"], f"sleep {delay:.2f}s")
            await asyncio.sleep(delay)
        self._last = time.time()


# ----------------------------- Data Models -----------------------------------


@dataclass
class PostItem:
    post_id: str
    author_name: str
    posted_at: str
    text: str
    hashtags: List[str]
    links: List[str]
    reactions_count: int
    comments_count: int


# ----------------------------- Parsing Layer ---------------------------------


class PostParser:
    """
    Parses a single post DOM container using multiple selector fallbacks.
    Works for both legacy 'feed-shared-update-v2' and more recent 'update-components' cards.
    """

    def __init__(self, logger: JsonLogger):
        self.log = logger

    async def parse(self, post_el) -> Optional[PostItem]:
        try:
            post_id = await self._get_post_id(post_el)
            if not post_id:
                self.log.info(EC["POST_PARSE_ERR"], "missing post_id")
                return None

            author = await self._get_first_text(
                post_el,
                "span.feed-shared-actor__name",
                "span.update-components-actor__name",
                "a.update-components-actor__meta-link"
            ) or ""

            posted_raw = await self._get_first_text(
                post_el,
                "span.feed-shared-actor__sub-description",
                "span.update-components-actor__sub-description",
                "span.update-components-actor__supplementary-text"
            ) or ""
            posted_at = normalize_datetime(posted_raw)

            text = await self._get_first_text(
                post_el,
                "div.feed-shared-update-v2__description",
                "div.update-components-text",
                "span.break-words"
            ) or ""
            text = clean_text(text)

            links = await self._collect_links(
                post_el,
                [
                    "div.feed-shared-update-v2__description a",
                    "div.update-components-text a",
                    "span.break-words a",
                ]
            )

            # Hashtags
            hashtags = sorted(set(re.findall(r"#\w+", text)))

            # Counts
            reactions = await self._get_first_text(
                post_el,
                "span.social-details-social-counts__reactions-count",
                "span.update-v2-social-activity__indicator--social-proof"
            ) or ""
            comments = await self._get_first_text(
                post_el,
                "span.social-details-social-counts__comments",
                "button.update-v2-social-activity__comment-count"
            ) or ""

            item = PostItem(
                post_id=post_id,
                author_name=clean_text(author),
                posted_at=posted_at,
                text=text,
                hashtags=hashtags,
                links=links,
                reactions_count=extract_numbers(reactions),
                comments_count=extract_numbers(comments),
            )
            return item
        except Exception as e:
            self.log.info(EC["POST_PARSE_ERR"], "exception parsing post", error=str(e))
            return None

    async def _get_post_id(self, post_el) -> Optional[str]:
        for attr in ["data-urn", "data-entity-urn", "data-id"]:
            try:
                val = await post_el.get_attribute(attr)
                if val:
                    return val
            except Exception:
                pass
        try:
            link_el = post_el.locator("a[href*='activity']")
            if await link_el.count() > 0:
                href = await link_el.first.get_attribute("href")
                if href:
                    m = re.search(r"(urn:li:[^/?#]+)", href)
                    if m:
                        return m.group(1)
                    m = re.search(r"/activity/(\d+)", href)
                    if m:
                        return f"urn:li:activity:{m.group(1)}"
        except Exception:
            pass
        return None

    async def _get_first_text(self, post_el, *selectors) -> Optional[str]:
        for sel in selectors:
            try:
                loc = post_el.locator(sel)
                if await loc.count() > 0:
                    txt = await loc.first.inner_text()
                    if txt:
                        return txt
            except Exception:
                continue
        return None

    async def _collect_links(self, post_el, selectors: List[str]) -> List[str]:
        urls: List[str] = []
        for sel in selectors:
            try:
                anchors = post_el.locator(sel)
                if await anchors.count() == 0:
                    continue
                count = await anchors.count()
                for i in range(count):
                    href = await anchors.nth(i).get_attribute("href")
                    if href and href.startswith("http"):
                        urls.append(href)
            except Exception:
                continue
        seen = set()
        out = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out


# ----------------------------- Session / Navigation ---------------------------


class SessionManager:
    """Ensures we reuse only storage_state.json (no creds persisted)."""

    def __init__(self, storage_path: str, logger: JsonLogger):
        self.storage_path = storage_path
        self.log = logger

    def ensure(self):
        if not os.path.exists(self.storage_path):
            self.log.info(EC["SESSION_MISSING"],
                          f"storage state '{self.storage_path}' not found. "
                          f"Create it via: playwright codegen --save-storage {self.storage_path} https://www.linkedin.com/login")
            raise FileNotFoundError(self.storage_path)


class Navigator:
    """Navigates to profile and Posts tab with fallback to direct URL."""

    def __init__(self, page: Page, logger: JsonLogger, pacer: ActionPacer):
        self.page = page
        self.log = logger
        self.pacer = pacer

    async def goto_posts(self, profile_url: str):
        await self.page.goto(profile_url, timeout=60000)
        await self.pacer.human_jitter()

        try:
            await self.page.get_by_role("link", name=re.compile(r"Posts", re.I)).click(timeout=5000)
            self.log.info(EC["NAV_OK"], "clicked Posts tab")
            await self.pacer.human_jitter()
            return
        except Exception:
            self.log.info(EC["NAV_FALLBACK"], "Posts tab click failed; trying direct /recent-activity/posts/ URL")

        clean = profile_url.split("?")[0].rstrip("/")
        posts_url = f"{clean}/recent-activity/posts/"
        await self.page.goto(posts_url, timeout=60000)
        await self.pacer.human_jitter()

        ok = await self._await_posts_container()
        if not ok:
            raise RuntimeError("Could not load Posts page")

    async def _await_posts_container(self) -> bool:
        try:
            await self.page.wait_for_selector(
                "div.feed-shared-update-v2, article:has(div.update-components-actor)",
                timeout=8000
            )
            self.log.info(EC["NAV_OK"], "posts container present")
            return True
        except PWTimeout:
            self.log.info(EC["NAV_FAIL"], "posts container not found")
            return False


# ----------------------------- Extractor Core --------------------------------


class LinkedInExtractor:
    def __init__(
        self,
        profile_url: str,
        storage_state: str,
        min_posts: int = 5,
        timeout_sec: int = 60,
        headless: bool = True,
        slow_mo_ms: int = 120,
        out_file: str = OUT_FILE,
        logger: Optional[JsonLogger] = None
    ):
        self.profile_url = profile_url
        self.storage_state = storage_state
        self.min_posts = min_posts
        self.timeout_sec = timeout_sec
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        self.out_file = out_file
        self.run_id = str(uuid.uuid4())
        self.log = logger or JsonLogger(self.run_id)
        self.pacer = ActionPacer(self.log)
        self.parser = PostParser(self.log)

    async def run(self):
        ensure_out_dir()
        self.log.info(EC["RUN_START"], "run started", profile_url=self.profile_url, min_posts=self.min_posts)

        SessionManager(self.storage_state, self.log).ensure()

        async with async_playwright() as pw:
            self.log.info(EC["BROWSER_START"], "launching chromium",
                          headless=self.headless, slow_mo_ms=self.slow_mo_ms)
            browser = await pw.chromium.launch(headless=self.headless, slow_mo=self.slow_mo_ms)
            context: BrowserContext = await browser.new_context(storage_state=self.storage_state)
            page: Page = await context.new_page()

            # Navigate
            self.log.info(EC["NAV_START"], "opening profile")
            nav = Navigator(page, self.log, self.pacer)
            await nav.goto_posts(self.profile_url)

            posts = await self._scroll_and_collect(page)

            result = {
                "run_id": self.run_id,
                "profile_url": self.profile_url,
                "fetched_at": now_utc_iso(),
                "total_posts": len(posts),
                "posts": [asdict(p) for p in posts],
            }
            with open(self.out_file, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2, ensure_ascii=False)
            self.log.info(EC["OUTPUT_SAVED"], f"saved {len(posts)} posts", path=self.out_file)

            await context.close()
            await browser.close()
            self.log.info(EC["RUN_DONE"], "done")

    async def _scroll_and_collect(self, page: Page) -> List[PostItem]:
        start = time.time()
        seen_ids: set[str] = set()
        items: List[PostItem] = []

        while True:
            posts_loc = page.locator("div.feed-shared-update-v2, article:has(div.update-components-actor)")
            count = await posts_loc.count()

            for i in range(count):
                el = posts_loc.nth(i)
                item = await self.parser.parse(el)
                if not item or not item.post_id:
                    continue
                if item.post_id in seen_ids:
                    continue
                seen_ids.add(item.post_id)
                items.append(item)
                self.log.info(EC["POST_FOUND"], item.post_id)

            if len(items) >= self.min_posts:
                self.log.info(EC["EXIT_MIN_REACHED"], f"collected {len(items)} posts")
                break

            if time.time() - start > self.timeout_sec:
                self.log.info(EC["EXIT_TIMEOUT"], f"timeout reached with {len(items)} posts")
                break

            await page.mouse.wheel(0, 1600)
            self.log.info(EC["SCROLL_STEP"], "scroll")
            await self.pacer.human_jitter()
            await self.pacer.pace()

        return items


# ----------------------------- CLI -------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="LinkedIn Recent Posts Extractor")
    p.add_argument("--profile-url", required=True, help="e.g., https://www.linkedin.com/in/juansebastianmd/")
    p.add_argument("--min-posts", type=int, default=5, help="Minimum number of posts to collect")
    p.add_argument("--timeout", type=int, default=60, help="Stop scrolling after N seconds")
    p.add_argument("--storage", default="storage_state.json", help="Playwright storage_state.json (cookies only)")
    p.add_argument("--headless", type=lambda v: v.lower() == "true", default=True, help="true|false")
    p.add_argument("--slow-mo", type=int, default=120, help="Playwright slow_mo in ms")
    return p.parse_args()


async def amain():
    ensure_out_dir()
    args = parse_args()
    extractor = LinkedInExtractor(
        profile_url=args.profile_url,
        storage_state=args.storage,
        min_posts=args.min_posts,
        timeout_sec=args.timeout,
        headless=args.headless,
        slow_mo_ms=args.slow_mo,
    )
    await extractor.run()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except FileNotFoundError as e:
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)