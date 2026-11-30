#!/usr/bin/env python3
"""Watch the official Saut Hermès ticket pages and email when sales open.

Runs on GitHub Actions every ~10 minutes (see .github/workflows/watch.yml).
Standard library only. State lives in state.json, committed back by the workflow.

Modes:
  check        normal scheduled run (default)
  simulate     run the real detector + real alert builder on an archived
               "tickets on sale" page and send it, marked [TEST], to everyone
  test-ops     send a [TEST] breakage alert to the ops recipient (Rob)
  weekly       send the weekly "still watching" summary now
  dry          fetch + classify live pages, print, send nothing, save nothing
"""
import argparse
import hashlib
import html as htmllib
import json
import os
import re
import smtplib
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "state.json")
FIXTURE_ONSALE = os.path.join(ROOT, "tests", "fixtures", "en_onsale_2024-12-12.html")
LONDON = ZoneInfo("Europe/London")
OFFICIAL_URL = "https://www.sauthermes.com/en/tickets/"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

PAGES = {
    "en": {"base": "https://www.sauthermes.com/en/", "slug": "tickets",
           "soon": ["very soon"]},
    "fr": {"base": "https://www.sauthermes.com/fr/", "slug": "billetterie",
           "soon": ["très prochainement", "tres prochainement"]},
}

# A buy route inside <main>: a link to a ticket seller, the site's ticket-button
# styling, or a link whose text says buy/book. Plain wording (e.g. "sales open on
# 5 December") deliberately does NOT count; that is a CHANGE alert instead,
# because the ON SALE alert only ever fires once.
SELLER_HREF = re.compile(
    r"eventim|ticketmaster|seetickets|see-tickets|weezevent|fnacspectacles|fnac\.com|"
    r"digitick|secutix|tixngo|shotgun\.live|yurplan|billetweb|ticketac|dice\.fm|"
    r"festicket|tickets?\.sauthermes|billetterie\.sauthermes", re.I)
BUY_TEXT = re.compile(
    r"\bbuy\b|\bpurchase\b|\bbook (?:my|your|now|tickets?)\b|get (?:my |your )?tickets|"
    r"j.ach[eè]te|acheter|\br[ée]server\b|\br[ée]servez\b", re.I)
# Eventim (the ticket seller in 2025 and 2026) anywhere on the page, header included.
STRONG_ANYWHERE = re.compile(r"eventim\.", re.I)

ERROR_ALERT_AFTER = 3            # consecutive failed runs (~30 min) before alerting
ERROR_REMIND_HOURS = 24          # repeat the breakage alert at most daily
GAP_ALERT_MIN = 90               # no run for this long = the trigger clock is broken
WEEKLY_HOUR_LONDON = 8           # Monday 08:00+ London


# ───────────────────────────── utilities ──────────────────────────────

def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def london(dt):
    return dt.astimezone(LONDON).strftime("%a %d %b %Y, %H:%M %Z")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def load_state():
    with open(STATE_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_PATH)


def http(url, data=None, headers=None, timeout=30, method=None):
    """Return (status, headers, text). Never raises for HTTP status codes."""
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, \
                r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp else ""
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body


# ───────────────────────────── detection ──────────────────────────────

def case_variant(word, n):
    """A mixed-case spelling of word. CloudFront caches by exact path for up to an
    hour, but WordPress matches the slug case-insensitively, so a spelling nobody
    has requested recently is a cache miss and comes fresh from the site."""
    k = (1 << len(word)) - 1
    idx = (n * 37) % k + 1          # 1..k, never 0 (the all-lowercase canonical)
    return "".join(c.upper() if (idx >> i) & 1 else c for i, c in enumerate(word))


def visible_text(fragment):
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", fragment)
    t = re.sub(r"\s+", " ", t)      # source newlines are just spaces in HTML
    t = re.sub(r"(?i)<br\s*/?>|</br>|</p>|</div>|</h\d>|</li>", "\n", t)
    t = htmllib.unescape(re.sub(r"(?s)<[^>]+>", " ", t))
    lines = [" ".join(l.split()) for l in t.split("\n")]
    return "\n".join(l for l in lines if l)


def ticket_links(page_html):
    """Where the site's own "Tickets" buttons/links point (header menu included).
    If these move to a new page, that's a change worth hearing about."""
    found = set()
    for attrs in re.findall(r"(?is)<a\b([^>]*)>", page_html):
        href = re.search(r'(?i)href\s*=\s*["\']([^"\']+)', attrs)
        if not href:
            continue
        h = htmllib.unescape(href.group(1))
        if "billetterie-button" in attrs or re.search(r"ticket|billet|eventim", h, re.I):
            found.add(h)
    return sorted(found)


def classify(lang, page_html):
    """Pure function: page HTML -> what it tells us. Used live and in tests."""
    cfg = PAGES[lang]
    out = {"ok": False, "error": None, "strong": [], "links": [], "text": "",
           "hash": None, "soon": None, "nav": ticket_links(page_html)}
    m = re.search(r"(?is)<main\b.*?</main>", page_html)
    if not m:
        if STRONG_ANYWHERE.search(page_html):
            out.update(ok=True, strong=["eventim link on page (no <main> block)"],
                       text=visible_text(page_html)[:1500])
            out["hash"] = sha(out["text"])
            return out
        title = re.search(r"(?is)<title>(.*?)</title>", page_html)
        out["error"] = ("page structure changed: no <main> block (title: %r). This can "
                        "mean the page was redesigned for ticket sales, so check it."
                        % (htmllib.unescape(title.group(1)).strip()[:120] if title else None))
        return out
    main = m.group(0)
    text = visible_text(main)
    if len(text) < 20:
        out["error"] = "page structure changed: <main> block is almost empty"
        return out
    links, strong = [], []
    for attrs, inner in re.findall(r"(?is)<a\b([^>]*)>(.*?)</a>", main):
        href = re.search(r'(?i)href\s*=\s*["\']([^"\']+)', attrs)
        href = htmllib.unescape(href.group(1)) if href else ""
        label = visible_text(inner).replace("\n", " ")
        if href:
            links.append(href)
        if SELLER_HREF.search(href):
            strong.append("seller link " + href)
        elif "billetterie-button" in attrs:
            strong.append("ticket button %r -> %s" % (label, href))
        elif BUY_TEXT.search(label) and href:
            strong.append("buy link %r -> %s" % (label, href))
    if STRONG_ANYWHERE.search(page_html) and not any("eventim" in x.lower() for x in strong):
        strong.append("eventim mentioned on page")
    out.update(ok=True, text=text, hash=sha(text), links=links,
               strong=list(dict.fromkeys(strong)),
               soon=any(s in text.lower() for s in cfg["soon"]))
    return out


def fetch_page(lang, attempt_base=None):
    """Fetch one language's tickets page fresh from the origin and classify it."""
    cfg = PAGES[lang]
    n = int(time.time() // 60) if attempt_base is None else attempt_base
    tries = []
    for attempt in range(3):
        slug = case_variant(cfg["slug"], n + attempt * 7)
        url = cfg["base"] + slug + "/"
        try:
            status, hdrs, body = http(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-GB,en;q=0.9,fr;q=0.8"})
        except Exception as e:  # network error, timeout, DNS, TLS
            tries.append("%s: %s" % (slug, type(e).__name__ + ": " + str(e)[:120]))
            time.sleep(5 * (attempt + 1))
            continue
        meta = {"url": url, "status": status, "x_cache": hdrs.get("x-cache"),
                "age": hdrs.get("age")}
        if status != 200:
            tries.append("%s: HTTP %s (%s)" % (slug, status, hdrs.get("x-cache")))
            time.sleep(5 * (attempt + 1))
            continue
        res = classify(lang, body)
        res.update(meta)
        if not res["ok"] and attempt < 2:
            tries.append("%s: %s" % (slug, res["error"]))
            time.sleep(5)
            continue
        res["tries"] = tries
        return res
    return {"ok": False, "error": "could not load page: " + " | ".join(tries),
            "strong": [], "tries": tries}


# ───────────────────────────── delivery ───────────────────────────────

def recipients():
    r = {}
    for key in ("rob", "agi"):
        v = os.environ.get("EMAIL_" + key.upper(), "").strip()
        if v:
            r[key] = v
    return r


def send_email(to_addr, subject, text, html_body):
    """Return a provider message id. Raises on failure."""
    if os.environ.get("RESEND_API_KEY"):
        payload = {"from": formataddr(("Saut Hermès ticket watch",
                                       os.environ["EMAIL_FROM"])),
                   "to": [to_addr], "subject": subject, "text": text, "html": html_body}
        status, _, body = http("https://api.resend.com/emails",
                               data=json.dumps(payload).encode(),
                               headers={"Authorization": "Bearer " + os.environ["RESEND_API_KEY"],
                                        "Content-Type": "application/json",
                                        "User-Agent": "saut-hermes-watch/1.0"},
                               method="POST")
        if status >= 300:
            raise RuntimeError("Resend HTTP %s: %s" % (status, body[:300]))
        return "resend:" + json.loads(body).get("id", "?")
    if os.environ.get("SMTP_HOST"):
        msg = EmailMessage()
        sender = os.environ.get("EMAIL_FROM") or os.environ["SMTP_USER"]
        msg["From"] = formataddr(("Saut Hermès ticket watch", sender))
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=30) as s:
            s.starttls()
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(msg)
        return "smtp:" + msg.get("Message-ID", "sent")
    raise RuntimeError("no email backend configured (RESEND_API_KEY or SMTP_HOST)")


def send_ntfy(topic_env, title, message, priority, tags, click=OFFICIAL_URL):
    topic = os.environ.get(topic_env, "").strip()
    if not topic:
        return None
    payload = {"topic": topic, "title": title, "message": message[:3500],
               "priority": priority, "tags": tags, "click": click}
    for attempt in range(3):
        try:
            status, _, body = http("https://ntfy.sh/", data=json.dumps(payload).encode(),
                                   headers={"Content-Type": "application/json",
                                            "User-Agent": "saut-hermes-watch/1.0"},
                                   method="POST")
            if status < 300:
                return "ntfy:" + json.loads(body).get("id", "?")
            err = "HTTP %s %s" % (status, body[:200])
        except Exception as e:
            err = repr(e)
        time.sleep(3 * (attempt + 1))
    print("WARN ntfy failed:", err)
    return None


def create_issue(title, body):
    """Open an issue that @mentions the repo owner. GitHub then emails the owner
    through its own mail system, so this still works if Resend is down."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER") or (repo or "/").split("/")[0]
    if not (token and repo):
        return None
    payload = {"title": title[:250], "body": body[:60000] + "\n\n@" + owner}
    err = None
    for attempt in range(3):
        try:
            status, _, resp = http("https://api.github.com/repos/%s/issues" % repo,
                                   data=json.dumps(payload).encode(), method="POST",
                                   headers={"Authorization": "Bearer " + token,
                                            "Accept": "application/vnd.github+json",
                                            "Content-Type": "application/json",
                                            "User-Agent": "saut-hermes-watch/1.0"})
            if status < 300:
                return json.loads(resp).get("html_url")
            err = "HTTP %s %s" % (status, resp[:200])
        except Exception as e:
            err = repr(e)
        time.sleep(3 * (attempt + 1))
    print("WARN GitHub issue failed:", err)
    return None


def queue(state, kind, to_keys, subject, text, html_body, push=None, issue=False):
    """Put a message in the outbox. Delivery happens in flush(); anything that
    fails stays queued (and committed) and is retried on the next run."""
    for k in to_keys:
        state["outbox"].append({"kind": kind, "to": k, "subject": subject,
                                "text": text, "html": html_body, "queued": iso(now_utc()),
                                "attempts": 0, "last_error": None})
    if push:
        state.setdefault("push_queue", []).append(push)
    if issue:
        state.setdefault("issue_queue", []).append({"title": subject, "body": text})


def flush(state):
    """Deliver queued email + push. Returns list of delivery errors."""
    rcpt = recipients()
    errors, remaining = [], []
    for msg in state["outbox"]:
        addr = rcpt.get(msg["to"])
        try:
            if not addr:
                raise RuntimeError("no address configured for %r" % msg["to"])
            last = None
            for attempt in range(3):
                try:
                    mid = send_email(addr, msg["subject"], msg["text"], msg["html"])
                    break
                except Exception as e:
                    last = e
                    time.sleep(4 * (attempt + 1))
            else:
                raise last
            state["sent_log"] = (state["sent_log"] + [{"at": iso(now_utc()), "kind": msg["kind"],
                                                       "to": msg["to"], "id": mid}])[-60:]
            print("SENT %s email to %s (%s)" % (msg["kind"], msg["to"], mid))
        except Exception as e:
            msg["attempts"] += 1
            msg["last_error"] = str(e)[:300]
            remaining.append(msg)
            errors.append("%s email to %s: %s" % (msg["kind"], msg["to"], str(e)[:200]))
    state["outbox"] = remaining
    for p in state.pop("push_queue", []):
        pid = send_ntfy(**p)
        if pid:
            print("PUSHED", p["topic_env"], pid)
    for i in state.pop("issue_queue", []):
        url = create_issue(i["title"], i["body"])
        if url:
            print("ISSUE", url)
    return errors


# ───────────────────────────── messages ───────────────────────────────

def wrap_html(heading, colour, paras, button_url=None, button_label=None, pre=None):
    body = "".join("<p style='margin:0 0 12px'>%s</p>" % p for p in paras)
    btn = ""
    if button_url:
        # Outlined, not white-on-colour: some mail views and print drop backgrounds,
        # which turned the old filled button into invisible pale text.
        u = htmllib.escape(button_url)
        btn = ("<p style='margin:18px 0'><a href='%s' style='color:%s;border:2px solid %s;"
               "padding:10px 18px;border-radius:6px;text-decoration:underline;font-weight:bold;"
               "font-size:16px;display:inline-block'>%s &rarr;</a><br>"
               "<a href='%s' style='font-size:12px;color:#555'>%s</a></p>"
               % (u, colour, colour, htmllib.escape(button_label), u, u))
    pre_html = ""
    if pre:
        pre_html = ("<pre style='white-space:pre-wrap;background:#f5f2ee;padding:12px;"
                    "border-radius:6px;font:13px/1.45 ui-monospace,Menlo,monospace'>%s</pre>"
                    % htmllib.escape(pre))
    return ("<div style='font:15px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
            "max-width:560px;color:#222'><h2 style='color:%s;margin:0 0 14px'>%s</h2>%s%s%s"
            "<p style='color:#888;font-size:12px;margin-top:22px'>Sent by the Saut Hermès "
            "ticket watcher (GitHub Actions).</p></div>" % (colour, htmllib.escape(heading),
                                                          body, btn, pre_html))


def open_message(results, detected_at, test=False):
    buy = []
    for lang, r in results.items():
        for l in r.get("links", []):
            if re.search(r"eventim|ticket|billet", l, re.I) and l not in buy:
                buy.append(l)
    signals = "; ".join("%s: %s" % (lang, ", ".join(r["strong"]))
                        for lang, r in results.items() if r.get("strong"))
    page_text = "\n\n".join("[%s]\n%s" % (lang.upper(), r.get("text", "")[:1200])
                            for lang, r in results.items() if r.get("ok"))
    pre = "[TEST] " if test else ""
    subject = pre + "🎟️ Saut Hermès 2027 tickets are ON SALE – book now"
    lines = [
        ("THIS IS A TEST of the real alert, built from the archived Dec 2024 page "
         "(when 2025 tickets were on sale). Nothing has gone on sale yet.\n\n") if test else "",
        "The official Saut Hermès ticket page now has a buy link.",
        "Detected: %s" % london(detected_at),
        "",
        "Official page: %s" % OFFICIAL_URL,
    ]
    lines += ["Buy link on the page: %s" % b for b in buy[:4]]
    lines += ["", "Saturday sold out within days in 2023, and all of 2026 had sold out "
              "by 10 Dec 2025.", "", "Why it fired: " + signals, "", "Page text now:",
              page_text]
    text = "\n".join(lines)
    paras = []
    if test:
        paras.append("<b>This is a test</b> of the real alert, built from the archived "
                     "Dec 2024 page (when 2025 tickets were on sale). Nothing has gone on "
                     "sale yet.")
    paras += ["The official Saut Hermès ticket page now has a buy link.",
              "Detected <b>%s</b>." % htmllib.escape(london(detected_at))]
    paras += ["Buy link on the page: <a href='%s'>%s</a>" % (htmllib.escape(b),
                                                            htmllib.escape(b)) for b in buy[:4]]
    paras.append("Saturday sold out within days in 2023, and all of 2026 had sold out by "
                 "10 Dec 2025.")
    paras.append("<span style='color:#777'>Why it fired: %s</span>" % htmllib.escape(signals))
    html_body = wrap_html(("TEST: " if test else "") + "Saut Hermès 2027 tickets are on sale",
                          "#c2410c", paras, OFFICIAL_URL, "Open the official ticket page",
                          page_text)
    push = {"topic_env": "NTFY_TOPIC", "title": pre + "Saut Hermès tickets ON SALE",
            "message": ("TEST of the real alert. " if test else "") +
                       "The official page has a buy link. Tap to open. " +
                       (("Buy link: " + buy[0]) if buy else ""),
            "priority": 3 if test else 5, "tags": ["rotating_light", "horse_racing"]}
    return subject, text, html_body, push


def change_message(changes, detected_at):
    subject = "Saut Hermès 2027 tickets page just changed – check it now"
    blocks = []
    for lang, (old, new) in changes.items():
        blocks.append("[%s] BEFORE:\n%s\n\n[%s] NOW:\n%s" % (lang.upper(), old, lang.upper(), new))
    diff = "\n\n-----\n\n".join(blocks)
    text = ("The wording on the official ticket page changed (%s). There is no buy link "
            "yet, so sales may not be open, but this could be an announced opening date, "
            "so read the new text.\n\nOfficial page: %s\n\n%s\n\nThe watcher keeps going "
            "and will send the ON SALE alert when a buy link appears."
            % (london(detected_at), OFFICIAL_URL, diff))
    html_body = wrap_html("Saut Hermès tickets page changed", "#1d4ed8", [
        "The wording on the official ticket page changed (<b>%s</b>). There is no buy "
        "link yet, so sales may not be open, but this could be an announced opening date, "
        "so read the new text." % htmllib.escape(london(detected_at)),
        "The watcher keeps going and will send the ON SALE alert when a buy link appears."],
        OFFICIAL_URL, "Open the official ticket page", diff)
    push = {"topic_env": "NTFY_TOPIC", "title": "Saut Hermès tickets page changed",
            "message": "The page wording changed, which may be an opening date. Tap to read it.",
            "priority": 4, "tags": ["eyes"]}
    return subject, text, html_body, push


def ops_message(kind, detail, state, test=False):
    run_url = run_link()
    pre = "[TEST] " if test else ""
    if kind == "error":
        subject = pre + "⚠️ Saut Hermès watcher is failing: check it"
        heading, colour = "The ticket watcher is failing", "#b91c1c"
        paras = ["%d checks in a row have failed, so the watcher can't currently see "
                 "the ticket page. It keeps retrying every 10 minutes and will email "
                 "you once it recovers." % state.get("consecutive_errors", 0),
                 "Last error: <code>%s</code>" % htmllib.escape(detail),
                 "If this lasts, check the official page yourself in the meantime."]
        if test:
            paras.insert(0, "<b>This is a test</b> of the breakage alert. Nothing is broken.")
    elif kind == "gap":
        subject = "⚠️ Saut Hermès watcher wasn't being triggered: check it"
        heading, colour = "The ticket watcher had a gap", "#b91c1c"
        paras = ["The watcher is meant to run every 10 minutes, but " + htmllib.escape(detail),
                 "That usually means the external clock that triggers it (the Supabase "
                 "cron job or its GitHub token) has stopped. GitHub's own schedule only "
                 "runs it a few times a day, which is how this alert got through.",
                 "Check the official page yourself until it's fixed."]
    else:
        subject = "✅ Saut Hermès watcher recovered"
        heading, colour = "The ticket watcher recovered", "#15803d"
        paras = ["Checks are succeeding again. " + htmllib.escape(detail)]
    text = re.sub(r"<[^>]+>", "", "\n\n".join(paras)) + \
        "\n\nOfficial page: %s\nRun log: %s" % (OFFICIAL_URL, run_url)
    html_body = wrap_html(heading, colour, paras + ["Run log: <a href='%s'>%s</a>"
                                                   % (run_url, run_url)],
                          OFFICIAL_URL, "Open the official ticket page")
    push = {"topic_env": "NTFY_TOPIC_OPS", "title": pre + heading,
            "message": detail[:500], "priority": 4 if kind == "error" else 2,
            "tags": ["warning"] if kind == "error" else ["white_check_mark"],
            "click": run_url}
    return subject, text, html_body, push


def run_link():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    rid = os.environ.get("GITHUB_RUN_ID", "")
    if repo and rid:
        return "https://github.com/%s/actions/runs/%s" % (repo, rid)
    return "https://github.com/%s/actions" % repo


def github_run_stats(days=7):
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return None
    since = (now_utc() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    for label, extra in (("total", ""), ("success", "&status=success"),
                         ("failure", "&status=failure")):
        status, _, body = http("https://api.github.com/repos/%s/actions/workflows/watch.yml/"
                               "runs?per_page=1&created=%%3E%%3D%s%s"
                               % (repo, since, extra),
                               headers={"Authorization": "Bearer " + token,
                                        "Accept": "application/vnd.github+json",
                                        "User-Agent": "saut-hermes-watch/1.0"})
        if status != 200:
            return None
        out[label] = json.loads(body).get("total_count")
    return out


def previous_run_at():
    """Start time of the most recent other run of this workflow, or None."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return None
    status, _, body = http("https://api.github.com/repos/%s/actions/workflows/watch.yml/"
                           "runs?per_page=10" % repo,
                           headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/vnd.github+json",
                                    "User-Agent": "saut-hermes-watch/1.0"})
    if status != 200:
        return None
    me = os.environ.get("GITHUB_RUN_ID", "")
    times = [parse_iso(r["created_at"]) for r in json.loads(body).get("workflow_runs", [])
             if str(r.get("id")) != me and r.get("conclusion") != "cancelled"]
    mine = [parse_iso(r["created_at"]) for r in json.loads(body).get("workflow_runs", [])
            if str(r.get("id")) == me]
    before = [t for t in times if not mine or t < mine[0]]
    return max(before) if before else None


def weekly_message(state, results):
    stats = github_run_stats()
    errs = [e for e in state.get("error_log", [])
            if parse_iso(e["at"]) > now_utc() - timedelta(days=7)]
    stat_line = ("Runs in the last 7 days: %s (%s ok, %s failed; about 1,000 expected)."
                 % (stats["total"], stats["success"], stats["failure"])) if stats else \
        "Couldn't read run statistics from GitHub this time."
    page_line = "; ".join("%s: %s" % (l.upper(), "OK, still 'coming soon'" if r.get("soon")
                                      else ("OK" if r.get("ok") else "ERROR " + str(r.get("error"))))
                          for l, r in results.items())
    subject = "Saut Hermès watcher: still watching (weekly check-in)"
    paras = ["The watcher is running. " + stat_line,
             "Page right now: " + page_line + ".",
             "Check-level errors this week: %d%s." % (len(errs), (" (latest: %s)"
                                                                 % errs[-1]["summary"][:200])
                                                     if errs else ""),
             "You'll get this every Monday morning. If one doesn't arrive, the watcher "
             "has stopped, so check the run log."]
    text = "\n\n".join(paras) + "\n\nRun log: %s" % run_link()
    html_body = wrap_html("Still watching", "#444", [htmllib.escape(p) for p in paras] +
                          ["Run log: <a href='%s'>%s</a>" % (run_link(), run_link())],
                          OFFICIAL_URL, "Official ticket page")
    return subject, text, html_body


# ───────────────────────────── main flow ──────────────────────────────

def summarise(results):
    parts = []
    for lang, r in results.items():
        if r.get("ok"):
            parts.append("%s ok %s/%s age=%s hash=%s soon=%s strong=%s" % (
                lang, r.get("status"), r.get("x_cache"), r.get("age"), r.get("hash"),
                r.get("soon"), r.get("strong") or "-"))
        else:
            parts.append("%s ERROR %s" % (lang, r.get("error")))
    return " | ".join(parts)


def step_summary(line):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n\n")


def disable_workflow():
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return
    status, _, body = http("https://api.github.com/repos/%s/actions/workflows/watch.yml/disable"
                           % repo, data=b"", method="PUT",
                           headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/vnd.github+json",
                                    "User-Agent": "saut-hermes-watch/1.0"})
    print("disable workflow -> HTTP", status, body[:200])


def run_check(state, mode):
    now = now_utc()
    if state["status"] == "open" and not state["outbox"]:
        print("Sales-open alert already delivered on %s; nothing to do." % state["opened_at"])
        disable_workflow()
        return 0

    results = {lang: fetch_page(lang) for lang in PAGES}
    line = summarise(results)
    print(iso(now), line)
    step_summary("`%s` %s" % (iso(now), line))
    if mode == "dry":
        print(json.dumps({l: {k: v for k, v in r.items() if k != "text"}
                          for l, r in results.items()}, indent=2, ensure_ascii=False))
        for l, r in results.items():
            print("----", l, "\n" + r.get("text", ""))
        return 0

    everyone = ["rob", "agi"]

    # 1. Sales open (buy link on either page) -> one alert, then stop for good.
    if state["status"] != "open" and any(r.get("strong") for r in results.values()):
        subj, text, html_body, push = open_message(results, now)
        queue(state, "OPEN", everyone, subj, text, html_body, push, issue=True)
        state["status"] = "open"
        state["opened_at"] = iso(now)
        for lang, r in results.items():
            if r.get("ok"):
                state["baseline"][lang] = {"hash": r["hash"], "text": r["text"],
                                           "nav": r.get("nav", []), "since": iso(now)}

    # 2. Wording changed without a buy link -> heads-up to both (once per new wording).
    elif state["status"] != "open":
        changes = {}
        for lang, r in results.items():
            base = state["baseline"].get(lang)
            if not (r.get("ok") and base):
                continue
            if "nav" not in base:                      # first run with link tracking
                base["nav"] = r.get("nav", [])
            nav_moved = r.get("nav", []) != base["nav"]
            if r["hash"] != base["hash"] or nav_moved:
                def show(text, nav):
                    return text + ("\n\nTicket links on the page: " + ", ".join(nav or ["(none)"])
                                   if nav_moved else "")
                changes[lang] = (show(base["text"], base["nav"]), show(r["text"], r.get("nav")))
        if changes:
            subj, text, html_body, push = change_message(changes, now)
            queue(state, "CHANGE", everyone, subj, text, html_body, push, issue=True)
            state["change_alerts"] = state.get("change_alerts", 0) + 1
            for lang in changes:
                r = results[lang]
                state["baseline"][lang] = {"hash": r["hash"], "text": r["text"],
                                           "nav": r.get("nav", []), "since": iso(now)}

    # 3. Health: any page we couldn't read counts as a failed check.
    failed = {l: r["error"] for l, r in results.items() if not r.get("ok")}
    if failed:
        summary = "; ".join("%s: %s" % kv for kv in failed.items())
        state["consecutive_errors"] += 1
        state["last_error"] = {"at": iso(now), "summary": summary[:500]}
        state["error_log"] = (state.get("error_log", []) + [state["last_error"]])[-40:]
        due = state["consecutive_errors"] >= ERROR_ALERT_AFTER and (
            not state.get("error_alerted_at") or
            now - parse_iso(state["error_alerted_at"]) > timedelta(hours=ERROR_REMIND_HOURS))
        if due:
            subj, text, html_body, push = ops_message("error", summary, state)
            queue(state, "ERROR", ["rob"], subj, text, html_body, push, issue=True)
            state["error_alerted_at"] = iso(now)
    else:
        if state.get("error_alerted_at"):
            subj, text, html_body, push = ops_message(
                "recovered", "Down for %d checks; last error was: %s" % (
                    state["consecutive_errors"], (state.get("last_error") or {}).get("summary")),
                state)
            queue(state, "RECOVERED", ["rob"], subj, text, html_body, push)
        state["consecutive_errors"] = 0
        state["error_alerted_at"] = None

    # 4. Trigger gaps: GitHub's own cron is heavily throttled on free accounts
    #    (observed 5-11 h between "every 5 min" runs), so an external clock
    #    dispatches this workflow. If it stops, the next run that does happen
    #    (GitHub's slow schedule is the backstop) notices the gap and says so.
    if mode == "check":
        prev = previous_run_at()
        if prev and now - prev > timedelta(minutes=GAP_ALERT_MIN):
            gap_h = (now - prev).total_seconds() / 3600
            print("GAP: previous run %.1f h ago" % gap_h)
            ga = state.get("gap_alerted_at")
            if not ga or now - parse_iso(ga) > timedelta(hours=ERROR_REMIND_HOURS):
                subj, text, html_body, push = ops_message(
                    "gap", "the previous run was %.1f hours before this one (%s)."
                    % (gap_h, london(prev)), state)
                queue(state, "GAP", ["rob"], subj, text, html_body, push, issue=True)
                state["gap_alerted_at"] = iso(now)

    # 5. Weekly "still watching" check-in (Monday morning, London).
    loc = now.astimezone(LONDON)
    today = loc.strftime("%Y-%m-%d")
    if mode == "weekly" or (loc.weekday() == 0 and loc.hour >= WEEKLY_HOUR_LONDON
                            and state.get("last_weekly") != today):
        subj, text, html_body = weekly_message(state, results)
        queue(state, "WEEKLY", ["rob"], subj, text, html_body)
        state["last_weekly"] = today

    # 6. Daily heartbeat: one commit a day keeps the public repo "active" so GitHub
    #    never auto-disables the schedule (it does after 60 days without activity).
    state["heartbeat_date"] = today

    delivery_errors = flush(state)
    if delivery_errors:
        print("DELIVERY ERRORS:", delivery_errors)
        send_ntfy(topic_env="NTFY_TOPIC_OPS", title="Saut Hermès watcher can't send email",
                  message="; ".join(delivery_errors)[:500], priority=5, tags=["warning"],
                  click=run_link())
        return 2          # fail the run so GitHub's own failure email reaches Rob
    if state["status"] == "open" and not state["outbox"]:
        disable_workflow()
    return 0


def run_simulate():
    """End-to-end test: real detector + real alert builder on the archived on-sale page."""
    with open(FIXTURE_ONSALE, encoding="utf-8") as f:
        fixture = f.read()
    r = classify("en", fixture)
    assert r["ok"] and r["strong"], "detector did not fire on the on-sale fixture: %r" % r
    print("detector fired on fixture:", r["strong"], r["links"])
    subj, text, html_body, push = open_message({"en": r}, now_utc(), test=True)
    temp = {"outbox": [], "sent_log": []}
    who = ["rob"] if os.environ.get("TEST_RECIPIENTS") == "rob" else ["rob", "agi"]
    queue(temp, "TEST-OPEN", who, subj, text, html_body, push, issue=True)
    errs = flush(temp)
    print(json.dumps(temp["sent_log"], indent=2))
    return 2 if errs else 0


def run_test_ops():
    temp = {"outbox": [], "sent_log": [], "consecutive_errors": ERROR_ALERT_AFTER}
    subj, text, html_body, push = ops_message(
        "error", "TEST: HTTP 403 (Error from cloudfront) on en/TiCkEtS", temp, test=True)
    queue(temp, "TEST-ERROR", ["rob"], subj, text, html_body, push)
    errs = flush(temp)
    print(json.dumps(temp["sent_log"], indent=2))
    return 2 if errs else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="check",
                    choices=["check", "simulate", "test-ops", "weekly", "dry"])
    mode = ap.parse_args().mode
    if mode == "simulate":
        return run_simulate()
    if mode == "test-ops":
        return run_test_ops()
    state = load_state()
    try:
        rc = run_check(state, mode)
    except Exception:
        traceback.print_exc()
        state["consecutive_errors"] = state.get("consecutive_errors", 0) + 1
        state["last_error"] = {"at": iso(now_utc()),
                               "summary": "watcher crashed: " + traceback.format_exc()[-400:]}
        state["error_log"] = (state.get("error_log", []) + [state["last_error"]])[-40:]
        rc = 1
    if mode != "dry":
        save_state(state)
    return rc


if __name__ == "__main__":
    sys.exit(main())
