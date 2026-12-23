# Guitar Hunting

A collection of AI skills and tooling that scrape the web to find guitar deals in Japan.

## Overview

Japan has a deep used and vintage guitar market spread across marketplaces, shop sites, and auction platforms. This repository holds the skills and functionality used to search those sources, compare listings, and surface good deals.

## Goals

- Scrape Japanese guitar marketplaces and retailer sites for listings
- Normalize listing data (model, year, condition, price, shop, URL)
- Flag deals priced below market value
- Make the search steps reusable as AI skills

## Status

Early stage. The repository is newly created and the structure below will change as the project takes shape.

## Planned Structure

```
.
├── .claude/skills/guitar-deals/   # skill: ingest, diff, baselines, deal scoring
│   ├── SKILL.md
│   ├── config/rules.json          # threshold, min samples, auction window, allowlist, exclusions
│   ├── references/yahoo-auctions.md  # verified URL shapes, commands, auction pricing rules
│   └── scripts/
│       ├── deals.py               # SQLite store (no network)
│       └── extract_yahoo.py       # Yahoo Auctions results page -> normalized listings
├── scrapers/
│   ├── polite_fetch.py            # GuitarHuntingBot: honest UA, robots.txt, rate limits
│   ├── browser_transport.py       # optional headless-Chromium backend (--browser), same rules
│   └── approved_hosts.txt         # hosts whose terms have been reviewed
└── README.md
```

Fetching and analysis are deliberately separate. The bot only fetches, and refuses any
host that hasn't been reviewed. An extractor turns a fetched page into listings, and the
store computes what changed and what is underpriced. Yahoo Auctions is supported end to
end. Digimart returns HTTP 403 / a bot challenge to both the plain bot and the headless
browser backend (tried 2026-12-23), so it is parked.

`polite_fetch.py --browser <url>` loads a page in headless Chromium for JavaScript-rendered
sites. It is the same bot with the same rules: honest `GuitarHuntingBot` User-Agent, approved
hosts only, robots.txt checked for every request the page makes, no images, and no stealth or
challenge solving. If the site answers with a block it stops and cools down.

## License

TBD
