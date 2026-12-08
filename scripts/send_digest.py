#!/usr/bin/env python3
"""Send the Observability News digest to subscribers.

Reads data/news-registry.json, selects the eligible items published on the day
the digest runs, renders an HTML and a plain-text digest and delivers it
through the configured transport. An item gets sent_at once at least one
subscriber has received it, so a partial failure never repeats it for the
addresses that already got it; the addresses that failed receive the remaining
items on the next run. The status stays "eligible" on purpose: build_site.py
only renders eligible items, and a sent item must not vanish from the site.

The window is the current UTC day: anything published before midnight is left
out, even when it was never sent. A day without new items sends nothing at all,
so the digest never carries old material and never repeats a backlog.

A release reported by two feeds of the same tool is kept once: the version is
normalized and compared within a short window, so the blog post and the GitHub
release of the same version do not both appear.

Unsubscribe links are signed per address: HMAC-SHA256 over the lowercased
email, keyed with UNSUBSCRIBE_SECRET, pointing at the Apps Script endpoint
in SUBSCRIBERS_URL, which flips the subscriber to inactive. When either
variable is missing, the digest falls back to the plain mailto link.

Usage:
    python3 scripts/send_digest.py --dry-run
    python3 scripts/send_digest.py --to you@example.com
    python3 scripts/send_digest.py --to you@example.com --include-sent
    python3 scripts/send_digest.py

Environment:
    DIGEST_SUBSCRIBERS  JSON array of {"email": "...", "tools": ["Grafana"]}.
                        Omit "tools" to receive every tool.
    DIGEST_TRANSPORT    "smtp" or "resend" (default: smtp)
    DIGEST_FROM         sender address (default: observabilitynews@gmail.com)
    SUBSCRIBERS_URL     Apps Script /exec URL, base of the unsubscribe links.
    UNSUBSCRIBE_SECRET  HMAC secret for the unsubscribe links. With
                        SUBSCRIBERS_URL set, the footer link and the
                        List-Unsubscribe header point to the signed endpoint
                        and the List-Unsubscribe-Post header enables
                        one-click unsubscribe; otherwise the mailto fallback
                        is used.
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD
    RESEND_API_KEY
"""

import argparse
import hashlib
import hmac
import html
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from urllib.parse import urlencode

REGISTRY_PATH = Path("data/news-registry.json")
PREVIEW_PATH = Path("digest-preview.html")
SITE_URL = "https://fernandofot.github.io/observability-news"
DIGEST_MAX_ITEMS = 20
DIGEST_PER_TOOL = 3
FOSS_TOOLS = ("Prometheus", "OpenTelemetry", "OpenTelemetry Collector")
FOSS_MIN_ITEMS = 8
RELEASE_DEDUP_DAYS = 7
DEFAULT_FROM = "observabilitynews@gmail.com"
UNSUBSCRIBE_MAILTO = "observabilitynews@gmail.com"

# Donation link, kept in one place so the footer of every digest stays in
# sync with the site.
KOFI_URL = "https://ko-fi.com/observabilitynews"

MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Observability News</title>
</head>
<body style="margin:0;padding:0;background:#f4f7fb;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f7fb;padding:24px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;">
        <tr><td style="padding:28px;">
          <div style="font:600 12px/1.4 Arial,sans-serif;color:#2563eb;text-transform:uppercase;letter-spacing:.1em;">Observability News</div>
          <h1 style="margin:8px 0 4px;font:600 24px/1.2 Georgia,serif;color:#0f172a;">__HEADLINE__</h1>
          <p style="margin:0 0 4px;font:400 14px/1.6 Arial,sans-serif;color:#64748b;">__INTRO__</p>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0">__BODY__</table>
          <p style="margin:24px 0 0;font:400 14px/1.6 Arial,sans-serif;color:#64748b;">
            <a href="__SITE__/news.html" style="color:#2563eb;font-weight:600;text-decoration:none;">Browse all the news</a>
          </p>
        </td></tr>
      </table>
      <p style="max-width:600px;margin:16px auto 0;font:400 12px/1.6 Arial,sans-serif;color:#94a3b8;text-align:center;">
        You receive this because you subscribed to Observability News.
        <a href="__UNSUB__" style="color:#94a3b8;">Unsubscribe</a>
        · <a href="__KOFI__" style="color:#94a3b8;">Buy me a coffee</a>.
      </p>
    </td></tr>
  </table>
</body>
</html>"""


def mailto_unsubscribe_url():
    return f"mailto:{UNSUBSCRIBE_MAILTO}?subject=unsubscribe"


def signed_links_ready():
    """True when both the endpoint URL and the HMAC secret are configured."""
    return bool(
        os.environ.get("SUBSCRIBERS_URL", "").strip()
        and os.environ.get("UNSUBSCRIBE_SECRET", "").strip()
    )


def unsubscribe_link(email):
    """Signed per-address unsubscribe URL for the Apps Script endpoint.

    The signature is HMAC-SHA256 over the lowercased address, keyed with
    UNSUBSCRIBE_SECRET, the same digest the endpoint computes with
    Utilities.computeHmacSha256Signature. Returns an empty string when the
    two variables are not configured, so callers can fall back to mailto.
    """
    if not signed_links_ready():
        return ""
    base = os.environ.get("SUBSCRIBERS_URL", "").strip()
    secret = os.environ.get("UNSUBSCRIBE_SECRET", "").strip()
    address = email.strip().lower()
    signature = hmac.new(secret.encode("utf-8"), address.encode("utf-8"), hashlib.sha256).hexdigest()
    query = urlencode({"action": "unsubscribe", "email": address, "sig": signature})
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{query}"


def parse_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_date(value):
    parsed = parse_datetime(value)
    if parsed is None:
        return ""
    return f"{MONTHS[parsed.month - 1]} {parsed.day}, {parsed.year}"


def plural_items(count):
    """Subject and headline wording, singular when there is one item."""
    return f"{count} new item" if count == 1 else f"{count} new items"


BARE_VERSION = re.compile(r"^v?\d+(?:\.\d+)*(?:\s*/\s*\d{4}-\d{2}-\d{2})?$")
VERSION_TOKEN = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def is_bare_version(item):
    return bool(BARE_VERSION.match((item.get("title") or "").strip()))


def version_key(item):
    """Normalized release version for cross-feed dedup, or None.

    Prometheus publishes one release twice: the blog titles it "3.16.0" and
    the GitHub releases feed titles it "v0.316.0", the Go module tag. Both
    normalize to "3160", so the digest keeps a single entry.
    """
    title = (item.get("title") or "").strip()
    if not title:
        return None
    head = title.split("/")[0].strip()
    match = VERSION_TOKEN.match(head)
    if not match:
        return None
    digits = match.group(1).replace(".", "")
    return digits.lstrip("0") or "0"


def dedupe_releases(fresh):
    """Drop a release that two feeds of the same tool report differently."""
    kept = []
    seen = {}
    for published, item in fresh:
        key = version_key(item)
        if key is not None:
            key = (item.get("tool") or "Unknown", key)
            previous = seen.get(key)
            if previous is not None and abs((published - previous).days) <= RELEASE_DEDUP_DAYS:
                continue
            seen[key] = published
        kept.append((published, item))
    return kept


def display_title(item):
    """Prefix bare version titles with the tool name.

    Feeds such as Prometheus and the Collector publish titles that are only a
    version string, sometimes with the release date appended. On their own they
    read as noise in an email, so "3.16.0 / 2026-11-04" becomes
    "Prometheus 3.16.0".
    """
    tool = item.get("tool") or "Unknown"
    title = (item.get("title") or "").strip()
    if not title:
        return "Untitled"
    if BARE_VERSION.match(title):
        version = title.split("/")[0].strip().lstrip("v")
        return f"{tool} {version}"
    return title


def detect_indent(raw):
    for line in raw.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(line) > len(stripped):
            return len(line) - len(stripped)
    return 2


def day_start(now):
    """Midnight UTC of the day the digest runs, the lower bound of the window."""
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def select_items(items, now, include_sent=False):
    cutoff = day_start(now)
    fresh = []
    for item in items:
        if item.get("status") != "eligible":
            continue
        if item.get("sent_at") and not include_sent:
            continue
        published = parse_datetime(item.get("published_at"))
        if published is None or published < cutoff:
            continue
        fresh.append((published, item))
    # Newest first, and on the same timestamp a real title before a bare
    # version, so the blog post wins over the release page.
    fresh.sort(key=lambda pair: (-pair[0].timestamp(), is_bare_version(pair[1])))
    fresh = dedupe_releases(fresh)

    per_tool = Counter()
    chosen = []
    taken = set()

    def take(index, published, item):
        tool = item.get("tool") or "Unknown"
        if per_tool[tool] >= DIGEST_PER_TOOL:
            return False
        chosen.append(item)
        taken.add(index)
        per_tool[tool] += 1
        return True

    # Pass 1 reserves slots for the FOSS projects. Vendor blogs publish far
    # more often, so on recency alone they crowd the FOSS feeds out of the
    # digest even with a per-tool cap in place.
    for index, (published, item) in enumerate(fresh):
        if len(chosen) >= FOSS_MIN_ITEMS:
            break
        if (item.get("tool") or "Unknown") not in FOSS_TOOLS:
            continue
        take(index, published, item)

    # Pass 2 fills the remaining slots by recency, FOSS items included.
    for index, (published, item) in enumerate(fresh):
        if len(chosen) >= DIGEST_MAX_ITEMS:
            break
        if index in taken:
            continue
        take(index, published, item)

    chosen.sort(key=lambda item: parse_datetime(item.get("published_at")) or now, reverse=True)
    return chosen


def render_html(items, now, unsubscribe_url):
    blocks = []
    for item in items:
        title = html.escape(display_title(item))
        url = html.escape(item.get("canonical_url") or item.get("source_url") or SITE_URL)
        tool = html.escape(item.get("tool") or "Unknown")
        date = format_date(item.get("published_at"))
        blocks.append(
            '<tr><td style="padding:16px 0;border-bottom:1px solid #e2e8f0;">'
            f'<div style="font:600 11px/1.4 Arial,sans-serif;color:#2563eb;'
            f'text-transform:uppercase;letter-spacing:.08em;">{tool} · {date}</div>'
            f'<a href="{url}" style="display:block;margin-top:6px;font:600 16px/1.45 '
            f'Georgia,serif;color:#0f172a;text-decoration:none;">{title}</a>'
            '</td></tr>'
        )
    headline = plural_items(len(items))
    intro = "Announcements and releases from official observability feeds, collected daily."
    return (
        HTML_TEMPLATE.replace("__HEADLINE__", headline)
        .replace("__INTRO__", intro)
        .replace("__BODY__", "".join(blocks))
        .replace("__SITE__", SITE_URL)
        .replace("__UNSUB__", html.escape(unsubscribe_url, quote=True))
        .replace("__KOFI__", html.escape(KOFI_URL, quote=True))
    )


def render_text(items, now, unsubscribe_url):
    lines = ["OBSERVABILITY NEWS", ""]
    for item in items:
        tool = item.get("tool") or "Unknown"
        date = format_date(item.get("published_at"))
        url = item.get("canonical_url") or item.get("source_url") or SITE_URL
        lines.append(f"{tool} · {date}")
        lines.append(display_title(item))
        lines.append(url)
        lines.append("")
    lines.append(f"Browse all the news: {SITE_URL}/news.html")
    lines.append(f"Buy me a coffee: {KOFI_URL}")
    lines.append(f"Unsubscribe: {unsubscribe_url}")
    return "\n".join(lines)


def build_message(items, now, recipient, unsubscribe_url):
    sender = os.environ.get("DIGEST_FROM", DEFAULT_FROM)
    message = EmailMessage()
    message["From"] = f"Observability News <{sender}>"
    message["To"] = recipient
    message["Subject"] = f"Observability News · {plural_items(len(items))}"
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid()
    message["List-Unsubscribe"] = f"<{unsubscribe_url}>"
    if not unsubscribe_url.startswith("mailto:"):
        # RFC 8058 one-click: the mail client POSTs to the URL above with the
        # query parameters intact, and the Apps Script flips the status.
        message["List-Unsubscribe-Post"] = "List-Unsubscribe/One-Click"
    message.set_content(render_text(items, now, unsubscribe_url))
    message.add_alternative(render_html(items, now, unsubscribe_url), subtype="html")
    return message


def load_subscribers():
    raw = os.environ.get("DIGEST_SUBSCRIBERS", "").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("DIGEST_SUBSCRIBERS must be a JSON array")
    subscribers = []
    for entry in data:
        if isinstance(entry, str):
            subscribers.append({"email": entry, "tools": None})
        elif isinstance(entry, dict) and entry.get("email"):
            tools = entry.get("tools")
            subscribers.append({"email": entry["email"], "tools": set(tools) if tools else None})
        else:
            raise ValueError(f"Invalid subscriber entry: {entry!r}")
    return subscribers


def deliver_smtp(pairs):
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    failures = []
    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls()
            server.login(user, password)
            for index, pair in enumerate(pairs):
                try:
                    server.send_message(
                        pair["message"],
                        from_addr=pair["message"]["From"],
                        to_addrs=[pair["recipient"]],
                    )
                except (smtplib.SMTPException, OSError) as exc:
                    failures.append((index, pair["recipient"], str(exc)))
    except (smtplib.SMTPException, OSError) as exc:
        # The connection or the login failed outright, so every message failed.
        failures = [(index, pair["recipient"], str(exc)) for index, pair in enumerate(pairs)]
    return failures


def deliver_resend(pairs):
    api_key = os.environ["RESEND_API_KEY"]
    failures = []
    for index, pair in enumerate(pairs):
        message = pair["message"]
        recipient = pair["recipient"]
        payload = json.dumps({
            "from": message["From"],
            "to": [recipient],
            "subject": message["Subject"],
            "html": message.get_body(("html",)).get_content(),
            "text": message.get_body(("plain",)).get_content(),
        }).encode("utf-8")
        request = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            failures.append((index, recipient, f"HTTP {exc.code}: {body}"))
        except urllib.error.URLError as exc:
            failures.append((index, recipient, str(exc.reason)))
    return failures


def deliver(pairs):
    """Deliver every pair and return (index, recipient, reason) per failure."""
    transport = os.environ.get("DIGEST_TRANSPORT", "smtp").strip().lower()
    if transport == "smtp":
        return deliver_smtp(pairs)
    if transport == "resend":
        return deliver_resend(pairs)
    raise ValueError(f"Unknown DIGEST_TRANSPORT: {transport}")


def save_registry(registry, items, indent):
    if isinstance(registry, dict):
        registry["items"] = items
        payload = registry
    else:
        payload = items
    REGISTRY_PATH.write_text(
        json.dumps(payload, indent=indent, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="write digest-preview.html and send nothing")
    parser.add_argument("--to", help="send a single test copy to this address and mark nothing as sent")
    parser.add_argument("--include-sent", action="store_true", help="with --to, also select items already sent")
    parser.add_argument("--limit", type=int, help="cap the number of items in the digest")
    args = parser.parse_args()

    if args.include_sent and not args.to:
        print("--include-sent is only allowed together with --to.", file=sys.stderr)
        return 2

    if not REGISTRY_PATH.exists():
        print(f"Registry not found: {REGISTRY_PATH}", file=sys.stderr)
        return 1

    raw = REGISTRY_PATH.read_text(encoding="utf-8")
    registry = json.loads(raw)
    items = registry["items"] if isinstance(registry, dict) else registry
    now = datetime.now(timezone.utc)

    chosen = select_items(items, now, include_sent=args.include_sent)
    if args.limit:
        chosen = chosen[: args.limit]

    if not chosen:
        print("No items published today are waiting to be sent. Nothing to send.")
        return 0

    counts = Counter(item.get("tool") or "Unknown" for item in chosen)
    print(f"{len(chosen)} items selected")
    for tool, count in counts.most_common():
        print(f"  {tool:28} {count:3}")
    foss = sum(count for tool, count in counts.items() if tool in FOSS_TOOLS)
    print(f"FOSS share: {foss} of {len(chosen)}")

    if args.dry_run:
        preview_url = unsubscribe_link("you@example.com") or mailto_unsubscribe_url()
        PREVIEW_PATH.write_text(render_html(chosen, now, preview_url), encoding="utf-8")
        mode = "signed per-subscriber links" if signed_links_ready() else "mailto fallback"
        print(f"dry run: wrote {PREVIEW_PATH}, nothing sent (unsubscribe: {mode})")
        return 0

    if args.to:
        url = unsubscribe_link(args.to) or mailto_unsubscribe_url()
        pairs = [{
            "message": build_message(chosen, now, args.to, url),
            "recipient": args.to,
            "items": chosen,
        }]
        mark_sent = False
    else:
        subscribers = load_subscribers()
        if not subscribers:
            print("No subscribers configured. Nothing to send.")
            return 0
        pairs = []
        for subscriber in subscribers:
            selected = chosen
            if subscriber["tools"]:
                selected = [i for i in chosen if (i.get("tool") or "Unknown") in subscriber["tools"]]
            if not selected:
                continue
            url = unsubscribe_link(subscriber["email"]) or mailto_unsubscribe_url()
            pairs.append({
                "message": build_message(selected, now, subscriber["email"], url),
                "recipient": subscriber["email"],
                "items": selected,
            })
        if not pairs:
            print("No subscriber matches the selected items. Nothing to send.")
            return 0
        mark_sent = True

    failures = deliver(pairs)
    failed = {index for index, _, _ in failures}
    sent = len(pairs) - len(failures)
    print(f"delivered {sent} of {len(pairs)}")

    for _, recipient, reason in failures:
        print(f"  failed {recipient}: {reason}", file=sys.stderr)

    # Only the items that reached at least one subscriber are marked, so a
    # partial failure never repeats them for the addresses that already have
    # them, and an item filtered out for every subscriber stays unsent.
    marked = 0
    if mark_sent:
        stamp = now.isoformat()
        delivered = []
        seen = set()
        for index, pair in enumerate(pairs):
            if index in failed:
                continue
            for item in pair["items"]:
                if id(item) in seen:
                    continue
                seen.add(id(item))
                delivered.append(item)
        for item in delivered:
            item["sent_at"] = stamp
        marked = len(delivered)
        if marked:
            save_registry(registry, items, detect_indent(raw))
            print(f"marked {marked} items with sent_at")

    if failures:
        if sent == 0:
            print("No delivery succeeded, so nothing was marked as sent. Safe to retry.", file=sys.stderr)
        else:
            print(
                f"{marked} items reached at least one subscriber and are marked as sent, so they will not be "
                "repeated. The addresses that failed receive the remaining items on the next run.",
                file=sys.stderr,
            )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())