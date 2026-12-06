"""Polling and parsing of the two built-in observation sources."""

from dataclasses import dataclass
from http.client import HTTPException
from time import time
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


@dataclass(frozen=True)
class Source:
    url: str
    high: bool = False
    broad: bool = False
    skip_prerelease: bool = False


SOURCES = {
    "hacker-news": Source("https://news.ycombinator.com/rss", broad=True),
    "hermes-releases": Source("https://github.com/NousResearch/hermes-agent/releases.atom",
                              high=True, skip_prerelease=True),
}
POLL_INTERVAL = 1800


def is_prerelease(entry):
    entry_id, title, link, _ = entry
    return "canary" in f"{entry_id or ''} {title or ''} {link or ''}".casefold()


def parse_feed(payload):
    root = ET.fromstring(payload)
    if root.tag == "{http://www.w3.org/2005/Atom}feed":
        for entry in root.findall("{*}entry"):
            link = next((el.get("href", "") for el in entry.findall("{*}link")
                         if el.get("rel", "alternate") == "alternate"), "")
            yield (entry.findtext("{*}id"), entry.findtext("{*}title", ""),
                   link, entry.findtext("{*}summary") or entry.findtext("{*}content", ""))
    elif root.tag == "rss":
        for item in root.findall("./channel/item"):
            link = item.findtext("link", "")
            yield (item.findtext("guid") or link, item.findtext("title", ""),
                   link, item.findtext("description", ""))
    else:
        raise ValueError(f"Unsupported feed root: {root.tag}")


def fetch(url):
    request = Request(url, headers={"User-Agent": "Hermes-Proactive-Agent/0.1"})
    with urlopen(request, timeout=10) as response:
        return response.read(2_000_000)


def poll(engine, now=None, fetch_feed=fetch):
    """Reserve the poll slot first and recheck pause/source state at commit."""
    now = time() if now is None else now
    for name, source in SOURCES.items():
        with engine.store.transaction() as db:
            if engine.store.get("paused", False):
                return
            epoch = engine.store.get("generation", 0)
            claimed = db.execute(
                "UPDATE feeds SET last_poll=? WHERE name=? AND enabled=1 "
                "AND (last_poll IS NULL OR last_poll<=?)",
                (now, name, now - POLL_INTERVAL),
            ).rowcount
        if not claimed:
            continue
        try:
            entries = list(parse_feed(fetch_feed(source.url)))
        except (OSError, HTTPException, ET.ParseError, ValueError) as exc:
            engine.store.log("rss.failure", {"source": name, "error": str(exc)}, now)
            continue
        engine.ingest(name, entries, now, epoch)
