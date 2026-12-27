import asyncio
import re
from collections.abc import KeysView
from functools import partial
from urllib.parse import urljoin

from playwright.async_api import Browser, Page, TimeoutError
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "SPRTSPASS"

CACHE_FILE = Cache(TAG, exp=14_400)

BASE_URL = "https://streamseast.fans"

SPORT_URLS = {
    sport: urljoin(BASE_URL, sport.lower())
    for sport in [
        # "Boxing",
        # "F1",
        # "MLB",
        # "MMA",
        "NBA",
        "NFL",
        # "NHL",
        # "Soccer",
    ]
}


async def process_event(
    url: str,
    url_num: int,
    page: Page,
) -> tuple[str | None, str | None, str | None]:

    captured: list[str] = []

    got_one = asyncio.Event()

    handler = partial(
        network.capture_req,
        captured=captured,
        got_one=got_one,
    )

    page.on("request", handler)

    try:
        resp = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=6_000,
        )

        if not resp or not resp.ok:
            log.error(f"URL {url_num}) Status Code: {resp.status if resp else 'None'}")
            return

        try:
            ifr = page.locator("iframe#player")

            await ifr.wait_for(timeout=1_250)

            ifr_src = await ifr.get_attribute("src")
        except TimeoutError:
            log.warning(f"URL {url_num}) No iframe found.")
            return

        await page.goto(
            ifr_src,
            wait_until="domcontentloaded",
            timeout=2_250,
        )

        wait_task = asyncio.create_task(got_one.wait())

        try:
            await asyncio.wait_for(wait_task, timeout=5)
        except TimeoutError:
            log.warning(f"URL {url_num}) Timed out waiting for M3U8.")
            return

        finally:
            if not wait_task.done():
                wait_task.cancel()

                try:
                    await wait_task
                except asyncio.CancelledError:
                    pass

        if captured:
            if "indianservers" in captured[0].lower():
                log.warning(f"URL {url_num}) Unsuitable M3U8 link captured.")
                return

            log.info(f"URL {url_num}) Captured M3U8")

            return captured[0]
    except Exception as e:
        log.warning(f"URL {url_num}) {e}")
        return

    finally:
        page.remove_listener("request", handler)


async def get_events(cached_keys: KeysView[str]) -> list[Event]:
    now = Time.rn()

    tasks = [network.request(url, log=log) for url in SPORT_URLS.values()]

    results = await asyncio.gather(*tasks)

    events: list[Event] = []

    if not (
        soups := [(HTMLParser(html.content), html.url) for html in results if html]
    ):
        return events

    urls = {
        k: urljoin(f"{url}", k.lower())
        for k, _ in SPORT_URLS.items()
        for _, url in soups
    }

    start_ts = now.delta(minutes=-30).timestamp()
    end_ts = now.delta(minutes=30).timestamp()

    name_ptrn = re.compile(r"^\/match\/\d*-")

    for soup, url in soups:
        sport = next((k for k, v in urls.items() if v == url), "Live Event")

        for event in soup.css("section.lgs > a"):
            if not (href := event.attributes.get("href")):
                continue

            elif not (event_ts := event.attributes.get("data-ts")):
                continue

            event_ts = float(event_ts)

            if not name_ptrn.search(href):
                continue

            name_id = name_ptrn.sub("", href)

            name = " ".join(i.capitalize() for i in name_id.split("-"))

            if not start_ts <= event_ts <= end_ts:
                continue

            elif f"[{sport}] {name} ({TAG})" in cached_keys:
                continue

            events.append(
                Event(
                    sport=sport,
                    name=name,
                    link=urljoin(f"{url}", href),
                    event_ts=event_ts,
                )
            )

    return events


async def scrape(browser: Browser) -> None:
    cached_sources = CACHE_FILE.load()

    valid_sources = {k: v for k, v in cached_sources.items() if v["source"]}

    valid_count = cached_count = len(valid_sources)

    urls.update(valid_sources)

    log.info(f"Loaded {cached_count} event(s) from cache")

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events(cached_sources.keys()):
        log.info(f"Processing {len(events)} URL(s)")

        async with network.event_context(browser) as context:
            for i, ev in enumerate(events, start=1):
                async with network.event_page(context) as page:
                    handler = partial(
                        process_event,
                        url=ev.link,
                        url_num=i,
                        page=page,
                    )

                    source = await network.safe_process(
                        handler,
                        url_num=i,
                        semaphore=network.PW_S,
                        log=log,
                    )

                    tvg_id, logo = leagues.get_tvg_info(ev.sport, ev.name)

                    key = f"[{ev.sport}] {ev.name} ({TAG})"

                    entry = {
                        "source": source,
                        "logo": logo,
                        "refer": ev.link,
                        "timestamp": ev.event_ts,
                        "tvg-id": tvg_id or "Live.Event.us",
                        "link": ev.link,
                    }

                    cached_sources[key] = entry

                if source:
                    valid_count += 1

                    urls[key] = entry

        log.info(f"Collected and cached {valid_count - cached_count} new event(s)")

    else:
        log.info("No new events found")

    CACHE_FILE.write(cached_sources)
