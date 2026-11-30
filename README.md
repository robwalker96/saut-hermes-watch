# Saut Hermès 2027 ticket watch

Checks the official ticket pages ([EN](https://www.sauthermes.com/en/tickets/),
[FR](https://www.sauthermes.com/fr/billetterie/)) every 10 minutes on GitHub Actions
and sends email + push alerts.

| Event | Who | How often |
|---|---|---|
| A buy link or ticket button appears (sales open) | everyone | once, then the workflow disables itself |
| The page wording changes without a buy link (e.g. an announced date) | everyone | once per new wording |
| 3 checks in a row fail (blocked, down, page redesigned) | owner | once, then at most daily, plus a "recovered" email |
| Email can't be sent | owner | the run fails, so GitHub's own failure email goes out |
| No run for 90+ minutes (the trigger clock broke) | owner | at most daily |
| Weekly check-in ("still watching") | owner | Monday mornings |

## What triggers it

GitHub's own `schedule` is heavily throttled on this account: an "every 5 minutes"
Upptime schedule ran only every 5–11 hours in Nov 2026. So three things start a check:

1. **Supabase pg_cron** (main clock): job `saut-hermes-watch-trigger` in the owner's Supabase
   project calls the `workflow_dispatch` API every 10 minutes, using a fine-grained token
   (Actions read/write on this repo only, expires 30 Apr 2027) kept in Supabase Vault as
   `saut_hermes_gh_dispatch_token`.
2. **GitHub's schedule:** slow, but a backstop that is independent of Supabase.
3. **Laptop cron (`watchdog.sh`), when the laptop is on:** starts a check if none has run for
   12 minutes, and pushes an alert if none has run for an hour.

Each run checks when the previous run was. After a 90-minute gap it alerts the owner (at most
daily), so a broken clock gets reported the next time any trigger fires.

Remove after the event:
`select cron.unschedule('saut-hermes-watch-trigger'); delete from vault.secrets where name = 'saut_hermes_gh_dispatch_token';`

## Things the code handles

* **CDN cache:** CloudFront caches the page for up to an hour and ignores query strings.
  WordPress matches slugs case-insensitively but CloudFront's cache key is case-sensitive,
  so each check requests a mixed-case spelling (`/en/TiCkeTS/`) that nobody has requested
  recently. That makes it a cache miss, so the copy comes fresh from the site.
* **What counts as "on sale":** a link to a ticket seller (Eventim sold 2025 and 2026), the
  site's `billetterie-button` styling, or a link whose text says buy, book or *j'achète*.
  Wording alone ("sales open on 5 December") counts as a *change* alert, because the
  on-sale alert only fires once.
* **Delivery:** alerts go into an outbox in `state.json` and are retried every run until each
  recipient's email is accepted.
* **Staying alive:** one state commit a day keeps the repo active, so GitHub never auto-disables
  the schedule (it does that after 60 days with no activity).

## Manual runs

Actions → watch → Run workflow → pick a mode:
`simulate` (the real detector + real alert on an archived Dec 2024 on-sale page, sent as [TEST]),
`test-ops`, `weekly`, `dry`.

Tests: `python3 -m unittest discover -s tests -v`

## Reset after a false alarm

Set `"status": "waiting"` in `state.json`, then re-enable the workflow (`gh workflow enable watch`).
