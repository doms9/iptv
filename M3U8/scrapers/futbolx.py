import asyncio
import re
from collections.abc import KeysView
from dataclasses import dataclass
from functools import partial
from itertools import chain
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "FUTBOLX"

CACHE_FILE = Cache(TAG, exp=14_400)

BASE_URL = "https://www.futbol-x.top"

SPORT_URLS = [
    urljoin(BASE_URL, f"api/{sport}.json")
    for sport in [
        "americanfootball",
        # "baseball",
        "basketball",
        "darts",
        "fights",
        "football",
        # "golf",
        "motorsports",
        "nhl",
        "others",
        # "rugby",
        "tennis",
        "wrestling",
    ]
]


@dataclass(kw_only=True, slots=True)
class FUTEvent(Event):
    logo: str | None = None


async def process_event(url: str, url_num: int) -> str | None:
    splits = urlsplit(url)

    if not (
        event_data := await network.request(
            urljoin(BASE_URL, "api/token.js"),
            url_num,
            params={
                "path": splits.path,
                "sourceHost": splits.netloc,
                "expires": CACHE_FILE.exp,
            },
            headers={"Referer": BASE_URL},
            log=log,
        )
    ):
        return

    event_json = event_data.json()

    if not (source_url := event_json.get("url")):
        log.warning(f"URL {url_num}) No source found.")
        return

    log.info(f"URL {url_num}) Captured M3U8")

    splits = urlsplit(source_url)

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "remote"]

    return urlunsplit(splits._replace(query=urlencode(params)))


async def get_events(cached_keys: KeysView[str]) -> list[FUTEvent]:
    now = Time.rn()

    events: list[FUTEvent] = []

    tasks = [network.request(url, log=log) for url in SPORT_URLS]

    results = await asyncio.gather(*tasks)

    if not (
        api_data := [
            *chain.from_iterable(r.json().get("streams", {}) for r in results if r)
        ]
    ):
        return events

    start_dt = now.delta(minutes=-30)
    end_dt = now.delta(minutes=30)

    ptrn = re.compile(r"^(https?:\/\/)?(www\.)?.*\.m3u8$", re.I)

    for event in api_data:
        if not (streams := event.get("streams")):
            continue

        for event_info in streams:
            if not all(
                values := [
                    event_info.get(k)
                    for k in (
                        "name",
                        "tag",
                        "starts_at",
                        "streams",
                    )
                ]
            ):
                continue

            name, sport, event_time, event_streams = values

            poster = event_info.get("poster")

            event_dt = Time.from_str(event_time, tz_name="MSK")

            if not start_dt <= event_dt <= end_dt:
                continue

            for stream_info in event_streams:
                if not (source := stream_info.get("url")):
                    continue

                elif not ptrn.search(source):
                    continue

                event_name = f"{name} | {stream_info['title']}"

                if f"[{sport}] {event_name} ({TAG})" in cached_keys:
                    continue

                events.append(
                    FUTEvent(
                        sport=sport,
                        name=event_name,
                        logo=poster,
                        link=source,
                        timestamp=now.timestamp(),
                        event_ts=event_dt.timestamp(),
                    )
                )

    return events


async def scrape() -> None:
    cached_sources = CACHE_FILE.load()

    valid_count = cached_count = len(
        valid_sources := {k: v for k, v in cached_sources.items() if v["source"]}
    )

    urls.update(valid_sources)

    log.info(f"Loaded {valid_count} event(s) from cache")

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events(cached_sources.keys()):
        log.info(f"Processing {len(events)} new URL(s)")

        for i, ev in enumerate(events, start=1):
            handler = partial(
                process_event,
                url=ev.link,
                url_num=i,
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
                "logo": ev.logo or logo,
                "refer": BASE_URL,
                "timestamp": ev.timestamp,
                "tvg-id": tvg_id or "Live.Event.us",
            }

            cached_sources[key] = entry

            if source:
                valid_count += 1

                urls[key] = entry

        log.info(f"Collected and cached {valid_count - cached_count} new event(s)")

    else:
        log.info("No new events found")

    CACHE_FILE.write(cached_sources)
