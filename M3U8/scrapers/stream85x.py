import base64
import json
import re
from collections import defaultdict
from functools import partial
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "STRM85X"

CACHE_FILE = Cache(TAG, exp=19_800)

BASE_URL = "https://stream85x.sbs"


def decode(data: list[tuple[int, str]], z: int) -> str:
    result = []

    for _, encoded in sorted(data, key=lambda e: e[0]):
        dec = base64.b64decode(encoded).decode("latin-1")

        digits = re.sub(r"[^0-9]", "", dec)

        code = int(digits) - z if digits else 0

        result.append(chr(code & 0xFFFF))

    return "".join(result)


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

    embed_list_ptrn = re.compile(r"var\s+data\s*=\s*(\[.*?\])\s*,\s*k\s*=", re.S)

    num_returns_ptrn = re.compile(r"return\s+(\d+)")

    if not (embed_match := embed_list_ptrn.search(event_data.text)):
        log.warning(f"URL {url_num}) Unable to decode embedded list")
        return

    elif not (nums_match := num_returns_ptrn.findall(event_data.text)):
        log.warning(f"URL {url_num}) Unable to find number returns")
        return

    embed_list: list[tuple[int, str]] = json.loads(embed_match[1])

    x, y = map(int, nums_match[:2])

    if not (m3u8 := decode(embed_list, x + y)):
        log.warning(f"URL {url_num}) Unable to decode url")
        return

    splits = urlsplit(m3u8)

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "ip"]

    log.info(f"URL {url_num}) Captured M3U8")

    return urlunsplit(splits._replace(query=urlencode(params)))


async def get_events() -> list[Event]:
    now = Time.rn()

    events: list[Event] = []

    if not (
        api_req := await network.request(
            urljoin(BASE_URL, "json/agenda888.json"),
            log=log,
        )
    ):
        return events

    counter: dict[str, int] = defaultdict(int)

    api_data: list[dict[str, str]] = api_req.json()

    for event_info in api_data:
        if not all(
            values := [
                event_info.get(x)
                for x in (
                    "title",
                    "link",
                    "date",
                )
            ]
        ):
            continue

        title, link, event_date = values

        if event_date != f"{now.date()}":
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

        # if not (url_splits := urlsplit(link)).query:
        #     continue

        # elif not dict(parse_qsl(url_splits.query)).get("stream"):
        #     continue

        name = (
            f"{name.split("|")[0].strip()} | {lang}"
            if (lang := event_info.get("language", "").capitalize())
            else f"{name.split("|")[0].strip()}"
        )

        counter[name] += 1

        events.append(
            Event(
                sport=sport,
                name=f"{name} {counter[name]}",
                link=link,
                timestamp=now.timestamp(),
            )
        )

    return events


async def scrape() -> None:
    if cached_sources := CACHE_FILE.load():
        urls.update({k: v for k, v in cached_sources.items() if v["source"]})

        log.info(f"Loaded {len(urls)} event(s) from cache")

        return

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events():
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
                urls[key] = entry

        log.info(f"Collected and cached {len(urls)} event(s)")

    else:
        log.info("No events found")

    CACHE_FILE.write(cached_sources)
