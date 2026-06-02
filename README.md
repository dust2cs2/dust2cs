# Dust2.us CS2 API

Unofficial FastAPI/Vercel wrapper for Dust2.us CS2 matches and results. Python 3.9 compatible.

## Deploy

Upload this folder to GitHub and import it into Vercel as a Python project.

## Local run

```bash
python3 -m pip install -r requirements.txt
python3 main.py
```

The default local port is `3004`.

## Main endpoints

```bash
curl "http://127.0.0.1:3004/v2/health"
```

```bash
curl "http://127.0.0.1:3004/v2/matches?q=live%2Bfinished&max_results=10"
```

`q=live+finished` means: live rows from `/matches` plus finished rows from `/results`. Scheduled/upcoming rows from `/matches` are filtered out.

```bash
curl "http://127.0.0.1:3004/v2/results?max_results=10"
```

```bash
curl "http://127.0.0.1:3004/v2/match/details?q=finished&team1=GenOne&team2=DONSTU&max_results=10"
```

Map winner verification example:

```bash
curl "http://127.0.0.1:3004/v2/match/details?q=finished&team1=SINNERS&team2=FlyQuest&proposed=FlyQuest&question=SINNERS%20vs.%20FlyQuest%20-%20Map%201%20Winner"
```

## Important behavior

`/v2/match/details` does not require exact team-name matching. It fetches `/matches` and/or `/results`, ranks candidates with fuzzy matching, then fetches detail pages for the top candidates.

Recommended bot query:

```text
/v2/match/details?q=live%2Bfinished&team1=<team A>&team2=<team B>&max_results=10&details_limit=5&proposed=<side>&question=<market question>
```

For lower API usage, keep `max_results=10` and `details_limit=3` to `5`.

## Environment variables

- `DUST2_API_PORT` default `3004`
- `DUST2_API_TIMEOUT` default `18`
- `DUST2_API_CACHE_TTL` default `20`
- `DUST2_MAX_RESULTS` default `50`
- `DUST2_DETAILS_LIMIT` default `5`
- `DUST2_USER_AGENT` optional custom user-agent

## Notes

This is a lightweight HTML wrapper, not an official Dust2.us API. Keep request volume low and cache results.

Status query behavior:

- `q=live` returns only live records from `/matches`.
- `q=finished` or `q=results` returns only finished records from `/results`.
- `q=live+finished` returns only live + finished records and excludes scheduled/upcoming records.
- `q=upcoming` or `q=scheduled` returns scheduled records from `/matches`.
- `q=all` returns everything from `/matches` and `/results`.
