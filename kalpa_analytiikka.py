"""KalPa-analytiikka 2026–2027 — itsenäinen HTML-raportti (tumma käyttöliittymä).

Hakee ottelut liiga.fi:n julkisesta API:sta ja kirjoittaa yhden HTML-tiedoston,
joka toimii selaimessa ilman verkkoyhteyttä.

Näkymät: Etusivu, Pelaajat, Ottelut, Graafit, Vertailut, Asetukset.
Värikoodaus: vihreä = Top 5 kategoriassa, punainen = Bottom 5.

Riippuvuudet: vain Python 3.10+ (ei asennettavia paketteja).

Käyttö:
    py kalpa_analytiikka.py --avaa
    py kalpa_analytiikka.py --kausi 2026 --tuloste raportti.html
    py kalpa_analytiikka.py --paivita-kaikki --avaa
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
import webbrowser

API = "https://liiga.fi/api/v2/"
TEAM = "kalpa"
TEAM_NAME = "KalPa"

FORWARD_ROLES = {"CENTER", "LEFT_WING", "RIGHT_WING", "STRIKER", "THIRTEENTH_STRIKER",
                 "FOURTEENTH_STRIKER", "FORWARD"}
FORWARD_CODES = {"KH", "VL", "OL", "H", "13. H", "14. H"}
DEFENDER_ROLES = {"DEFENSEMAN", "LEFT_DEFENSEMAN", "RIGHT_DEFENSEMAN",
                  "SEVENTH_DEFENSEMAN", "EIGHTH_DEFENSEMAN"}
DEFENDER_CODES = {"P", "VP", "OP", "7. P", "8. P"}
GOALIE_ROLES = {"GOALKEEPER", "GOALIE"}
FINISHED_LABEL = {"ENDED_DURING_REGULAR_GAME_TIME": "RT",
                  "ENDED_DURING_EXTENDED_GAME_TIME": "JA",
                  "ENDED_DURING_WINNING_SHOT_COMPETITION": "VL"}
ROLE_LABEL = {"CENTER": "Keskushyökkääjä", "LEFT_WING": "Vasen laitahyökkääjä",
              "RIGHT_WING": "Oikea laitahyökkääjä", "STRIKER": "Hyökkääjä",
              "THIRTEENTH_STRIKER": "Hyökkääjä", "FOURTEENTH_STRIKER": "Hyökkääjä",
              "DEFENSEMAN": "Puolustaja", "LEFT_DEFENSEMAN": "Puolustaja",
              "RIGHT_DEFENSEMAN": "Puolustaja", "SEVENTH_DEFENSEMAN": "Puolustaja",
              "EIGHTH_DEFENSEMAN": "Puolustaja", "GOALKEEPER": "Maalivahti"}


# --------------------------------------------------------------------------- apurit

def helsinki(start):
    utc = datetime.fromisoformat(start.replace("Z", "+00:00"))
    try:
        from zoneinfo import ZoneInfo
        return utc.astimezone(ZoneInfo("Europe/Helsinki"))
    except Exception:  # noqa: BLE001 - Windows ilman IANA-aikavyöhykkeitä
        hours = 3 if 4 <= utc.month <= 10 else 2
        return utc.astimezone(timezone(timedelta(hours=hours)))


def atomic_write(path, contents):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        f.write(contents)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Liiga:
    """Pieni välimuistillinen client liiga.fi:n julkiselle API:lle."""

    def __init__(self, cache):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.last_request = 0.0

    def get(self, endpoint, filename, valid, *, fresh=False):
        path = self.cache / filename
        cached = None
        try:
            candidate = json.loads(path.read_bytes())
            if valid(candidate):
                cached = candidate
        except (OSError, ValueError):
            pass
        if cached is not None and not fresh:
            return cached

        for attempt in range(2):
            time.sleep(max(0, 1.0 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                request = Request(API + endpoint, headers={"User-Agent": "KalPa Analytics/2.1",
                                                           "Accept": "application/json"})
                with urlopen(request, timeout=20) as response:
                    raw = response.read()
                data = json.loads(raw)
                if not valid(data):
                    raise ValueError("Liiga palautti puuttuvia tai odottamattomia tietoja")
                atomic_write(path, raw)
                return data
            except (OSError, URLError, ValueError) as exc:
                if attempt == 0 and getattr(exc, "code", None) not in (401, 403, 404, 429):
                    continue
                message = f"{endpoint}: {exc}"
                if cached is not None:
                    print(f"{message}. Käytetään aiemmin tallennettuja tietoja.", file=sys.stderr)
                    return cached
                raise RuntimeError(message) from exc


# --------------------------------------------------------------------------- tiedon haku

def is_our_team(team_id):
    return str(team_id).rsplit(":", 1)[-1].lower() == TEAM


def from_schedule(game):
    side = "home" if is_our_team(game.get("homeTeamId")) else "away"
    other = "away" if side == "home" else "home"
    winner = game.get("homeTeamWinner")
    won = winner == (side == "home") if isinstance(winner, bool) else (
        game[side + "TeamGoals"] > game[other + "TeamGoals"])
    return {"id": game["id"], "season": game["season"], "date": helsinki(game["start"]).date(),
            "side": side, "opponent": game[other + "TeamName"],
            "opponent_logo": (game.get(other + "TeamLogo") or {}).get("darkBg"),
            "won": won, "goals_for": game[side + "TeamGoals"], "goals_against": game[other + "TeamGoals"],
            "score": f'{game[side + "TeamGoals"]}–{game[other + "TeamGoals"]}',
            "ending": FINISHED_LABEL.get(game.get("finishedType"), ""),
            "players": [], "team": {}, "theirs": {}, "goalie": {}, "possession": None,
            "shotmap": [], "corsi_ev": {}, "error": None}


def possession(stats, side):
    periods = [p for p in (stats.get("puckStats") or []) if 1 <= p.get("periodNumber", 0) <= 4]
    keys = ("homeTeamControlDuration", "awayTeamControlDuration")
    measured = [p for p in periods if all(isinstance(p.get(k), (int, float)) for k in keys)]
    if len(measured) != len(periods) or {1, 2, 3} - {p["periodNumber"] for p in measured}:
        return None
    home, away = (sum(p[k] for p in measured) for k in keys)
    if home + away <= 0:
        return None
    return 100 * (home if side == "home" else away) / (home + away)


def team_totals(stats, side):
    periods = [p for p in stats[side + "Team"] if 1 <= p.get("period", 0) <= 4]
    other = [p for p in stats[("away" if side == "home" else "home") + "Team"]
             if 1 <= p.get("period", 0) <= 4]

    def total(rows, key):
        values = [r.get(key) for r in rows]
        return (sum(v or 0 for v in values)
                if all(isinstance(v, (int, float)) for v in values) else None)

    def entries(rows, key):
        """Liigan ylivoima-/alivoimakirjaukset ovat koodilistoja, esim. ['B', 'D']."""
        if not all(isinstance(r.get(key), list) for r in rows):
            return None
        return sum(len(r[key]) for r in rows)

    ours = {"shots": total(periods, "shots"), "goals": total(periods, "goals"),
            "pp_goals": total(periods, "powerPlayGoals"), "pp": entries(periods, "powerPlayInstances"),
            "sh_goals": total(periods, "shortHandedGoalsAgainst"), "sh": entries(periods, "shortHandedInstances"),
            "penalty_minutes": total(periods, "penaltyMinutes"),
            "faceoffs_won": total(periods, "faceOffWins"),
            "faceoffs_total": (sum((row.get("period") or {}).get("faceoffsTotal") or 0
                                   for r in periods for row in (r.get("periodPlayerStats") or [])) or None),
            "distance": total(periods, "totalDistanceTravelled")}
    # Corsi = laukausyritykset (laukaukset + blokatut + ohilaukaukset), kenttäpelaajien summa
    corsi_for = sum((row.get("period") or {}).get("corsiFor") or 0
                    for r in periods for row in (r.get("periodPlayerStats") or []))
    corsi_against = sum((row.get("period") or {}).get("corsiAgainst") or 0
                        for r in periods for row in (r.get("periodPlayerStats") or []))
    if corsi_for or corsi_against:
        ours["corsi_for"] = corsi_for
        ours["corsi_against"] = corsi_against
        ours["corsi_pct"] = 100 * corsi_for / (corsi_for + corsi_against) if corsi_for + corsi_against else None
    def by_period(rows):
        """Eräkohtaiset luvut: [{period, shots, goals, pp_goals, penalties}].

        Jatkoaika- ja voittolaukauserät ovat Liigan datassa usein tyhjiä
        (laukaukset None, maalit 0) — ne jätetään pois, jotta erälista ei näytä
        nollaa erää, jota ei pelattu.
        """
        items = []
        for row in sorted(rows, key=lambda r: r.get("period") or 0):
            number = row.get("period")
            if not isinstance(number, int) or not 1 <= number <= 5:
                continue
            shots, goals = row.get("shots"), row.get("goals")
            if shots is None and not goals:
                continue  # tyhjä erä (ei laukauksia eikä maaleja)
            items.append({"period": number,
                          "shots": shots, "goals": goals,
                          "ppGoals": row.get("powerPlayGoals"),
                          "penaltyMinutes": row.get("penaltyMinutes")})
        return items or None

    theirs = {"shots": total(other, "shots"), "goals": total(other, "goals"),
              "pp_goals": total(other, "powerPlayGoals"), "pp": entries(other, "powerPlayInstances"),
              "sh_goals": total(other, "shortHandedGoalsAgainst"), "sh": entries(other, "shortHandedInstances"),
              "penalty_minutes": total(other, "penaltyMinutes")}
    ours["periods"] = by_period(periods)
    theirs["periods"] = by_period(other)
    # jos Liiga ei anna ottelun kokonaislaukauksia (esim. jatkoaika), summataan eristä
    for own, rows in ((ours, periods), (theirs, other)):
        if own.get("shots") is None and own["periods"]:
            vals = [p["shots"] for p in own["periods"]]
            own["shots"] = sum(v for v in vals if isinstance(v, (int, float))) if any(
                isinstance(v, (int, float)) for v in vals) else None
    return ours, theirs


def match_players(lineup, stats, side):
    by_player = defaultdict(list)
    for period in stats[side + "Team"]:
        if not 1 <= period.get("period", 0) <= 4:
            continue
        for row in period.get("periodPlayerStats") or []:
            by_player[row["playerId"]].append(row)

    players = []
    for player in lineup[side + "TeamPlayers"]:
        if player.get("role") in GOALIE_ROLES or player.get("roleCode") == "MV":
            continue
        rows = by_player[player["id"]]
        ice = sum(row["period"].get("timeofice") or 0 for row in rows)
        if not ice and not player.get("line"):
            continue
        distances = [row.get("distance") for row in rows if
                     (row["period"].get("timeofice") or 0) > 0 or (row.get("distance") or 0) > 0]
        # Liigan ottelutaulukko näyttää kokonaismatkan lähimpään metriin pyöristettynä.
        distance = (math.floor(sum(distances) + 0.5)
                    if ice and distances and all(isinstance(d, (int, float)) and d >= 0
                                                 for d in distances) and sum(distances) > 0 else None)
        stat_rows = [row["period"] for row in rows]
        result = dict(id=player["id"], jersey=player.get("jersey"), name=player.get("lastName"),
                      first=player.get("firstName"),
                      role=ROLE_LABEL.get(player.get("role")) or
                      ("Puolustaja" if player.get("roleCode") in DEFENDER_CODES else "Hyökkääjä"),
                      is_defender=(player.get("role") in DEFENDER_ROLES
                                   or player.get("roleCode") in DEFENDER_CODES),
                      height=player.get("height"), weight=player.get("weight"),
                      born=(player.get("dateOfBirth") or "")[:4] or None,
                      photo=player.get("pictureUrl"), ice=ice, distance=distance,
                      passes=sum((row.get("totalPasses") or 0) for row in rows),
                      passes_ok=sum((row.get("successfulPasses") or 0) for row in rows),
                      xg=sum((row.get("expectedGoalsPlayer") or 0) for row in rows),
                      under_pressure=sum((row.get("playerPassesUnderPressure") or 0) for row in rows),
                      under_pressure_ok=sum((row.get("playerSuccessfulPassesUnderPressure") or 0)
                                            for row in rows),
                      high_pressure=sum((row.get("playerPassesUnderHighPressure") or 0) for row in rows),
                      high_pressure_ok=sum((row.get("playerSuccessfulPassesUnderHighPressure") or 0)
                                           for row in rows))
        for key in ("plusminus", "goals", "assists", "shots", "faceoffsWon", "faceoffsTotal",
                    "corsiFor", "corsiAgainst", "blockedShots"):
            values = [row.get(key) for row in stat_rows]
            result[key] = sum(v or 0 for v in values) if all(v is not None for v in values) else None
        players.append(result)
    return players


def shotmap_events(client, season, game_id, kalpa_id=None, refresh=False):
    """Kaukalokarttadatan laukaukset: sijainti, laukaisija, blokkaaja ja maalivahti."""
    try:
        shots = client.get(f"shotmap/{season}/{game_id}", f"{game_id}-shotmap.json",
                           lambda d: isinstance(d, list), fresh=refresh)
    except RuntimeError as exc:
        print(f"{game_id}: kaukalokartta puuttuu ({exc})", file=sys.stderr)
        return []
    out = []
    ev_cf = ev_ca = None
    for shot in shots:
        if not isinstance(shot, dict):
            continue
        x, y = shot.get("shotX"), shot.get("shotY")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            continue
        # Kenttäpelaajat kaukalossa: yksi laukaus = yksi Corsi-yritys jokaiselle heistä.
        on_ice = [p.get("playerId") for p in (shot.get("playerStartPositions") or [])
                  if isinstance(p, dict) and p.get("playerId")]
        out.append({"x": round(x, 1), "y": round(y, 1),
                    "shooter": shot.get("shooterId") or 0,
                    "blocker": shot.get("blockerId") or 0,
                    "team": shot.get("shootingTeamId"),
                    "event": shot.get("eventType") or "",
                    "type": shot.get("type") or "",
                    "period": shot.get("period"),
                    "time": shot.get("gameTime"),
                    "xg": shot.get("xg"),
                    "on_ice": on_ice})
    even = [e for e in out if e["type"] == "EvenStrengthShot"]
    if even:
        ev_cf = sum(1 for e in even if e["team"] == kalpa_id)
        ev_ca = len(even) - ev_cf
        even_out = {"corsi_for": ev_cf, "corsi_against": ev_ca,
                    "corsi_pct": 100 * ev_cf / len(even) if even else None}
    else:
        even_out = {}
    return out, even_out


def collect(client, season, refresh):
    schedule = client.get(
        f"schedule?season={season}&tournament=runkosarja", "schedule.json",
        lambda data: isinstance(data, list) and bool(data) and all(
            isinstance(row, dict) and "id" in row and "ended" in row for row in data), fresh=True)
    finished = {g["id"]: g for g in schedule if g["ended"] and
                (is_our_team(g.get("homeTeamId")) or is_our_team(g.get("awayTeamId")))}
    games = []
    for row in sorted(finished.values(), key=lambda g: g["start"]):
        game = from_schedule(row)
        game_id, side = game["id"], game["side"]
        # Päivitä tuoreiden otteluiden tiedot jokaisella tarkistuksella, jotta
        # Liigan jälkikäteen täydentyvät tilastot tulevat mukaan. Vanhoja otteluita
        # ei haeta uudelleen, ellei käyttäjä pyydä koko aineiston päivitystä.
        today = helsinki(datetime.now(timezone.utc).isoformat()).date()
        refresh_recent = refresh or game["date"] >= today - timedelta(days=2)
        print(f'{game["date"]} {game["opponent"]}', flush=True)
        try:
            lineup = client.get(f"games/{season}/{game_id}", f"{game_id}-lineup.json",
                                lambda o: isinstance(o, dict) and
                                isinstance(o.get(side + "TeamPlayers"), list) and
                                bool(o[side + "TeamPlayers"]), fresh=refresh_recent)
            stats = client.get(f"games/stats/{season}/{game_id}", f"{game_id}-stats.json",
                               lambda o: isinstance(o, dict) and isinstance(o.get(side + "Team"), list)
                               and bool(o[side + "Team"]), fresh=refresh_recent)
            raw_id = (stats.get(side + "Team") or [{}])[0].get("teamId")
            other_side = "away" if side == "home" else "home"
            raw_opponent_id = (stats.get(other_side + "Team") or [{}])[0].get("teamId")
            game["team_id"] = int(str(raw_id).split(":")[0]) if raw_id else None
            game["opponent_team_id"] = int(str(raw_opponent_id).split(":")[0]) if raw_opponent_id else None
            game["players"] = match_players(lineup, stats, side)
            game["possession"] = possession(stats, side)
            ours, theirs = team_totals(stats, side)
            game["team"], game["theirs"] = ours, theirs
            goalie_rows = defaultdict(list)
            for period in stats[side + "Team"]:
                for item in (period.get("goaliePeriodStats") or []):
                    if item.get("playerId") is not None:
                        goalie_rows[item["playerId"]].append(item.get("period") or {})
            lineup_by_id = {p.get("id"): p for p in lineup[side + "TeamPlayers"]}
            game["goalies"] = []
            for goalie_id, rows in goalie_rows.items():
                player = lineup_by_id.get(goalie_id) or {}
                minutes = sum(r.get("timeofice") or 0 for r in rows)
                saves = sum(r.get("saves") or 0 for r in rows)
                conceded = sum(r.get("goalsAllowed") or 0 for r in rows)
                if minutes <= 0:
                    continue
                game["goalies"].append({
                    "id": goalie_id, "name": player.get("lastName") or player.get("name"),
                    "first": player.get("firstName"), "jersey": player.get("jersey"),
                    "photo": player.get("pictureUrl"), "saves": saves, "conceded": conceded,
                    "minutes": minutes,
                    "save_pct": 100 * saves / (saves + conceded) if saves + conceded else None,
                })
            game["goalies"].sort(key=lambda g: g["minutes"], reverse=True)
            # Ottelun yhteenvetoon valitaan eniten pelannut maalivahti.
            game["goalie"] = game["goalies"][0] if game["goalies"] else {}
            if not any(p["ice"] for p in game["players"]):
                raise ValueError("Pelaajien peliaikoja ei löytynyt")
            game["shotmap"], game["corsi_ev"] = shotmap_events(
                client, season, game_id, game.get("team_id"), refresh=refresh_recent)
        except (RuntimeError, KeyError, ValueError, TypeError) as exc:
            print(f"{game_id}: {exc}", file=sys.stderr)
            game["error"] = "Ottelun pelaajatilastot jäivät puutteellisiksi."
        games.append(game)
    return games


def standings_row(client, season):
    try:
        data = client.get(f"standings?season={season}", "standings.json",
                          lambda d: isinstance(d, dict) and isinstance(d.get("season"), list))
    except RuntimeError:
        return {}
    # kaikkien joukkueiden luvut: sijoitusten vertailuun tärkeimmissä tilastoissa
    league = []
    for row in sorted(data["season"], key=lambda r: r.get("ranking", 99)):
        league.append({
            "name": row.get("teamName") or row.get("shortName"),
            "goals_per_game": ((row.get("goals") or 0) / row["games"]) if row.get("games") else None,
            "against_per_game": ((row.get("goalsAgainst") or 0) / row["games"]) if row.get("games") else None,
            "pp_pct": (None if row.get("powerPlayPercentage") is None
                       else 100 * float(row["powerPlayPercentage"])),
            "pk_pct": (None if row.get("penaltyKillPercentage") is None
                       else 100 * float(row["penaltyKillPercentage"])),
            "points": row.get("points"),
            # huom: liigan standings ei anna laukaus- eikä CF-lukuja, joten
            # laukaus-% ja CF% jäävät ilman joukkuevaaköintiä (ei keksittyä vertailua)
        })
    rows_sorted = sorted(data["season"], key=lambda r: r.get("ranking", 99))
    for i, row in enumerate(rows_sorted, 1):
        if is_our_team(row.get("teamId")):
            return {"rank": row.get("ranking", i), "points": row.get("points"),
                    "league": league,
                    "all_teams": rows_sorted,
                    "played": row.get("games"), "wins": row.get("wins"),
                    "losses": row.get("losses"), "ties": row.get("ties"),
                    "overtime_losses": row.get("overtimeLosses"),
                    "goals_for": row.get("goals"), "goals_against": row.get("goalsAgainst"),
                    "pp_pct": row.get("powerPlayPercentage"),
                    "pk_pct": row.get("penaltyKillPercentage"),
                    "logo": (row.get("teamLogos") or {}).get("darkBg"),
                    "team_count": len(data["season"])}
    return {}


# --------------------------------------------------------------------------- data sivulle

def league_avg(rows):
    """Liigan keskiarvot joukkueiden kausitilastoista (lähde: liiga.fi standings).

    Samat mittarit kuin pelaajien tutkaprofiili käyttää, mutta joukkuetasolla.
    Vain ne luvut, jotka rajapinta oikeasti antaa; muut jäävät pois (ei keksittyä).
    """
    if not rows:
        return {}

    def total(key):
        vals = [r.get(key) for r in rows if isinstance(r.get(key), (int, float))]
        return sum(vals) if vals else None

    games = total("games")
    goals = total("goals")
    against = total("goalsAgainst")
    shots = total("shots") or total("shotsFor") or total("shotsOnGoal")
    points = total("points")
    ppi = total("powerPlayInstances")
    ppg = total("powerPlayGoals")
    out = {"teams": len(rows), "games": games}
    if games:
        if points is not None:
            out["pointsPerGame"] = points / games
        if goals is not None:
            out["goalsPerGame"] = goals / games
        if against is not None:
            out["againstPerGame"] = against / games
    if ppi:
        out["powerPlayPct"] = 100 * (ppg or 0) / ppi
    # liigan kausitason laukausyritykset: laukaukset + maalit (Corsi-laskennan pohja).
    # Vain KalPan otteluiden laukauskarttadata kattaa kaikki 17 joukkuetta epätasaisesti,
    # joten liigan keskiarvo lasketaan joukkueiden kausiluvuista.
    if shots and goals:
        out["shotsTotal"] = shots + goals
        out["goalsTotal"] = goals
        out["corsiTeams"] = n
    return {k: v for k, v in out.items() if v is not None}


def payload(games, season, standing):
    out = []
    for g in games:
        team = g["team"] or {}
        out.append({
            "id": g["id"],
            "date": f'{g["date"]:%d.%m.}',
            "iso": f'{g["date"]:%Y-%m-%d}',
            "long": f'{g["date"]:%d.%m.%Y}',
            "opponent": g["opponent"],
            "opponentLogo": g["opponent_logo"],
            "side": "Koti" if g["side"] == "home" else "Vieras",
            "won": g["won"],
            "score": g["score"],
            "goalsFor": g["goals_for"],
            "goalsAgainst": g["goals_against"],
            "ending": g["ending"],
            "possession": None if g["possession"] is None else round(g["possession"], 1),
            "shots": team.get("shots"),
            "shotsAgainst": (g["theirs"] or {}).get("shots"),
            "periods": [{"n": pn,
                         "shots": (pa or {}).get("shots"), "shotsAgainst": (pb or {}).get("shots"),
                         "goals": (pa or {}).get("goals"), "goalsAgainst": (pb or {}).get("goals")}
                        for pn in sorted({p["period"] for p in (team.get("periods") or [])}
                                         | {p["period"] for p in ((g["theirs"] or {}).get("periods") or [])})
                        for pa, pb in [(
                            next((p for p in team.get("periods") or [] if p["period"] == pn), {}),
                            next((p for p in (g["theirs"] or {}).get("periods") or [] if p["period"] == pn), {})
                        )]] or None,
            "ppGoals": team.get("pp_goals"),
            "pp": team.get("pp"),
            "shGoals": team.get("sh_goals"),
            "sh": team.get("sh"),
            "penaltyMinutes": team.get("penalty_minutes"),
            "corsiFor": team.get("corsi_for"),
            "corsiAgainst": team.get("corsi_against"),
            "corsiPct": None if team.get("corsi_pct") is None else round(team["corsi_pct"], 1),
            "corsiDiff": (team.get("corsi_for") - team.get("corsi_against")
                          if team.get("corsi_for") is not None and team.get("corsi_against") is not None else None),
            "corsiEvFor": (g.get("corsi_ev") or {}).get("corsi_for"),
            "corsiEvAgainst": (g.get("corsi_ev") or {}).get("corsi_against"),
            "corsiEvPct": (None if (g.get("corsi_ev") or {}).get("corsi_pct") is None
                           else round(g["corsi_ev"]["corsi_pct"], 1)),
            "faceoffWins": team.get("faceoffs_won"),
            "faceoffPct": (round(100 * (team.get("faceoffs_won") or 0) / team["faceoffs_total"], 1)
                           if team.get("faceoffs_total") else None),
            "teamId": g.get("team_id"),
            "opponentTeamId": g.get("opponent_team_id"),
            "goalie": g["goalie"] or None,
            "goalies": g.get("goalies") or ([g["goalie"]] if g.get("goalie") else []),
            "shots_xy": [{"x": e["x"], "y": e["y"], "team": e["team"], "s": e["shooter"], "b": e["blocker"],
                          "e": e["event"], "sit": e["type"], "p": e["period"], "t": e["time"], "x_g": e["xg"],
                          "on": e.get("on_ice") or []}
                         for e in (g.get("shotmap") or [])],
            "error": g["error"],
            "players": [{
                "jersey": p["jersey"], "name": p["name"], "first": p["first"],
                "id": p.get("id"),
                "key": "17|Miklis" if p.get("id") == 61122780 else f'{p["jersey"]}|{p["name"]}',
                "role": p["role"], "photo": p["photo"],
                "height": p["height"], "weight": p["weight"], "born": p["born"],
                "ice": p["ice"], "distance": p["distance"],
                "rate": None if not p["distance"] or not p["ice"] else round(60 * p["distance"] / p["ice"], 1),
                "plusminus": p["plusminus"], "goals": p["goals"],
                "assists": p["assists"], "shots": p["shots"],
                "faceoffWins": p["faceoffsWon"], "faceoffs": p["faceoffsTotal"],
                "corsiFor": p["corsiFor"], "corsiAgainst": p["corsiAgainst"],
                "corsiPct": (round(100 * (p["corsiFor"] or 0) / (p["corsiFor"] + p["corsiAgainst"]), 1)
                             if p["corsiFor"] is not None and p["corsiAgainst"] is not None
                             and (p["corsiFor"] + p["corsiAgainst"]) else None),
                "corsiDiff": (p["corsiFor"] - p["corsiAgainst"]
                              if p["corsiFor"] is not None and p["corsiAgainst"] is not None else None),
                "blockedShots": p["blockedShots"],
                "passes": p["passes"], "passesOk": p["passes_ok"],
                "passPct": round(100 * p["passes_ok"] / p["passes"], 1) if p["passes"] else None,
                "xg": round(p["xg"], 2) if p["xg"] else None,
                "pressurePct": (round(100 * p["under_pressure_ok"] / p["under_pressure"], 1)
                                if p["under_pressure"] else None),
                "pressureN": p["under_pressure"],
                "pressureOk": p["under_pressure_ok"],
                "highPressurePct": (round(100 * p["high_pressure_ok"] / p["high_pressure"], 1)
                                    if p["high_pressure"] else None),
                "highPressureN": p["high_pressure"],
            } for p in g["players"] if p["ice"]],
        })
    # kaikkien liigajoukkueiden logot (Ottelut-välilehden logorivi)
    teams = [{"name": r.get("teamName") or r.get("shortName"),
              "logo": (r.get("teamLogos") or {}).get("darkBg") or (r.get("teamLogos") or {}).get("lightBg"),
              "rank": r.get("ranking"), "points": r.get("points"),
              "our": is_our_team(r.get("teamId"))}
             for r in sorted((standing or {}).get("all_teams") or [], key=lambda r: r.get("ranking", 99))]
    return {"season": season, "title": f"{TEAM_NAME} · {season - 1}–{season}",
            "standing": standing, "rink": {"w": 1000, "h": 500}, "games": out, "teams": teams,
            "league": league_avg(standing.get("all_teams") or [])}


# --------------------------------------------------------------------------- HTML-apurit (offline-osat)

def fmt(value, decimals=2):
    if value is None:
        return "—"
    return f"{value:,.{decimals}f}".replace(",", "\u202f").replace(".", ",").replace("-", "−")


def signed(value, decimals=0):
    return ("+" if value is not None and value > 0 else "") + fmt(value, decimals)


def clock(seconds):
    minutes, remainder = divmod(seconds, 60)
    return f"{minutes}:{remainder:02d}"


def table(headers, rows):
    if not rows:
        return '<p class="note">Raportoitavia tietoja ei löytynyt.</p>'
    headings = "".join(f'<th scope="col">{escape(h)}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="table-wrap" tabindex="0"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def match_report(game, expanded):
    """Palvelinpuolen varmistus: sama sisältö myös ilman JavaScriptiä."""
    rows = [p for p in game["players"] if p["ice"]]
    note = f'<p class="note">{escape(game["error"])}</p>' if game["error"] else ""
    won = "Voitto" if game["won"] else "Tappio"
    puck = game["possession"]
    puck_display = f'{fmt(puck, 0)} % – {fmt(100 - puck, 0)} %' if puck is not None else "—"
    source = f'https://liiga.fi/fi/peli/{game["season"]}/{game["id"]}'
    body = "".join(
        f'<tr><td>{escape(str(p["jersey"] or ""))}</td><td>{escape(p["name"] or "")}</td>'
        f'<td>{clock(p["ice"])}</td><td>{fmt(p["distance"], 0)}</td>'
        f'<td>{fmt(None if not p["distance"] or not p["ice"] else 60 * p["distance"] / p["ice"])}</td>'
        f'<td>{signed(p["plusminus"])}</td><td>{fmt(p["goals"], 0)}</td>'
        f'<td>{fmt(p["assists"], 0)}</td><td>{fmt(p["shots"], 0)}</td></tr>' for p in rows)
    return (f'<details id="ottelu-{game["id"]}"{" open" if expanded else ""}>'
            f'<summary><span>{game["date"]:%d.%m.%Y} · {escape(game["opponent"])}</span> '
            f'<strong class="{"win" if game["won"] else "loss"}">{game["score"]}{game["ending"]} · {won}</strong>'
            f'</summary><div class="match"><p>{("Kotiottelu" if game["side"] == "home" else "Vierasottelu")}'
            f' · <a href="{source}">Liigan ottelutilastot</a></p>'
            f'<p>Kiekonhallinta {TEAM_NAME}–vastustaja <strong>{puck_display}</strong></p>{note}'
            f'<div class="table-wrap"><table><thead><tr><th>#</th><th>Pelaaja</th><th>Peliaika</th>'
            f'<th>Matka (m)</th><th>m/min</th><th>+/−</th><th>M</th><th>S</th><th>L</th></tr></thead>'
            f'<tbody>{body}</tbody></table></div></div></details>')


CSS = """
:root{
  color-scheme:dark;
  --bg:#070707; --bg2:#0d0d0d; --card:#141414; --card2:#191919; --line:#2a2a2a; --line2:#343434;
  --ink:#f4f4f4; --muted:#9aa0a6; --dim:#6f757a;
  --gold:#ffd21e; --gold2:#f0b429; --gold-soft:rgba(255,210,30,.14);
  --good:#4ade80; --bad:#f4635b; --cold:#4a90e2;
}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--bg);color:var(--ink);font:15px/1.5 Inter,"Segoe UI",system-ui,sans-serif;
  background-color:#05070a;background-attachment:fixed;
  background-image:
    /* jään kiilto ylhäällä */
    radial-gradient(1600px 620px at 50% -22%,rgba(96,165,250,.20),transparent 62%),
    /* joukkueen kultainen hehku vasemmassa reunassa */
    radial-gradient(900px 700px at -8% 6%,rgba(255,210,30,.16),transparent 58%),
    /* viileä hehku oikeassa alareunassa */
    radial-gradient(1000px 760px at 104% 82%,rgba(56,189,248,.10),transparent 60%),
    /* jääpinnan hieno ruudukko (siniviivat) */
    repeating-linear-gradient(90deg,rgba(255,255,255,.022) 0 1px,transparent 1px 132px),
    repeating-linear-gradient(0deg,rgba(255,255,255,.014) 0 1px,transparent 1px 132px),
    /* pystyviirut, kuten NHL-lähetyksen tausta */
    linear-gradient(180deg,#0a1017 0%,#070a0e 45%,#05070a 100%)}
a{color:var(--gold)}a:hover{color:#fff}
.shell{max-width:1560px;margin:auto;padding:14px}

/* ---------- header ---------- */
.topbar{display:flex;align-items:center;gap:18px;flex-wrap:wrap;background:
  linear-gradient(105deg,#151515 0%,#101010 45%,#1b1608 100%);border:1px solid var(--line);border-radius:14px;padding:14px 18px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:14px;min-width:250px}
.brand img{height:76px;width:auto;max-width:100px;filter:drop-shadow(0 4px 14px rgba(0,0,0,.6))}
.brand h1{margin:0;font-size:30px;line-height:1.05;letter-spacing:-.02em}
.brand p{margin:2px 0 0;color:var(--muted);font-size:13.5px;letter-spacing:.02em}
nav{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-left:auto;padding:6px 4px 8px}
/* ---------- 3D-painikkeet ---------- */
nav a,.season{
  position:relative;display:inline-flex;align-items:center;justify-content:center;gap:7px;
  text-decoration:none;white-space:nowrap;cursor:pointer;
  font:inherit;font-size:13.5px;font-weight:700;letter-spacing:.02em;
  padding:10px 16px;border-radius:11px;
  color:#e9edf1;
  background:linear-gradient(180deg,#2a3038 0%,#1a1f26 52%,#12161b 100%);
  border:1px solid #39414b;
  box-shadow:
    0 1px 0 rgba(255,255,255,.16) inset,      /* yläreunan valo */
    0 -2px 0 rgba(0,0,0,.55) inset,            /* alareunan varjo */
    0 4px 0 #0b0e12,                            /* 3D-reuna */
    0 8px 14px -4px rgba(0,0,0,.75);            /* heitto */
  transform:translateY(0);
  transition:transform .09s ease,box-shadow .09s ease,background .16s ease,color .16s ease;
}
nav a:hover,.season:hover{
  color:#fff;
  background:linear-gradient(180deg,#343c46 0%,#232a33 52%,#181d24 100%);
  transform:translateY(-1px);
  box-shadow:0 1px 0 rgba(255,255,255,.22) inset,0 -2px 0 rgba(0,0,0,.55) inset,
             0 5px 0 #0b0e12,0 10px 16px -4px rgba(0,0,0,.8);
}
nav a:active,.season:active{
  transform:translateY(3px);
  box-shadow:0 1px 0 rgba(255,255,255,.10) inset,0 -1px 0 rgba(0,0,0,.6) inset,
             0 1px 0 #0b0e12,0 2px 5px -2px rgba(0,0,0,.7);
}
/* aktiivinen välilehti: kultainen 3D-nappi */
nav a[aria-current=page]{
  color:#1a1405;
  background:linear-gradient(180deg,#ffe066 0%,#ffd21e 48%,#e0a80f 100%);
  border-color:#c8940a;
  box-shadow:
    0 1px 0 rgba(255,255,255,.55) inset,
    0 -2px 0 rgba(140,96,0,.55) inset,
    0 4px 0 #8a6108,
    0 9px 18px -5px rgba(255,210,30,.55);
}
nav a[aria-current=page]:hover{transform:translateY(-1px);
  box-shadow:0 1px 0 rgba(255,255,255,.6) inset,0 -2px 0 rgba(140,96,0,.55) inset,
             0 5px 0 #8a6108,0 12px 20px -5px rgba(255,210,30,.6);}
nav a[aria-current=page]:active{transform:translateY(3px);
  box-shadow:0 1px 0 rgba(255,255,255,.4) inset,0 -1px 0 rgba(140,96,0,.6) inset,
             0 1px 0 #8a6108,0 3px 6px -2px rgba(255,210,30,.5);}
/* kausivalitsin: sama 3D-pinta, mutta hillitympi */
.season{margin-left:6px;padding:10px 14px}
.season:after{content:"▾";color:#c9cfd6;font-size:11px;margin-left:2px}
nav a:focus-visible,.season:focus-visible{outline:2px solid var(--gold);outline-offset:3px}

/* ---------- layout ---------- */
.grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.08fr);gap:14px;align-items:start}
.grid-3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-top:14px;align-items:start}
.stack{display:grid;gap:14px}
.grid-profile{grid-template-columns:minmax(0,1.12fr) minmax(0,1fr)}
@media(max-width:1250px){.grid,.grid-3{grid-template-columns:minmax(0,1fr)}}

.card{background:linear-gradient(180deg,rgba(26,31,38,.93),rgba(14,17,21,.96));
  border:1px solid #26303a;border-radius:14px;padding:16px 16px 14px;
  box-shadow:0 1px 0 rgba(255,255,255,.045) inset,0 18px 40px -28px rgba(0,0,0,.9)}
.card h2,.card h3{margin:0 0 12px;font-size:12.5px;letter-spacing:.11em;text-transform:uppercase;color:#e9e9e9;font-weight:800}
.card h3.mt{margin-top:18px}
.crumb{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted);margin-bottom:8px}
.crumb b{color:#e8e8e8;font-weight:700}
.crumb .back{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;
  border:1px solid var(--line2);color:#cfd3d6;text-decoration:none;font-size:12px}

/* ---------- team status ---------- */
.rows{display:grid;gap:2px}
.row{display:flex;justify-content:space-between;gap:12px;padding:8px 10px;border-radius:7px;font-size:14px}
.row:nth-child(odd){background:rgba(255,255,255,.035)}
.row span{color:#cfd3d6}
.row strong{font-variant-numeric:tabular-nums;font-size:15px}
.row strong.top5{color:var(--good)}
.row strong.bottom5{color:var(--bad)}

/* ---------- key stats ---------- */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:6px;margin-top:4px}
.kpi{text-align:center;padding:12px 6px;border-radius:9px;background:rgba(255,255,255,.03);border:1px solid #232323}
/* Top 5 = tummanvihreä, sijat 6–10 = vaaleanvihreä */
.kpi.top{border-color:#1c6b38;background:rgba(22,101,52,.55)}
.kpi.top b{color:#86efac}
.kpi.top10{border-color:#3f7a4e;background:rgba(74,222,128,.13)}
.kpi.top10 b{color:#bbf7d0}
/* Bottom 5 = tummanpunainen, sijat 6–10 = vaaleanpunainen */
.kpi.bottom{border-color:#7f1d1d;background:rgba(127,29,29,.55)}
.kpi.bottom b{color:#fecaca}
.kpi.bottom10{border-color:#8a4444;background:rgba(248,113,113,.13)}
.kpi.bottom10 b{color:#fecdd3}
.kpi b{display:block;font-size:26px;letter-spacing:-.02em;font-variant-numeric:tabular-nums;line-height:1.15}
.kpi span{display:block;margin-top:5px;font-size:11.5px;color:var(--muted);line-height:1.3}

/* ---------- player hero ---------- */
/* pelaajakortti: kuva ja tiedot omissa sarakkeissaan, ei päällekkäisyyttä */
.hero{display:grid;grid-template-columns:320px minmax(0,1fr);gap:22px;align-items:start;padding:2px 0;max-width:820px}
@media(max-width:760px){.hero{grid-template-columns:1fr}}
.hero-photo{position:relative;width:320px;height:320px;border-radius:18px;overflow:hidden;flex:none;
  background:radial-gradient(120% 90% at 50% 0%,#2a2310 0%,#141414 70%);
  border:1px solid #3a3320;box-shadow:0 14px 30px -16px rgba(0,0,0,.9),0 0 0 3px rgba(255,210,30,.10)}
.hero-photo img{width:100%;height:100%;object-fit:cover;object-position:top center;display:block}
.hero-num{position:absolute;left:12px;bottom:10px;font-size:44px;font-weight:900;color:var(--gold);
  line-height:1;text-shadow:0 2px 10px rgba(0,0,0,.85)}
.hero-info{min-width:0;overflow-wrap:anywhere}
.hero-info .rows{gap:0}
.hero-info .row{padding:6px 11px;font-size:13.5px}
.hero-info .row span{font-size:13px;color:var(--muted)}
.hero-info .row strong{font-size:14px;font-weight:700}
/* neliportainen sijoitusväri pelaajakortin riveillä */
.hero-info .row.z-top,.hero-info .row.z-top:nth-child(odd){background:rgba(22,101,52,.55);box-shadow:inset 0 0 0 1px #1c6b38}
.hero-info .row.z-top strong{color:#86efac}
.hero-info .row.z-top10,.hero-info .row.z-top10:nth-child(odd){background:rgba(74,222,128,.13);box-shadow:inset 0 0 0 1px #3f7a4e}
.hero-info .row.z-top10 strong{color:#bbf7d0}
.hero-info .row.z-bottom,.hero-info .row.z-bottom:nth-child(odd){background:rgba(127,29,29,.55);box-shadow:inset 0 0 0 1px #7f1d1d}
.hero-info .row.z-bottom strong{color:#fecaca}
.hero-info .row.z-bottom10,.hero-info .row.z-bottom10:nth-child(odd){background:rgba(248,113,113,.13);box-shadow:inset 0 0 0 1px #8a4444}
.hero-info .row.z-bottom10 strong{color:#fecdd3}
.portrait{position:relative;border-radius:12px;overflow:hidden;min-height:300px;
  background:radial-gradient(120% 90% at 50% 0%,#2a2310 0%,#141414 70%);border:1px solid #262626;display:flex;align-items:flex-end;justify-content:center}
.portrait img{width:100%;height:100%;object-fit:contain;object-position:bottom center;display:block}
.portrait .ghost{position:absolute;inset:0;display:grid;place-items:center;color:#3a3a3a;font-size:60px;font-weight:900}
.hero-id{display:flex;gap:14px;align-items:flex-start}
.hero-id .num{font-size:44px;font-weight:900;color:var(--gold);line-height:1;letter-spacing:-.03em}
.hero-id h2{margin:2px 0 0;font-size:30px;line-height:1.06;letter-spacing:-.02em;text-transform:none;font-weight:800}
.meta{color:var(--muted);font-size:13px;margin-top:6px}
.statlist{display:grid;gap:2px;margin-top:14px}
.statlist .row{font-size:13.5px;padding:7px 10px}
.statlist .row strong{font-size:14.5px}

/* ---------- bars & radar ---------- */
.bars{display:grid;gap:9px}
.bar{display:grid;grid-template-columns:minmax(0,1fr) 78px;gap:10px;align-items:center}
.bar .lab{font-size:13px;color:#d5d9dc}
.bar .track{grid-column:1;height:9px;border-radius:6px;background:#262626;overflow:hidden;margin-top:4px}
.bar .fill{height:100%;border-radius:6px;background:linear-gradient(90deg,var(--gold2),var(--gold))}
.bar .val{grid-row:1/span 2;grid-column:2;text-align:right;font-weight:800;font-variant-numeric:tabular-nums;align-self:center}
.bar .labwrap{display:grid;grid-template-columns:1fr auto;gap:6px}

/* ---------- chips / tabs ---------- */
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}
.chip{appearance:none;border:1px solid var(--line2);background:#1b1b1b;color:#d6dadd;border-radius:999px;
  padding:6px 13px;font:inherit;font-size:12.5px;font-weight:700;cursor:pointer}
.chip:hover{border-color:#4a4a4a;color:#fff}
.chip[aria-pressed=true],.chip.on{background:var(--gold);border-color:var(--gold2);color:#151515}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:12px 0}
.tabs button{appearance:none;border:1px solid var(--line2);background:#1b1b1b;color:#d6dadd;border-radius:8px;
  padding:7px 14px;font:inherit;font-size:13px;font-weight:700;cursor:pointer}
.tabs button[aria-selected=true]{background:var(--gold);border-color:var(--gold2);color:#151515}
.cardhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.cardhead h2{margin:0}
select{appearance:none;background:#1b1b1b url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='10' height='6'><path d='M0 0l5 6 5-6z' fill='%239aa0a6'/></svg>") no-repeat right 10px center;
  border:1px solid var(--line2);color:#eaeaea;border-radius:8px;padding:8px 28px 8px 11px;font:inherit;font-size:13px;font-weight:600;min-height:36px}
select[multiple]{background-image:none;padding-right:11px;min-height:120px}

/* ---------- scoreboard ---------- */
.score{display:grid;grid-template-columns:1fr auto 1fr;gap:10px;align-items:center;margin:4px 0 6px}
.score .side{display:grid;justify-items:center;gap:6px;text-align:center}
.score .side img{height:76px;width:auto;max-width:100px;object-fit:contain;filter:drop-shadow(0 3px 8px rgba(0,0,0,.45))}
.score .side span{font-size:12.5px;color:#cfd3d6;font-weight:700}
.score .mid{display:grid;justify-items:center}
.score .mid b{font-size:40px;font-weight:900;letter-spacing:-.03em;font-variant-numeric:tabular-nums}
.score .mid small{color:var(--muted);font-size:12px}
.center{text-align:center}

/* ---------- table ---------- */
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px;margin:10px 0;background:#101010}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}
th,td{text-align:center;padding:8px 10px;white-space:nowrap}
th{background:#1d1d1d;color:#c9ced2;font-size:11px;letter-spacing:.06em;text-transform:uppercase;font-weight:800;
  border-bottom:1px solid var(--line)}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
tbody tr:nth-child(even){background:rgba(255,255,255,.025)}
tbody tr:hover{background:rgba(255,210,30,.06)}
td{border-top:1px solid #212121}
td a{text-decoration:none;font-weight:700}

/* ---------- Top 5 / Bottom 5 ---------- */
.rank-top{color:var(--good)!important;font-weight:800}
.rank-bottom{color:var(--bad)!important;font-weight:800}
td.rank-top{background:rgba(74,222,128,.09)!important;border-radius:0}
td.rank-bottom{background:rgba(244,99,91,.10)!important}
.rankbox{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#101010}
.rankbox h4{margin:0 0 8px;font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:#cfd3d6}
.rankbox ol{list-style:none;margin:0;padding:0;display:grid;gap:1px;counter-reset:r}
.rankbox li{display:flex;justify-content:space-between;gap:10px;padding:5px 6px;font-size:13px;border-radius:5px}
.rankbox li:nth-child(odd){background:rgba(255,255,255,.035)}
.rankbox li i{font-style:normal;color:var(--dim);margin-right:7px;font-variant-numeric:tabular-nums}
.rankbox li em{font-style:normal;font-weight:800;font-variant-numeric:tabular-nums}
.rankbox.top em{color:var(--good)}
.rankbox.bottom em{color:var(--bad)}
.rankgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
@media(max-width:520px){.rankgrid{grid-template-columns:1fr}}
.match-actions{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin-top:12px}
.btn-open{font:inherit;font-size:13.5px;font-weight:800;cursor:pointer;padding:11px 18px;border-radius:11px;
  color:#1a1405;background:linear-gradient(180deg,#ffe066,#ffd21e 48%,#e0a80f);border:1px solid #c8940a;
  box-shadow:0 1px 0 rgba(255,255,255,.5) inset,0 -2px 0 rgba(140,96,0,.5) inset,0 4px 0 #8a6108,
             0 9px 18px -6px rgba(255,210,30,.5);transition:transform .09s,box-shadow .09s}
.btn-open:hover{transform:translateY(-1px)}
.btn-open:active{transform:translateY(3px);box-shadow:0 1px 0 rgba(255,255,255,.4) inset,0 1px 0 #8a6108}
.res-win{color:#86efac;font-weight:700}
.res-loss{color:#fca5a5;font-weight:700}
.sum-table table td:first-child{white-space:nowrap}
.sum-table table tbody tr:last-child{background:rgba(255,210,30,.10)}
.sum-table table tbody tr:last-child td{border-top:1px solid rgba(255,210,30,.45);color:#fff}
.legend-filter{gap:6px}
.legend-item{display:inline-flex;align-items:center;cursor:pointer;font:inherit;font-size:12.5px;
  padding:5px 10px;border-radius:999px;background:rgba(255,255,255,.04);border:1px solid var(--line2);
  color:var(--ink);transition:opacity .15s,border-color .15s,background .15s}
.legend-item:hover{border-color:#4a5560;background:rgba(255,255,255,.08)}
.legend-item[aria-pressed="false"]{opacity:.38;border-style:dashed}
.legend-item.heat{border-color:rgba(255,77,23,.5)}
.legend-item.sit{font-weight:800;letter-spacing:.04em;min-width:46px;justify-content:center}
.legend-item.sit-pp{border-color:rgba(255,210,30,.6);color:#ffe066}
.legend-item.sit-sh{border-color:rgba(74,144,226,.6);color:#8ec5ff}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:10px}
.legend i{font-style:normal;font-weight:800}
.legend .g{color:var(--good)}.legend .r{color:var(--bad)}

/* ---------- charts ---------- */
.chart{display:block;width:100%;height:auto}
/* klikattavat pylväät */
.chart .bar-hit{cursor:pointer}
.chart .bar{pointer-events:none;transition:opacity .12s ease}
.chart .bar-hit:hover + .bar{opacity:1;filter:brightness(1.18)}
.chart text{font-family:Inter,"Segoe UI",system-ui,sans-serif;fill:#8d9499;font-size:11px}
/* aikajanan päivämäärät pienemmällä */
.chart text.tick{font-size:9px}
.chart .grid{stroke:#242424;stroke-width:1}
.chart .axis{stroke:#3a3a3a;stroke-width:1}
.chart .series{fill:none;stroke-width:2.6;stroke-linejoin:round;stroke-linecap:round}
.radar-chart{width:100%!important;max-width:100%!important;margin:8px auto 12px;display:block}
.legend-line{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:6px}
.legend-line span:before{content:"";display:inline-block;width:16px;height:3px;border-radius:2px;vertical-align:middle;margin-right:6px;background:var(--c)}
.legend-line span.dashed:before{height:0;border-top:2px dashed var(--c);border-radius:0;background:none}
.donut{display:grid;place-items:center;gap:2px}
.donut .val{font-size:26px;font-weight:900;letter-spacing:-.02em}
.donut small{color:var(--muted);font-size:11.5px}
.form{display:flex;gap:5px;justify-content:center;margin-top:8px}
.form b{width:22px;height:22px;border-radius:5px;display:grid;place-items:center;font-size:11.5px;font-weight:800;color:#0d0d0d}
.form b.v{background:var(--good)}.form b.h{background:var(--bad)}

/* ---------- rink ---------- */
.rink-wrap{background:#0c0c0c;border:1px solid var(--line);border-radius:10px;padding:8px;overflow:hidden}
.rink{display:block;width:100%;height:auto;background:#f7f8fa;border-radius:8px}
.note,footer{color:var(--muted);font-size:12.5px}
/* infoteksti tutkan selitykselle */
.info-box{margin:10px 0 0;padding:11px 13px;border-radius:12px;background:rgba(255,210,30,.06);
  border:1px solid rgba(255,210,30,.22);color:#d8dbe0;font-size:12.5px;line-height:1.55}
.info-box b{color:var(--gold);font-weight:600}
.info-box .info-title{display:block;margin-bottom:4px;color:var(--gold);font-size:12px;
  letter-spacing:.06em;text-transform:uppercase}
.info-box ul{margin:6px 0 0;padding-left:18px}
.info-box li{margin:2px 0}
/* uudet: graafikortit, tilastolaatikot, linkit */
.chart-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.chart-grid.full{grid-template-columns:minmax(0,1fr)}
/* pelaajan ottelukohtainen tarkka tilasto */
.game-detail{margin-bottom:12px}
.detail-box{border:1px solid #26303a;border-radius:12px;padding:12px;
  background:linear-gradient(180deg,rgba(255,210,30,.05),rgba(255,255,255,.015))}
.detail-top{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}
.detail-score b{font-size:26px;font-weight:900;color:var(--gold);letter-spacing:-.02em}
.detail-sub{display:block;font-size:12px;color:var(--muted);margin-top:2px}
.detail-res{font-size:11px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;
  padding:3px 9px;border-radius:999px}
.detail-res.win{color:#86efac;background:rgba(22,101,52,.5);border:1px solid #1c6b38}
.detail-res.loss{color:#fecaca;background:rgba(127,29,29,.5);border:1px solid #7f1d1d}
.detail-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(104px,1fr));gap:6px}
.detail-item{background:rgba(255,255,255,.035);border:1px solid #222a33;border-radius:9px;
  padding:6px 8px;display:grid;gap:2px}
.detail-lab{font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.detail-val{font-size:14.5px;font-weight:800;color:#f2f4f6}
.detail-team{margin-top:10px;padding-top:9px;border-top:1px solid rgba(255,255,255,.07)}
/* vertailun valintarivi: aikaväli + mittari */
.cmp-ctrl{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:0 0 10px}
.cmp-ctrl .ctrl-lab{font-size:11.5px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted)}
.cmp-ctrl select{min-width:190px}
/* otsikko kortin oikeaan reunaan */
.cardhead .head-right{margin-left:auto;text-align:right}
/* vertailun kaksi saraketta: palkkikuva vasemmalla, tutkakuva oikealla */
.cmp-duo{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);gap:12px;align-items:start;margin-bottom:12px}
.cmp-duo .chart-card{margin:0}
@media(max-width:980px){.cmp-duo{grid-template-columns:minmax(0,1fr)}}
/* graafit omassa pinossa: jokainen kuva koko leveydeltään */
.chart-stack{display:grid;gap:12px;grid-template-columns:minmax(0,1fr);width:100%}
.chart-stack .chart-card{width:100%}
.chart-stack .chart-card.wide{grid-column:auto}
.chart-stack svg{max-height:none}
/* kaikki käyrät -näkymä: kaksi saraketta leveällä ruudulla */
.chart-stack-all{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr));width:100%}
.chart-stack-all .chart-card{width:100%;margin:0}
@media(max-width:900px){.chart-stack-all{grid-template-columns:minmax(0,1fr)}}
.chart-wide svg{max-height:none;min-height:340px}
/* koostekuva omalla rivillään, koko sisältöalueen levyinen */
.chart-grid.full .chart-card svg{max-height:380px}
@media(max-width:900px){.chart-grid{grid-template-columns:minmax(0,1fr)}}
.chart-card{border:1px solid var(--line);border-radius:11px;padding:10px 12px;background:#101010}
.chart-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:6px}
.chart-head h3{margin:0;font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:#cfd3d6}
.chart-head b{font-size:15px;font-weight:800;font-variant-numeric:tabular-nums;color:var(--gold)}
.grid-top{display:grid;grid-template-columns:minmax(0,1fr);gap:14px;margin-bottom:14px;align-items:start}
@media(max-width:1250px){.grid-top{grid-template-columns:minmax(0,1fr)}}
.statbox{border:1px solid var(--line);border-radius:11px;padding:10px 12px;background:#101010}
.statbox h4{margin:0 0 8px;font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:#cfd3d6}
.statrow{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;margin:10px 0}
.cardhead-ctrl{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.cardhead-ctrl select{max-width:280px;font-size:14px;padding:8px 11px}
.card-body{display:block}
.corsi-block{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
.corsi-block .kpis{margin-top:0}
.kpi-title{grid-column:1/-1;margin:0 0 6px;font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.shot-row{display:block}
.shot-row .card{width:100%}
.shot-row .card svg.rink{width:100%;height:auto;max-height:420px}
.chart-card.wide{grid-column:1/-1}
.chart-card{min-width:0}
.cmp-pick{display:grid;grid-template-columns:280px minmax(0,1fr);gap:14px;padding:0 16px 12px}
.cmp-col{min-width:0}
.cmp-pick select{width:100%}
.chips-sel{display:flex;gap:8px;flex-wrap:wrap;align-content:flex-start}
.metric-chip{display:inline-flex;align-items:center;gap:6px;padding:5px 8px 5px 10px;border-radius:999px;background:rgba(255,255,255,.05);border:1px solid var(--c);font-size:12.5px}
.metric-chip b{font-weight:700}
.metric-chip button{background:none;border:0;color:var(--muted);cursor:pointer;font-size:15px;line-height:1;padding:0 2px}
.metric-chip button:hover{color:#fff}
@media(max-width:820px){.cmp-pick{grid-template-columns:minmax(0,1fr)}}
.pick-wrap{display:flex;gap:18px;align-items:flex-start;flex-wrap:wrap;flex:1}
.pick-wrap select{max-width:300px;min-width:220px;font-size:14px;padding:9px 12px}
.faces{display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start}
.faces .face{margin:0;display:flex;flex-direction:column;align-items:center;gap:8px;width:186px}
.faces .face img{width:178px;height:178px;object-fit:cover;object-position:top center;border-radius:50%;
  border:4px solid var(--gold);background:#1a1a1a;
  box-shadow:0 16px 34px -14px rgba(0,0,0,.95),0 0 0 6px rgba(255,210,30,.12)}
.faces .face figcaption{font-size:12px;font-weight:800;color:#d4d8dc;letter-spacing:.02em}
.faces .face .face-name{font-size:14.5px;color:#c8cfd6;text-align:center;line-height:1.25;font-weight:600}
@media(max-width:700px){.faces .face{width:120px}.faces .face img{width:114px;height:114px}
  .faces .face figcaption{font-size:11px}.faces .face .face-name{font-size:12.5px}}
.chart-card svg{width:100%;height:auto;display:block;overflow:visible}
.chart-head{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.chart-head b{color:#fff;font-size:15px;white-space:nowrap}
.statrow-3{grid-template-columns:repeat(3,minmax(0,1fr));grid-column:1/-1}
/* yhdistetty tilastolaatikko: rivi + kolme aikaväliä vierekkäin */
.statbox .row.win-head strong{font-size:11px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted)}
.statbox .row.win-row strong{text-align:right;min-width:0}
.statbox .row.win-row span{flex:1 1 auto;min-width:120px}
.statbox .row.win-head span,.statbox .row.win-row{display:flex;gap:10px;align-items:baseline}
.statbox .row.win-row > strong,.statbox .row.win-head > strong{flex:1 1 0;min-width:0;text-align:right}
.statbox .row.win-row > strong{background:transparent}
.statbox .row.win-row > strong.z-top{background:rgba(22,101,52,.55);box-shadow:inset 0 0 0 1px #1c6b38;border-radius:6px;padding:1px 6px}
.statbox .row.win-row > strong.z-top10{background:rgba(74,222,128,.13);box-shadow:inset 0 0 0 1px #3f7a4e;border-radius:6px;padding:1px 6px}
.statbox .row.win-row > strong.z-bottom10{background:rgba(248,113,113,.13);box-shadow:inset 0 0 0 1px #8a4444;border-radius:6px;padding:1px 6px}
.statbox .row.win-row > strong.z-bottom{background:rgba(127,29,29,.55);box-shadow:inset 0 0 0 1px #7f1d1d;border-radius:6px;padding:1px 6px}
.statbox .row.win-row > strong.z-top{color:#86efac}
.statbox .row.win-row > strong.z-top10{color:#bbf7d0}
.statbox .row.win-row > strong.z-bottom10{color:#fecdd3}
.statbox .row.win-row > strong.z-bottom{color:#fecaca}
/* statbox-rivien neliportainen sijoitusväritys */
.statbox .row.z-top,.statbox .row.z-top:nth-child(odd){background:rgba(22,101,52,.55);box-shadow:inset 0 0 0 1px #1c6b38}
.statbox .row.z-top strong{color:#86efac}
.statbox .row.z-top10,.statbox .row.z-top10:nth-child(odd){background:rgba(74,222,128,.13);box-shadow:inset 0 0 0 1px #3f7a4e}
.statbox .row.z-top10 strong{color:#bbf7d0}
.statbox .row.z-bottom,.statbox .row.z-bottom:nth-child(odd){background:rgba(127,29,29,.55);box-shadow:inset 0 0 0 1px #7f1d1d}
.statbox .row.z-bottom strong{color:#fecaca}
.statbox .row.z-bottom10,.statbox .row.z-bottom10:nth-child(odd){background:rgba(248,113,113,.13);box-shadow:inset 0 0 0 1px #8a4444}
.statbox .row.z-bottom10 strong{color:#fecdd3}
@media(max-width:900px){.statrow-3{grid-template-columns:minmax(0,1fr)}}
.more{display:inline-block;margin-top:10px;font-size:12.5px;font-weight:700;text-decoration:none}
.back-bar{display:flex;justify-content:flex-end;align-items:center;margin-top:6px}
.more.back-right{margin-top:0;padding:7px 14px;border-radius:9px;font-size:13px;
  border:1px solid #2b3540;background:rgba(255,255,255,.045);color:var(--gold);
  transition:border-color .12s ease,background .12s ease,transform .12s ease}
.more.back-right:hover{border-color:rgba(255,210,30,.6);background:rgba(255,210,30,.10);
  color:#fff;transform:translateX(-2px)}
a.player-link,a.match-link{text-decoration:none;font-weight:700;border-bottom:1px dashed rgba(255,210,30,.45)}
a.player-link:hover,a.match-link:hover{color:#fff;border-bottom-color:var(--gold)}
.cmp-controls{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px}
.match-detail-head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.match-detail-head h3{margin:0;font-size:17px;letter-spacing:-.01em;text-transform:none;color:#fff}
.match-detail h4{margin:16px 0 6px;font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:#cfd3d6}

footer{margin:18px 0 6px;line-height:1.7}
.empty{color:var(--dim);font-size:13px;padding:10px 0}
:focus-visible{outline:3px solid #7fb2ff;outline-offset:2px}
[hidden]{display:none!important}
@media(max-width:700px){.brand h1{font-size:24px}.hero-id h2{font-size:23px}.kpi b{font-size:21px}}
"""

SCRIPT = r"""
const DATA = JSON.parse(document.getElementById('data').textContent);
/* DATA.games tulee generaattorilta vanhin ensin – käännetään niin, että
   games[0] on aina uusin ottelu ja slice(0, N) antaa N viimeisintä. */
const games = [...DATA.games].reverse();     // uusin ensin
const RINK = DATA.rink || {w: 1000, h: 500};
const TEAM_ID = (games.find(g => g.teamId) || {}).teamId || null;
const byDate = [...games].reverse();         // vanhin ensin
const STANDING = DATA.standing || {};
const GOLD = '#ffd21e', GREY = '#8d9499', COLD = '#4a90e2', GOOD = '#4ade80', BAD = '#f4635b';
const SERIES = [GOLD, COLD, GOOD, BAD, '#b07cff', '#ff9f43'];

const nf = (v, d = 2) => v == null || !Number.isFinite(v) ? '—'
  : new Intl.NumberFormat('fi-FI', {minimumFractionDigits: d, maximumFractionDigits: d}).format(v);
const signed = (v, d = 0) => v == null ? '—' : (v > 0 ? '+' : '') + nf(v, d);
const pct = v => v == null ? '—' : nf(v, 1) + ' %';
const iceTotal = s => {
  if (s == null) return '—';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = Math.round(s % 60);
  return `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
};
const timeText = s => s == null ? '—' : `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}`;
const avg = xs => { const v = xs.filter(x => x != null && Number.isFinite(x)); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null; };
const sum = xs => xs.reduce((a, b) => a + (b || 0), 0);
/* kumulatiivinen keskiarvo: jokainen piste = siihenastisten otteluiden keskiarvo */
const cumulativeAvg = xs => {
  let total = 0, count = 0;
  return xs.map(v => {
    if (v == null || !Number.isFinite(v)) return null;
    total += v; count += 1;
    return total / count;
  });
};

const teamRate = arr => {
  let d = 0, i = 0;
  arr.forEach(g => g.players.forEach(p => { if (p.ice != null && p.distance != null) { d += p.distance; i += p.ice; } }));
  return i ? 60 * d / i : null;
};

/* ================= Top 5 / Bottom 5 ================= */
/* Pelaajan sijoitus omalla pelipaikalla (hyökkääjät / puolustajat):
   top = 5 parasta, top10 = sijat 6–10, bottom10 = sijat 6–10 heikoimmasta,
   bottom = 5 heikointa. Alle 12 vertailukelpoista pelaajaa -> ei väriä. */
function peerValues(player, key) {
  return playerList
    .filter(x => key !== 'corsiEvPct' || x.corsiEvPct != null)
    .filter(x => (x.is_defender ? 'D' : 'F') === (player.is_defender ? 'D' : 'F'))
    .map(x => x[key])
    .filter(v => v != null && Number.isFinite(v));
}
function playerZone(player, key, higherIsBetter = true) {
  const values = peerValues(player, key);
  const value = player[key];
  if (value == null || !Number.isFinite(value) || values.length < 12) return '';
  return rankZone(values, value, higherIsBetter);
}

function rankClass(values, value) {
  const valid = values.filter(v => v != null && Number.isFinite(v));
  if (value == null || !Number.isFinite(value) || valid.length < 10) return '';
  const s = [...valid].sort((a, b) => b - a);
  const top = s[4], bottom = s[s.length - 5];
  const isTop = value >= top, isBottom = value <= bottom;
  if (isTop && !isBottom) return 'rank-top';
  if (isBottom && !isTop) return 'rank-bottom';
  return '';
}

function rankedNode(display, values, raw) {
  const n = document.createElement('span');
  n.textContent = display == null ? '—' : String(display);
  const cls = rankClass(values, raw === undefined ? display : raw);
  if (cls) { n.className = cls; n.title = cls === 'rank-top' ? 'Top 5 kategoriassa' : 'Bottom 5 kategoriassa'; }
  return n;
}

function rankBox(title, rows, kind) {
  const box = document.createElement('div');
  box.className = 'rankbox ' + kind;
  const h = document.createElement('h4');
  h.textContent = title;
  const ol = document.createElement('ol');
  rows.forEach((r, i) => {
    const li = document.createElement('li');
    const name = document.createElement('span');
    name.append(el('i', `${i + 1}.`), document.createTextNode(' ' + r.name));
    const v = document.createElement('em');
    v.textContent = r.value;
    li.append(name, v);
    ol.append(li);
  });
  if (!rows.length) {
    const p = el('p', 'Ei riittävästi dataa.', 'empty');
    box.append(h, p);
    return box;
  }
  box.append(h, ol);
  return box;
}

function topBottom(items, key, label, signedValue = true, count = 5) {
  const valid = items.filter(x => x[key] != null && Number.isFinite(x[key]));
  const sorted = [...valid].sort((a, b) => b[key] - a[key]);
  const fmtv = v => signedValue ? signed(v) : nf(v, 1);
  const top = sorted.slice(0, count).map(x => ({name: x.name, value: fmtv(x[key])}));
  const bottom = sorted.slice(-count).reverse().map(x => ({name: x.name, value: fmtv(x[key])}));
  const frag = document.createDocumentFragment();
  frag.append(rankBox(`Top 5 (${label})`, top, 'top'), rankBox(`Bottom 5 (${label})`, bottom, 'bottom'));
  return frag;
}

/* ================= DOM-apurit ================= */
const el = (tag, txt, cls) => { const n = document.createElement(tag); if (txt !== undefined) n.textContent = txt; if (cls) n.className = cls; return n; };
const SVGNS = 'http://www.w3.org/2000/svg';
function svgEl(tag, attrs, text) {
  const n = document.createElementNS(SVGNS, tag);
  Object.entries(attrs || {}).forEach(([k, v]) => n.setAttribute(k, v));
  if (text !== undefined) n.textContent = text;
  return n;
}

function table(headers, rows) {
  const wrap = el('div', undefined, 'table-wrap'), t = el('table'), thead = el('thead'), hr = el('tr');
  headers.forEach(h => hr.append(el('th', h)));
  thead.append(hr); t.append(thead);
  const tb = el('tbody');
  rows.forEach(row => {
    const tr = el('tr');
    row.forEach(v => {
      const td = el('td');
      if (v && v.nodeType === 1) td.append(v);
      else td.textContent = v == null ? '—' : String(v);
      tr.append(td);
    });
    tb.append(tr);
  });
  t.append(tb); wrap.append(t);
  return wrap;
}

/* Liigan joukkueiden sijoitus annetulla mittarilla.
   top = 5 parasta, top10 = sijat 6–10, bottom10 = sijat 6–10 heikoimmasta,
   bottom = 5 heikointa. */
function rankOf(key, value, higherIsBetter) {
  const rows = (STANDING.league || []).filter(r => r[key] != null);
  if (!rows.length || value == null) return null;
  const sorted = [...rows].sort((a, b) => higherIsBetter ? b[key] - a[key] : a[key] - b[key]);
  const i = sorted.findIndex(r => Math.abs(r[key] - value) < 0.051);
  if (i < 0) return null;
  if (i < 5) return 'top';
  if (i < 10) return 'top10';
  if (i >= sorted.length - 5) return 'bottom';
  if (i >= sorted.length - 10) return 'bottom10';
  return null;
}

function kpis(items, extra) {
  const box = el('div', undefined, 'kpis' + (extra ? ' ' + extra : ''));
  items.forEach(([label, value, mark]) => {
    const c = el('div', undefined, 'kpi' + (mark ? ' ' + mark : '')), b = el('b');
    if (value instanceof Node) b.append(value); else b.textContent = value == null ? '—' : String(value);
    c.append(b, el('span', label));
    if (mark) {
      c.title = {
        top: 'Liigan 5 parhaan joukossa',
        top10: 'Liigan sijojen 6–10 joukossa',
        bottom10: 'Liigan sijojen 6–10 heikoimmassa päässä',
        bottom: 'Liigan 5 heikoimman joukossa',
      }[mark] || '';
    }
    box.append(c);
  });
  return box;
}

function rowsList(items, ranks) {
  const box = el('div', undefined, 'rows');
  items.forEach(([label, value, raw]) => {
    const r = el('div', undefined, 'row');
    r.append(el('span', label));
    const strong = el('strong');
    if (value instanceof Node) strong.append(value); else strong.textContent = value == null ? '—' : String(value);
    if (ranks) { const cls = rankClass(ranks, raw === undefined ? value : raw); if (cls) strong.classList.add(cls); }
    r.append(strong);
    box.append(r);
  });
  return box;
}

function chipGroup(options, onPick, initial = 0) {
  const box = el('div', undefined, 'chips');
  options.forEach(([value, label], i) => {
    const b = el('button', label, 'chip');
    b.type = 'button';
    b.dataset.value = value;
    b.setAttribute('aria-pressed', i === initial ? 'true' : 'false');
    b.onclick = () => {
      box.querySelectorAll('.chip').forEach(x => x.setAttribute('aria-pressed', 'false'));
      b.setAttribute('aria-pressed', 'true');
      onPick(value);
    };
    box.append(b);
  });
  return box;
}

/* Joukkueiden keskiarvot liigasta, laskettuna standings-riveistä (per ottelu). */
function leagueRate(key, perGame) {
  return (STANDING.league || []).filter(r => r[key] != null && r.games)
    .map(r => perGame ? r[key] / r.games : r[key]);
}
/* rankZone(arvot, arvo, korkeampiParempi) -> 'top' | 'top10' | 'bottom10' | 'bottom' | '' */
function rankZone(values, value, higherIsBetter) {
  const valid = values.filter(v => v != null && Number.isFinite(v));
  if (value == null || !Number.isFinite(value) || valid.length < 10) return '';
  const sorted = [...valid].sort((a, b) => higherIsBetter ? b - a : a - b);
  const n = sorted.length;
  const rank = sorted.filter(v => higherIsBetter ? v > value : v < value).length;
  if (rank < 5) return 'top';
  if (rank < 10) return 'top10';
  const fromBottom = sorted.filter(v => higherIsBetter ? v < value : v > value).length;
  if (fromBottom < 5) return 'bottom';
  if (fromBottom < 10) return 'bottom10';
  return '';
}

function statBox(title, items, opts) {
  const box = el('div', undefined, 'statbox');
  box.append(el('h4', title));
  /* yhdistetty laatikko: yksi rivi ja useita aikavälejä vierekkäin */
  if (opts && opts.windows && opts.windows.length) {
    const names = opts.windows.map(w => w.title);
    const head = el('div', undefined, 'row win-head');
    head.append(el('span', ''));
    names.forEach(t => head.append(el('strong', t)));
    box.append(head);
    const list = el('div', undefined, 'rows');
    items.forEach(([label, values, zones]) => {
      const r = el('div', undefined, 'row win-row');
      r.append(el('span', label));
      (values || []).forEach((value, i) => {
        const b = el('strong');
        if (value instanceof Node) b.append(value); else b.textContent = value == null ? '—' : String(value);
        const zone = zones && zones[i];
        if (zone) {
          b.classList.add('z-' + zone);
          b.title = {
            top: 'Liigan 5 parhaan joukossa',
            top10: 'Liigan sijojen 6–10 joukossa',
            bottom10: 'Liigan sijojen 6–10 heikoimmassa päässä',
            bottom: 'Liigan 5 heikoimman joukossa',
          }[zone] || '';
        }
        r.append(b);
      });
      list.append(r);
    });
    box.append(list);
    return box;
  }
  const list = el('div', undefined, 'rows');
  items.forEach(([label, value, zone]) => {
    const r = el('div', undefined, 'row');
    r.append(el('span', label));
    const b = el('strong');
    if (value instanceof Node) b.append(value); else b.textContent = value == null ? '—' : String(value);
    if (zone) {
      r.classList.add('z-' + zone);
      r.title = {
        top: 'Liigan 5 parhaan joukossa',
        top10: 'Liigan sijojen 6–10 joukossa',
        bottom10: 'Liigan sijojen 6–10 heikoimmassa päässä',
        bottom: 'Liigan 5 heikoimman joukossa',
      }[zone] || '';
    }
    r.append(b);
    list.append(r);
  });
  box.append(list);
  return box;
}

function secHead(breadcrumb, title, extra) {
  const head = el('div', undefined, 'cardhead');
  const crumb = el('div', undefined, 'crumb');
  const parts = breadcrumb.split('›');
  if (parts.length > 1) {
    crumb.append(document.createTextNode(parts[0].trim() + ' › '), el('b', parts.slice(1).join('›').trim()));
  } else {
    crumb.append(el('b', breadcrumb));
  }
  head.append(crumb);
  if (extra) head.append(extra);
  const card = el('div', undefined, 'card');
  card.append(head);
  if (title) card.append(el('h2', title));
  return card;
}

/* ================= graafit ================= */
/* ================= ottelupisteet =================
   Liigan pisteytys: voitosta 3, jatkoaika-/voittolaukausvoitosta 2,
   jatkoaika-/voittolaukaushäviöstä 1, varsinaisen ajan häviöstä 0. */
function gamePoints(g) {
  if (g.won) return (g.ending === 'RT' || !g.ending) ? 3 : 2;
  return (g.ending === 'RT' || !g.ending) ? 0 : 1;
}

function lineChart({values, min, max, labels, color = GOLD, dots = true, height = 210, avgLine = true,
                    avgLabel = 'ka. ', avgColor = GREY, valueFmt = (v) => nf(v, Number.isInteger(v) ? 0 : 1),
                    yFmt = null, zeroLine = false}) {
  const W = 640, H = height, L = 40, R = 14, T = 14, B = 32;
  const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img'});
  const w = W - L - R, h = H - T - B;
  const n = Math.max(1, values.length);
  const y = v => T + (max - v) / (max - min) * h;
  const x = i => L + (n === 1 ? w / 2 : i * w / (n - 1));
  const fmtY = yFmt || (v => nf(v, Number.isInteger(v) ? 0 : 1));
  for (let i = 0; i <= 3; i++) {
    const yy = T + h * i / 3, val = max - (max - min) * i / 3;
    svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, class: 'grid'}));
    svg.append(svgEl('text', {x: L - 6, y: yy + 4, 'text-anchor': 'end'}, fmtY(val)));
  }
  svg.append(svgEl('line', {x1: L, y1: T, x2: L, y2: T + h, class: 'axis'}));
  if (zeroLine && min < 0 && max > 0) {
    const y0 = y(0);
    svg.append(svgEl('line', {x1: L, y1: y0, x2: L + w, y2: y0, stroke: '#f2f2f2', 'stroke-width': 1.6,
      'stroke-dasharray': '2 3', opacity: '.9'}));
    svg.append(svgEl('text', {x: L + 4, y: y0 - 5, fill: '#f2f2f2', style: 'font-size:10px;font-weight:700'}, '0'));
  }
  const cum = cumulativeAvg(values);
  const mean = cum.filter(v => v != null).slice(-1)[0] ?? null;
  if (avgLine && mean != null) {
    let ap = '', startedAvg = false;
    cum.forEach((v, i) => {
      if (v == null) return;
      ap += (startedAvg ? ' L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1);
      startedAvg = true;
    });
    svg.append(svgEl('path', {d: ap, fill: 'none', stroke: avgColor, 'stroke-width': 1.8,
      'stroke-dasharray': '7 5', opacity: '.95'}));
    svg.append(svgEl('text', {x: L + w, y: y(mean) - 8, 'text-anchor': 'end', fill: avgColor,
      style: 'font-size:11px;font-weight:700'}, `${avgLabel}${fmtY(mean)}`));
  }
  let path = '', started = false;
  values.forEach((v, i) => {
    if (v == null) return;
    path += (started ? ' L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1);
    started = true;
    if (dots) svg.append(svgEl('circle', {cx: x(i), cy: y(v), r: 4, fill: color}));
  });
  if (started) svg.append(svgEl('path', {d: path, class: 'series', stroke: color}));
  (labels || []).forEach((t, i) => svg.append(svgEl('text',
    {x: x(i), y: H - 8, 'text-anchor': 'middle', class: 'tick'}, t)));
  return svg;
}

/* Corsi +/− pylväsgraafi: nollaviiva keskellä, pylväät ylös (+) ja alas (−) */
function corsiBars({values, labels, height = 210, color = GOOD, badColor = BAD, yFmt = null, onPick = null}) {
  const W = 640, H = height, L = 40, R = 14, T = 16, B = 32;
  const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img'});
  const w = W - L - R, h = H - T - B;
  const n = Math.max(1, values.length);
  const nums = values.filter(v => v != null);
  const hiRaw = nums.length ? Math.max(...nums) : 0;
  const loRaw = nums.length ? Math.min(...nums) : 0;
  const span = Math.max(6, Math.abs(hiRaw), Math.abs(loRaw));
  /* asteikko jaetaan korkeintaan kuuteen väliin, jotta tekstit eivät mene päällekkäin */
  const rawStep = Math.max(4, span * 2) / 5;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const step = [1, 2, 2.5, 5, 10].map(k => k * mag).find(v => v >= rawStep) || 10 * mag;
  const top = Math.ceil(Math.max(step, hiRaw) / step) * step;
  const bot = -Math.ceil(Math.max(step, Math.abs(loRaw)) / step) * step;
  const y = v => T + (top - v) / (top - bot) * h;
  const bw = w / n;
  const fmtY = yFmt || (v => nf(v, 0));
  /* ruudukko + asteikko */
  for (let v = bot; v <= top + 1e-9; v += step) {
    const yy = y(v);
    svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, class: 'grid'}));
    svg.append(svgEl('text', {x: L - 6, y: yy + 4, 'text-anchor': 'end'}, fmtY(v)));
  }
  svg.append(svgEl('line', {x1: L, y1: T, x2: L, y2: T + h, class: 'axis'}));
  /* nollaviiva korostettuna */
  const y0 = y(0);
  svg.append(svgEl('line', {x1: L, y1: y0, x2: L + w, y2: y0, stroke: '#f2f2f2', 'stroke-width': 1.6,
    'stroke-dasharray': '2 3', opacity: '.9'}));
  /* pylväät: koko sarake on klikattava (myös nollan kohdalla) */
  values.forEach((v, i) => {
    if (v == null) return;
    const x = L + bw * i + bw * 0.22;
    const yy = Math.min(y0, y(v));
    const bh = Math.max(1.5, Math.abs(y(v) - y0));
    if (onPick) {
      /* näkymätön osuma-alue koko sarakkeen korkeudelle, jotta klikkaus osuu helposti */
      const hit = svgEl('rect', {x: L + bw * i, y: T, width: bw, height: h,
        fill: 'transparent', class: 'bar-hit'});
      hit.onclick = () => onPick(i);
      const tip = svgEl('title', {});
      tip.textContent = `${labels[i] || ''} · Corsi ${v >= 0 ? '+' : ''}${nf(v, 0)} · avaa ottelu`;
      hit.append(tip);
      svg.append(hit);
    }
    const bar = svgEl('rect', {x: x, y: yy, width: bw * 0.56, height: bh, rx: 2,
      fill: v >= 0 ? color : badColor, opacity: v >= 0 ? '.9' : '.85'});
    if (onPick) bar.setAttribute('class', 'bar');
    svg.append(bar);
  });
  /* kumulatiivinen keskiarvo viivana */
  const cum = cumulativeAvg(values);
  const mean = cum.filter(c => c != null).slice(-1)[0];
  if (mean != null) {
    let ap = '', started = false;
    cum.forEach((v, i) => {
      if (v == null) return;
      const xx = L + bw * i + bw * 0.5;
      ap += (started ? ' L' : 'M') + xx.toFixed(1) + ' ' + y(v).toFixed(1);
      started = true;
    });
    if (started) svg.append(svgEl('path', {d: ap, fill: 'none', stroke: '#e8e8e8', 'stroke-width': 1.8,
      'stroke-dasharray': '6 4', opacity: '.95'}));
    svg.append(svgEl('text', {x: L + w, y: y(mean) - 6, 'text-anchor': 'end', fill: '#e8e8e8',
      style: 'font-size:10.5px;font-weight:700'}, `ka. ${nf(mean, 1)}`));
  }
  (labels || []).forEach((t, i) => svg.append(svgEl('text', {x: L + bw * i + bw * 0.5, y: H - 8,
    'text-anchor': 'middle'}, t)));
  return svg;
}

function multiLineChart({series, min, max, labels, height = 260, avgLine = false, mirror = false}) {
  const W = 640, H = height, L = 40, R = mirror ? 40 : 14, T = 14, B = 32;
  const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img'});
  const w = W - L - R, h = H - T - B;
  const n = Math.max(1, labels.length);
  const y = v => T + (max - v) / (max - min) * h;
  const x = i => L + (n === 1 ? w / 2 : i * w / (n - 1));
  for (let i = 0; i <= 3; i++) {
    const yy = T + h * i / 3, val = max - (max - min) * i / 3;
    svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, class: 'grid'}));
    svg.append(svgEl('text', {x: L - 6, y: yy + 4, 'text-anchor': 'end'}, nf(val, Number.isInteger(val) ? 0 : 1)));
  }
  svg.append(svgEl('line', {x1: L, y1: T, x2: L, y2: T + h, class: 'axis'}));
  if (avgLine) {
    const mean = avg(series.flatMap(s => s.values));
    if (mean != null) {
      const yy = y(mean);
      svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, stroke: '#e8e8e8', 'stroke-width': 1.4,
        'stroke-dasharray': '3 4'}));
      svg.append(svgEl('text', {x: L + 4, y: yy - 5, fill: '#e8e8e8', style: 'font-size:10px'}, `ka. ${nf(mean, 1)}`));
    }
  }
  series.filter(sr => sr.avg).forEach((sr, si) => {
    const cum = cumulativeAvg(sr.values);
    const mean = cum.filter(v => v != null).slice(-1)[0];
    if (mean == null) return;
    let ap = '', startedAvg = false;
    cum.forEach((v, i) => {
      if (v == null) return;
      ap += (startedAvg ? ' L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1);
      startedAvg = true;
    });
    svg.append(svgEl('path', {d: ap, fill: 'none', stroke: sr.color, 'stroke-width': 1.5,
      'stroke-dasharray': '7 5', opacity: '.85'}));
    svg.append(svgEl('text', {x: L + w, y: y(mean) - (si === 0 ? 6 : -14), 'text-anchor': 'end', fill: sr.color,
      style: 'font-size:10.5px;font-weight:700'}, `${sr.name} ka. ${nf(mean, 2)}`));
  });
  series.forEach((s, si) => {
    const color = s.color || SERIES[si % SERIES.length];
    let path = '', started = false;
    s.values.forEach((v, i) => {
      if (v == null) return;
      path += (started ? ' L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1);
      started = true;
      svg.append(svgEl('circle', {cx: x(i), cy: y(v), r: 3, fill: color}));
    });
    if (started) svg.append(svgEl('path', {d: path, class: 'series', stroke: color, 'stroke-width': 2.2}));
  });
  /* oikean reunan asteikko: sama 0–100 % skaala peilattuna */
  if (mirror) {
    for (let i = 0; i <= 3; i++) {
      const yy = T + h * i / 3, val = max - (max - min) * i / 3;
      svg.append(svgEl('text', {x: L + w + 6, y: yy + 4, 'text-anchor': 'start'}, nf(val, Number.isInteger(val) ? 0 : 1)));
    }
    svg.append(svgEl('line', {x1: L + w, y1: T, x2: L + w, y2: T + h, class: 'axis'}));
  }
  labels.forEach((t, i) => svg.append(svgEl('text',
    {x: x(i), y: H - 8, 'text-anchor': 'middle', class: 'tick'}, t)));
  return svg;
}

function legendLine(series) {
  const lg = el('div', undefined, 'legend-line');
  series.forEach((s, i) => {
    const sp = el('span', s.name);
    sp.style.setProperty('--c', s.color || SERIES[i % SERIES.length]);
    if (s.dashed) sp.className = 'dashed';
    lg.append(sp);
  });
  return lg;
}

function chartCard(title, node, opts = {}) {
  const card = el('div', undefined, 'chart-card');
  const head = el('div', undefined, 'chart-head');
  head.append(el('h3', title));
  if (opts.value) head.append(el('b', opts.value));
  card.append(head, node);
  if (opts.legend) card.append(opts.legend);
  if (opts.note) card.append(el('p', opts.note, 'note'));
  return card;
}

function donut(pctValue, label) {
  const box = el('div', undefined, 'donut');
  const S = 150, r = 58, c = 2 * Math.PI * r, v = Math.max(0, Math.min(100, pctValue || 0));
  const svg = svgEl('svg', {viewBox: `0 0 ${S} ${S}`, class: 'chart', style: `max-width:${S}px`});
  svg.append(svgEl('circle', {cx: S / 2, cy: S / 2, r, fill: 'none', stroke: '#262626', 'stroke-width': 16}));
  svg.append(svgEl('circle', {cx: S / 2, cy: S / 2, r, fill: 'none', stroke: GOLD, 'stroke-width': 16,
    'stroke-linecap': 'round', 'stroke-dasharray': `${c * v / 100} ${c}`, transform: `rotate(-90 ${S / 2} ${S / 2})`}));
  svg.append(svgEl('text', {x: S / 2, y: S / 2 + 6, 'text-anchor': 'middle', fill: '#fff',
    style: 'font-size:22px;font-weight:800'}, nf(v, 1) + '%'));
  box.append(svg, el('small', label));
  return box;
}

function bars(items) {
  const box = el('div', undefined, 'bars');
  items.forEach(([label, value, display]) => {
    const b = el('div', undefined, 'bar');
    const labwrap = el('div', undefined, 'labwrap');
    labwrap.append(el('span', label, 'lab'));
    const track = el('div', undefined, 'track');
    const fill = el('div', undefined, 'fill');
    fill.style.width = Math.max(0, Math.min(100, value || 0)) + '%';
    track.append(fill);
    const val = el('div', display == null ? '—' : display, 'val');
    b.append(labwrap, track, val);
    box.append(b);
  });
  return box;
}

/* eräkohtaiset laukaukset: kaksi pylvästä per erä (KalPa kulta, vastustaja harmaa) */
function periodBars(periods, opts) {
  const o = opts || {};
  const W = 640, H = o.height || 200, L = 34, R = 12, T = 16, B = 34;
  const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img'});
  const w = W - L - R, h = H - T - B;
  const n = Math.max(1, periods.length);
  const maxV = Math.max(1, ...periods.flatMap(p => [p.shots || 0, p.shotsAgainst || 0]));
  const step = maxV <= 10 ? 2 : maxV <= 20 ? 5 : 10;
  const top = Math.ceil(maxV / step) * step;
  const y = v => T + (top - v) / top * h;
  for (let v = 0; v <= top + 1e-9; v += step) {
    const yy = y(v);
    svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, class: 'grid'}));
    svg.append(svgEl('text', {x: L - 6, y: yy + 4, 'text-anchor': 'end'}, nf(v, 0)));
  }
  svg.append(svgEl('line', {x1: L, y1: T, x2: L, y2: T + h, class: 'axis'}));
  const gw = w / n;
  periods.forEach((p, i) => {
    const bw = gw * 0.26;
    const base = L + gw * i + gw * 0.5;
    [[p.shots, GOLD, -1], [p.shotsAgainst, '#8d99a6', 1]].forEach(([v, color, dir]) => {
      if (v == null) return;
      const bh = Math.max(1.5, h * (v / top));
      const x = dir < 0 ? base - bw - 2 : base + 2;
      svg.append(svgEl('rect', {x, y: T + h - bh, width: bw, height: bh, rx: 2, fill: color, opacity: '.92'}));
      svg.append(svgEl('text', {x: x + bw / 2, y: T + h - bh - 5, 'text-anchor': 'middle',
        fill: color, style: 'font-size:11px;font-weight:800'}, nf(v, 0)));
    });
    svg.append(svgEl('text', {x: base, y: H - 10, 'text-anchor': 'middle'},
      p.n >= 4 ? 'JA' : `${p.n}. erä`));
  });
  return svg;
}

function radar(items, compare, opts) {
  const o = opts || {};
  const S = o.size || 380, R = o.radius || 100, n = items.length;
  const cx = S / 2, cy = S / 2 + 4;
  const fs1 = o.labelSize || 15, fs2 = o.valueSize || 15, dot = o.dot || 3.2;
  const svg = svgEl('svg', {viewBox: `0 0 ${S} ${S}`, class: 'chart radar-chart',
    style: `max-width:100%;width:${S}px;margin:auto;display:block`});
  const pt = (i, frac) => {
    const a = -Math.PI / 2 + i * 2 * Math.PI / n;
    return [cx + Math.cos(a) * R * frac, cy + Math.sin(a) * R * frac];
  };
  [0.25, 0.5, 0.75, 1].forEach(f => {
    const pts = items.map((_, i) => pt(i, f).map(v => v.toFixed(1)).join(',')).join(' ');
    svg.append(svgEl('polygon', {points: pts, fill: 'none', stroke: '#2e2e2e'}));
  });
  items.forEach((_, i) => {
    const [x, y] = pt(i, 1);
    svg.append(svgEl('line', {x1: cx, y1: cy, x2: x, y2: y, stroke: '#2e2e2e'}));
  });
  const pts = items.map((it, i) => pt(i, Math.max(0.05, Math.min(1, it.value))).map(v => v.toFixed(1)).join(',')).join(' ');
  svg.append(svgEl('polygon', {points: pts, fill: 'rgba(255,210,30,.30)', stroke: GOLD, 'stroke-width': 2.4}));
  /* liigan keskiarvo: punainen katkoviiva pelaajan kultaisen alueen päällä */
  if (compare && compare.length === n) {
    const cpts = compare.map((v, i) => pt(i, Math.max(0.05, Math.min(1, v))).map(x => x.toFixed(1)).join(',')).join(' ');
    svg.append(svgEl('polygon', {points: cpts, fill: 'rgba(255,59,48,.08)', stroke: '#ff3b30',
      'stroke-width': 1.8, 'stroke-dasharray': '5 4'}));
  }
  /* kärkipisteet */
  items.forEach((it, i) => {
    const [x, y] = pt(i, Math.max(0.05, Math.min(1, it.value)));
    svg.append(svgEl('circle', {cx: x.toFixed(1), cy: y.toFixed(1), r: dot, fill: GOLD}));
  });
  if (compare && compare.length === n) {
    compare.forEach((v, i) => {
      const [x, y] = pt(i, Math.max(0.05, Math.min(1, v)));
      svg.append(svgEl('circle', {cx: x.toFixed(1), cy: y.toFixed(1), r: dot - 0.4, fill: '#ff3b30'}));
    });
  }
  /* akselien nimet: nimi ja arvo omalla rivillä, kauempana kehästä */
  items.forEach((it, i) => {
    const [x, y] = pt(i, o.labelDist || 1.24);
    const anchor = x < cx - 6 ? 'end' : x > cx + 6 ? 'start' : 'middle';
    const t = svgEl('text', {x: x.toFixed(1), y: (y + 3).toFixed(1), 'text-anchor': anchor,
      style: `font-size:${fs1}px;font-weight:700;fill:#d5d9dc`}, it.label);
    svg.append(t);
    if (it.text != null) {
      svg.append(svgEl('text', {x: x.toFixed(1), y: (y + 16).toFixed(1), 'text-anchor': anchor,
        style: `font-size:${fs2}px;font-weight:800;fill:` + GOLD}, it.text));
    }
  });
  return svg;
}

/* ================= laukauskartta (heatmap) ================= */
/* Data: liiga.fi kaukalokartat (shotmap-rajapinta). Jokaisella laukauksella on
   sijainti, laukaisija, blokkaaja ja maalivahti. */

/* Selite on samalla suodatin: klikkaus piilottaa/näyttää laukauslajin.
   onChange(kinds) kutsutaan aina kun valinta muuttuu. */
function shotLegend(onChange) {
  const box = el('div', undefined, 'legend legend-filter');
  const items = [
    ['goal', 'Maali', '#ffd21e', '#15181a'],
    ['saved', 'Torjuttu', '#0d0d0d', '#22c55e'],
    ['blocked', 'Blokattu', '#0d0d0d', '#3b82f6'],
    ['missed', 'Ohilaukaus', '#0d0d0d', '#ffffff'],
  ];
  const active = new Set(items.map(([k]) => k));
  items.forEach(([key, label, fill, stroke]) => {
    const b = el('button', undefined, 'legend-item');
    b.type = 'button';
    b.dataset.kind = key;
    b.setAttribute('aria-pressed', 'true');
    const i = el('i');
    i.style.cssText = `display:inline-block;width:11px;height:11px;border-radius:50%;background:${fill};` +
      (stroke ? `border:1.8px solid ${stroke};` : '') + 'margin-right:6px';
    b.append(i, document.createTextNode(label));
    b.onclick = () => {
      if (active.has(key)) active.delete(key); else active.add(key);
      b.setAttribute('aria-pressed', active.has(key) ? 'true' : 'false');
      if (onChange) onChange([...active]);
    };
    box.append(b);
  });
  /* pelitilannesuodatin: 5v5 / ylivoima / alivoima */
  const sits = [
    ['even', '5v5', 'EvenStrengthShot'],
    ['pp', 'YV', 'PowerplayShot'],
    ['sh', 'AV', 'ShorthandedShot'],
  ];
  const activeSits = new Set(sits.map(([k]) => k));
  sits.forEach(([key, label, code]) => {
    const b = el('button', undefined, 'legend-item sit sit-' + key);
    b.type = 'button';
    b.dataset.sit = code;
    b.setAttribute('aria-pressed', 'true');
    b.append(document.createTextNode(label));
    b.onclick = () => {
      if (activeSits.has(key)) activeSits.delete(key); else activeSits.add(key);
      b.setAttribute('aria-pressed', activeSits.has(key) ? 'true' : 'false');
      if (onChange) onChange([...active]);
    };
    box.append(b);
  });

  /* lämpökartta päälle/pois */
  const heat = el('button', undefined, 'legend-item heat');
  heat.type = 'button';
  heat.setAttribute('aria-pressed', 'true');
  const hi = el('i');
  hi.style.cssText = 'display:inline-block;width:11px;height:11px;border-radius:50%;background:#ff4d17;margin-right:6px';
  heat.append(hi, document.createTextNode('Lämpö = laukauksia'));
  heat.onclick = () => {
    heat.on = !heat.on;
    heat.setAttribute('aria-pressed', heat.on ? 'false' : 'true');
    if (onChange) onChange([...active]);
  };
  heat.on = true;
  box.append(heat);
  box.allKinds = () => [...active];
  box.heatOn = () => heat.on;
  /* valitut pelitilanteet koodeina; tyhjä lista = ei suodateta */
  box.allSits = () => sits.filter(([k]) => activeSits.has(k)).map(([, , code]) => code);
  return box;
}

function shotMapCard(scopeLabel, opts) {
  const o = opts || {};
  const card = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', `Laukauskartta – ${scopeLabel}`));
  const rinkBox = el('div', undefined, 'rink-wrap');
  const stat = el('span', undefined, 'pill');
  /* tilastopilleri kortin otsikkoriville, jotta se päivittyy suodatuksen mukana */
  const headCtrl = el('div', undefined, 'cardhead-ctrl');
  headCtrl.append(stat);

  /* otteluvalikko: koko kausi, kotipelit, vieraspelit tai yksittäinen ottelu */
  const venueSel = el('select');
  venueSel.id = 'shotGamePick';
  [['all', 'Koko kausi · kaikki ottelut'], ['home', 'Vain kotipelit'], ['away', 'Vain vieraspelit']]
    .forEach(([v, t]) => { const op = el('option', t); op.value = v; venueSel.append(op); });
  const og = el('optgroup');
  og.label = 'Yksittäinen ottelu';
  games.forEach(g => {
    const op = el('option', `${g.long} · ${g.opponent} · ${g.goalsFor}–${g.goalsAgainst}`);
    op.value = 'g:' + g.id;
    og.append(op);
  });
  venueSel.append(og);
  headCtrl.append(venueSel);
  head.append(headCtrl);
  card.append(head);

  let window_ = 'kaikki';
  let kinds = ['goal', 'saved', 'blocked', 'missed'];
  let sits = ['EvenStrengthShot', 'PowerplayShot', 'ShorthandedShot'];
  let heatOn = true;
  const paint = () => {
    let arr = games;
    /* valittu arvo: selain antaa select.value, mutta varmistetaan myös valittu optio */
    const selOpt = venueSel.selectedOptions && venueSel.selectedOptions[0];
    const pickVal = String((selOpt && selOpt.value) || venueSel.value || 'all');
    const oneGame = pickVal.startsWith('g:');
    if (oneGame) {
      /* yksittäinen ottelu: otteluikkuna ja koti/vieras eivät rajaa */
      const gid = pickVal.slice(2);
      arr = games.filter(g => String(g.id) === gid);
    } else if (pickVal === 'home') {
      arr = games.filter(g => g.side === 'Koti');
    } else if (pickVal === 'away') {
      arr = games.filter(g => g.side === 'Vieras');
    }
    if (!oneGame && window_ !== 'kaikki') arr = arr.slice(0, Number(window_));
    const all = shotsOf(arr, {teamId: o.teamId, player: o.player});
    const pts = all.filter(p => sits.includes(p.sit || 'EvenStrengthShot'));
    rinkBox.replaceChildren(rink(pts, {kinds, noHeat: !heatOn}));
    const goals = pts.filter(p => p.goal).length;
    const saved = pts.filter(p => p.saved && !p.blocked).length;
    const blocked = pts.filter(p => p.blocked).length;
    const missed = pts.filter(p => p.missed).length;
    const parts = [];
    if (kinds.includes('goal')) parts.push(`${goals} maalia`);
    if (kinds.includes('saved')) parts.push(`${saved} torjuttua`);
    if (kinds.includes('blocked')) parts.push(`${blocked} blokattua`);
    if (kinds.includes('missed')) parts.push(`${missed} ohi`);
    const yv = pts.filter(p => p.sit === 'PowerplayShot').length;
    const av = pts.filter(p => p.sit === 'ShorthandedShot').length;
    if (yv) parts.push(`YV ${yv}`);
    if (av) parts.push(`AV ${av}`);
    stat.textContent = oneGame && arr[0]
      ? `${parts.join(' · ')} · ${arr[0].long} · ${arr[0].opponent}`
      : `${parts.join(' · ')} · ${arr.length} ottelua`;
  };
  const chips = chipGroup([['kaikki', 'Kaikki'], ['10', '10 ottelua'], ['5', '5 ottelua']], (win) => {
    window_ = win;
    paint();
  });
  const legend = shotLegend((sel) => {
    kinds = sel;
    sits = legend.allSits();
    heatOn = legend.heatOn();
    paint();
  });
  card.append(rinkBox, chips, legend);
  venueSel.addEventListener('change', paint);
  venueSel.onchange = paint;
  card.append(el('p', 'Lähde: liiga.fi kaukalokartat – jokaisen laukauksen sijainti, laukaisija ja blokkaaja.', 'note'));
  paint();
  return card;
}

/* ================= pelaajadata ================= */
function aggregateFor(arr) {
  const m = new Map();
  arr.forEach(g => g.players.forEach(p => {
    if (!m.has(p.key)) m.set(p.key, {...p, games: [], ice: 0, trackedIce: 0, distance: 0, pm: 0, pmN: 0,
      goals: 0, assists: 0, shots: 0, foW: 0, fo: 0, passes: 0, passesOk: 0, xg: 0, cf: 0, ca: 0, blocked: 0});
    const a = m.get(p.key);
    a.games.push(g);
    a.ice += p.ice || 0;
    if (p.ice != null && p.distance != null) { a.trackedIce += p.ice; a.distance += p.distance; }
    if (p.plusminus != null) { a.pm += p.plusminus; a.pmN++; }
    ['goals', 'assists', 'shots', 'blockedShots'].forEach(k => a[k] += p[k] || 0);
    a.foW += p.faceoffWins || 0; a.fo += p.faceoffs || 0;
    a.passes += p.passes || 0; a.passesOk += p.passesOk || 0;
    a.xg += p.xg || 0; a.cf += p.corsiFor || 0; a.ca += p.corsiAgainst || 0;
    if (p.photo) a.photo = p.photo;
  }));
  /* 5v5 Corsi: jokainen laukausyritys lasketaan kaikille kaukalossa olleille pelaajille
     (laukaisija, blokkaaja ja kentällä olleet), kuten Corsi kuuluukin laskea. */
  const ev = new Map();
  const bump = (pid, ours) => {
    if (!pid) return;
    const e = ev.get(pid) || {cf: 0, ca: 0};
    if (ours) e.cf += 1; else e.ca += 1;
    ev.set(pid, e);
  };
  arr.forEach(g => (g.shots_xy || []).forEach(sh => {
    if ((sh.sit || sh.type) !== 'EvenStrengthShot') return;
    const ours = String(sh.team) === String(TEAM_ID);
    const ids = new Set([sh.s, sh.b, ...(sh.on || [])]);
    ids.forEach(pid => bump(pid, ours));
  }));
  return [...m.values()].map(p => {
    const tracked = p.games.filter(g => g.players.find(x => x.key === p.key)?.distance != null).length;
    return {...p,
      rate: p.trackedIce ? 60 * p.distance / p.trackedIce : null,
      pm: p.pmN ? p.pm : null,
      trackedGames: tracked,
      points: p.goals + p.assists,
      pointsPerGame: p.games.length ? (p.goals + p.assists) / p.games.length : null,
      goalsPerGame: p.games.length ? p.goals / p.games.length : null,
      shotPct: p.shots ? 100 * p.goals / p.shots : null,
      faceoffPct: p.fo ? 100 * p.foW / p.fo : null,
      passPct: p.passes ? 100 * p.passesOk / p.passes : null,
      xg90: p.ice ? p.xg / (p.ice / 3600) : null,
      corsiPct: (p.cf + p.ca) ? 100 * p.cf / (p.cf + p.ca) : null,
      corsiEvFor: (ev.get(Number(p.id)) || {}).cf ?? null,
      corsiEvAgainst: (ev.get(Number(p.id)) || {}).ca ?? null,
      corsiEvPct: (() => {
        const e = ev.get(Number(p.id));
        return e && (e.cf + e.ca) ? 100 * e.cf / (e.cf + e.ca) : null;
      })(),
      minutesPerGame: p.games.length ? p.ice / p.games.length / 60 : null,
    };
  });
}

const playerList = aggregateFor(games).sort((a, b) => a.name.localeCompare(b.name, 'fi'));
const playerFullName = p => [p.first, p.name].filter(Boolean).join(' ');

/* Joukkueen keskiarvo tutkaprofiilia varten: keskiarvot pelaajakohtaisista luvuista
   (%-luvut pelaajakeskiarvoina, pisteet per ottelu ja m/min samoin). */
const TEAM_AVG = (() => {
  const mean = key => {
    const vals = playerList.map(p => p[key]).filter(v => v != null && Number.isFinite(v));
    return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
  };
  return {pointsPerGame: mean('pointsPerGame'), rate: mean('rate'), corsiPct: mean('corsiPct'),
    corsiEvPct: mean('corsiEvPct'), passPct: mean('passPct'), shotPct: mean('shotPct')};
})();

/* Liigan keskiarvo tutkaprofiilin vertailuviivaksi.
   Pisteet ja laukaus-%: joukkueiden kausiluvut liiga.fi standings -datasta.
   CF% ja 5v5 CF%: lasketaan liigan laukauskarttadatasta jokaisen joukkueen
   puolustavan joukkueen näkökulmasta (maalit lasketaan mukaan laukausyrityksiin).
   m/min ja Syöttö-%: liigan standings ei anna näitä lainkaan, joten arvo on "—". */
const LEAGUE = (() => {
  const lg = DATA.league || {};
  const out = {pointsPerGame: lg.pointsPerGame, shotPct: lg.shotPct != null ? lg.shotPct : null,
    corsiPct: null, corsiEvPct: null, rate: null, passPct: null,
    teams: lg.teams || null, teamsInShots: 0};
  /* Liigan keskiarvo pelaajamittareille, joita joukkueiden kausitilastot eivät anna.
     Lasketaan liigan laukauskarttadatasta ottelukohtaisesti, molemmat joukkueet
     samasta ottelusta (näin jokaisella otteluparilla on sama paino):
       CF%     = 100 × omat laukausyritykset / (omat + vastustajan yritykset)
       5v5 CF% = sama, mutta vain 5v5-tilanteet
       Laukaus-% = maalit / laukaukset (5v5) */
  const all = (DATA.games || []).reduce((acc, g) => acc.concat(g.shots_xy || []), []);
  if (all.length) {
    const byGame = new Map();
    (DATA.games || []).forEach(g => byGame.set(String(g.id), g.shots_xy || []));
    const corsi = [], ev = [];
    byGame.forEach(sh => {
      if (!sh.length) return;
      const ids = [...new Set(sh.map(s => String(s.team)))];
      if (ids.length < 2) return;
      const a = ids[0], b = ids[1];
      const own = sh.filter(s => String(s.team) === a).length;
      const opp = sh.filter(s => String(s.team) === b).length;
      if (own + opp) corsi.push(100 * own / (own + opp));
      const ownEv = sh.filter(s => String(s.team) === a && (s.sit || 'EvenStrengthShot') === 'EvenStrengthShot').length;
      const oppEv = sh.filter(s => String(s.team) === b && (s.sit || 'EvenStrengthShot') === 'EvenStrengthShot').length;
      if (ownEv + oppEv) ev.push(100 * ownEv / (ownEv + oppEv));
    });
    const mean = a => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;
    out.corsiPct = mean(corsi);
    out.corsiEvPct = mean(ev);
    out.gamesInShots = corsi.length;
  }
  return out;
})();

/* Tutkavertailu: usean pelaajan tutkaprofiilit samaan kuvaan.
   Akselit ovat samat kuin pelaajakortin tutkassa ja vertailuviiva on liigan
   keskiarvo (punainen katkoviiva). Kaikki arvot normalisoidaan samalla asteikolla. */
const RADAR_AXES = [
  ['pointsPerGame', 'Pisteet', 0, 1.5],
  ['rate', 'm/min', 180, 320],
  ['corsiPct', 'CF%', 30, 70],
  ['corsiEvPct', '5v5 CF%', 30, 70],
  ['passPct', 'Syöttö-%', 60, 95],
  ['shotPct', 'Laukaus-%', 0, 30],
];
const radarNorm = (v, lo, hi) => v == null ? null : Math.max(0, Math.min(1, (v - lo) / (hi - lo)));
const radarFmt = (k, v) => {
  if (v == null) return '—';
  if (k === 'pointsPerGame') return nf(v, 2);
  if (k === 'rate') return nf(v, 0);
  return pct(v);
};
/* pelaajan arvot valitulta aikaväliltä */
function radarValuesFor(p, scope, m) {
  const v = (m && m.get(p.key)) || {};
  const n = scope.length || 0;
  const ice = v.ice || 0, distance = v.distance || 0;
  return {
    pointsPerGame: n ? (v.points || 0) / n : null,
    rate: ice ? 60 * distance / ice : null,
    corsiPct: v.corsiPct,
    corsiEvPct: v.corsiEvPct,
    passPct: v.passPct,
    shotPct: v.shots ? 100 * (v.goals || 0) / v.shots : null,
  };
}
/* tutkan arvot pelaajan otteluriveistä (valittu aikaväli).
   Keskiarvot lasketaan vain niistä otteluista, joissa arvo on olemassa. */
function radarFromRows(rows) {
  const list = rows || [];
  const meanOf = key => {
    const vals = list.map(r => r[key]).filter(v => v != null && !Number.isNaN(v));
    return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
  };
  const goals = list.reduce((a, r) => a + (r.goals || 0), 0);
  const shots = list.reduce((a, r) => a + (r.shots || 0), 0);
  const ice = list.reduce((a, r) => a + (r.ice || 0), 0);
  const distance = list.reduce((a, r) => a + (r.distance || 0), 0);
  const points = list.reduce((a, r) => a + (r.points != null ? r.points : (r.goals || 0) + (r.assists || 0)), 0);
  return {
    pointsPerGame: list.length ? points / list.length : null,
    rate: ice ? 60 * distance / ice : null,
    corsiPct: meanOf('corsiPct'),
    corsiEvPct: meanOf('corsiEvPct'),
    passPct: meanOf('passPct'),
    shotPct: shots ? 100 * goals / shots : null,
  };
}

/* tutka usealle pelaajalle: series = [{name, color, values}] */
function compareRadar(series, opts) {
  const o = opts || {};
  const S = o.size || 620, R = o.radius || 168, n = RADAR_AXES.length;
  const cx = S / 2, cy = S / 2 + 4;
  const svg = svgEl('svg', {viewBox: `0 0 ${S} ${S}`, class: 'chart radar-chart',
    style: `max-width:100%;width:${S}px;margin:auto;display:block`});
  const pt = (i, frac) => {
    const a = -Math.PI / 2 + i * 2 * Math.PI / n;
    return [cx + Math.cos(a) * R * frac, cy + Math.sin(a) * R * frac];
  };
  [0.25, 0.5, 0.75, 1].forEach(f => {
    svg.append(svgEl('polygon', {
      points: RADAR_AXES.map((_, i) => pt(i, f).map(v => v.toFixed(1)).join(',')).join(' '),
      fill: 'none', stroke: '#2e2e2e'}));
  });
  RADAR_AXES.forEach((_, i) => {
    const [x, y] = pt(i, 1);
    svg.append(svgEl('line', {x1: cx, y1: cy, x2: x, y2: y, stroke: '#2e2e2e'}));
  });
  /* pelaajat */
  series.forEach(sr => {
    const pts = RADAR_AXES.map(([k, , lo, hi], i) => {
      const v = radarNorm(sr.values[k], lo, hi);
      return pt(i, Math.max(0.05, v == null ? 0.05 : v)).map(x => x.toFixed(1)).join(',');
    }).join(' ');
    svg.append(svgEl('polygon', {points: pts, fill: sr.color + '2e', stroke: sr.color,
      'stroke-width': 2.6}));
    RADAR_AXES.forEach(([k, , lo, hi], i) => {
      const v = radarNorm(sr.values[k], lo, hi);
      const [x, y] = pt(i, Math.max(0.05, v == null ? 0.05 : v));
      svg.append(svgEl('circle', {cx: x.toFixed(1), cy: y.toFixed(1), r: 4, fill: sr.color}));
    });
  });
  /* akselien nimet */
  RADAR_AXES.forEach(([k, label, lo, hi], i) => {
    const [x, y] = pt(i, 1.2);
    const anchor = x < cx - 6 ? 'end' : x > cx + 6 ? 'start' : 'middle';
    svg.append(svgEl('text', {x: x.toFixed(1), y: (y + 3).toFixed(1), 'text-anchor': anchor,
      style: 'font-size:15px;font-weight:700;fill:#d5d9dc'}, label));
  });
  return svg;
}

const playerByKey = new Map(playerList.map(p => [p.key, p]));
const filteredBy = f => byDate.filter(g => f === 'all' || (f === 'home' ? g.side === 'Koti' : g.side === 'Vieras'));
const labelDates = arr => arr.map(g => g.date.replace('.', ''));
const goTo = (hash, state) => {
  const clean = String(hash).replace(/^#/, '');
  const q = new URLSearchParams();
  Object.entries(state || {}).forEach(([k, v]) => {
    if (v == null || v === '') return;
    q.set(k === 'player' ? 'pelaaja' : k === 'game' ? 'ottelu' : k, v);
  });
  const qs = q.toString();
  HASH_STATE = Object.assign({}, state || {}, {__pending: true});
  location.hash = '#' + clean + (qs ? '?' + qs : '');
};

/* ================= pelaajanäkymä (Pelaajat-välilehti) ================= */
/* ================= tutkaprofiilin selitys =================
   Sama infoteksti sekä pelaajakortissa että Vertailut-välilehdellä. */
function radarInfoBox() {
  const box = el('div', undefined, 'info-box');
  box.append(el('span', 'Mikä tutkaprofiili on?', 'info-title'));
  const p1 = el('div');
  p1.textContent = 'Tutkaprofiili on kuusikulmio, joka näyttää pelaajan vahvuudet yhdellä silmäyksellä. '
    + 'Mitä kauempana kärki on keskustasta, sitä parempi pelaaja on kyseisessä asiassa.';
  const ul = el('ul');
  const li = t => { const x = el('li'); x.textContent = t; ul.append(x); };
  li('Pisteet – pisteet ottelua kohti');
  li('m/min – luistelumatka minuutissa (luisteluvauhti)');
  li('CF% – laukausyritysten osuus kaikista kentällä olleista yrityksistä');
  li('5v5 CF% – sama, mutta vain tasavajaalla');
  li('Syöttö-% – onnistuneet syötöt kaikista syötöistä');
  li('Laukaus-% – maalit laukauksista');
  box.append(p1, ul);
  const p2 = el('div');
  p2.style.marginTop = '6px';
  p2.textContent = 'Jokainen akseli skaalataan kiinteälle asteikolle, joten muoto kertoo suunnan ja '
    + 'koko kertoo tason. Vertailu on mielekäs saman pelipaikan pelaajien kesken.';
  box.append(p2);
  return box;
}

function renderPlayerProfile(root, key) {
  root.replaceChildren();
  const p = playerByKey.get(key) || playerList[0];
  if (!p) { root.append(el('p', 'Ei pelaajadataa.', 'empty')); return; }

  /* paluupolku oikeaan reunaan */
  const backBar = el('div', undefined, 'back-bar');
  const back = el('a', '← Pelaajat', 'more back-right');
  back.href = '#pelaajat';
  back.onclick = e => { e.preventDefault(); goTo('#pelaajat'); };
  backBar.append(back);
  root.append(backBar);

  /* rivi 1: pelaajakortti + tutkaprofiili oikeassa yläkulmassa */
  const grid = el('div', undefined, 'grid grid-profile');
  grid.style.marginTop = '10px';
  const left = el('div', undefined, 'stack');
  const right = el('div', undefined, 'stack');
  grid.append(left, right);
  root.append(grid);

  /* pelaajakortti */
  const heroCard = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', `#${p.jersey} ${p.first ? p.first + ' ' : ''}${p.name}`));
  heroCard.append(head);
  const heroBody = el('div', undefined, 'hero');
  const photoBox = el('div', undefined, 'hero-photo');
  if (p.photo) { const img = el('img'); img.src = p.photo; img.alt = p.name; photoBox.append(img); }
  photoBox.append(el('b', `#${p.jersey}`, 'hero-num'));
  const info = el('div', undefined, 'hero-info');
  const zoneRow = (label, value, key, higher = true) => {
    const r = el('div', undefined, 'row');
    r.append(el('span', label));
    const b = el('strong', value);
    const zone = playerZone(p, key, higher);
    if (zone) {
      r.classList.add('z-' + zone);
      r.title = {
        top: 'Top 5 omalla pelipaikalla',
        top10: 'Sijat 6–10 omalla pelipaikalla',
        bottom10: 'Sijat 6–10 heikoimmassa päässä omalla pelipaikalla',
        bottom: 'Bottom 5 omalla pelipaikalla',
      }[zone] || '';
    }
    r.append(b);
    return r;
  };
  const rows = el('div', undefined, 'rows');
  [
    ['Pelipaikka', p.role],
    ['Syntynyt', p.born || '—'],
    ['Pituus', p.height ? `${p.height} cm` : '—'],
    ['Paino', p.weight ? `${p.weight} kg` : '—'],
    ['Ottelut', String(p.games.length)],
  ].forEach(([l, v]) => rows.append(zoneRow(l, v)));
  rows.append(zoneRow('Peliaika', timeText(p.ice)));
  rows.append(zoneRow('m/min', nf(p.rate), 'rate'));
  rows.append(zoneRow('+/−', signed(p.pm), 'pm'));
  rows.append(zoneRow('Tehopisteet', String(p.points), 'points'));
  rows.append(zoneRow('CF%', pct(p.corsiPct), 'corsiPct'));
  if (p.corsiEvPct != null) rows.append(zoneRow('5v5 CF%', pct(p.corsiEvPct), 'corsiEvPct'));
  info.append(rows);
  heroBody.append(photoBox, info);
  heroCard.append(heroBody);
  left.append(heroCard);

  /* tutkaprofiili */
  const radarCard = el('div', undefined, 'card');
  radarCard.append(el('h2', 'Tutkaprofiili'));
  const norm = (v, lo, hi) => v == null ? 0 : Math.max(0, Math.min(1, (v - lo) / (hi - lo)));
  /* tutkan kuusi ulottuvuutta: avain, nimi, asteikon ala- ja yläraja */
  const AXES = [
    ['pointsPerGame', 'Pisteet', 0, 1.5],
    ['rate', 'm/min', 180, 320],
    ['corsiPct', 'CF%', 30, 70],
    ['corsiEvPct', '5v5 CF%', 30, 70],
    ['passPct', 'Syöttö-%', 60, 95],
    ['shotPct', 'Laukaus-%', 0, 30],
  ];
  const axisValue = (obj, key) => obj[key];
  const fmtAxis = (k, v) => {
    if (v == null) return '—';
    if (k === 'pointsPerGame') return nf(v, 2);
    if (k === 'rate') return nf(v, 0);
    return pct(v);
  };
  radarCard.append(radar(
    AXES.map(([k, label, lo, hi]) => ({label, value: norm(axisValue(p, k), lo, hi),
      text: fmtAxis(k, axisValue(p, k))})),
    null,
    {size: 600, radius: 160, labelSize: 16, valueSize: 16, dot: 4.2, labelDist: 1.2}));
  radarCard.append(radarInfoBox());
  /* selite: pelaaja vs liigan keskiarvo */
  const radarLegend = el('div', undefined, 'legend-line');
  const lg = (color, text, dashed) => {
    const sp = el('span');
    const line = svgEl('svg', {width: 22, height: 8, viewBox: '0 0 22 8'});
    line.append(svgEl('line', {x1: 0, y1: 4, x2: 22, y2: 4, stroke: color, 'stroke-width': 2.4,
      'stroke-dasharray': dashed ? '5 4' : '0'}));
    sp.append(line, document.createTextNode(' ' + text));
    return sp;
  };
  radarLegend.append(lg(GOLD, p.name));
  radarCard.append(radarLegend);
  right.append(radarCard);

  /* laukauskartta tutkaprofiilin alla: sama interaktiivinen kortti kuin
     joukkuesivulla (laukauslaji, 5v5/YV/AV, lämpö, koti/vieras, otteluikkuna) */
  right.append(shotMapCard(p.name, {teamId: TEAM_ID, player: Number(p.id)}));

  /* ottelukohtaiset rivit */
  const rowsCard = el('div', undefined, 'card');
  const rowsHead = el('div', undefined, 'cardhead');
  rowsHead.append(el('h2', 'Ottelukohtaiset tilastot'));

  /* otteluvalikko: valitse peli ja näe sen tarkat tilastot */
  const gameSel = el('select');
  gameSel.id = 'playerGamePick';
  p.games.forEach(g => {
    const o = el('option', `${g.long} · ${g.opponent} · ${g.goalsFor}–${g.goalsAgainst}`);
    o.value = String(g.id);
    gameSel.append(o);
  });
  const rowsCtrl = el('div', undefined, 'cardhead-ctrl');
  rowsCtrl.append(gameSel);
  rowsHead.append(rowsCtrl);
  rowsCard.append(rowsHead);

  /* ottelun tarkat tiedot pelaajan osalta */
  const detailBox = el('div', undefined, 'game-detail');
  const rowsBox = el('div');
  rowsBox.append(table(['Pvm', 'Vastustaja', 'Tulos', 'Peliaika', 'm/min', '+/−', 'M', 'S', 'L', 'CF', 'CA', 'CF%'],
    p.games.map(g => {
      const x = g.players.find(y => y.key === p.key) || {};
      return [g.date, g.opponent, `${g.goalsFor}–${g.goalsAgainst}`,
        timeText(x.ice), nf(x.rate), signed(x.plusminus), x.goals ?? '—', x.assists ?? '—', x.shots ?? '—',
        x.corsiFor ?? '—', x.corsiAgainst ?? '—', pct(x.corsiPct)];
    })));
  rowsCard.append(detailBox, rowsBox);

  const paintGameDetail = () => {
    detailBox.replaceChildren();
    const g = p.games.find(x => String(x.id) === gameSel.value) || p.games[0];
    if (!g) return;
    const x = g.players.find(y => y.key === p.key) || {};
    const box = el('div', undefined, 'detail-box');

    /* ottelun otsikko: tulos ja vastustaja */
    const top = el('div', undefined, 'detail-top');
    const score = el('div', undefined, 'detail-score');
    score.append(el('b', `${g.goalsFor}–${g.goalsAgainst}`),
      el('span', `${g.long} · ${g.opponent} · ${g.side}`, 'detail-sub'));
    top.append(score);
    if (g.won != null) top.append(el('span', g.won ? 'Voitto' : 'Tappio', 'detail-res ' + (g.won ? 'win' : 'loss')));
    box.append(top);

    /* pelaajan tarkat luvut */
    const grid = el('div', undefined, 'detail-grid');
    const item = (label, value, cls) => {
      const d = el('div', undefined, 'detail-item' + (cls ? ' ' + cls : ''));
      d.append(el('span', label, 'detail-lab'), el('b', value, 'detail-val'));
      grid.append(d);
    };
    item('Peliaika', timeText(x.ice));
    item('Luistelumatka', x.distance != null ? `${nf(x.distance, 0)} m` : '—');
    item('m/min', nf(x.rate));
    item('+/−', signed(x.plusminus));
    item('Maalit', x.goals ?? '—');
    item('Syötöt', x.assists ?? '—');
    item('Pisteet', (x.goals ?? 0) + (x.assists ?? 0));
    item('Laukaukset', x.shots ?? '—');
    item('Laukaus-%', x.shots ? pct(100 * (x.goals || 0) / x.shots) : '—');
    item('Blokattu', x.blockedShots ?? '—');
    item('CF', x.corsiFor ?? '—');
    item('CA', x.corsiAgainst ?? '—');
    item('CF%', pct(x.corsiPct));
    item('Corsi +/−', x.corsiDiff != null ? signed(x.corsiDiff) : '—');
    item('Aloitukset', x.faceoffs ? `${x.faceoffWins ?? 0}/${x.faceoffs}` : '—');
    item('Aloitus-%', x.faceoffs ? pct(100 * (x.faceoffWins || 0) / x.faceoffs) : '—');
    item('Syötöt (kpl)', x.passes ?? '—');
    item('Syöttö-%', pct(x.passPct));
    item('xG', nf(x.xg, 2));
    /* paineen alla -syöttöprosentti: näytetään otos (kpl) ja merkitään pieni otos */
    item('Paineen alla %', x.pressurePct == null ? '—'
      : `${pct(x.pressurePct)}${x.pressureN ? ` (${x.pressureOk ?? 0}/${x.pressureN})` : ''}`
        + (x.pressureN != null && x.pressureN < 5 ? ' · pieni otos' : ''));
    item('Korkea paine %', x.highPressurePct == null ? '—'
      : `${pct(x.highPressurePct)}${x.highPressureN ? ` (${x.highPressureN} syöttöä)` : ''}`
        + (x.highPressureN != null && x.highPressureN < 5 ? ' · pieni otos' : ''));
    box.append(grid);

    /* ottelun joukkueluvut samasta pelistä */
    const team = el('div', undefined, 'detail-team');
    team.append(el('span', `KalPa ${g.goalsFor}–${g.goalsAgainst} · laukaukset ${g.shots ?? '—'}–${g.shotsAgainst ?? '—'}`
      + ` · kiekonhallinta ${pct(g.possession)}`, 'detail-sub'));
    box.append(team);

    detailBox.append(box);
  };
  gameSel.addEventListener('change', paintGameDetail);
  gameSel.onchange = paintGameDetail;
  paintGameDetail();

  /* ottelukohtaiset tilastot kuvakortin alle, koko kortin levyisenä */
  heroCard.append(rowsCard);

}

/* ================= pelaajat-välilehti ================= */
function teamStatsBlock(arr, title, opts) {
  const n = arr.length;
  const shots = sum(arr.map(g => g.shots || 0));
  const goals = sum(arr.map(g => g.goalsFor || 0));
  const against = sum(arr.map(g => g.goalsAgainst || 0));
  const gpg = n ? goals / n : null;
  const apg = n ? against / n : null;
  const shPct = shots ? 100 * goals / shots : null;
  const cfPct = avg(arr.map(g => g.corsiPct));
  const evCfPct = avg(arr.map(g => g.corsiEvPct));

  /* Liigan vertailuarvot: maalit ja päästetyt ottelua kohden, laukaus-% ja CF% */
  const lGpg = leagueRate('goals_per_game', true);
  const lApg = leagueRate('against_per_game', true);

  return statBox(title, [
    ['Otteluita', n],
    ['Voitot–tappiot', `${arr.filter(g => g.won).length}–${arr.filter(g => !g.won).length}`],
    ['Maalit', `${goals}–${against}`],
    ['Maalit / ottelu', nf(gpg), rankZone(lGpg, gpg, true)],
    ['Päästetyt / ottelu', nf(apg), rankZone(lApg, apg, false)],
    ['Laukaus-%', shPct == null ? '—' : nf(shPct, 1) + ' %'],
    ['Kiekonhallinta', pct(avg(arr.map(g => g.possession)))],
    ['m/min', nf(teamRate(arr))],
    ['CF%', pct(cfPct)],
    ['Corsi For / Against', `${nf(avg(arr.map(g => g.corsiFor)), 0)}–${nf(avg(arr.map(g => g.corsiAgainst)), 0)}`],
    ['5v5 CF%', pct(evCfPct)],
  ], opts);
}

/* Kolme aikaväliä samassa laatikossa: samat pelaajat, eri ikkuna.
   Arvot ovat taulukossa samassa järjestyksessä kuin teamStatsBlockin rivit. */
function teamStatsMerged(arrs, titles) {
  const rows = arrs.map(a => {
    const n = a.length;
    const shots = sum(a.map(g => g.shots || 0));
    const goals = sum(a.map(g => g.goalsFor || 0));
    const against = sum(a.map(g => g.goalsAgainst || 0));
    const gpg = n ? goals / n : null;
    const apg = n ? against / n : null;
    return {
      n,
      record: `${a.filter(g => g.won).length}–${a.filter(g => !g.won).length}`,
      goals: `${goals}–${against}`,
      gpg: nf(gpg), gpgZone: rankZone(leagueRate('goals_per_game', true), gpg, true),
      apg: nf(apg), apgZone: rankZone(leagueRate('against_per_game', true), apg, false),
      shPct: shots ? nf(100 * goals / shots, 1) + ' %' : '—',
      possession: pct(avg(a.map(g => g.possession))),
      rate: nf(teamRate(a)),
      cf: pct(avg(a.map(g => g.corsiPct))),
      corsi: `${nf(avg(a.map(g => g.corsiFor)), 0)}–${nf(avg(a.map(g => g.corsiAgainst)), 0)}`,
      evCf: pct(avg(a.map(g => g.corsiEvPct))),
    };
  });
  return statBox('Joukkueen tilastot', [
    ['Otteluita', rows.map(r => r.n)],
    ['Voitot–tappiot', rows.map(r => r.record)],
    ['Maalit', rows.map(r => r.goals)],
    ['Maalit / ottelu', rows.map(r => r.gpg), rows.map(r => r.gpgZone)],
    ['Päästetyt / ottelu', rows.map(r => r.apg), rows.map(r => r.apgZone)],
    ['Laukaus-%', rows.map(r => r.shPct)],
    ['Kiekonhallinta', rows.map(r => r.possession)],
    ['m/min', rows.map(r => r.rate)],
    ['CF%', rows.map(r => r.cf)],
    ['Corsi For / Against', rows.map(r => r.corsi)],
    ['5v5 CF%', rows.map(r => r.evCf)],
  ], {windows: titles.map(t => ({title: t}))});
}

function renderHome() {
  const root = document.querySelector('#view-etusivu');
  root.replaceChildren();

  /* 1) Tärkeimmät tilastot */
  const key = el('div', undefined, 'card');
  key.append(el('h2', 'Tärkeimmät tilastot'));
  const shots = sum(games.map(g => g.shots || 0));
  const goals = sum(games.map(g => g.goalsFor || 0));
  const against = sum(games.map(g => g.goalsAgainst || 0));
  const gpg = games.length ? goals / games.length : null;
  const apg = games.length ? against / games.length : null;
  const ppPct = STANDING.pp_pct ? 100 * Number(STANDING.pp_pct) : null;
  key.append(kpis([
    ['Tehdyt maalit / ottelu', nf(gpg), rankOf('goals_per_game', gpg, true)],
    ['Päästetyt maalit / ottelu', nf(apg), rankOf('against_per_game', apg, false)],
    ['Laukausprosentti', shots ? nf(100 * goals / shots, 1) + ' %' : '—'],
    ['Kiekonhallinta', pct(avg(games.map(g => g.possession)))],
    ['Joukkueen m/min', nf(teamRate(games))],
    ['Aloitusvoitto-%', pct(avg(games.map(g => g.faceoffPct)))],
    ['Ylivoima', ppPct == null ? '—' : nf(ppPct, 1) + ' %', rankOf('pp_pct', ppPct, true)],
    ['Maaliero', signed(goals - against)],
  ]));
  /* Corsi-mittarit omalla rivillään */
  const corsiRow = el('div', undefined, 'corsi-block');
  corsiRow.append(el('h3', 'Corsi (laukausyritykset)', 'kpi-title'));
  /* kahdeksan korttia = sama ristikko ja sama korttileveys kuin ylärivillä */
  corsiRow.append(kpis([
    ['CF%', pct(avg(games.map(g => g.corsiPct)))],
    ['5v5 CF%', pct(avg(games.map(g => g.corsiEvPct)))],
    ['Corsi For', nf(avg(games.map(g => g.corsiFor)), 1)],
    ['Corsi Against', nf(avg(games.map(g => g.corsiAgainst)), 1)],
    ['Corsi +/−', signed(avg(games.map(g => g.corsiDiff)), 1)],
    ['Laukaukset / ottelu', nf(avg(games.map(g => g.shots)), 1)],
    ['Laukaukset vast. / ottelu', nf(avg(games.map(g => g.shotsAgainst)), 1), null],
    ['Laukausyritykset / ottelu',
      (() => { const v = avg(games.map(g => (g.corsiFor == null || g.corsiAgainst == null)
        ? null : g.corsiFor + g.corsiAgainst)); return v == null ? '—' : nf(v, 1); })()],
  ]));
  key.append(corsiRow);
  root.append(key);

  /* 2) Joukkueen graafit: kaikki käppyrät samassa näkymässä, valikko suodattaa */
  const graphCard = el('div', undefined, 'card');
  graphCard.style.marginTop = '14px';
  const ghead = el('div', undefined, 'cardhead');
  ghead.append(el('h2', 'Joukkueen graafit'));
  const winSel = el('select');
  [['kaikki', 'Koko kausi'], ['10', '10 viimeisintä'], ['5', '5 viimeisintä']]
    .forEach(([v, t]) => { const o = el('option', t); o.value = v; winSel.append(o); });
  const metricSel = el('select');
  metricSel.id = 'graphMetric';
  [['kaikki', 'Kaikki käyrät'], ['rate', 'Luisteluteho (m/min)'], ['possession', 'Kiekonhallinta (%)'],
   ['shots', 'Laukaukset'], ['goals', 'Maalit ja päästetyt maalit'], ['faceoff', 'Aloitusvoitot (%)'],
   ['pp', 'Ylivoima'], ['form', 'Ottelupisteet'],
   ['corsi', 'CF% ja 5v5 CF%'], ['corsiDiff', 'Corsi +/−']]
    .forEach(([v, t]) => { const o = el('option', t); o.value = v; metricSel.append(o); });
  const ctrl = el('div', undefined, 'cardhead-ctrl');
  ctrl.append(winSel, metricSel);
  ghead.append(ctrl);

  const graphBody = el('div');
  graphBody.className = 'chart-stack';
  const statsWrap = el('div');

  const buildCharts = (arr) => {
    /* graafeissa vanhin ottelu vasemmalla, uusin oikealla */
    const labels = labelDates(arr);
    const cards = [];
    cards.push(['rate', chartCard('Luisteluteho (m/min)',
      lineChart({values: arr.map(g => teamRate([g])), min: 180, max: 320, labels, height: 210}),
      {value: nf(teamRate(arr))})]);
    cards.push(['possession', chartCard('Kiekonhallinta (%)',
      lineChart({values: arr.map(g => g.possession), min: 0, max: 100, labels, color: COLD, height: 210, avgLine: true, avgColor: '#ffcf40',
        yFmt: v => nf(v, 0)}), {value: pct(avg(arr.map(g => g.possession)))})]);
    cards.push(['shots', chartCard('Laukaukset',
      lineChart({values: arr.map(g => g.shots), min: 0, max: Math.max(40, ...arr.map(g => g.shots || 0)),
        labels, color: '#e6e6e6', height: 210}), {value: nf(avg(arr.map(g => g.shots)))})]);
    cards.push(['goals', chartCard('Maalit ja päästetyt maalit (ka.)',
      multiLineChart({labels, min: 0, max: Math.max(6, ...arr.map(g => Math.max(g.goalsFor || 0, g.goalsAgainst || 0))),
        series: [{name: 'Tehdyt', values: arr.map(g => g.goalsFor), color: GOLD, avg: true},
                 {name: 'Päästetyt', values: arr.map(g => g.goalsAgainst), color: BAD, avg: true}], height: 210}),
      {legend: legendLine([{name: 'Tehdyt maalit', color: GOLD},
                           {name: 'Tehdyt (kum. ka.)', color: GOLD, dashed: true},
                           {name: 'Päästetyt maalit', color: BAD},
                           {name: 'Päästetyt (kum. ka.)', color: BAD, dashed: true}])})]);
    cards.push(['faceoff', chartCard('Aloitusvoitot (%)',
      lineChart({values: arr.map(g => g.faceoffPct), min: 0, max: 100, labels, color: GOOD, height: 210,
        yFmt: v => nf(v, 0)}), {value: pct(avg(arr.map(g => g.faceoffPct)))})]);
    cards.push(['pp', chartCard('Ylivoima ja alivoima (kpl / ottelu)',
      multiLineChart({labels, min: 0, max: Math.max(3, ...arr.map(g => Math.max(g.pp || 0, g.sh || 0))),
        series: [{name: 'YV', values: arr.map(g => g.pp), color: GOLD, avg: true},
                 {name: 'AV', values: arr.map(g => g.sh), color: COLD, avg: true}], height: 210}),
      {legend: legendLine([{name: 'Ylivoima', color: GOLD},
                           {name: 'Ylivoima (kum. ka.)', color: GOLD, dashed: true},
                           {name: 'Alivoima', color: COLD},
                           {name: 'Alivoima (kum. ka.)', color: COLD, dashed: true}])})]);
    cards.push(['corsi', chartCard('CF% ja 5v5 CF%',
      multiLineChart({labels, min: 0, max: 100,
        series: [{name: 'CF%', values: arr.map(g => g.corsiPct), color: '#b07cff', avg: true},
                 {name: '5v5 CF%', values: arr.map(g => g.corsiEvPct), color: '#ff9f43', avg: true}], height: 210}),
      {legend: legendLine([{name: 'CF% (ka.)', color: '#b07cff'}, {name: '5v5 CF% (ka.)', color: '#ff9f43'}])})]);
    cards.push(['corsiDiff', chartCard('Corsi +/− (kpl, omat − vastustajan yritykset)',
      corsiBars({values: arr.map(g => g.corsiDiff), labels, height: 210,
        onPick: i => goTo('ottelut', {game: arr[i].id})}),
      {value: signed(avg(arr.map(g => g.corsiDiff)), 1),
       legend: legendLine([{name: 'Ottelu +', color: GOOD}, {name: 'Ottelu −', color: BAD},
                           {name: 'Kum. ka.', color: '#e8e8e8', dashed: true}])})]);
    cards.push(['form', chartCard('Ottelupisteet (3 = varsinaisen ajan voitto)',
      lineChart({values: arr.map(gamePoints), min: 0, max: 3, labels, color: GOLD, height: 210,
        avgLine: true, avgLabel: 'ka. ', yFmt: v => nf(v, 0)}),
      {value: `${arr.reduce((a, g) => a + gamePoints(g), 0)} p · ${arr.filter(g => g.won).length}–${arr.filter(g => !g.won).length}`,
       legend: legendLine([{name: '3 = RT-voitto', color: GOLD},
                           {name: '2 = JA/VL-voitto', color: GOLD},
                           {name: '1 = JA/VL-tappio', color: BAD},
                           {name: '0 = RT-tappio', color: BAD}])})]);
    return cards;
  };

  const paintGraphs = () => {
    const win = winSel.value;
    /* graafien aikajana: vanhin ottelu vasemmalla, uusin oikealla */
    const arr = win === 'kaikki' ? [...byDate] : byDate.slice(-Number(win));
    const metric = metricSel.value;
    const cards = buildCharts(arr);
    graphBody.replaceChildren();
    if (metric === 'kaikki') {
      /* oletus: kaikki käyrät näkyvissä */
      const wrap = el('div', undefined, 'chart-stack-all');
      cards.forEach(([, node]) => wrap.append(node));
      graphBody.append(wrap);
    } else {
      cards.filter(([k]) => k === metric).forEach(([, node]) => graphBody.append(node));
    }
    statsWrap.replaceChildren();
    statsWrap.append(teamStatsMerged([games, games.slice(0, 10), games.slice(0, 5)],
      ['Koko kausi', 'Viimeiset 10', 'Viimeiset 5']));
  };
  winSel.children[0].selected = true;
  metricSel.children[0].selected = true;
  winSel.value = 'kaikki';
  metricSel.value = 'kaikki';
  winSel.addEventListener('change', paintGraphs);
  metricSel.addEventListener('change', paintGraphs);
  graphCard.append(ghead, graphBody, statsWrap);
  root.append(graphCard);
  paintGraphs();

  /* 3) Laukauskartta omalla rivillä */
  const shotRow = el('div', undefined, 'shot-row');
  shotRow.style.marginTop = '14px';
  const shotCard = shotMapCard('KalPa', {teamId: TEAM_ID});
  shotCard.className = (shotCard.className || '') + ' wide';
  shotRow.append(shotCard);
  root.append(shotRow);

}


/* ================= pelaajavertailu (kaksi pelaajaa) ================= */
function playerCompareCard() {
  const card = el('div', undefined, 'card');
  card.style.marginTop = '14px';
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', 'Pelaajavertailu'));
  const controls = el('div', undefined, 'cmp-controls');
  const s1 = el('select'), s2 = el('select');
  playerList.forEach((p, i) => {
    [s1, s2].forEach((s, k) => { const o = el('option', `#${p.jersey} ${playerFullName(p)}`); o.value = p.key; s.append(o); if (i === k) s.selectedIndex = i; });
  });
  controls.append(s1, s2);
  head.append(controls);
  card.append(head);
  const cmpBody = el('div');
  card.append(cmpBody);
  const paintCmp = () => {
    cmpBody.replaceChildren();
    const a = playerByKey.get(s1.value), b = playerByKey.get(s2.value);
    if (!a || !b) return;
    const W = 640, H = 230, L = 34, T = 26, B = 34, R = 10;
    const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img'});
    const metrics = [['Pisteet', a.points, b.points], ['Tehokkuus', a.pointsPerGame, b.pointsPerGame],
                     ['m/min', a.rate, b.rate], ['Laukaus-%', a.shotPct, b.shotPct]];
    const max = Math.max(1, ...metrics.flatMap(m => [m[1] || 0, m[2] || 0]));
    const w = W - L - R, h = H - T - B, bw = w / metrics.length;
    metrics.forEach(([label, va, vb], i) => {
      const cx = L + bw * i + bw / 2;
      [[GOLD, va, -17], [GREY, vb, 3]].forEach(([color, v, off]) => {
        const bh = h * ((v || 0) / max), x = cx + off, yy = T + h - bh;
        svg.append(svgEl('rect', {x, y: yy, width: 14, height: Math.max(1, bh), rx: 3, fill: color}));
        svg.append(svgEl('text', {x: x + 7, y: yy - 5, 'text-anchor': 'middle', fill: '#cfd3d6'}, nf(v, v >= 100 ? 0 : 2)));
      });
      svg.append(svgEl('text', {x: cx, y: H - 12, 'text-anchor': 'middle'}, label));
    });
    cmpBody.append(svg);
    cmpBody.append(legendLine([{name: a.name, color: GOLD}, {name: b.name, color: GREY}]));
  };
  s1.addEventListener('change', paintCmp);
  s2.addEventListener('change', paintCmp);
  paintCmp();
  return card;
}

function renderPlayers() {
  const root = document.querySelector('#view-pelaajat');
  if (HASH_STATE && HASH_STATE.player) { renderPlayerProfile(root, HASH_STATE.player); return; }
  root.replaceChildren();
  const card = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', 'Pelaajat – kausisummat'));
  const sort = el('select');
  [['rate', 'm/min'], ['points', 'Pisteet'], ['pm', '+/−'], ['goals', 'Maalit'], ['ice', 'Peliaika'],
   ['distance', 'Luistelumatka'], ['passPct', 'Syöttötarkkuus'], ['corsiPct', 'Corsi-%']]
    .forEach(([k, t]) => { const o = el('option', t); o.value = k; sort.append(o); });
  head.append(sort);
  card.append(head);
  const body = el('div');
  card.append(body);
  const paint = () => {
    body.replaceChildren();
    const k = sort.value;
    const list = [...playerList].sort((a, b) => (b[k] ?? -Infinity) - (a[k] ?? -Infinity));
    body.append(table(['#', 'Pelaaja', 'Pelipaikka', 'Ottelut', 'Peliaika', 'Matka (m)', 'm/min', '+/−', 'M', 'S', 'P', 'L',
      'CF', 'CA', 'CF%', 'C+/−', '5v5 CF%', 'Syöttö-%'],
      list.map(p => [
        p.jersey,
        (() => {
          const a = el('a', `${p.first ? p.first + ' ' : ''}${p.name}`);
          a.href = '#pelaajat?pelaaja=' + encodeURIComponent(p.key);
          a.className = 'player-link';
          a.onclick = e => { e.preventDefault(); goTo('#pelaajat', {player: p.key}); };
          return a;
        })(),
        p.role,
        p.games.length,
        timeText(p.ice),
        p.distance ? nf(p.distance, 0) : '—',
        rankedNode(nf(p.rate), playerList.map(x => x.rate), p.rate),
        rankedNode(signed(p.pm), playerList.map(x => x.pm), p.pm),
        rankedNode(p.goals, playerList.map(x => x.goals), p.goals),
        rankedNode(p.assists, playerList.map(x => x.assists), p.assists),
        rankedNode(p.points, playerList.map(x => x.points), p.points),
        rankedNode(p.shots, playerList.map(x => x.shots), p.shots),
        rankedNode(p.cf, playerList.map(x => x.cf), p.cf),
        rankedNode(p.ca, playerList.map(x => x.ca), p.ca),
        rankedNode(pct(p.corsiPct), playerList.map(x => x.corsiPct), p.corsiPct),
        rankedNode(signed(p.cf - p.ca), playerList.map(x => x.cf - x.ca), p.cf - p.ca),
        rankedNode(pct(p.corsiEvPct), playerList.map(x => x.corsiEvPct), p.corsiEvPct),
        rankedNode(pct(p.passPct), playerList.map(x => x.passPct), p.passPct),
      ])));
    const lg = el('div', undefined, 'legend');
    lg.append(document.createTextNode('Klikkaa nimeä avataksesi pelaajakortin. Värikoodaus: '),
      el('i', 'vihreä = Top 5', 'g'), document.createTextNode(' '), el('i', 'punainen = Bottom 5', 'r'),
      document.createTextNode(' koko kauden hyökkääjistä.'));
    body.append(lg);
  };
  sort.addEventListener('change', paint);
  paint();
  root.append(card);

  const card2 = el('div', undefined, 'card');
  card2.style.marginTop = '14px';
  card2.append(el('h2', 'Pelaajakohtainen voitto–tappiovertailu'));
  card2.append(table(['Pelaaja', 'Voittoja', 'Voitot m/min', 'Voitot +/−', 'Tappioita', 'Tappiot m/min', 'Tappiot +/−', 'Ero m/min'],
    playerList.map(p => {
      const calc = xs => {
        let d = 0, i = 0, pm = 0, pn = 0;
        xs.forEach(g => {
          const x = g.players.find(y => y.key === p.key);
          if (!x) return;
          if (x.distance != null && x.ice != null) { d += x.distance; i += x.ice; }
          if (x.plusminus != null) { pm += x.plusminus; pn++; }
        });
        return {rate: i ? 60 * d / i : null, pm: pn ? pm : null};
      };
      const w = calc(p.games.filter(g => g.won)), l = calc(p.games.filter(g => !g.won));
      return [p.name, p.games.filter(g => g.won).length, nf(w.rate), signed(w.pm),
              p.games.filter(g => !g.won).length, nf(l.rate), signed(l.pm),
              w.rate != null && l.rate != null ? nf(w.rate - l.rate) : '—'];
    })));
  root.append(card2);
  root.append(playerCompareCard());
}

/* ================= ottelut-välilehti ================= */
function matchDetail(g) {
  const box = el('div', undefined, 'match-detail');
  const head = el('div', undefined, 'match-detail-head');
  head.append(el('h3', `${g.long} · ${g.opponent}`));
  const res = el('b', `${g.score}${g.ending} · ${g.won ? 'Voitto' : 'Tappio'}`);
  res.style.color = g.won ? 'var(--good)' : 'var(--bad)';
  head.append(res);
  box.append(head);
  if (g.error) box.append(el('p', g.error, 'note'));

  /* eräkohtaiset laukaukset: oma kortti, jotta erät näkyvät numeroina ja pylväinä */
  if (g.periods && g.periods.length) {
    const pcard = el('div', undefined, 'chart-card');
    pcard.style.margin = '10px 0 12px';
    const phead = el('div', undefined, 'chart-head');
    phead.append(el('h3', 'Laukaukset erä erältä'));
    phead.append(el('small', `yhteensä ${g.shots ?? '—'} – ${g.shotsAgainst ?? '—'}`, 'note'));
    pcard.append(phead);
    pcard.append(periodBars(g.periods, {height: 200}));
    pcard.append(legendLine([{name: 'KalPa', color: GOLD}, {name: g.opponent || 'Vastustaja', color: '#8d99a6'}]));
    /* erätaulukko: laukaukset ja maalit erä erältä */
    pcard.append(table(['Erä', 'Laukaukset', 'Vastustajan laukaukset', 'Maalit', 'Päästetyt'],
      g.periods.map(p => [p.n >= 4 ? 'Jatkoaika' : `${p.n}. erä`,
        p.shots ?? '—', p.shotsAgainst ?? '—', p.goals ?? '—', p.goalsAgainst ?? '—'])));
    box.append(pcard);
  }

  const stats = el('div', undefined, 'statrow');
  stats.append(statBox('Ottelun tilastot', [
    ['Paikka', g.side],
    ['Laukaukset', `${g.shots ?? '—'} – ${g.shotsAgainst ?? '—'}`],
    ['Kiekonhallinta', pct(g.possession)],
    ['YV-maalit', `${g.ppGoals ?? '—'}/${g.pp ?? '—'}`],
    ['AV-maalit', `${g.shGoals ?? '—'}/${g.sh ?? '—'}`],
    ['Rangaistukset', g.penaltyMinutes == null ? '—' : g.penaltyMinutes + ' min'],
    ['Aloitus-%', pct(g.faceoffPct)],
    ['Joukkueen m/min', nf(teamRate([g]))],
  ]), g.goalie ? statBox('Maalivahti', [
    ['Maalivahti', g.goalie.name || '—'],
    ['Torjunnat', g.goalie.saves],
    ['Päästetyt', g.goalie.conceded],
    ['Torjunta-%', pct(g.goalie.save_pct)],
    ['Peliaika', timeText(g.goalie.minutes)],
  ]) : el('div'));
  box.append(stats);

  box.append(chartCard('Laukaukset ottelussa',
    multiLineChart({labels: ['KalPa', 'Vastustaja'], min: 0, max: Math.max(10, g.shots || 0, g.shotsAgainst || 0),
      series: [{name: 'KalPa', values: [g.shots, null], color: GOLD},
               {name: 'Vastustaja', values: [null, g.shotsAgainst], color: GREY}], height: 120}),
    {legend: legendLine([{name: 'KalPa', color: GOLD}, {name: 'Vastustaja', color: GREY}])}));

  const rinkBox = el('div');
  rinkBox.append(chartCard('Laukauskartta – KalPa (kaukalokartat)',
    (() => { const w = el('div', undefined, 'rink-wrap'); w.append(rink(shotsOf([g], {teamId: g.teamId || TEAM_ID}))); return w; })(),
    {legend: shotLegend()}));
  rinkBox.append(chartCard('Laukauskartta – vastustaja',
    (() => {
      const w = el('div', undefined, 'rink-wrap');
      const ours = shotsOf([g], {teamId: g.teamId || TEAM_ID});
      const all = shotsOf([g], {});
      w.append(rink(all.filter(p => !ours.some(q => q.x === p.x && q.y === p.y && q.time === p.time))));
      return w;
    })(),
    {legend: shotLegend()}));
  box.append(rinkBox);

  box.append(el('h4', 'Pelaajat'));
  box.append(table(['#', 'Pelaaja', 'Peliaika', 'Matka (m)', 'm/min', '+/−', 'M', 'S', 'L', 'CF', 'CA', 'CF%', 'C+/−'],
    g.players.map(p => [p.jersey,
      (() => { const a = el('a', p.name, 'player-link');
        a.href = '#pelaajat?pelaaja=' + encodeURIComponent(p.key);
        a.onclick = e => { e.preventDefault(); goTo('#pelaajat', {player: p.key}); }; return a; })(),
      timeText(p.ice), p.distance ? nf(p.distance, 0) : '—',
      rankedNode(nf(p.rate), g.players.map(x => x.rate), p.rate),
      rankedNode(signed(p.plusminus), g.players.map(x => x.plusminus), p.plusminus),
      rankedNode(p.goals, g.players.map(x => x.goals), p.goals),
      rankedNode(p.assists, g.players.map(x => x.assists), p.assists),
      rankedNode(p.shots, g.players.map(x => x.shots), p.shots),
      rankedNode(p.corsiFor ?? '—', g.players.map(x => x.corsiFor), p.corsiFor),
      rankedNode(p.corsiAgainst ?? '—', g.players.map(x => x.corsiAgainst), p.corsiAgainst),
      rankedNode(pct(p.corsiPct), g.players.map(x => x.corsiPct), p.corsiPct),
      rankedNode(signed(p.corsiDiff), g.players.map(x => x.corsiDiff), p.corsiDiff)])));
  return box;
}

/* otteluanalyysi-kortti (siirretty etusivulta ottelut-välilehdelle) */
function matchAnalysisCard() {
  const matchCard = secHead('Otteluanalyysi');
  const gsel = el('select');
  games.forEach(g => { const o = el('option', `${g.long} · ${g.opponent}`); o.value = g.id; gsel.append(o); });
  matchCard.children[0].append(gsel);
  const matchBody = el('div');
  matchCard.append(matchBody);
  const paintMatch = () => {
    matchBody.replaceChildren();
    const g = games.find(x => String(x.id) === gsel.value) || games[0];
    if (!g) { matchBody.append(el('p', 'Ei otteluita.', 'empty')); return; }
    const sc = el('div', undefined, 'score');
    const home = el('div', undefined, 'side');
    if (STANDING.logo) { const i = el('img'); i.src = STANDING.logo; i.alt = 'KalPa';
      i.onerror = () => i.remove(); home.append(i); }
    home.append(el('span', 'KalPa'));
    const mid = el('div', undefined, 'mid');
    mid.append(el('b', `${g.goalsFor} – ${g.goalsAgainst}`), el('small', `${g.long} · ${g.side}`));
    const away = el('div', undefined, 'side');
    /* otteluohjelma ei sisällä logoja: haetaan vastustajan logo liigan
       joukkuelistasta nimen perusteella */
    const oppTeam = (DATA.teams || []).find(t => t.name &&
      String(t.name).toLowerCase() === String(g.opponent || '').toLowerCase());
    const oppLogo = g.opponentLogo || (oppTeam && oppTeam.logo) || null;
    if (oppLogo) { const i = el('img'); i.src = oppLogo; i.alt = g.opponent;
      i.onerror = () => i.remove(); away.append(i); }
    away.append(el('span', g.opponent));
    sc.append(home, mid, away);
    matchBody.append(sc);
    const tabs = el('div', undefined, 'tabs');
    const panes = el('div');
    const defs = [
      ['Yhteenveto', () => table(['Tilasto', 'KalPa', 'Vastustaja'], [
        ['Laukaukset', g.shots ?? '—', g.shotsAgainst ?? '—'],
        ['Maalit', g.goalsFor, g.goalsAgainst],
        ['YV-maalit', `${g.ppGoals ?? '—'}/${g.pp ?? '—'}`, '—'],
        ['AV-maalit', `${g.shGoals ?? '—'}/${g.sh ?? '—'}`, '—'],
        ['Rangaistusminuutit', g.penaltyMinutes ?? '—', '—'],
        ['Kiekonhallinta', pct(g.possession), g.possession == null ? '—' : pct(100 - g.possession)],
        ['m/min', nf(teamRate([g])), '—'],
      ])],
      ['Maalivahti', () => g.goalie ? table(['Maalivahti', 'Torjunnat', 'Päästetyt', 'Torjunta-%'], [
        [g.goalie.name || '—', g.goalie.saves, g.goalie.conceded, pct(g.goalie.save_pct)]])
        : el('p', 'Maalivahtitilastoja ei ole saatavilla.', 'empty')],
      ['Pelaajat', () => table(['#', 'Pelaaja', 'Peliaika', 'm/min', '+/−', 'M', 'S', 'L'],
        g.players.map(p => [p.jersey, p.name, timeText(p.ice), nf(p.rate), signed(p.plusminus),
          p.goals ?? '—', p.assists ?? '—', p.shots ?? '—']))],
      ['Laukaukset', () => {
        const box = el('div');
        const pts = shotsOf([g], {teamId: g.teamId || TEAM_ID});
        box.append(rink(pts));
        box.append(shotLegend());
        return box;
      }],
    ];
    defs.forEach(([label, build], i) => {
      const b = el('button', label);
      b.type = 'button';
      b.setAttribute('aria-selected', i === 0 ? 'true' : 'false');
      b.onclick = () => {
        tabs.querySelectorAll('button').forEach(x => x.setAttribute('aria-selected', 'false'));
        b.setAttribute('aria-selected', 'true');
        panes.replaceChildren(build());
      };
      tabs.append(b);
    });
    panes.append(defs[0][1]());
    matchBody.append(tabs, panes);
    /* avaa ottelu: siirtyy ottelun pelaajatilastoihin */
    const openBtn = el('button', `Avaa ottelu: pelaajatilastot →`, 'btn-open');
    openBtn.type = 'button';
    openBtn.onclick = () => goTo('ottelut', {game: g.id});
    const more = el('a', 'Kaikki ottelut →', 'more');
    more.href = '#ottelut';
    more.onclick = e => { e.preventDefault(); goTo('ottelut', {}); };
    const linkRow = el('div', undefined, 'match-actions');
    linkRow.append(openBtn, more);
    matchBody.append(linkRow);
  };
  gsel.addEventListener('change', paintMatch);
  paintMatch();
  return matchCard;
}

function renderGames() {
  const root = document.querySelector('#view-ottelut');
  root.replaceChildren();
  const detailId = HASH_STATE && HASH_STATE.game ? String(HASH_STATE.game) : null;
  const selected = detailId ? games.find(g => String(g.id) === detailId) : null;

  /* otteluanalyysi omalla rivillä */
  const analysisRow = el('div', undefined, 'shot-row');
  analysisRow.append(matchAnalysisCard());
  root.append(analysisRow);

  if (selected) {
    const card = el('div', undefined, 'card');
    const head = el('div', undefined, 'cardhead');
    const crumb = el('div', undefined, 'crumb');
    const back = el('a', '←', 'back');
    back.href = '#ottelut';
    back.onclick = e => { e.preventDefault(); goTo('ottelut', {}); };
    crumb.append(back, document.createTextNode('Ottelut › '), el('b', `${selected.long} · ${selected.opponent}`));
    head.append(crumb);
    card.append(head, matchDetail(selected));
    root.append(card);

    /* ottelun pelaajatilastot (entinen Summaus) suoraan ottelun alle */
    const pcard = el('div', undefined, 'card');
    pcard.style.marginTop = '14px';
    const phead = el('div', undefined, 'cardhead');
    phead.append(el('h2', 'Ottelukohtaiset pelaajatilastot'));
    const sideSel = el('select');
    [['all', 'Kaikki pelaajat'], ['for', 'Hyökkääjät'], ['def', 'Puolustajat']]
      .forEach(([v, t]) => { const o = el('option', t); o.value = v; sideSel.append(o); });
    const ctrl = el('div', undefined, 'cardhead-ctrl');
    ctrl.append(sideSel);
    phead.append(ctrl);
    pcard.append(phead);
    const pbody = el('div');
    pcard.append(pbody);
    const paintPlayers = () => {
      pbody.replaceChildren();
      if (selected.error) { pbody.append(el('p', selected.error, 'note')); return; }
      const list = selected.players.filter(p => sideSel.value === 'all'
        ? true : (sideSel.value === 'def' ? p.is_defender : !p.is_defender));
      if (!list.length) { pbody.append(el('p', 'Ei pelaajia valitulla rajauksella.', 'note')); return; }
      const rows = list.map(p => [p.jersey,
        (() => { const a = el('a', p.name, 'player-link');
                 a.href = '#pelaajat?pelaaja=' + encodeURIComponent(p.key);
                 a.onclick = e => { e.preventDefault(); goTo('pelaajat', {player: p.key}); }; return a; })(),
        p.roleLabel || (p.is_defender ? 'P' : 'H'),
        timeText(p.ice), p.distance == null ? '—' : nf(p.distance, 0),
        rankedNode(nf(p.rate), list.map(x => x.rate), p.rate),
        rankedNode(signed(p.plusminus), list.map(x => x.plusminus), p.plusminus),
        rankedNode(p.goals, list.map(x => x.goals), p.goals),
        rankedNode(p.assists, list.map(x => x.assists), p.assists),
        rankedNode(p.shots, list.map(x => x.shots), p.shots),
        rankedNode(p.corsiFor ?? '—', list.map(x => x.corsiFor), p.corsiFor),
        rankedNode(p.corsiAgainst ?? '—', list.map(x => x.corsiAgainst), p.corsiAgainst),
        rankedNode(pct(p.corsiPct), list.map(x => x.corsiPct), p.corsiPct),
        rankedNode(signed(p.corsiDiff), list.map(x => x.corsiDiff), p.corsiDiff)]);
      const wrap = table(['#', 'Pelaaja', 'Pelipaikka', 'Peliaika', 'Matka (m)', 'm/min', '+/−',
        'M', 'S', 'L', 'CF', 'CA', 'CF%', 'C+/−'], rows);
      wrap.classList.add('sum-table');
      pbody.append(wrap);
    };
    sideSel.addEventListener('change', paintPlayers);
    paintPlayers();
    pcard.append(el('p', 'M = maalit, S = syötöt, L = laukaukset. Matka ja m/min puuttuvat osasta otteluita (–).', 'note'));
    root.append(pcard);
  }

  const card = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', 'Ottelut'));
  card.append(head);
  card.append(table(['Ottelu', 'Paikka', 'Tulos', 'Tilanne', 'm/min', 'Kiekonhallinta', 'Laukaukset', 'Maalivahti'],
    games.map(g => {
      const a = el('a', `${g.long} · ${g.opponent}`, 'match-link');
      a.href = '#ottelut';
      a.onclick = e => { e.preventDefault(); goTo('#ottelut', {game: g.id}); };
      return [a, g.side, g.score + g.ending, g.won ? 'Voitto' : 'Tappio',
              rankedNode(nf(teamRate([g])), games.map(x => teamRate([x])), teamRate([g])),
              pct(g.possession), `${g.shots ?? '—'} – ${g.shotsAgainst ?? '—'}`,
              g.goalie ? `${g.goalie.name || '—'} ${pct(g.goalie.save_pct)}` : '—'];
    })));
  card.append(el('p', 'Klikkaa ottelua avataksesi ottelukohtaiset tilastot.', 'note'));
  if (selected) {
    root.append(card);
  } else {
    root.append(card);
  }

}

/* ================= graafit-välilehti ================= */
function renderGraphs() {
  const root = document.querySelector('#view-graafit');
  root.replaceChildren();

  /* kaikki mittarit yhdellä määritelmällä: avain, nimi, yksikkö, arvo, asteikko, suunta */
  const METRICS = [
    {k: 'rate', name: 'Luisteluteho', unit: 'm/min', value: g => teamRate([g]),
     lo: 180, hi: 320, avg: true, color: GOLD, better: 'high'},
    {k: 'possession', name: 'Kiekonhallinta', unit: '%', value: g => g.possession,
     lo: 0, hi: 100, avg: true, color: COLD, better: 'high'},
    {k: 'shots', name: 'Laukaukset', unit: 'kpl', value: g => g.shots,
     lo: 0, hi: 45, avg: true, color: '#e6e6e6', better: 'high'},
    {k: 'goals', name: 'Tehdyt maalit', unit: 'kpl', value: g => g.goalsFor,
     lo: 0, hi: 8, avg: true, color: GOOD, better: 'high'},
    {k: 'against', name: 'Päästetyt maalit', unit: 'kpl', value: g => g.goalsAgainst,
     lo: 0, hi: 8, avg: true, color: BAD, better: 'low'},
    {k: 'corsiPct', name: 'CF%', unit: '%', value: g => g.corsiPct,
     lo: 0, hi: 100, avg: true, color: '#b07cff', better: 'high'},
    {k: 'corsiEvPct', name: '5v5 CF%', unit: '%', value: g => g.corsiEvPct,
     lo: 0, hi: 100, avg: true, color: '#ff9f43', better: 'high'},
    {k: 'corsiDiff', name: 'Corsi +/−', unit: 'kpl', value: g => g.corsiDiff,
     lo: -40, hi: 40, avg: true, color: GOOD, better: 'high'},
  ];

  const card = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  head.append(el('h2', 'Joukkueen graafit'));

  /* koostekuva koko sivun levyisenä, omalla rivillään kortin yläosassa */

  /* otteluvalikko */
  const f = el('select');
  [['all', 'Kaikki ottelut'], ['home', 'Kotiottelut'], ['away', 'Vierasottelut']]
    .forEach(([v, t]) => { const o = el('option', t); o.value = v; f.append(o); });
  const ctrl = el('div', undefined, 'cardhead-ctrl');
  ctrl.append(f);
  head.append(ctrl);
  card.append(head);

  /* vertailuvalikko: valitse 1–4 mittaria samaan kuvaan */
  const pickWrap = el('div', undefined, 'cmp-pick');
  pickWrap.append(el('h3', 'Vertaile mittareita', 'kpi-title'));
  const pick = el('select');
  pick.multiple = true;
  pick.size = 8;
  pick.id = 'metricPick';
  METRICS.forEach((m, i) => {
    const o = el('option', `${m.name}${m.unit === '%' ? ' (%)' : ''}`);
    o.value = m.k;
    if (i === 0) o.selected = true;
    pick.append(o);
  });
  const chips = el('div', undefined, 'chips-sel');
  const body = el('div');
  body.className = 'chart-grid full';
  const pickCol = el('div', undefined, 'cmp-col');
  pickCol.append(pick);
  const selCol = el('div', undefined, 'cmp-col');
  selCol.append(chips);
  pickWrap.append(pickCol, selCol);
  card.append(pickWrap, body);

  const chosenMetrics = () => [...pick.selectedOptions].map(o => o.value)
    .map(k => METRICS.find(m => m.k === k)).filter(Boolean).slice(0, 4);

  const paintChips = () => {
    chips.replaceChildren();
    chosenMetrics().forEach(m => {
      const sp = el('span', undefined, 'metric-chip');
      sp.style.setProperty('--c', m.color);
      sp.append(el('b', m.name));
      const x = el('button', '×');
      x.type = 'button';
      x.title = 'Poista vertailusta';
      x.onclick = () => {
        const o = [...pick.options].find(opt => opt.value === m.k);
        if (o) o.selected = false;
        paint();
      };
      sp.append(x);
      chips.append(sp);
    });
    if (!chosenMetrics().length) chips.append(el('span', 'Valitse vähintään yksi mittari.', 'note'));
  };

  const paint = () => {
    paintChips();
    body.replaceChildren();
    /* aikajana vanhimmasta uusimpaan */
    const arr = filteredBy(f.value);
    const labels = labelDates(arr);
    const chosen = chosenMetrics();
    if (!chosen.length) {
      body.append(el('p', 'Valitse vähintään yksi mittari.', 'empty'));
      return;
    }

    /* vertailukuva: normalisoidut sarjat samalle 0–100-asteikolle */
    const norm = (vals, lo, hi) => vals.map(v => v == null ? null
      : Math.max(0, Math.min(100, 100 * (v - lo) / (hi - lo))));
    /* Corsi +/− voi mennä miinukselle: omat pylväät nollaviivalla, muut normalisoituun viivakuvaan */
    const signedOnes = chosen.filter(m => m.k === 'corsiDiff');
    const plainOnes = chosen.filter(m => m.k !== 'corsiDiff');
    if (signedOnes.length) {
      signedOnes.forEach(m => {
        const vals = arr.map(m.value).filter(v => v != null);
        body.append(chartCard('Corsi +/− (kpl) — omat miinus vastustajan laukausyritykset',
          corsiBars({values: arr.map(m.value), labels, height: 260,
            onPick: i => goTo('ottelut', {game: arr[i].id})}),
          {value: signed(avg(arr.map(m.value)), 1),
           legend: legendLine([{name: 'Ottelu +', color: GOOD}, {name: 'Ottelu −', color: BAD},
                               {name: 'Kum. ka.', color: '#e8e8e8', dashed: true}])}));
      });
    }
    if (plainOnes.length) {
      const series = plainOnes.map(m => ({name: m.name, color: m.color,
        values: norm(arr.map(m.value), m.lo, m.hi)}));
      const legend = legendLine(plainOnes.map(m => ({name: `${m.name} (${m.unit})`, color: m.color})));
      body.append(chartCard(plainOnes.length === 1
          ? `${plainOnes[0].name} (${plainOnes[0].unit})`
          : `Vertailu: ${plainOnes.map(m => m.name).join(' · ')}`,
        multiLineChart({labels, min: 0, max: 100, series, height: 320, avgLine: false}),
        {legend}));
    }

    /* tarkat arvot valituille mittareille */
    const statRow = el('div', undefined, 'statrow statrow-3');
    chosen.forEach(m => {
      const vals = arr.map(m.value);
      statRow.append(statBox(`${m.name} (${m.unit})`, [
        ['Keskiarvo', m.unit === '%' ? pct(avg(vals)) : nf(avg(vals), 2)],
        ['Paras', m.unit === '%' ? pct(Math.max(...vals.filter(v => v != null)))
          : nf(Math.max(...vals.filter(v => v != null)), 2)],
        ['Heikoin', m.unit === '%' ? pct(Math.min(...vals.filter(v => v != null)))
          : nf(Math.min(...vals.filter(v => v != null)), 2)],
        ['Viimeisin', (() => { const last = [...vals].reverse().find(v => v != null);
          return last == null ? '—' : (m.unit === '%' ? pct(last) : nf(last, 2)); })()],
      ]));
    });
    body.append(statRow);

  };

  pick.addEventListener('change', paint);
  f.addEventListener('change', paint);
  paint();
  root.append(card);
}

/* ================= vertailut-välilehti ================= */
function renderCompare() {
  const root = document.querySelector('#view-vertailut');
  root.replaceChildren();
  const card = el('div', undefined, 'card');
  const head = el('div', undefined, 'cardhead');
  /* otsikko oikeaan reunaan: tyhjä vasen solu + otsikko */
  const titleRight = el('div', undefined, 'head-right');
  titleRight.append(el('h2', 'Pelaajien monivertailu'));
  head.append(titleRight);
  const pick = el('select');
  pick.multiple = true;
  pick.size = 8;
  pick.id = 'cmpPick';
  playerList.forEach((p, i) => {
    const o = el('option', `#${p.jersey} ${playerFullName(p)}`);
    o.value = p.key;
    if (i < 2) o.selected = true;
    pick.append(o);
  });
  const pickWrap = el('div', undefined, 'pick-wrap');
  pickWrap.append(pick);
  const faces = el('div', undefined, 'faces');
  pickWrap.append(faces);
  head.append(pickWrap);
  card.append(head);

  const paintFaces = () => {
    faces.replaceChildren();
    const chosen = [...pick.selectedOptions].map(o => playerByKey.get(o.value)).filter(Boolean).slice(0, 6);
    chosen.forEach(p => {
      const fig = el('figure', undefined, 'face');
      if (p.photo) { const img = el('img'); img.src = p.photo; img.alt = p.name; img.loading = 'lazy'; fig.append(img); }
      fig.append(el('figcaption', `#${p.jersey}`), el('span', playerFullName(p), 'face-name'));
      fig.title = playerFullName(p);
      faces.append(fig);
    });
    if (!chosen.length) faces.append(el('span', 'Valitse pelaajia', 'note'));
  };

  const metricSel = el('select');
  [['points', 'Pisteet'], ['pm', '+/−'], ['rate', 'm/min'], ['goals', 'Maalit'], ['assists', 'Syötöt'],
   ['shots', 'Laukaukset'], ['passPct', 'Syöttötarkkuus'], ['corsiPct', 'Corsi-%'], ['ice', 'Peliaika']]
    .forEach(([k, t]) => { const o = el('option', t); o.value = k; metricSel.append(o); });
  /* aikaväli: koko kausi tai viimeiset 10 / 5 ottelua */
  const winSel = el('select');
  winSel.id = 'cmpWindow';
  [['kaikki', 'Koko kausi'], ['10', '10 viimeisintä ottelua'], ['5', '5 viimeisintä ottelua']]
    .forEach(([v, t]) => { const o = el('option', t); o.value = v; winSel.append(o); });
  const ctrlRow = el('div', undefined, 'cmp-ctrl');
  ctrlRow.append(el('span', 'Aikaväli', 'ctrl-lab'), winSel, el('span', 'Mittari', 'ctrl-lab'), metricSel);
  /* valinnat kortin alkuun omalle rivilleen */
  card.append(ctrlRow);
  /* rivi 1: pelaajien tunnusluvut taulukkona, ennen kuvia */
  const tableBox = el('div');
  card.append(tableBox);
  /* rivi 2: palkkikuva vasemmalla, tutkakuva oikealla */
  const duo = el('div', undefined, 'cmp-duo');
  const chartCardEl = el('div', undefined, 'chart-card');
  const chartHead = el('div', undefined, 'chart-head');
  chartHead.append(el('h3', 'Valittu mittari'));
  chartHead.append(el('small', '', 'note'));
  const chartBox = el('div');
  chartCardEl.append(chartHead, chartBox);
  const radarCardEl = el('div', undefined, 'chart-card');
  duo.append(chartCardEl, radarCardEl);
  card.append(duo);
  const rinkWrap = el('div');
  rinkWrap.className = 'chart-grid';
  card.append(rinkWrap);

  /* valitun aikavälin ottelut (uusin ensin -järjestyksessä) */
  const winVal = () => {
    const o = [...winSel.options].find(x => x.selected);
    return o ? o.value : 'kaikki';
  };
  const windowGames = () => {
    const v = winVal();
    return v === 'kaikki' ? games : games.slice(0, Number(v));
  };

  /* pelaajan ottelurivit valitulta aikaväliltä: tutka lasketaan suoraan riveistä,
     jotta myös 5v5 CF%, syöttö-% ja laukaus-% ovat mukana */
  const rowsFor = (key, arr) => {
    const out = [];
    arr.forEach(g => (g.players || []).forEach(pl => { if (pl.key === key) out.push(pl); }));
    return out;
  };

  /* pelaajakohtaiset summat valituilta otteluilta */
  const stats = arr => {
    const map = new Map();
    /* kaikilla pelaajilla nollarivi, jotta aikaväli jolla ei pelannut näkyy nollana */
    playerList.forEach(p => map.set(p.key, {n: 0, games: 0, points: 0, pm: 0, goals: 0, assists: 0, shots: 0,
      ice: 0, distance: 0, rate: null, passPct: null, corsiPct: null, _p: 0, _c: 0}));
    arr.forEach(g => (g.players || []).forEach(pl => {
      if (!map.has(pl.key)) return;
      const cur = map.get(pl.key);
      cur.games += 1;
      cur.n = (cur.n || 0) + 1;
      cur.goals += pl.goals || 0;
      cur.assists += pl.assists || 0;
      cur.points += pl.points != null ? pl.points : (pl.goals || 0) + (pl.assists || 0);
      cur.pm += pl.plusminus || 0;
      cur.shots += pl.shots || 0;
      cur.ice += pl.ice || 0;
      cur.distance += pl.distance || 0;
      if (pl.passPct != null) { cur._p += pl.passPct; cur.passPct = cur._p; }
      if (pl.corsiPct != null) { cur._c += pl.corsiPct; cur.corsiPct = cur._c; }
      if (pl.corsiEvPct != null) { cur._e = (cur._e || 0) + pl.corsiEvPct; cur.corsiEvPct = cur._e; }
      map.set(pl.key, cur);
    }));
    map.forEach((v, key) => {
      /* ottelumäärä on aina luku, ei ottelulista */
      v.key = key;
      v.games = v.n || 0;
      v.rate = v.ice ? 60 * v.distance / v.ice : null;
      v.passPct = v.passPct == null ? null : v.passPct / v.games;
      v.corsiPct = v.corsiPct == null ? null : v.corsiPct / v.games;
      v.corsiEvPct = v.corsiEvPct == null ? null : v.corsiEvPct / v.games;
      v.passPct = v.games ? v.passPct : null;
      v.corsiPct = v.games ? v.corsiPct : null;
    });
    return map;
  };

  const paint = () => {
    const keys = [...pick.options].filter(o => o.selected).map(o => o.value).slice(0, 6);
    const chosen = keys.map(k => playerByKey.get(k)).filter(Boolean);
    chartBox.replaceChildren();
    tableBox.replaceChildren();
    rinkWrap.replaceChildren();
    if (!chosen.length) {
      chartBox.append(el('p', 'Valitse vähintään yksi pelaaja.', 'empty'));
      return;
    }
    const metric = metricSel.value;
    const scope = windowGames();
    const m = stats(scope);
    const labels = chosen.map(playerFullName);
    const vals = chosen.map(p => (m.get(p.key) || {})[metric] || 0);
    const max = Math.max(1, ...vals.map(v => v || 0));
    const W = 760, H = 280, L = 46, T = 22, B = 46, R = 20;
    const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart'});
    const w = W - L - R, h = H - T - B, bw = w / chosen.length;
    const mean = avg(vals);
    const fmtV = v => nf(v, Math.abs(v) >= 100 ? 1 : 2);
    vals.forEach((v, i) => {
      const bh = Math.max(2, h * ((v || 0) / max)), x = L + bw * i + bw * 0.2, yy = T + h - bh;
      const color = SERIES[i % SERIES.length];
      svg.append(svgEl('rect', {x, y: yy, width: bw * 0.6, height: bh, rx: 4, fill: color}));
      /* arvo pylvään sisälle, pylvään yläreunaan */
      svg.append(svgEl('text', {x: x + bw * 0.3, y: yy + Math.min(bh - 8, 20), 'text-anchor': 'middle',
        fill: '#0d0d0d', style: 'font-weight:800;font-size:12px'}, fmtV(v)));
      const name = labels[i];
      svg.append(svgEl('text', {x: x + bw * 0.3, y: H - 16, 'text-anchor': 'middle'}, name.length > 14 ? name.slice(0, 13) + '…' : name));
    });
    if (mean != null) {
      const yy = T + h - h * (mean / max);
      svg.append(svgEl('line', {x1: L, y1: yy, x2: L + w, y2: yy, stroke: '#e8e8e8', 'stroke-width': 1.4,
        'stroke-dasharray': '6 4'}));
      svg.append(svgEl('text', {x: L + w, y: yy - 6, 'text-anchor': 'end', fill: '#e8e8e8',
        style: 'font-size:11px'}, `ka. ${nf(mean, 2)}`));
    }
    chartBox.append(svg);
    /* palkkikuvan otsikko: mittarin nimi ja aikaväli */
    chartHead.children[0].textContent = `Palkkikuva: ${metricSel.options[metricSel.selectedIndex].textContent}`;
    chartHead.children[1].textContent = winSel.options[winSel.selectedIndex].textContent;
    chartBox.append(legendLine(chosen.map((p, i) => ({name: playerFullName(p), color: SERIES[i % SERIES.length]}))));

    /* tutkakuva oikeaan sarakkeeseen: valittujen pelaajien profiilit */
    const radarHead = el('div', undefined, 'chart-head');
    radarHead.append(el('h3', 'Tutkaprofiilit'));
    radarHead.append(el('small', winSel.options[winSel.selectedIndex].textContent, 'note'));
    const radarLegend = el('div', undefined, 'legend-line');
    const lgLine = (color, text) => {
      const sp = el('span');
      const line = svgEl('svg', {width: 22, height: 8, viewBox: '0 0 22 8'});
      line.append(svgEl('line', {x1: 0, y1: 4, x2: 22, y2: 4, stroke: color, 'stroke-width': 2.4}));
      sp.append(line, document.createTextNode(' ' + text));
      return sp;
    };
    chosen.forEach((p, i) => radarLegend.append(lgLine(SERIES[i % SERIES.length], p.name)));
    radarCardEl.replaceChildren(radarHead,
      compareRadar(chosen.map((p, i) => ({
        name: playerFullName(p), color: SERIES[i % SERIES.length],
        values: radarFromRows(rowsFor(p.key, scope))}))),
      radarLegend, radarInfoBox());

    const allM = stats(games);
    const col = key => [...allM.values()].map(x => x[key]);
    tableBox.replaceChildren(table(['Pelaaja', 'Ottelut', 'Pisteet', '+/−', 'm/min', 'M', 'S', 'L', 'Syöttö-%', 'Corsi-%'],
      chosen.map(p => {
        const v = m.get(p.key) || {};
        return [playerFullName(p), v.games || 0, rankedNode(v.points || 0, col('points'), v.points || 0),
          rankedNode(signed(v.pm || 0), col('pm'), v.pm || 0),
          rankedNode(nf(v.rate), col('rate'), v.rate),
          rankedNode(v.goals || 0, col('goals'), v.goals || 0),
          rankedNode(v.assists || 0, col('assists'), v.assists || 0),
          rankedNode(v.shots || 0, col('shots'), v.shots || 0),
          rankedNode(pct(v.passPct), col('passPct'), v.passPct),
          rankedNode(pct(v.corsiPct), col('corsiPct'), v.corsiPct)];
      })));

    chosen.slice(0, 3).forEach(p => {
      rinkWrap.append(shotMapCard(p.name, {teamId: TEAM_ID, player: Number(p.id)}));
    });
  };
  pick.addEventListener('change', () => { paintFaces(); paint(); });
  pick.onchange = () => { paintFaces(); paint(); };
  metricSel.addEventListener('change', paint);
  winSel.addEventListener('change', paint);
  paintFaces();
  paint();
  root.append(card);

  const card2 = el('div', undefined, 'card');
  card2.style.marginTop = '14px';
  const head2 = el('div', undefined, 'cardhead');
  head2.append(el('h2', 'Top 5 / Bottom 5'));
  card2.append(head2);
  const pick2 = el('select');
  [['pm', '+/−'], ['points', 'Pisteet'], ['goals', 'Maalit'], ['assists', 'Syötöt'], ['rate', 'm/min'],
   ['shots', 'Laukaukset'], ['distance', 'Luistelumatka'], ['passPct', 'Syöttötarkkuus'], ['corsiPct', 'Corsi-%']]
    .forEach(([k, t]) => { const o = el('option', t); o.value = k; pick2.append(o); });
  head2.append(pick2);
  const grid = el('div', undefined, 'rankgrid');
  card2.append(grid);
  const paint2 = () => {
    grid.replaceChildren();
    const k = pick2.value;
    grid.append(topBottom(playerList.map(p => ({name: `#${p.jersey} ${p.name}`, [k]: p[k]})), k,
      pick2.options[pick2.selectedIndex].textContent, ['pm', 'points', 'goals', 'assists', 'shots'].includes(k)));
  };
  pick2.addEventListener('change', paint2);
  paint2();
  root.append(card2);

  const card3 = el('div', undefined, 'card');
  card3.style.marginTop = '14px';
  card3.append(el('h2', 'Voitot vs. tappiot'));
  const w = games.filter(g => g.won), l = games.filter(g => !g.won);
  card3.append(table(['Tulos', 'Ottelut', 'm/min', 'Kiekonhallinta', 'Hallinta mitattu'],
    [['Voitot', w.length, nf(teamRate(w)), pct(avg(w.map(g => g.possession))), w.filter(g => g.possession != null).length],
     ['Tappiot', l.length, nf(teamRate(l)), pct(avg(l.map(g => g.possession))), l.filter(g => g.possession != null).length]]));
  root.append(card3);
}

function renderSettings() {
  const root = document.querySelector('#view-asetukset');
  root.replaceChildren();
  const card = el('div', undefined, 'card');
  card.append(el('h2', 'Asetukset'));
  card.append(rowsList([
    ['Kausi', DATA.season - 1 + '–' + DATA.season],
    ['Joukkue', 'KalPa'],
    ['Otteluita raportissa', games.length],
    ['Tietolähde', 'liiga.fi julkinen API (v2)'],
    ['Värikoodaus', 'vihreä = Top 5, punainen = Bottom 5'],
    ['Keskiarvoviiva', 'kaikki graafit näyttävät kauden keskiarvon'],
    ['Laukauskartta', 'liiga.fi kaukalokartat: laukauksen sijainti, laukaisija, blokkaaja (API:ssa)'],
  ]));
  card.append(el('p', 'Päivitä raportti: py kalpa_analytiikka.py --avaa. Koko aineisto uudelleen: --paivita-kaikki.', 'note'));
  root.append(card);
}

/* ================= navigointi ================= */
let HASH_STATE = {};
const VIEWS = ['etusivu', 'pelaajat', 'ottelut', 'graafit', 'vertailut', 'asetukset'];
const RENDER = {etusivu: renderHome, pelaajat: renderPlayers, ottelut: renderGames,
  graafit: renderGraphs, vertailut: renderCompare, asetukset: renderSettings};
let lastView = null;

function show() {
  /* osoite kantaa valinnan: #pelaajat?pelaaja=<avain> tai #ottelut?ottelu=<id> */
  const raw = location.hash.slice(1) || 'etusivu';
  const parts = raw.split('?');
  const view = VIEWS.includes(parts[0]) ? parts[0] : 'etusivu';
  const params = new URLSearchParams(parts[1] || '');
  const prevView = lastView ? lastView.split('?')[0] : null;
  if (view !== prevView) HASH_STATE = {};
  delete HASH_STATE.__pending;
  if (params.get('pelaaja')) HASH_STATE.player = params.get('pelaaja');
  if (params.get('ottelu')) HASH_STATE.game = params.get('ottelu');
  VIEWS.forEach(v => { document.querySelector('#view-' + v).hidden = v !== view; });
  document.querySelectorAll('nav a[data-view]').forEach(a => {
    if (a.dataset.view === view) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
  RENDER[view]();
  lastView = raw;
  window.scrollTo({top: 0, behavior: 'instant'});
}

window.addEventListener('hashchange', show);
show();

function rink(points, opts) {
  /* Oikea kaukalogeometria: IIHF/Liiga 60 x 30 m, kulmat pyöristetty (r = 8,5 m).
     Koordinaatit ovat metrejä; liigan kaukalokartta on 0–1000 x 0–500. */
  const LW = 60, LH = 30;                     // kaukalon mitat metreinä
  const S = 11;                               // px per metri
  const MX = 14, MY = 14;                     // marginaali
  const W = LW * S + 2 * MX, H = LH * S + 2 * MY;
  const svg = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, class: 'chart rink', role: 'img'});
  const defs = svgEl('defs');
  const filt = svgEl('filter', {id: 'heat', x: '-40%', y: '-40%', width: '180%', height: '180%'});
  filt.append(svgEl('feGaussianBlur', {stdDeviation: 9}));
  defs.append(filt);
  svg.append(defs);

  const X = m => MX + m * S;                  // kenttäkoordinaatti -> px
  const Y = m => MY + m * S;
  const RED = '#c9302c', BLUE = '#2f6fbf', LINE = '#b9c0c6';

  /* ---------- kaukalon pohja ---------- */
  const cr = 8.5;                             // kulman kaarevuussäde
  const outline = `M${X(cr)} ${Y(0)} H${X(LW - cr)} A${cr * S} ${cr * S} 0 0 1 ${X(LW)} ${Y(cr)} ` +
    `V${Y(LH - cr)} A${cr * S} ${cr * S} 0 0 1 ${X(LW - cr)} ${Y(LH)} H${X(cr)} ` +
    `A${cr * S} ${cr * S} 0 0 1 ${X(0)} ${Y(LH - cr)} V${Y(cr)} A${cr * S} ${cr * S} 0 0 1 ${X(cr)} ${Y(0)} Z`;
  svg.append(svgEl('path', {d: outline, fill: '#f7f8fa', stroke: LINE, 'stroke-width': 2}));

  /* maaliviivat 4 m päätyrajasta, siniviivat 22,86 m päädystä */
  const goalL = 4, goalR = LW - 4, blueL = 22.86, blueR = LW - 22.86;

  /* ---------- värjätty alue: tolpat → b-pisteet → siniviiva ---------- */
  const posts = [LH / 2 - 3.66, LH / 2 + 3.66]; // maalivahdin alueen ylä- ja alakulmat
  const foY = [6.05, LH - 6.05];               // b-pisteiden etäisyys laidasta 6,05 m
  const foL = 17.23, foR = LW - 17.23;         // b-pisteet 17,23 m päädystä (= 6,77 m siniviivasta)
  [0, 1].forEach(side => {
    const gl = side === 0 ? goalL : goalR;
    const fx = side === 0 ? foL : foR;
    const bl = side === 0 ? blueL : blueR;
    /* maalivahdin alueen kulmat → lähimmät B-pisteet */
    posts.forEach(py => {
      const near = py < LH / 2 ? foY[0] : foY[1];
      const creaseX = gl + (side === 0 ? 1 : -1) * 1.22;
      svg.append(svgEl('line', {x1: X(creaseX), y1: Y(py), x2: X(fx), y2: Y(near),
        stroke: RED, 'stroke-width': 1.5, opacity: '.85'}));
    });
    /* b-pisteet → siniviiva kohtisuoraan */
    foY.forEach(fy => svg.append(svgEl('line', {x1: X(fx), y1: Y(fy), x2: X(bl), y2: Y(fy),
      stroke: RED, 'stroke-width': 1.5, opacity: '.85'})));
    /* täytetty sektori tolppien ja b-pisteiden rajaamana */
    svg.append(svgEl('path', {
      d: `M${X(gl + (side === 0 ? 1 : -1) * 1.22)} ${Y(posts[0])} L${X(fx)} ${Y(foY[0])} L${X(fx)} ${Y(foY[1])} L${X(gl + (side === 0 ? 1 : -1) * 1.22)} ${Y(posts[1])} Z`,
      fill: 'rgba(255,210,30,.18)', stroke: 'none'}));
    /* sektorin jatko b-pisteiltä siniviivalle */
    svg.append(svgEl('path', {
      d: `M${X(fx)} ${Y(foY[0])} L${X(bl)} ${Y(foY[0])} L${X(bl)} ${Y(foY[1])} L${X(fx)} ${Y(foY[1])} Z`,
      fill: 'rgba(255,210,30,.10)', stroke: 'none'}));
  });

  /* ---------- kenttäviivat ---------- */
  svg.append(svgEl('line', {x1: X(LW / 2), y1: Y(0), x2: X(LW / 2), y2: Y(LH),
    stroke: RED, 'stroke-width': 2.5}));
  [blueL, blueR].forEach(bx => svg.append(svgEl('line', {x1: X(bx), y1: Y(0), x2: X(bx), y2: Y(LH),
    stroke: BLUE, 'stroke-width': 2})));
  [goalL, goalR].forEach(gx => svg.append(svgEl('line', {x1: X(gx), y1: Y(LH / 2 - 3), x2: X(gx),
    y2: Y(LH / 2 + 3), stroke: RED, 'stroke-width': 1.6})));

  /* b-pisteiden väliset katkoviivat */
  foY.forEach(fy => svg.append(svgEl('line', {x1: X(foL), y1: Y(fy), x2: X(foR), y2: Y(fy),
    stroke: RED, 'stroke-width': 1.1, 'stroke-dasharray': '6 6', opacity: '.5'})));

  /* ---------- aloitusympyrät ja -pisteet ---------- */
  const foCircles = [[LW / 2, LH / 2, 4.5], [foL, foY[0], 4.5], [foR, foY[0], 4.5],
                     [foL, foY[1], 4.5], [foR, foY[1], 4.5]];
  foCircles.forEach(([cx, cy, r]) => {
    svg.append(svgEl('circle', {cx: X(cx), cy: Y(cy), r: r * S, fill: 'none', stroke: BLUE,
      'stroke-width': 1.4, opacity: '.75'}));
  });
  [[LW / 2, LH / 2], [foL, foY[0]], [foR, foY[0]], [foL, foY[1]], [foR, foY[1]]].forEach(([cx, cy]) =>
    svg.append(svgEl('circle', {cx: X(cx), cy: Y(cy), r: 2.4, fill: RED})));

  /* ---------- maalialueet ja maalit ---------- */
  [0, 1].forEach(side => {
    const gl = side === 0 ? goalL : goalR;
    const dir = side === 0 ? 1 : -1;           // maalialue kentälle päin
    const depth = 1.22, half = 3.66;           // syvyys 1,22 m, puolileveys 3,66 m
    svg.append(svgEl('path', {
      d: `M${X(gl)} ${Y(LH / 2 - half)} H${X(gl + dir * depth)} V${Y(LH / 2 + half)} H${X(gl)}`,
      fill: 'rgba(47,111,191,.12)', stroke: BLUE, 'stroke-width': 1.4}));
    /* maali tolppineen */
    svg.append(svgEl('path', {
      d: `M${X(gl)} ${Y(LH / 2 - 0.9)} H${X(gl + dir * 1.2)} V${Y(LH / 2 + 0.9)} H${X(gl)}`,
      fill: 'rgba(201,48,44,.15)', stroke: RED, 'stroke-width': 1.6}));
  });

  /* ---------- laukaukset ---------- */
  const pad = MX, w = LW * S, h = LH * S;
  /* tyyppisuodatin: näytä vain valitut laukauslajit */
  const kinds = (opts && opts.kinds) || null;
  const keep = p => {
    if (!kinds) return true;
    const k = p.goal ? 'goal' : (p.blocked ? 'blocked' : (p.saved ? 'saved' : 'missed'));
    return kinds.includes(k);
  };
  const pts = (points || []).filter(p => p && Number.isFinite(p.x) && Number.isFinite(p.y) && keep(p));
  if (!pts.length) {
    svg.append(svgEl('text', {x: W / 2, y: H / 2, 'text-anchor': 'middle', fill: '#8b9298'},
      'Ei laukauksia valitulla jaksolla.'));
    return svg;
  }
  const showHeat = !(opts && opts.noHeat);
  if (showHeat) {
    const GX = 26, GY = 13, cells = new Map();
    pts.forEach(p => {
      const gx = Math.min(GX - 1, Math.floor(p.x / RINK.w * GX));
      const gy = Math.min(GY - 1, Math.floor(p.y / RINK.h * GY));
      const k = gx + ':' + gy;
      const c = cells.get(k) || {gx, gy, n: 0};
      c.n += 1;
      cells.set(k, c);
    });
    const maxCell = Math.max(...[...cells.values()].map(c => c.n), 1);
    const cw = w / GX, ch = h / GY;
    [...cells.values()].forEach(c => {
      const t = c.n / maxCell;
      const hue = 210 - 210 * t;
      svg.append(svgEl('rect', {x: pad + c.gx * cw, y: pad + c.gy * ch, width: cw, height: ch,
        fill: `hsla(${hue},95%,52%,${(0.12 + 0.55 * t).toFixed(3)})`, filter: 'url(#heat)'}));
    });
  }
  /* pisteet: maali = kultainen, torjuttu = vihreä reunus,
     blokattu = sininen reunus, ohilaukaus = valkoinen reunus.
     YV-laukaukset merkitään keltaisella korostusrenkaalla. */
  const RING = {saved: '#22c55e', blocked: '#3b82f6', missed: '#ffffff'};
  pts.forEach(p => {
    const cx = X(p.x / RINK.w * LW), cy = Y(p.y / RINK.h * LH);
    const pp = p.sit === 'PowerplayShot';
    if (pp) {
      /* ylivoimakorostus: kultainen hehkurengas pisteen alla */
      svg.append(svgEl('circle', {cx, cy, r: 8.5, fill: 'rgba(255,210,30,.22)',
        stroke: '#ffd21e', 'stroke-width': 1.6}));
    }
    if (p.goal) {
      svg.append(svgEl('circle', {cx, cy, r: 5, fill: '#ffd21e', stroke: '#15181a', 'stroke-width': 1.6}));
      if (pp) svg.append(svgEl('circle', {cx, cy, r: 6.4, fill: 'none', stroke: '#ffd21e', 'stroke-width': 1.2, 'stroke-dasharray': '2 2'}));
      return;
    }
    const kind = p.blocked ? 'blocked' : (p.saved ? 'saved' : 'missed');
    svg.append(svgEl('circle', {cx, cy, r: 3.2, fill: 'rgba(13,13,13,.55)',
      stroke: RING[kind], 'stroke-width': 1.8}));
  });
  return svg;
}

/* suodattaa oikean kaukalodatan ottelulistan ja pelaajan/teaman mukaan */
function shotsOf(arr, opts) {
  const o = opts || {};
  const side = o.teamId == null ? null : String(o.teamId);
  const out = [];
  arr.forEach(g => (g.shots_xy || []).forEach(s => {
    if (side && String(s.team) !== side) return;
    if (o.player != null && Number(s.s) !== Number(o.player) && Number(s.b) !== Number(o.player)) return;
    out.push({x: s.x, y: s.y, goal: s.e === 'GOAL', saved: s.e === 'GOALIE_BLOCKED' || s.e === 'PLAYER_BLOCKED',
      blocked: s.e === 'PLAYER_BLOCKED', missed: s.e === 'MISSED', period: s.p, time: s.t, xg: s.x_g,
      shooter: s.s, blocker: s.b, sit: s.sit || ''});
  }));
  return out;
}
"""


def report(games, season, standing):
    title = f"{TEAM_NAME} · {season - 1}–{season}"
    source = (f"https://liiga.fi/fi/ohjelma?kausi={season - 1}-{season}&amp;sarja=runkosarja"
              "&amp;joukkue=kalpa&amp;nakyma=ottelut&amp;rajaus=kausi")
    timestamp = helsinki(datetime.now(timezone.utc).isoformat()).strftime("%d.%m.%Y %H:%M")
    data = json.dumps(payload(games, season, standing), ensure_ascii=False, allow_nan=False)
    data = data.replace("</", "<\\/")
    logo = standing.get("logo") or ""
    logo_html = f'<img src="{escape(logo)}" alt="{TEAM_NAME}">' if logo else ""
    nav = "".join(
        f'<a href="#{key}" data-view="{key}">{text}</a>'
        for key, text in (("etusivu", "Etusivu"), ("pelaajat", "Pelaajat"), ("ottelut", "Ottelut"),
                          ("graafit", "Graafit"), ("vertailut", "Vertailut"), ("asetukset", "Asetukset")))
    sections = "".join(f'<section id="view-{key}"{" hidden" if key != "etusivu" else ""}></section>'
                       for key in ("etusivu", "pelaajat", "ottelut", "graafit", "vertailut", "asetukset"))
    return f"""<!doctype html>
<html lang="fi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} | Analytiikka</title><style>{CSS}</style></head>
<body><div class="shell">
<header class="topbar">
  <div class="brand">{logo_html}<div><h1>{TEAM_NAME}</h1><p>Analytiikka {season - 1}–{season}</p></div></div>
  <nav aria-label="Näkymät">{nav}<span class="season">{season - 1}–{season}</span></nav>
</header>
<main>{sections}
<footer>
  <p>m/min = kokonaismatka jaettuna saman aineiston peliaikaminuuteilla. Kiekonhallinta on osuus joukkueiden yhteenlasketusta hallinta-ajasta. M = maalit, S = syötöt, L = laukaukset. Värikoodaus: vihreä = Top 5, punainen = Bottom 5; tasatulokset rajalla jätetään neutraaleiksi. Raportti luotu {timestamp} Suomen aikaa.</p>
</footer>
</main></div>
<script type="application/json" id="data">{data}</script><script>{SCRIPT}</script></body></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kausi", type=int, default=2027, help="kauden päättymisvuosi, oletus 2027")
    parser.add_argument("--tuloste", type=Path, default=Path("KalPa_raportti.html"))
    parser.add_argument("--cache", type=Path, default=Path(".kalpa_cache"))
    parser.add_argument("--paivita-kaikki", action="store_true", help="hae myös aiempien otteluiden tilastot uudelleen")
    parser.add_argument("--avaa", action="store_true", help="avaa valmis raportti selaimessa")
    args = parser.parse_args()
    client = Liiga(args.cache / str(args.kausi))
    try:
        games = collect(client, args.kausi, args.paivita_kaikki)
        standing = standings_row(client, args.kausi)
        atomic_write(args.tuloste, report(games, args.kausi, standing).encode("utf-8"))
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Haku epäonnistui: {exc}\n")
    # ristiintarkistus: kaukalokarttojen maalit vs. tilastorajapinnan maalit
    for g in games:
        kp = sum(1 for sh in g.get("shotmap") or []
                 if sh.get("event") == "GOAL" and int(sh.get("team") or 0) == int(g.get("team_id") or 0))
        if g.get("shotmap") and kp != (g.get("team") or {}).get("goals"):
            print(f"VAROITUS {g['date']:%d.%m.%Y}: kaukalokartalla {kp} maalia, "
                  f"tilastoissa {(g.get('team') or {}).get('goals')} – tarkista data")
    print(f"Valmis: {args.tuloste.resolve()}")
    if args.avaa:
        webbrowser.open(args.tuloste.resolve().as_uri())


if __name__ == "__main__":
    main()


if __name__ == "__main__":
    main()
