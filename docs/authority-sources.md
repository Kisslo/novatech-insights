# Authority feed registration — issue #52

## Sources

| Source name | Normalized key | Language | Feed |
|---|---|---|---|
| European Commission Digital Strategy | european commission digital strategy | en | https://digital-strategy.ec.europa.eu/en/rss.xml |
| IMY | imy | sv | https://www.imy.se/nyheter/rss/ |
| CERT-SE | cert-se | sv | https://www.cert.se/feed/rss.xml |
| European Data Protection Board | european data protection board | en | https://www.edpb.europa.eu/rss.xml_en |

## Coverage

- European Commission Digital Strategy: EU digital-policy news.
- IMY: Swedish data-protection news and guidance.
- CERT-SE: Swedish cybersecurity alerts and vulnerability information.
- European Data Protection Board: EU-level data-protection developments.

The additions broaden coverage through cybersecurity alerts and
EU-level data-protection information, rather than increasing source
count alone.

## Source identity

Use the exact source names above in data/sources.csv.
Generate comparison keys using the shared Python normalize_source helper.

The registry stores classifications, not per-source ranking weights.
Ranking parameters remain in configuration under issue #51.

## Feed validation

Feeds were fetched with the collector's User-Agent and parsed as RSS
with channel/item entries.

Date checks used collect_news.parse_date.
Seven-day eligibility used MAX_AGE_DAYS and UTC timestamps.

| Source | Validation date | Items | Valid title, link and date | Eligible within seven days |
|---|---|---:|---:|---:|
| European Commission Digital Strategy | 2026-11-11 | 10 | 10 | 1 |
| IMY | 2026-11-11 | 236 | 236 | 4 |
| CERT-SE | 2026-11-12 | 10 | 10 | 3 |
| European Data Protection Board | 2026-11-12 | 10 | 10 | 4 |

Counts are observations from those checks, not fixed expectations.
These checks did not write news.csv or Supabase.
Full-article fetching and the complete pipeline remain unverified.

## Registration and classification

- data/sources.csv includes all four feeds.
- The registry seed includes their display names and normalized keys.
- The seed test expects 34 sources.
- Seeding preserves existing names and classifications.
- Newly seeded sources initially have source_type = NULL.
- classify_authority_sources.sql sets the four named sources to authority.
- The classification script updates existing rows as well as new rows.
- It fails if any required source is missing.
- Other sources remain unchanged.
- Repeating classification is safe.

Mathias approved all four sources and their authority classifications
in PR #61.

## Local tests

The updated tests passed in novatech_source_registry_test:

- All 34 expected sources exist after seeding.
- Repeated seeding creates no duplicate source keys.
- Existing classifications survive seeding.
- Existing NULL and media classifications are changed to authority for
  the four specified sources.
- Other source records and the total row count are preserved.
- Repeating classification does not change the result.

All temporary test records and classifications were rolled back.
CI is configured to run both tests in both SQL test databases.
The implementation changes were committed and pushed in 9ca4b52.
All three CI checks passed on that commit.

## Shared deployment plan

Coordinate deployment with Mathias and affected backend owners:

1. Check whether public.source_registry already exists.
2. Apply merged migration 009 only if the table is absent.
   If it exists, inspect its schema rather than blindly rerunning CREATE.
3. Apply the reviewed seed.
4. Apply the reviewed classification script.
5. Verify source records, classifications, RLS and backend read access.
6. Coordinate ranking integration and its configuration separately.

Migration 009, this updated seed and the classification script have
not been applied to shared Supabase in this work.

The Python collector reads data/sources.csv.
CSV changes do not automatically update public.rss_feeds.
Confirm whether an active workflow also needs the new feed records.

## Additions and review (2026-11-30)

Kisslo's direction document names Skatteverket, Bolagsverket and MSB as
important authority sources. Mathias asked for more Swedish and EU-level
authorities. Each candidate was fetched from Sweden on 2026-11-30 with the
collector's User-Agent and parsed with collect_news.parse_date.

### Added as authority

| Source name | Normalized key | Language | Feed | Items | Valid | Within 7 days |
|---|---|---|---|---:|---:|---:|
| Skatteverket | skatteverket | sv | https://skatteverket.se/4.dfe345a107ebcc9baf800017593/12.dfe345a107ebcc9baf800017599.portlet?state=rss&sv.contenttype=text/xml;charset=UTF-8 | 10 | 10 | 1 |
| Konsumentverket | konsumentverket | sv | https://www.konsumentverket.se/api/feed/rss/nyheter-rss/ | 15 | 15 | 1 |

- Skatteverket: tax news and notices for companies, for example the legal
  review of Microsoft 365.
- Konsumentverket: consumer-law news and enforcement, for example fines for
  misleading campaign prices.

### Changed feed

European Data Protection Board now uses https://www.edpb.europa.eu/feed/news_en
instead of https://www.edpb.europa.eu/rss.xml_en. The old feed's newest item
was from 13 October 2026, while the news feed had items from late November,
including national DPA decisions. The source name and key are unchanged.
EDPB publications (https://www.edpb.europa.eu/feed/publications_en) works but
contains mainly formal opinions, so it was not added.

### Already covered

European Commission Digital Strategy ("Shaping Europe's digital future")
is already a source. The AI Office publishes on the same site, so its news
is covered by that feed.

### Checked but not added

| Candidate | Result |
|---|---|
| Regeringen | The only working feed lists the weekly "Regeringsärenden vecka X". No press-release feed found, so it does not suit topic grouping. |
| EDPS | https://edps.europa.eu/feed/news_en answers 403 Forbidden to the collector. We do not work around it. |
| ENISA | The old feed addresses answer 404. No RSS feed found. |
| Finansinspektionen | The news feed returns invalid XML (mismatched tag), which the collector rejects. Other addresses answer 404. |
| MCF (formerly MSB), Bolagsverket, PTS, Tillväxtverket | No RSS feed found, only email newsletters. Kept here so Kisslo can decide how to handle them. |
| Computer Sweden | robots.txt disallows automated reading of the feed. Removed from the candidates; we do not work around robots.txt. |

Seed, classification and both SQL tests include the two new sources. The seed
test expects 36 sources, and the classification test six authority sources.
