"""A1: daily watcher for new UK PFAS data (CLAUDE.md §6).

Watches (config/watcher.yaml):
  ckan          data.gov.uk CKAN package_search?q=PFAS  -> fingerprint (id, metadata_modified)
  govuk         GOV.UK search API ?q=PFAS               -> fingerprint (link, public_timestamp)
  ea_engagement EA "role with PFAS" engagement page     -> fingerprint of main-content
                                                           text blocks and links

State: one sync_state row per watch (job_key "ea_daily_watcher:<watch>") holding the
fingerprint hash (last_hash) and the items behind it (extra.items), so the next run can
say what was *added*, not just that something changed.

Alerting: when any fingerprint changes with new or updated items, one issue titled
"🚨 New UK PFAS data detected (<date>)" lists them (a same-day rerun comments on it).
A changed watch's new state is committed only after the issue was opened, so a failed
alert is retried by the next run. Without a GitHub token (local runs) changed state is
not committed at all: the diff is logged and left for the scheduled run to report.

The first run for a watch records a baseline and alerts nothing. An HTML page that
answers 401/403/429 is recorded as blocked and skipped without failing the run.
No drift check (watchers, §4.2). Nothing goes to R2: the fingerprint is the product.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from agents._common import (
    AgentRun,
    Checkpoint,
    DriftPolicy,
    Http,
    _gh_run_url,
    content_hash,
    entrypoint,
    load_config,
    open_or_update_issue,
    redact_personal,
)

log = logging.getLogger("agents.ea_daily_watcher")

JOB_KEY = "ea_daily_watcher"
DRIFT = DriftPolicy("none")
MAX_LISTED = 50  # items per section in the issue body
MAX_TEXT = 500  # characters kept per HTML text block

Items = dict[str, dict[str, str]]  # key -> {"v": version, "title": ..., "url": ...}


# --------------------------------------------------------------------------- fingerprints


def fingerprint(items: Items) -> str:
    """Hash of the sorted (key, version) pairs: titles and URLs don't affect it."""
    return content_hash(sorted([k, v.get("v", "")] for k, v in items.items()))


@dataclass
class Diff:
    added: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    updated: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    removed: int = 0

    def __bool__(self) -> bool:
        return bool(self.added or self.updated)


def diff(old: Items, new: Items) -> Diff:
    d = Diff()
    for k in sorted(new, key=lambda k: (new[k].get("v", ""), k), reverse=True):
        if k not in old:
            d.added.append((k, new[k]))
        elif old[k].get("v", "") != new[k].get("v", ""):
            d.updated.append((k, new[k]))
    d.removed = sum(1 for k in old if k not in new)
    return d


# --------------------------------------------------------------------------- CKAN


def ckan_items(results: list[dict[str, Any]], cfg: dict[str, Any]) -> Items:
    tmpl = cfg.get("dataset_url", "https://www.data.gov.uk/dataset/{id}/{name}")
    out: Items = {}
    for r in results:
        out[r["id"]] = {
            "v": r.get("metadata_modified") or "",
            "title": (r.get("title") or r.get("name") or r["id"]).strip(),
            "url": tmpl.format(id=r["id"], name=r.get("name") or ""),
        }
    return out


def fetch_ckan(http: Http, cfg: dict[str, Any]) -> Items:
    rows, start, results = int(cfg.get("rows", 100)), 0, []
    while True:
        data = http.get_json(cfg["url"], params={**cfg["params"], "rows": rows, "start": start})
        if not data.get("success"):
            raise RuntimeError(f"CKAN error: {data.get('error')}")
        page = data["result"]["results"]
        results.extend(page)
        start += len(page)
        if not page or start >= int(data["result"]["count"]):
            break
    return ckan_items(results, cfg)


# --------------------------------------------------------------------------- GOV.UK search


def govuk_items(results: list[dict[str, Any]], cfg: dict[str, Any]) -> Items:
    base = cfg.get("base_url", "https://www.gov.uk")
    out: Items = {}
    for r in results:
        link = r["link"]
        out[link] = {
            "v": r.get("public_timestamp") or "",
            "title": (r.get("title") or link).strip(),
            "url": link if link.startswith("http") else base + link,
            "format": r.get("format") or "",
        }
    return out


def fetch_govuk(http: Http, cfg: dict[str, Any]) -> Items:
    count, start, results = int(cfg.get("count", 1000)), 0, []
    while True:
        data = http.get_json(cfg["url"], params={**cfg["params"], "count": count, "start": start})
        page = data["results"]
        results.extend(page)
        start += len(page)
        if not page or start >= int(data["total"]):
            break
    return govuk_items(results, cfg)


# --------------------------------------------------------------------------- HTML page

_BLOCK_TAGS = frozenset(
    {
        *("address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt"),
        *("figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6"),
        *("header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table"),
        *("tbody", "td", "th", "thead", "tr", "ul"),
    }
)
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})

_MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_PATTERNS = [
    re.compile(
        r"\b\d{4}-\d{2}-\d{2}"
        r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    ),
    re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTHS}\.?,?\s+\d{{4}}\b", re.I),
    re.compile(rf"\b{_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b", re.I),
    re.compile(r"\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b"),
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?\b", re.I),
]
_WS = re.compile(r"\s+")


def normalise_text(text: str) -> str:
    """Collapse whitespace and remove dates and times (they change without news)."""
    for p in _DATE_PATTERNS:
        text = p.sub(" ", text)
    return _WS.sub(" ", text).strip(" \u00a0")


def unwrap_link(href: str, page_url: str) -> str:
    """Absolute URL with Outlook 'safelinks' wrappers removed; mailto/tel dropped."""
    href = href.strip()
    if href.lower().startswith(("mailto:", "tel:", "javascript:")) or href.startswith("#"):
        return ""
    url = urljoin(page_url, href)
    parsed = urlparse(url)
    if parsed.hostname and parsed.hostname.endswith("safelinks.protection.outlook.com"):
        inner = parse_qs(parsed.query).get("url")
        if inner:
            url = inner[0]
    return url


class _ContentParser(HTMLParser):
    """Collect text blocks and links inside the first element with `content_class`."""

    def __init__(self, content_class: str):
        super().__init__(convert_charrefs=True)
        self.content_class = content_class
        self.target: str | None = None  # tag name of the content element once found
        self.depth = 0  # nesting of `target`-named tags inside it
        self.done = False
        self.skip = 0
        self.blocks: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._buf: list[str] = []
        self._link: tuple[str, list[str]] | None = None

    @property
    def inside(self) -> bool:
        return self.target is not None and not self.done

    def _flush(self) -> None:
        text = "".join(self._buf)
        self._buf = []
        if text.strip():
            self.blocks.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        if self.target is None:
            classes = (dict(attrs).get("class") or "").split()
            if self.content_class in classes and tag not in _VOID_TAGS:
                self.target, self.depth = tag, 1
            return
        if tag in _SKIP_TAGS:
            self.skip += 1
            return
        if tag == self.target:
            self.depth += 1
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag == "a":
            self._link = (dict(attrs).get("href") or "", [])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.inside and tag in _BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if not self.inside:
            return
        if tag in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if tag == "a" and self._link is not None:
            href, parts = self._link
            self.links.append((href, "".join(parts)))
            self._link = None
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag == self.target:
            self.depth -= 1
            if self.depth == 0:
                self._flush()
                self.done = True

    def handle_data(self, data: str) -> None:
        if not self.inside or self.skip:
            return
        self._buf.append(data)
        if self._link is not None:
            self._link[1].append(data)


def _key(prefix: str, value: str) -> str:
    return f"{prefix}:{hashlib.sha256(value.encode()).hexdigest()[:16]}"


def html_items(html: str, cfg: dict[str, Any]) -> Items:
    """Text blocks and links of the main content, normalised and redacted."""
    p = _ContentParser(cfg["content_class"])
    p.feed(html)
    p.close()
    if p.target is None:
        raise RuntimeError(f"content element .{cfg['content_class']} not found on {cfg['url']}")
    # One block per line so redact_personal can also drop signature/contact lines.
    blocks = redact_personal("\n".join(normalise_text(b) for b in p.blocks)) or ""
    out: Items = {}
    for text in blocks.splitlines():
        text = text.strip()
        if len(text) < 3 or not re.search(r"[A-Za-z]", text):
            continue
        out[_key("text", text)] = {"v": "", "title": text[:MAX_TEXT], "kind": "text"}
    for href, label in p.links:
        url = unwrap_link(href, cfg["url"])
        if not url:
            continue
        label = (redact_personal(normalise_text(label)) or "").strip()
        key = _key("link", url)
        if key in out and not label:
            continue  # same URL seen with a better label (e.g. an image link first)
        out[key] = {"v": "", "title": (label or url)[:MAX_TEXT], "url": url, "kind": "link"}
    return out


def fetch_html(http: Http, cfg: dict[str, Any]) -> Items:
    resp = http.get(cfg["url"], headers={"Accept": "text/html"})
    return html_items(resp.text, cfg)


FETCHERS: dict[str, Callable[[Http, dict[str, Any]], Items]] = {
    "ckan": fetch_ckan,
    "govuk_search": fetch_govuk,
    "html": fetch_html,
}

LABELS = {
    "ckan": "data.gov.uk (CKAN catalogue)",
    "govuk_search": "GOV.UK search",
    "html": "Environment Agency engagement page",
}


# --------------------------------------------------------------------------- issue body


def _line(item: dict[str, str]) -> str:
    title = item.get("title", "").replace("[", "(").replace("]", ")")
    url = item.get("url")
    text = f"[{title}]({url})" if url else title
    extra = [item[k] for k in ("format",) if item.get(k)]
    if item.get("v"):
        extra.append(item["v"][:10])
    return f"- {text}" + (f" — {', '.join(extra)}" if extra else "")


def issue_body(findings: dict[str, tuple[dict[str, Any], Diff]], today: dt.date) -> str:
    parts = [f"`ea_daily_watcher` found changes on {today.isoformat()}."]
    for name, (cfg, d) in findings.items():
        parts.append(f"\n### {LABELS.get(cfg['kind'], name)}\n")
        if cfg["kind"] == "html":
            parts.append(f"Page: {cfg['url']}\n")
        for heading, rows in (("New", d.added), ("Updated", d.updated)):
            if not rows:
                continue
            parts.append(f"**{heading}** ({len(rows)})")
            parts.extend(_line(item) for _, item in rows[:MAX_LISTED])
            if len(rows) > MAX_LISTED:
                parts.append(f"- …and {len(rows) - MAX_LISTED} more")
            parts.append("")
    parts.append(
        "\n_These are new or changed publications that mention PFAS: leads to review, "
        "not evidence of contamination._"
    )
    parts.append(f"\nRun: {_gh_run_url() or 'local'}")
    return "\n".join(parts)


# --------------------------------------------------------------------------- main


@dataclass
class WatchResult:
    name: str
    cfg: dict[str, Any]
    checkpoint: Checkpoint
    items: Items | None = None
    fp: str | None = None
    status: str = "ok"
    http_status: int | None = None
    diff: Diff | None = None
    baseline: bool = False
    changed: bool = False


def _state_extra(r: WatchResult, previous: dict[str, Any]) -> dict[str, Any]:
    if r.status == "blocked":  # keep the last good items so the next diff is still right
        return {
            **previous,
            "status": "blocked",
            "http_status": r.http_status,
            "blocked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
    return {"status": "ok", "count": len(r.items or {}), "items": r.items}


def run_watcher(
    *,
    watches: list[str] | None = None,
    deadline_min: float | None = None,
    http_factory: Callable[[str], Http] = Http,
    today: dt.date | None = None,
    conn=None,
    clock=None,
) -> int:
    cfg = load_config("watcher")
    names = watches or list(cfg["watches"])
    unknown = set(names) - set(cfg["watches"])
    if unknown:
        raise SystemExit(f"unknown watch(es): {', '.join(sorted(unknown))}")
    today = today or dt.datetime.now(dt.UTC).date()
    have_token = bool(
        (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        and os.environ.get("GITHUB_REPOSITORY")
    )
    kw: dict[str, Any] = {"deadline_min": deadline_min, "drift": DRIFT, "conn": conn}
    if clock is not None:
        kw["clock"] = clock

    with AgentRun(JOB_KEY, **kw) as run:
        results: list[WatchResult] = []
        errors: list[str] = []
        stopped = False
        for name in names:
            if run.out_of_time():
                stopped = True
                break
            wcfg = {**cfg["watches"][name]}
            r = WatchResult(name, wcfg, Checkpoint(run.conn, f"{JOB_KEY}:{name}"))
            try:
                with http_factory(wcfg["source_id"]) as http:
                    r.items = FETCHERS[wcfg["kind"]](http, wcfg)
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if wcfg["kind"] == "html" and code in wcfg.get("block_ok", []):
                    log.warning("%s: HTTP %s, recording as blocked and skipping", name, code)
                    r.status, r.http_status = "blocked", code
                else:
                    errors.append(f"{name}: HTTP {code}")
                    log.error("%s failed: HTTP %s", name, code)
                    continue
            except (httpx.HTTPError, RuntimeError, KeyError, ValueError) as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")
                log.error("%s failed: %s", name, e)
                continue
            results.append(r)
            if r.items is None:
                continue
            run.seen(len(r.items))
            r.fp = fingerprint(r.items)
            state = r.checkpoint.get()
            old = state["extra"].get("items")
            if state["last_hash"] is None or old is None:
                r.baseline = True
                log.info("%s: baseline recorded (%d items)", name, len(r.items))
            elif r.fp != state["last_hash"]:
                r.changed = True
                r.diff = diff(old, r.items)
                log.info(
                    "%s: changed (+%d new, %d updated, -%d gone)",
                    name,
                    len(r.diff.added),
                    len(r.diff.updated),
                    r.diff.removed,
                )
            else:
                log.info("%s: unchanged (%d items)", name, len(r.items))

        findings = {r.name: (r.cfg, r.diff) for r in results if r.diff}
        alerted = False
        if findings:
            title = f"{cfg['issue_title']} ({today.isoformat()})"
            body = issue_body(findings, today)
            if have_token:
                url = open_or_update_issue(
                    title=title, match=title, body=body, labels=cfg.get("issue_labels", [])
                )
                alerted = url is not None
                if alerted:
                    log.info("alert: %s", url)
                    run.detail["issue"] = url
                else:
                    errors.append("could not open the alert issue; state kept for retry")
            else:
                log.warning("no GitHub token: changed state not committed. Would report:\n%s", body)
            run.detail["findings"] = {
                n: {"added": len(d.added), "updated": len(d.updated)}
                for n, (_, d) in findings.items()
            }

        for r in results:
            # A change with something to report is committed only once it was reported.
            if r.diff and not alerted:
                continue
            if r.changed and not r.diff and not have_token:
                continue  # removals only: harmless, but leave local runs read-only
            previous = r.checkpoint.get()
            with run.tx() as cur:
                r.checkpoint.set(
                    cur,
                    None,
                    last_date=dt.datetime.now(dt.UTC),
                    last_hash=r.fp if r.fp is not None else previous["last_hash"],
                    extra=_state_extra(r, previous["extra"]),
                )
            if r.baseline or r.changed:
                run.written(1)

        run.detail["watches"] = {
            r.name: {"status": r.status, "items": len(r.items or {}), "changed": r.changed}
            for r in results
        }
        if errors:
            raise RuntimeError("; ".join(errors))
        if not stopped:
            run.complete()
    return run.exit_code


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--watch", action="append", help="only this watch (repeatable)")
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run_watcher(watches=args.watch, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
