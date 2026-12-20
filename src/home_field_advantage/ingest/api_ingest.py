from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import os


@dataclass
class APISource:
    league: str
    url: str
    format: str = "csv"
    token_env: str | None = None
    query: dict[str, str] | None = None
    adapter: str | None = None
    paginated: bool = False


# First month of each league's season; earlier months belong to last year's season.
_SEASON_START_MONTH = {"nfl": 8, "nba": 10, "mlb": 1}


def current_season(league: str, today: date | None = None) -> int:
    """Season label (its starting year) in progress, or most recently finished, on ``today``."""
    today = today or date.today()
    return today.year if today.month >= _SEASON_START_MONTH.get(league.lower(), 1) else today.year - 1


def _with_query(url: str, query: dict[str, str] | None) -> str:
    if not query:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode(query)}"


def _headers(token_env: str | None) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": "home-field-advantage/1.0"}
    if token_env:
        token = os.getenv(token_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _fetch_url(url: str, token_env: str | None) -> bytes:
    request = Request(url=url, headers=_headers(token_env))
    for attempt in range(6):
        try:
            with urlopen(request, timeout=30) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            # BallDontLie's free tier allows 5 requests a minute.
            if isinstance(exc, HTTPError) and exc.code == 429 and attempt < 5:
                time.sleep(20)
                continue
            raise RuntimeError(f"Failed to fetch {url}: {exc}") from exc
    raise AssertionError("unreachable")


# --- Adapters: transform each API's JSON response → canonical list[dict] ---

def _adapt_mlb_statsapi(raw_bytes: bytes) -> list[dict[str, Any]]:
    """MLB Stats API: statsapi.mlb.com/api/v1/schedule"""
    payload = json.loads(raw_bytes.decode("utf-8"))
    records: list[dict[str, Any]] = []
    for date_entry in payload.get("dates", []):
        for game in date_entry.get("games", []):
            home = game.get("teams", {}).get("home", {})
            away = game.get("teams", {}).get("away", {})
            if home.get("score") is None or away.get("score") is None:
                continue  # game not yet played
            records.append({
                "game_id": str(game["gamePk"]),
                "date": game.get("officialDate", game["gameDate"][:10]),
                "season": str(game.get("season", "")),
                "home_team": home.get("team", {}).get("name", ""),
                "away_team": away.get("team", {}).get("name", ""),
                "home_score": int(home["score"]),
                "away_score": int(away["score"]),
                "neutral_site": "false",
            })
    return records


def _adapt_nhl_api_web(raw_bytes: bytes) -> list[dict[str, Any]]:
    """NHL API (api-web.nhle.com): /v1/schedule/now or /v1/schedule/{date}"""
    payload = json.loads(raw_bytes.decode("utf-8"))
    records: list[dict[str, Any]] = []
    for day in payload.get("gameWeek", []):
        for game in day.get("games", []):
            if game.get("gameState") not in ("FINAL", "OFF"):
                continue  # not finished: scheduled, or still being played
            if game.get("gameType") not in (2, 3):
                continue  # regular season and playoffs only, like the other leagues
            home = game.get("homeTeam", {})
            away = game.get("awayTeam", {})
            home_score = home.get("score")
            away_score = away.get("score")
            if home_score is None or away_score is None:
                continue
            home_name = (
                home.get("placeName", {}).get("default", "")
                + " "
                + home.get("commonName", {}).get("default", "")
            ).strip() or home.get("abbrev", "")
            away_name = (
                away.get("placeName", {}).get("default", "")
                + " "
                + away.get("commonName", {}).get("default", "")
            ).strip() or away.get("abbrev", "")
            records.append({
                "game_id": str(game["id"]),
                "date": game.get("gameDate", day.get("date", ""))[:10],
                "season": str(game.get("season", "")),
                "home_team": home_name,
                "away_team": away_name,
                "home_score": int(home_score),
                "away_score": int(away_score),
                "neutral_site": "true" if game.get("neutralSite") else "false",
            })
    return records


def _adapt_nba_balldontlie(raw_bytes: bytes) -> list[dict[str, Any]]:
    """BallDontLie NBA API: api.balldontlie.io/v1/games"""
    payload = json.loads(raw_bytes.decode("utf-8"))
    records: list[dict[str, Any]] = []
    for game in payload.get("data", []):
        if game.get("status") != "Final":
            continue  # unplayed games are listed with a 0-0 score
        home_score = game.get("home_team_score")
        away_score = game.get("visitor_team_score")
        if home_score is None or away_score is None:
            continue  # game not yet played
        records.append({
            "game_id": str(game["id"]),
            "date": game["date"][:10],
            "season": str(game.get("season", "")),
            "home_team": game.get("home_team", {}).get("full_name", ""),
            "away_team": game.get("visitor_team", {}).get("full_name", ""),
            "home_score": int(home_score),
            "away_score": int(away_score),
            "neutral_site": "false",
        })
    return records


def _nba_next_cursor(raw_bytes: bytes) -> str | None:
    cursor = json.loads(raw_bytes.decode("utf-8")).get("meta", {}).get("next_cursor")
    return str(cursor) if cursor else None


def _us_date(utc_timestamp: str) -> str:
    """ESPN times are UTC, which puts night games on the next day."""
    when = datetime.fromisoformat(utc_timestamp.replace("Z", "+00:00"))
    return when.astimezone(ZoneInfo("America/New_York")).date().isoformat()


def _adapt_nfl_espn(raw_bytes: bytes) -> list[dict[str, Any]]:
    """ESPN NFL scoreboard API: site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"""
    payload = json.loads(raw_bytes.decode("utf-8"))
    records: list[dict[str, Any]] = []
    for event in payload.get("events", []):
        if not event.get("status", {}).get("type", {}).get("completed"):
            continue  # unplayed games are listed with a 0-0 score
        season_year = str(event.get("season", {}).get("year", ""))
        for comp in event.get("competitions", []):
            neutral = comp.get("neutralSite", False)
            competitors = comp.get("competitors", [])
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home or not away:
                continue
            if not home.get("score") or not away.get("score"):
                continue  # game not yet played
            records.append({
                "game_id": str(event["id"]),
                "date": _us_date(comp["date"]),
                "season": season_year,
                "home_team": home.get("team", {}).get("displayName", ""),
                "away_team": away.get("team", {}).get("displayName", ""),
                "home_score": int(home["score"]),
                "away_score": int(away["score"]),
                "neutral_site": "true" if neutral else "false",
            })
    return records


_ADAPTERS: dict[str, Callable[[bytes], list[dict[str, Any]]]] = {
    "mlb_statsapi": _adapt_mlb_statsapi,
    "nhl_api_web": _adapt_nhl_api_web,
    "nba_balldontlie": _adapt_nba_balldontlie,
    "nfl_espn": _adapt_nfl_espn,
}


def merge_records_into_csv(records: list[dict[str, Any]], output_file: Path) -> None:
    """Merge records into the existing CSV by ``game_id``, preserving prior rows.

    Incoming records win on conflict — that's how a daily refresh picks up final
    scores for a game that was previously in-progress, without dropping
    historical games that aren't in the current API window.
    """
    if not records and not output_file.exists():
        return
    output_file.parent.mkdir(parents=True, exist_ok=True)

    existing: dict[str, dict[str, Any]] = {}
    if output_file.exists():
        with output_file.open("r", newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                existing[row["game_id"]] = row

    incoming = {str(r["game_id"]): r for r in records}
    combined = {**existing, **incoming}
    if not combined:
        return

    rows = sorted(combined.values(), key=lambda r: (r.get("date", ""), r["game_id"]))
    fieldnames = list(rows[0].keys())
    with output_file.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_records_to_csv(records: list[dict[str, Any]], output_file: Path) -> None:
    merge_records_into_csv(records, output_file)


def _write_csv_bytes(raw_bytes: bytes, output_file: Path) -> None:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_bytes(raw_bytes)


def _write_json_rows(raw_bytes: bytes, output_file: Path) -> None:
    payload = json.loads(raw_bytes.decode("utf-8"))
    rows: list[dict[str, Any]]
    if isinstance(payload, dict) and "games" in payload and isinstance(payload["games"], list):
        rows = payload["games"]
    elif isinstance(payload, list):
        rows = payload
    else:
        raise ValueError("JSON API payload must be a list or object with 'games' list")

    if not rows:
        return

    fieldnames = sorted({key for row in rows for key in row.keys()})
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _fetch_paginated(
    source: APISource,
    adapter_fn: Callable[[bytes], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Fetch all pages from a BallDontLie-style cursor-paginated API."""
    all_records: list[dict[str, Any]] = []
    query = dict(source.query or {})
    while True:
        url = _with_query(source.url, query)
        raw_bytes = _fetch_url(url, source.token_env)
        records = adapter_fn(raw_bytes)
        all_records.extend(records)
        cursor = _nba_next_cursor(raw_bytes)
        if cursor is None:
            break
        query["cursor"] = cursor
    return all_records


# ESPN rejects date ranges, so a season is read one week at a time: (season type, last week).
_NFL_WEEKS = ((2, 18), (3, 5))  # regular season, playoffs


def _fetch_nfl_weeks(
    source: APISource,
    adapter_fn: Callable[[bytes], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for season_type, last_week in _NFL_WEEKS:
        for week in range(1, last_week + 1):
            query = {**(source.query or {}), "seasontype": str(season_type), "week": str(week)}
            records.extend(adapter_fn(_fetch_url(_with_query(source.url, query), source.token_env)))
    return records


def _latest_stored_date(output_file: Path, season: int) -> date | None:
    if not output_file.exists():
        return None
    with output_file.open(newline="", encoding="utf-8") as handle:
        dates = [r["date"] for r in csv.DictReader(handle) if r["season"] == str(season)]
    return date.fromisoformat(max(dates)) if dates else None


def _resolve_query(source: APISource, output_file: Path, today: date) -> dict[str, str] | None:
    """Fill in ``{season}``; for paginated sources, ask only for days not stored yet."""
    if not source.query:
        return source.query
    season = current_season(source.league, today)
    query = {k: v.replace("{season}", str(season)) for k, v in source.query.items()}
    if source.paginated:
        query["end_date"] = today.isoformat()
        latest = _latest_stored_date(output_file, season)
        if latest:  # re-read a week, in case a score was late or corrected
            query["start_date"] = (latest - timedelta(days=7)).isoformat()
    return query


def fetch_api_source(source: APISource, raw_dir: Path) -> Path:
    output_file = raw_dir / f"{source.league.lower()}_games.csv"
    source = replace(source, query=_resolve_query(source, output_file, date.today()))

    if source.adapter and source.format.lower() == "json":
        adapter_fn = _ADAPTERS.get(source.adapter)
        if adapter_fn is None:
            raise ValueError(f"Unknown adapter: {source.adapter!r}")

        if source.paginated:
            records = _fetch_paginated(source, adapter_fn)
        elif source.adapter == "nfl_espn":
            records = _fetch_nfl_weeks(source, adapter_fn)
        else:
            url = _with_query(source.url, source.query)
            raw_bytes = _fetch_url(url, source.token_env)
            records = adapter_fn(raw_bytes)

        _write_records_to_csv(records, output_file)
        return output_file

    # Legacy path: no adapter — raw pass-through
    url = _with_query(source.url, source.query)
    raw_bytes = _fetch_url(url, source.token_env)

    if source.format.lower() == "json":
        _write_json_rows(raw_bytes, output_file)
    else:
        _write_csv_bytes(raw_bytes, output_file)
    return output_file


def sync_api_sources(sources: list[APISource], raw_dir: Path) -> list[Path]:
    import sys
    output_files: list[Path] = []
    for source in sources:
        try:
            output_files.append(fetch_api_source(source, raw_dir))
        except Exception as exc:
            print(f"WARNING: skipping {source.league} ({exc})", file=sys.stderr)
    return output_files
