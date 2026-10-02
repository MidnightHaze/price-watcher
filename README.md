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
| Anything else | | schema.org product data, then price meta tags, then Playwright if installed |

Amazon.co.za blocks scripts, so it isn't watched.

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
6. Schedule it:
   `powershell -ExecutionPolicy Bypass -File .\install_task.ps1`
   The task wakes every 15 minutes and checks only what is due (see below).

## Each shop and item on its own schedule

Every item and shop search can have its own timing, set on its edit form in
the GUI or in `watchlist.yaml`:

```yaml
  - name: Geek Zone
    every: 30m                  # 15m, 30m, 1h, 2h, 6h, 1d ...
    only_between: 07:00-23:00   # optional; can cross midnight (22:00-06:00)
```

Anything without `every` uses `default_every` (2h unless you change it on the
Settings page). Each shop can also have its own `match`, `exclude` and
`min_price`, which decide which of its products count.

## Daily summary

Alerts only fire when something changes. On top of that, the watcher sends one
summary a day (between 08:00 and 10:00 by default): the cheapest price for each
product in `compare:`, and everything currently in stock. Change it under
`summary:` in `watchlist.yaml` or on the Settings page, which also has
*Send summary now*. From the command line: `python watch.py --summary`.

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
