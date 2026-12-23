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
├── skills/     # AI skills for searching, parsing, and evaluating listings
├── scrapers/   # Site-specific scraping logic
└── README.md
```

## License

TBD
