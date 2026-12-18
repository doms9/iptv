import re
from collections import defaultdict
from collections.abc import KeysView
from functools import partial
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from playwright.async_api import Browser

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "LA18"

CACHE_FILE = Cache(TAG, exp=14_400)

API_FILE = Cache(f"{TAG}-api", exp=19_800)

BASE_URL = "https://la18tv.su"


def clean(s: str) -> str:
    splits = urlsplit(s)

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "ip"]

    return urlunsplit(splits._replace(query=urlencode(params)))


async def get_events(cached_keys: KeysView[str]) -> list[Event]:
    now = Time.rn()

    events: list[Event] = []

    if not (api_data := API_FILE.load(per_entry=False, ts_index=-1)):
        log.info("Refreshing API cache")

        api_data = [{"timestamp": now.timestamp()}]

        if r := await network.request(
            urljoin(BASE_URL, "eventos/json/agenda123.json"),
            log=log,
        ):
            api_data: list[dict[str, Any]] = r.json()

            api_data[-1]["timestamp"] = now.timestamp()

        API_FILE.write(api_data)

    counter: dict[str, int] = defaultdict(int)

    start_dt = now.delta(minutes=-30)
    end_dt = now.delta(minutes=30)

    for event_info in api_data:
        if not all(
            values := [
                event_info.get(x)
                for x in (
                    "title",
                    "category",
                    "date",
                    "time",
                    "link",
                )
            ]
        ):
            continue

        title, sport, event_date, event_time, link = values

        event_dt = Time.from_str(
            f"{event_date} {event_time}",
            fmt="%Y-%m-%d %H:%M",
            tz_name="EST",
        )

        if not start_dt <= event_dt <= end_dt:
            continue

        try:
            sport, name = (
                i.strip()
                for i in re.split(
                    r"[:–-]",
                    title,
                    maxsplit=1,
                )
            )
        except ValueError:
            sport, name = "Live Event", title

        if not (url_splits := urlsplit(link)).query:
            continue

        elif not dict(parse_qsl(url_splits.query)).get("stream"):
            continue

        if not link.startswith(BASE_URL):
            link: str = urlunsplit(url_splits._replace(netloc=BASE_URL.split("/")[-1]))

        name = (
            f"{name.split("|")[0].strip()} | {lang}"
            if (lang := event_info.get("language", "").capitalize())
            else f"{name.split("|")[0].strip()}"
        )

        counter[name] += 1

        if f"[{sport}] {name} {counter[name]} ({TAG})" in cached_keys:
            continue

        events.append(
            Event(
                sport=sport,
                name=f"{name} {counter[name]}",
                link=link.strip(),
                timestamp=event_dt.timestamp(),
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
                        network.process_event,
                        url=ev.link,
                        url_num=i,
                        page=page,
                        log=log,
                    )

                    source = await network.safe_process(
                        handler,
                        url_num=i,
                        semaphore=network.HTTP_S,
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
