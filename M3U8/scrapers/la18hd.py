import re
from collections import defaultdict
from collections.abc import KeysView
from functools import partial
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "LA18"

CACHE_FILE = Cache(TAG, exp=14_400)

API_FILE = Cache(f"{TAG}-api", exp=19_800)

BASE_URL = "https://la18tv.su"


async def process_event(url: str, url_num: int) -> str | None:
    if not (
        event_data := await network.request(
            url,
            url_num,
            headers={
                "Referer": BASE_URL,
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
            },
            log=log,
        )
    ):
        return

    valid_m3u8 = re.compile(r'"src"\s?:"([^"]*)"', re.I)

    if not (match := valid_m3u8.search(event_data.text)):
        log.warning(f"URL {url_num}) No M3U8 found")
        return

    splits = urlsplit(match[1])

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "ip"]

    log.info(f"URL {url_num}) Captured M3U8")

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


async def scrape() -> None:
    cached_sources = CACHE_FILE.load()

    valid_sources = {k: v for k, v in cached_sources.items() if v["source"]}

    valid_count = cached_count = len(valid_sources)

    urls.update(valid_sources)

    log.info(f"Loaded {cached_count} event(s) from cache")

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events(cached_sources.keys()):
        log.info(f"Processing {len(events)} URL(s)")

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
                "logo": logo,
                "refer": ev.link,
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
