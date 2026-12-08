#!/usr/bin/env python3
"""Collect observability news from official feeds into the item registry.

Reads config/sources.json, fetches every enabled feed, normalizes entries,
drops anything older than MAX_AGE_DAYS, applies the MVP editorial filters and
merges new items into data/news-registry.json. This script never sends emails.

The publication date of an entry is read before its update date: an Atom feed
that re-edits an old entry refreshes <updated> while <published> stays put, and
reading them as one field let stale items re-enter the window every time they
were touched. The update date is kept in its own field and only used when the
entry carries no publication date at all.

A fetch is retried only on transient failures. A 404, a 410 or a malformed XML
body fails at once, and any feed that could not be read makes the run exit
non-zero, so a broken source shows up as a failed job instead of a line in the
log. Feeds listed in TOLERATED_SOURCES are the exception: their failures are
reported as warnings and do not fail the run, because their CDN blocks the
runner's address range often enough that a red job would stop meaning anything.
The registry is still written before the non-zero exit, so items from the feeds
that did work are never lost, and last_successful_run is only advanced when
every feed that counts was read.

Usage:
    python3 scripts/collect.py             # collect and update the registry
    python3 scripts/collect.py --dry-run   # print a summary, write nothing
"""

import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import certifi

CONFIG_PATH = Path("config/sources.json")
REGISTRY_PATH = Path("data/news-registry.json")

MAX_AGE_DAYS = 30

# Some vendor CDNs reject non-browser agents with 403, Splunk among them, so
# the collector presents a browser agent and asks for a feed explicitly.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
FEED_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": (
        "application/rss+xml, application/atom+xml, "
        "application/xml;q=0.9, */*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# The Splunk CDN answers 403 intermittently, so a single attempt is not enough.
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = 5

# Statuses that can clear on a second attempt. Everything else is permanent.
TRANSIENT_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}

# Sources whose CDN blocks the GitHub runner address range often enough that a
# red job would stop being a signal. Their failures are reported as warnings and
# do not fail the run. Remove an id from this set once its feed is reliable.
TOLERATED_SOURCES = {"splunk_security_advisories"}

PRERELEASE_PATTERN = re.compile(
    r"[-.](rc|alpha|beta|nightly|preview)", re.IGNORECASE
)
COMPONENT_PATTERN = re.compile(r"^cmd/")
ANNOUNCEMENT_PATTERN = re.compile(
    r"(announc|releas|generally available|now available|launch|introducing)",
    re.IGNORECASE,
)
COMMUNITY_PATTERN = re.compile(
    r"(working group|election|governance|survey|kubecon|humans of|"
    r"community|meetup|podcast|webinar|meeting|office hours)",
    re.IGNORECASE,
)

EXCLUDED_PRERELEASE = "prerelease_or_nightly"
EXCLUDED_COMPONENT = "component_release"
EXCLUDED_NOT_ANNOUNCEMENT = "not_a_product_announcement"
EXCLUDED_COMMUNITY = "community_content"
EXCLUDED_DUPLICATE_CROSS_SOURCE = "duplicate_cross_source"


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(element, names):
    for child in element:
        if local_name(child.tag) in names:
            return (child.text or "").strip()
    return ""


def entry_link(element):
    """Return the alternate link of an entry, falling back to any link.

    Atom allows several <link> children per entry, and the order is not
    guaranteed. Preferring rel="alternate" keeps the item pointing at the
    article instead of at the feed itself.
    """
    fallback = ""

    for child in element:
        if local_name(child.tag) != "link":
            continue

        href = child.attrib.get("href")
        value = (href or child.text or "").strip()
        if not value:
            continue

        if child.attrib.get("rel", "alternate") == "alternate":
            return value

        fallback = fallback or value

    return fallback


def parse_entries(xml_content):
    """Split the publication date from the update date of every entry.

    The two are read into separate keys on purpose. Merging them into one
    field let the document order decide which one won, and an Atom entry that
    carries <updated> before <published> was dated by its last edit.
    """
    root = ET.fromstring(xml_content)
    entries = []

    for element in root.iter():
        if local_name(element.tag) not in {"item", "entry"}:
            continue

        entries.append({
            "entry_id": child_text(element, {"id", "guid"}),
            "title": child_text(element, {"title"}),
            "link": entry_link(element),
            "published": child_text(
                element, {"pubDate", "published", "issued", "date"}
            ),
            "updated": child_text(element, {"updated", "modified"}),
        })

    return entries


def is_transient(error):
    """True for failures worth another attempt.

    A 403 from a CDN that rate-limits, a 503, a reset connection or a timeout
    can clear on a second try. A 404, a 410 or a malformed XML body will not,
    so retrying them only delays the run and hides the real cause.
    """
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_HTTP_STATUS
    if isinstance(error, urllib.error.URLError):
        return True
    return isinstance(error, (TimeoutError, ConnectionError, ssl.SSLError))


def fetch_feed(url):
    """Fetch and parse a feed, retrying only transient failures."""
    context = ssl.create_default_context(cafile=certifi.where())
    last_error = None

    for attempt in range(1, FETCH_ATTEMPTS + 1):
        request = urllib.request.Request(url, headers=FEED_HEADERS)

        try:
            with urllib.request.urlopen(
                request,
                timeout=30,
                context=context,
            ) as response:
                return parse_entries(response.read())
        except Exception as error:
            last_error = error
            if not is_transient(error) or attempt == FETCH_ATTEMPTS:
                break
            time.sleep(FETCH_BACKOFF_SECONDS * attempt)

    raise last_error


def normalize_date(raw_date):
    if not raw_date:
        return None

    parsed = None

    try:
        parsed = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc).isoformat()


def parse_published(raw_date):
    """Return an aware UTC datetime for a feed date, or None."""
    iso_date = normalize_date(raw_date)
    if iso_date is None:
        return None
    return datetime.fromisoformat(iso_date)


def entry_dates(entry):
    """Publication date first, update date kept apart and used as fallback.

    A feed that re-edits an old entry refreshes <updated> and leaves
    <published> untouched. Taking the update date as the publication date made
    the item look new on every edit, which is how stale items kept reaching the
    digest. The publication date now wins whenever it exists.
    """
    published = parse_published(entry["published"])
    updated = parse_published(entry["updated"])

    if published is None:
        published = updated

    return published, updated


def is_recent(published, max_age_days=MAX_AGE_DAYS):
    """False when the entry is older than the window or has no date."""
    if published is None:
        return False
    return published >= datetime.now(timezone.utc) - timedelta(days=max_age_days)


def normalize_url(url):
    if not url:
        return ""

    parts = urlsplit(url.strip())
    query = "&".join(
        part for part in parts.query.split("&")
        if part and not part.lower().startswith(("utm_",))
    )

    return urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path.rstrip("/"),
        query,
        "",
    ))


def apply_filters(source, entry, item):
    if source["type"] == "releases":
        if COMPONENT_PATTERN.match(entry["title"]):
            item["status"] = "excluded"
            item["exclusion_reason"] = EXCLUDED_COMPONENT
            return

        release_text = f"{entry['title']} {entry['link']} {entry['entry_id']}"

        if PRERELEASE_PATTERN.search(release_text):
            item["status"] = "excluded"
            item["exclusion_reason"] = EXCLUDED_PRERELEASE
            return

        return

    # Blog sources: the MVP digest only carries product announcements.
    if COMMUNITY_PATTERN.search(entry["title"]):
        item["status"] = "excluded"
        item["exclusion_reason"] = EXCLUDED_COMMUNITY
        return

    if not ANNOUNCEMENT_PATTERN.search(entry["title"]):
        item["status"] = "excluded"
        item["exclusion_reason"] = EXCLUDED_NOT_ANNOUNCEMENT


def build_item(source, entry, seen_at, published, updated):
    item = {
        "source": source["id"],
        "source_url": source["url"],
        "source_item_id": entry["entry_id"] or None,
        "title": entry["title"],
        "published_at": published.isoformat(),
        "updated_at": updated.isoformat() if updated else None,
        "tool": source["tool"],
        "canonical_url": normalize_url(entry["link"]),
        "status": "eligible",
        "exclusion_reason": None,
        "first_seen_at": seen_at,
        "sent_at": None,
        "related_urls": [],
    }

    apply_filters(source, entry, item)
    return item


def is_duplicate(existing, source_id, entry_id_value, canonical_url):
    if existing.get("source") != source_id:
        return False

    if entry_id_value and existing.get("source_item_id") == entry_id_value:
        return True

    return bool(canonical_url) and canonical_url == existing.get("canonical_url", "")


def deduplicate_cross_source(items, source_types):
    """Exclude eligible duplicate URLs across sources, preferring release feeds."""
    groups = {}

    for index, item in enumerate(items):
        if item.get("status") not in {"eligible", "sent"}:
            continue

        canonical_url = item.get("canonical_url")
        if canonical_url:
            groups.setdefault(canonical_url, []).append((index, item))

    excluded_count = 0

    for candidates in groups.values():
        source_ids = {item.get("source") for _, item in candidates}
        if len(candidates) < 2 or len(source_ids) < 2:
            continue

        # Keep an already-sent item first, otherwise prefer an official release
        # entry over a blog entry. The earlier registry item breaks ties.
        winner_index, winner = max(
            candidates,
            key=lambda pair: (
                pair[1].get("status") == "sent",
                source_types.get(pair[1].get("source")) == "releases",
                -pair[0],
            ),
        )

        for index, item in candidates:
            if index == winner_index:
                continue
            if item.get("status") != "eligible":
                continue
            if item.get("source") == winner.get("source"):
                continue

            item["status"] = "excluded"
            item["exclusion_reason"] = EXCLUDED_DUPLICATE_CROSS_SOURCE
            excluded_count += 1

    return excluded_count


def main():
    dry_run = "--dry-run" in sys.argv
    now = datetime.now(timezone.utc).isoformat()

    if not CONFIG_PATH.is_file() or not REGISTRY_PATH.is_file():
        print("Missing config/sources.json or data/news-registry.json")
        return 1

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    items = registry.get("items", [])
    source_types = {
        source["id"]: source["type"]
        for source in config["sources"]
    }

    failed_sources = []
    tolerated_failures = []

    for source in config["sources"]:
        if not source.get("enabled", False):
            continue

        try:
            entries = fetch_feed(source["url"])
        except Exception as error:
            print(f"{source['id']}: FETCH ERROR: {error}", file=sys.stderr)
            if source["id"] in TOLERATED_SOURCES:
                tolerated_failures.append(source["id"])
            else:
                failed_sources.append(source["id"])
            continue

        stats = {
            "fetched": len(entries),
            "undated": 0,
            "stale": 0,
            "new": 0,
            "eligible": 0,
            "excluded": 0,
            "duplicate": 0,
        }

        for entry in entries:
            entry_id_value = entry["entry_id"] or entry["link"]
            canonical_url = normalize_url(entry["link"])

            published, updated = entry_dates(entry)
            if published is None:
                stats["undated"] += 1
                continue

            if not is_recent(published):
                stats["stale"] += 1
                continue

            if any(
                is_duplicate(existing, source["id"], entry_id_value, canonical_url)
                for existing in items
            ):
                stats["duplicate"] += 1
                continue

            item = build_item(source, entry, now, published, updated)
            items.append(item)
            stats["new"] += 1

            if item["status"] == "eligible":
                stats["eligible"] += 1
            else:
                stats["excluded"] += 1

        print(
            f"{source['id']}: fetched={stats['fetched']} undated={stats['undated']} "
            f"stale={stats['stale']} new={stats['new']} eligible={stats['eligible']} "
            f"excluded={stats['excluded']} duplicate={stats['duplicate']}"
        )

        if stats["undated"]:
            print(
                f"{source['id']}: WARNING {stats['undated']} entry(ies) have no "
                "readable date, check the feed date format."
            )

    cross_source_excluded = deduplicate_cross_source(items, source_types)
    if cross_source_excluded:
        print(
            "Cross-source deduplication: "
            f"marked {cross_source_excluded} duplicate item(s) excluded."
        )

    if dry_run:
        print("Dry run: registry not updated.")
    else:
        registry["items"] = items
        # last_successful_run only moves when every feed that counts was read.
        # A tolerated feed is not counted, so its 403 does not hold the field
        # back; a real failure keeps the previous value, so the field never
        # claims a clean run that did not happen.
        if not failed_sources:
            registry["last_successful_run"] = now
        REGISTRY_PATH.write_text(
            json.dumps(registry, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"Registry updated: {len(items)} items total.")

    if tolerated_failures:
        print(
            f"{len(tolerated_failures)} tolerated feed(s) could not be read: "
            f"{', '.join(tolerated_failures)}",
            file=sys.stderr,
        )

    if failed_sources:
        print(
            f"{len(failed_sources)} feed(s) could not be read: "
            f"{', '.join(failed_sources)}",
            file=sys.stderr,
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())