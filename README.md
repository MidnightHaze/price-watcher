# Pokémon price and restock watcher

Checks a list of product pages at Toys R Us SA, Toy Kingdom and EKD Online,
keeps a price history in `history.db`, and sends a phone alert (ntfy) or an
email only when something changes: back in stock, pre-order opens, or the
price hits your target.

## Two ways to watch

- **items**: specific product pages, with an optional target price.
- **searches**: a whole shop, scanned for every Pokémon 30th anniversary
  listing, including out-of-stock ones. You get an alert when a new listing
  appears, when something comes back in stock, or when a pre-order opens. The
  first scan of each shop only records what's there. Change `search_defaults`
  in `watchlist.yaml` to watch for something other than the 30th anniversary.

## Shops

| Shop | Platform | How it's read |
|---|---|---|
| Aniware (sealed), Geekstop | Shopify | whole collection as JSON |
| Big Bang Shop, Level Up, Vitika Imports | Shopify | Shopify's search (10 results per query, so several queries) |
| Toy Kingdom | Shopify, JSON blocked | category pages, then each product page |
| Toys R Us SA | Magento | category pages, then each product page (price meta tag and stock label) |
| EKD Online, Geek Zone, The Geek Home, Poke Store, Rocket Grunt TCG | WooCommerce | WooCommerce Store API search |
| Wizards Books and Games | WooCommerce, API returns nothing | normal search page, then each product page |
| Takealot | own platform | Takealot's search API (in stock = can add to cart now) |
| Checkers Sixty60 | own platform | Sixty60's catalogue API for the stores that deliver to `location` |
| Amazon.co.za | Amazon | each ASIN's offer list (`asins:`); its search needs JavaScript and hides sold-out listings |
| Anything else | | schema.org product data, then price meta tags, then Playwright if installed |

Amazon.co.za blocks scripted searches, so the Amazon entry lists the ASINs to watch
(the 10 characters after `/dp/` in a product link). A robot check counts like HTTP 429.
Checkers Sixty60 stocks per store, so its entry has a `location: [lat, lon]`: the
watcher asks Sixty60 which stores deliver there, as the app does from your address.

Single cards, Funko Pops and reserved listings ("Only for Emily") are
filtered out by `exclude` and `min_price`.

## The GUI

Double-click `run_gui.bat` (or run `python gui.py`) and it opens in your
browser at http://127.0.0.1:8765. Only your PC can reach it.

- **Products**: everything tracked, with price, landed rand cost for US items,
  lowest price seen and stock. Click a row for its price history.
- **Compare**: the same product across SA and US shops, cheapest first, and the
  comparison groups you can edit.
- **My items**: paste a product link, press *Test this link* to see what the
  watcher reads, then add it with an alert price.
- **Shops**: add a new shop. *Detect platform* works out how to read it, and
  *Test search* shows what it would find before you save.
- **Settings**: ntfy topic, email, match rules, import costs.
- **Check everything now** runs a full check without waiting for the schedule.

The GUI saves to `watchlist.yaml`. The first save keeps your original file as
`watchlist.backup.yaml`, because the GUI rewrites the file without its comments.
The scheduled task keeps running on its own, whether the GUI is open or not.

## Importing from the US

Target, GameStop and Pokémon Center items are priced in USD. The watcher
converts them to a rough landed cost in rand: live exchange rate plus card
fee, forwarding cost, SARS duty, and 15% VAT on (value + 10% + duty). Set the
numbers under `import:` in `watchlist.yaml` from your forwarder's quotes.

`compare:` groups the same product across all shops. You get an alert when an
in-stock US item lands at least `alert_margin_pct` cheaper than the best South
African price. To see the whole table: `python watch.py --compare`.

None of these US shops ship to South Africa, so you need a US forwarding
address. Pokémon Center blocks scripts (it needs Playwright, and may still
block it) and reportedly cancels orders sent to forwarders. GameStop marks
some drops as in-store only, and the watcher treats those as not buyable.

## Setup (Windows, one time)

1. Install Python 3.10 or newer from python.org (tick "Add python.exe to PATH").
2. In this folder, open PowerShell and run:
   ```
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   ```
3. Install the **ntfy** app on your phone and subscribe to a topic name only
   you know. Copy `secrets.example.yaml` to `secrets.yaml` and put the same
   name under `ntfy: topic:` (or set it on the GUI's Settings page).
   `secrets.yaml` is git-ignored, so your topic and email address never end up
   in the repo. `WATCHER_NTFY_TOPIC` works too, as an environment variable.
4. Check alerts work: `.venv\Scripts\python watch.py --test-alert`
5. Check a product parses: `.venv\Scripts\python watch.py --test <url>`
   and a shop search: `.venv\Scripts\python watch.py --search "geek zone"`
6. Keep it running:
   `powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -AtLogon`
   This starts `watch.py --loop` now and at every logon. It keeps running in the
   background and checks each item and shop when its own `every` comes round,
   down to seconds (Takealot runs every 30 s or so). Only one copy ever runs.
   Without the task, `start_watcher.bat` starts it once; `stop_watcher.bat`
   (or `python watch.py --stop`) stops it, and `python watch.py --status` says
   whether it is running.
   The older way, `install_task.ps1 -Minutes 5`, wakes `watch.py` for one pass every
   5 minutes, so nothing is checked more often than that. It runs `watch.py` with the venv's `pythonw.exe`, so
   no console window pops up over games; results go to `watch.log`, and any
   crash traceback to `watch.out.log`. `run_watch.bat` is still
   there for a manual run in a console. If you set the task up before this
   change, run `install_task.ps1` again to switch it over.

## Running on GitHub while the PC is offline

`.github/workflows/cloud-watch.yml` runs one pass of `watch.py` on GitHub's
servers every 5 minutes (GitHub often starts these late). Alerts go to Discord
through the `WATCHER_DISCORD_WEBHOOK` repo secret (Settings > Secrets and
variables > Actions); add `WATCHER_NTFY_TOPIC` too for ntfy. `history.db` is
kept between runs in the Actions cache, so it starts from scratch and the first
scan of each shop only records what's there. Takealot's 30-second fast lane only
exists with `--loop`, so here it is checked once per run.

When the PC is back, turn it off: Actions tab > Cloud price watcher > ... >
Disable workflow. Otherwise both send the same alerts.

## Each shop and item on its own schedule

Every item and shop search can have its own timing, set on its edit form in
the GUI or in `watchlist.yaml`:

```yaml
  - name: Geek Zone
    every: 30m                  # 15m, 30m, 1h, 2h, 6h, 1d ...
    only_between: 07:00-23:00   # optional; can cross midnight (22:00-06:00)
```

An `every` under a minute (`30s`) gets a fast lane of its own while the watcher
runs with `--loop`, with `jitter: [25, 40]` to vary the gap. If the shop answers
HTTP 403, 429, 435 (Target) or 503 (Amazon), that lane waits 2 minutes, then 4, 8 and
up to 20, and is back to full speed after one clean check; it alerts after 3 refusals
in a row. Target (`type: target`, a list of `tcins`) and Amazon (`type: amazon`, a list
of `asins`; `only_sellers: [Amazon.com]` for amazon.com) are watched this way too.
Takealot also has `rotate_queries` (one query per check), `track_listings` (keep
checking listings directly after Takealot hides them from search, which it does
while they can't be bought) and `highlight` (loudest alerts: max ntfy priority,
orange in Discord, TAKEALOT in the title). Who Discord pings is set per kind of
message under `discord: mentions:` in watchlist.yaml: `highlight` (alerts at
highlighted shops), `stock` (alerts at other shops) and `error` (a page the watcher
can't read, a shop refusing it), each `"@everyone"`, a role `"<@&ROLE_ID>"`, a person
`"<@USER_ID>"` or `""` for no ping.

`lane: true` gives any shop search a lane of its own at its `every` (say `90s`), with
15% wobble, so no shop waits for the others; every shop is now set up this way and the
main pass only does the daily items and the cinemas. Shopify shops use
`rotate_queries: true` with `every_pass: 30th celebration`: one specific query per
check, taking turns, plus the broad one each time (Shopify lists in-stock products
first, so a restock is never more than one check away). `type: products` with
`urls:` (each `{url, adapter}`) checks a fixed list of product pages directly, one
cheap request each (the Wave 2 UPC and Figure Collection lanes); a shop there that
refuses is skipped for 2 minutes, doubling to 20, while the others carry on.

`loud:` tiers make alerts stand out by product: any alert whose title matches a
tier's `match` gets its `label` up front (`🚨 UPC: Back in stock: ...`) and the
`highlight` ping, or the tier's own `mention` (`""` for none). `rush:` (dates, hours,
`factor`) shortens every lane's wait on release days. `quiet_minutes` (20) sends one
error alert when a lane has gone that long without a clean read, and a line in
watch.log says when it reads cleanly again. Every 10 minutes watch.log gets a
`Lanes: N running` line.

### Listings a shop hides from search: sitemaps

Takealot drops a listing from its search while it can't be bought, and some shops
(EKD) hide products from search altogether, so a search lane can miss a listing
entirely. Shops still list every product page in the sitemap they publish for search
engines, so `sitemaps:` jobs read those instead:

```yaml
sitemaps:
  - name: Takealot sitemap
    index: https://www.takealot.com/sitemap.xml   # a sitemap index, or a single sitemap
    include: sitemap_nonbook_     # which files of the index to read (regex)
    at: ["09:45", "18:00"]        # when to scan (default); Takealot rebuilds them each morning
    delay: 3                      # seconds between files
    every: 3m                     # how often a new find is then checked
    loud_every: 60s               # ...if it fits a loud: tier
    # url_match: '...'            # which links count (default: 30th-celebration, or
                                  # pokemon + 30th / ultra-premium / figure-collection / ditto)
```

A new link that matches `url_match`, isn't already watched and passes
`search_defaults` is read once, alerted as **New listing found via sitemap**
(highlighted, with its loud label), and then checked like an item: it's kept in the
`tracked` table of history.db, so it survives restarts without touching
watchlist.yaml. The first run of a job only records what's there. A job stops at the
first 403, 429 or bot check (with an error alert) and tries again at its next time.
The jobs run in their own thread under `--loop`; `python watch.py --sitemap takealot`
runs one now and lists what matched. The Takealot scan reads 103 files (about 93 MB)
in about 6 minutes.

`changes_every: 5m` (with `changes_files: 2`) adds a light check between scans for
`phone_scan: true` on a job also takes finds from an Android phone, for a shop that refuses the
scan from GitHub's servers. The phone runs `tools/phone_scan.sh` in Termux (setup is at the top of
that file) and sends its finds through the private ntfy topic `<your topic>-scan`. While the
phone keeps scanning, the watcher skips its own scan of that shop; if the phone is silent for
36 hours it sends an alert.

WordPress shops (Yoast sitemaps, e.g. EKD): Yoast lists products oldest edit first, with
each one's last edit time, so a product that was just edited moves into the last file
with a new `<lastmod>`. Only the newest files are read, and a 30th page that changed or
appeared sends **EKD changed ... - check now** (loud label where it fits). It works even
while the shop bot-checks its product pages. The first run reads every file and only
records what's there.

### Amazon: new listings

Amazon's search is behind a bot check, so an Amazon search watches a fixed `asins`
list. `discover_every: 10m` adds a weak safety net: one watched product page is read
each time (taking turns) and the products it links are looked at; a new one whose name
fits `search_defaults` is alerted as a new listing and checked every
`discover_track_every`. A page links only a handful of products, so send any new listing
you spot to the `asins` list.

### Shops that bot-check the watcher

An item whose page comes back as a bot check ("Checking your browser...") isn't counted
as a failure: every item at that shop waits 10 minutes, then 20, 40, up to 60, and is
read normally once the shop answers again. A WooCommerce page that already says whether
it's in stock isn't re-read in a headless browser just because it shows no price (EKD
shows R 0.00 before launch, and its host bot-checks headless browsers).

`seen_as: <lane>` lets a second lane on the same shop hand its new listings to another
lane, e.g. "Takealot fast" (the broad query every 90 s, 07:00-22:00, release week only)
passes its finds to the "Takealot" lane, whose `track_listings` keeps checking them.

Anything without `every` uses `default_every` (2h unless you change it on the
Settings page). Each shop can also have its own `match`, `exclude` and
`min_price`, which decide which of its products count.

## Daily summary

Alerts only fire when something changes. On top of that, the watcher sends one
summary a day (between 08:00 and 10:00 by default): the cheapest price for each
product in `compare:`, and everything currently in stock. Change it under
`summary:` in `watchlist.yaml` or on the Settings page, which also has
*Send summary now*. From the command line: `python watch.py --summary`.

## Cinema showtimes in Japan

The `cinemas` section of `watchlist.yaml` watches Japanese cinemas for a film's
showtimes (set up for Avengers: Doomsday). The chains' own sites build their
timetables with JavaScript, so the watcher reads each cinema's page on
[eiga.com](https://eiga.com/theater/), which lists every chain's week as plain HTML
with the format (Dolby Cinema, ScreenX, 4DX...), 字幕 subtitled or 吹替 dubbed, and
the seat status once tickets go on sale.

- A high-priority alert when sessions appear, or tickets open, on a group's
  `alert_dates` in the wanted `language`. It lists the whole day at that cinema;
  premium formats are starred.
- A quiet note the first time the film shows up at a cinema at all.
- Everything goes out as one message per check, through the same ntfy/Discord/email
  settings as the price alerts.

To add a cinema, find it on eiga.com and copy the numbers from its URL
(`eiga.com/theater/13/130201/3016/` becomes `eiga: 13/130201/3016`).
`python watch.py --cinemas` shows what every cinema lists right now, and
`python watch.py --cinemas "エンドゲーム"` tries the same thing on a film that's showing.

## Everyday use

- Add products by pasting URLs into `watchlist.yaml`.
- `python watch.py` checks whatever is due. `python watch.py --all` checks
  everything now (same as the GUI's *Check everything now*). Output also goes
  to `watch.log`.
- `python watch.py --history <url>` shows every price and stock change seen,
  plus the lowest and highest price, which helps spot fake "sales".

## Discord instead of (or as well as) ntfy

In your Discord server: channel settings (gear icon) > Integrations > Webhooks >
New Webhook > Copy Webhook URL. Paste it into the GUI's Settings page, or under
`discord: webhook:` in `secrets.yaml`. Treat the URL like a password: anyone who
has it can post in that channel.

## Email instead of (or as well as) ntfy

Create a Gmail app password (Google Account > Security > 2-Step Verification >
App passwords), then in PowerShell:
```
setx WATCHER_GMAIL_APP_PASSWORD "abcd efgh ijkl mnop"
```
and set `email: enabled: true` in `watchlist.yaml`, with your address under
`email: from:` in `secrets.yaml`.

## If a shop's page stops parsing

Run `--test <url>`. If price comes back `?`, try `--test <url> --adapter browser`
after `pip install playwright` and `playwright install chromium`. If that works,
add `adapter: browser` to that item in the watchlist.
