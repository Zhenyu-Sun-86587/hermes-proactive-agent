"""Polling and parsing of user-managed RSS/Atom observation sources."""

import ipaddress
import re
from dataclasses import dataclass
from http.client import HTTPException
from time import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class Source:
    url: str
    high: bool = False
    broad: bool = False
    exclude_keywords: tuple[str, ...] = ()


SOURCES = {
    "hacker-news": Source("https://news.ycombinator.com/rss", broad=True),
    "hermes-releases": Source("https://github.com/NousResearch/hermes-agent/releases.atom",
                              high=True, exclude_keywords=("canary",)),
}
POLL_INTERVAL = 1800


def validate_source_name(name):
    if not isinstance(name, str):
        raise ValueError("RSS 源名称必须是字符串")
    cleaned = name.strip()
    if not _NAME_RE.fullmatch(cleaned):
        raise ValueError("RSS 源名称仅允许小写字母、数字、下划线或连字符（1~64 位）")
    return cleaned


def validate_feed_url(url):
    if not isinstance(url, str):
        raise ValueError("RSS 地址必须是字符串")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch.isspace() for ch in cleaned):
        raise ValueError("请输入有效的 RSS URL（不超过 2048 字符且不含空白）")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("RSS 地址必须使用 http 或 https 协议")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("RSS 地址不允许包含用户名或密码")
    host = parsed.hostname.lower()
    if host in ("localhost", "0.0.0.0") or host.endswith((".localhost", ".local")):
        raise ValueError("RSS URL 不能指向本机或内网地址")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                           or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
        raise ValueError("RSS URL 不能指向私有或回环 IP")
    return cleaned


def normalize_excludes(words):
    if words is None:
        return ()
    if not isinstance(words, (list, tuple)):
        raise ValueError("exclude_keywords 必须是字符串列表")
    result = []
    seen = set()
    for item in words:
        if not isinstance(item, str):
            raise ValueError("排除词必须是字符串")
        cleaned = item.strip()
        if not cleaned:
            continue
        if len(cleaned) > 64:
            raise ValueError("单个排除词不能超过 64 字符")
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            result.append(cleaned)
        if len(result) > 32:
            raise ValueError("排除词最多 32 个")
    return tuple(result)


def is_excluded(entry, exclude_keywords):
    if not exclude_keywords:
        return False
    entry_id, title, link, summary = entry
    haystack = f"{entry_id or ''} {title or ''} {link or ''} {summary or ''}".casefold()
    return any(k.casefold() in haystack for k in exclude_keywords if k)


def is_prerelease(entry):
    return is_excluded(entry, ("canary",))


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
    tid = engine.store.track_id
    for name, source in engine.sources().items():
        with engine.store.transaction() as db:
            if engine.store.is_paused():
                return
            epoch = engine.store.get("generation", 0) if tid == "general" else engine.store.track(tid)["generation"]
            claimed = db.execute(
                "UPDATE feeds SET last_poll=? WHERE track_id=? AND name=? AND enabled=1 "
                "AND (last_poll IS NULL OR last_poll<=?)",
                (now, tid, name, now - POLL_INTERVAL),
            ).rowcount
        if not claimed:
            continue
        try:
            entries = list(parse_feed(fetch_feed(source.url)))
        except (OSError, HTTPException, ET.ParseError, ValueError) as exc:
            engine.store.log("rss.failure", {"source": name, "error": str(exc)}, now)
            continue
        engine.ingest(name, entries, now, epoch)


def poll_all(store, now=None, fetch_feed=fetch):
    """Poll enabled feeds across all active business tracks without cross-track leakage."""
    from .engine import Engine, track_policy

    if store.get("paused", False):
        return
    rows = store.db.execute(
        "SELECT id FROM tracks WHERE kind='business' AND deleted_at IS NULL AND enabled=1 AND paused=0"
    ).fetchall()
    for row in rows:
        tstore = store.for_track(row["id"])
        tengine = Engine(tstore, track_policy(tstore))
        if now is None and fetch_feed is fetch:
            poll(tengine)
        else:
            poll(tengine, now=now, fetch_feed=fetch_feed)
