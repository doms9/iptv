from collections.abc import KeysView
from functools import partial
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from playwright.async_api import Browser

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "STRMXHD"

CACHE_FILE = Cache(TAG, exp=19_800)

BASE_URL = "https://streamxhd1.com"


def clean(s: str) -> str:
    splits = urlsplit(s)

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "ip"]

    return urlunsplit(splits._replace(query=urlencode(params)))


async def get_events(cached_keys: KeysView[str]) -> list[Event]:
    events: list[Event] = []

    if not (
        api_req := await network.request(
            urljoin(BASE_URL, "eventos.json"),
            log=log,
        )
    ):
        return events

    elif not (api_data := api_req.json()):
        return events

    now = Time.rn()

    for event in api_data.get("sports", []):
        if not (sport_leagues := event.get("leagues")):
            continue

        for league in sport_leagues:
            sport = league["name"]

            if not (league_events := league.get("events")):
                continue

            for event_info in league_events:
                name = event_info["title"]

                event_time = event_info["time"]

                event_dt = Time.from_str(event_time, tz_name="EST")

                if event_dt.date() != now.date():
                    continue

                elif not (event_servers := event_info.get("servers")):
                    continue

                event_links = {
                    x["url"]: x["name"] for x in event_servers if ".php" in x["url"]
                }

                events.extend(
                    Event(
                        sport=sport,
                        name=f"{name} | {lang}",
                        link=link,
                        timestamp=now.timestamp(),
                    )
                    for link, lang in event_links.items()
                    if f"[{sport}] {name} | {lang} ({TAG})" not in cached_keys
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
                        network.process_event,
                        url=ev.link,
                        url_num=i,
                        page=page,
                        log=log,
                    )

                    source = await network.safe_process(
                        handler,
                        url_num=i,
                        semaphore=network.PW_S,
                        log=log,
                    )

                    key = f"[{ev.sport}] {ev.name} ({TAG})"

                    tvg_id, logo = leagues.get_tvg_info(ev.sport, ev.name)

                    entry = {
                        "source": source,
                        "logo": logo,
                        "refer": ev.link,
                        "timestamp": ev.timestamp,
                        "tvg-id": tvg_id or "Live.Event.us",
                    }

                    cached_sources[key] = entry

                    if source:
                        valid_count += 1

                        entry["source"] = clean(entry["source"])

                        urls[key] = entry

        log.info(f"Collected and cached {valid_count - cached_count} new event(s)")

    else:
        log.info("No new events found")

    CACHE_FILE.write(cached_sources)
