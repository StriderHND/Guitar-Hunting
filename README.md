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
│   ├── config/rules.json          # threshold, min samples, allowlist, exclusions
│   └── scripts/deals.py           # SQLite store (no network) + tests
├── scrapers/
│   ├── polite_fetch.py            # GuitarHuntingBot: honest UA, robots.txt, rate limits
│   └── approved_hosts.txt         # hosts whose terms have been reviewed
└── README.md
```

Fetching and analysis are deliberately separate. The bot only fetches, and refuses any
host that hasn't been reviewed. The skill reads pages, extracts listings, and uses the
store to compute what changed and what is underpriced.

## License

TBD
