#!/usr/bin/env python3
"""
Production 2026-27 College Basketball Ranking & Daily Updater Pipeline
----------------------------------------------------------------------
Run this script any day during the 2026-27 season:
    python3 update_2027_season.py

Data sources:
1. Primary: barttorvik.com/2027_super_sked.json & 2027_team_results.json
2. Automated GitHub Actions Fallback: ESPN public NCAA Men's Basketball API
   (site.api.espn.com) backfills completed game box scores & team W-L records
   directly into 2027_super_sked.json & 2027_team_results.json whenever
   CloudFront blocks data-center runner IPs.
3. Vegas Closing & Live Spreads: Syncs DraftKings/Vegas spreads from ESPN's
   public pickcenter endpoint into vegas_lines_2027.json for ATS tracking.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kenpom_engine import DATA_DIR, PRODUCTION_CONFIG, load_season_games


def _norm_team(s: str) -> str:
    s = s.lower().replace("é", "e").replace("&", "and").replace("-", " ").replace(".", "")
    s = re.sub(r"\bstate\b", "st", s)
    s = re.sub(r"\bsaint\b", "st", s)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return " ".join(s.split())


# Complete 1-to-1 alias map for the 20 D-I teams whose ESPN display/location names differ from Bart Torvik
_ESPN_TO_TORVIK_ALIASES = {
    _norm_team("App State"): "Appalachian St.",
    _norm_team("California Baptist"): "Cal Baptist",
    _norm_team("CA Baptist"): "Cal Baptist",
    _norm_team("Grambling"): "Grambling St.",
    _norm_team("Kansas City"): "UMKC",
    _norm_team("LSU New Orleans"): "New Orleans",
    _norm_team("LSU N Orleans"): "New Orleans",
    _norm_team("McNeese"): "McNeese St.",
    _norm_team("Miami"): "Miami FL",
    _norm_team("Nicholls"): "Nicholls St.",
    _norm_team("Ole Miss"): "Mississippi",
    _norm_team("Omaha"): "Nebraska Omaha",
    _norm_team("SE Louisiana"): "Southeastern Louisiana",
    _norm_team("Sam Houston"): "Sam Houston St.",
    _norm_team("Seattle U"): "Seattle",
    _norm_team("South Carolina Upstate"): "USC Upstate",
    _norm_team("SC Upstate"): "USC Upstate",
    _norm_team("Texas A&M-Corpus Christi"): "Texas A&M Corpus Chris",
    _norm_team("Texas A&M-CC"): "Texas A&M Corpus Chris",
    _norm_team("UAlbany"): "Albany",
    _norm_team("UConn"): "Connecticut",
    _norm_team("UIC"): "Illinois Chicago",
    _norm_team("UL Monroe"): "Louisiana Monroe",
    _norm_team("UT Martin"): "Tennessee Martin",
}


def _espn_name_set(team_obj: dict) -> set[str]:
    names = {
        _norm_team(team_obj.get(k, ""))
        for k in ("location", "shortDisplayName", "abbreviation", "displayName")
        if team_obj.get(k)
    }
    for n in list(names):
        if n in _ESPN_TO_TORVIK_ALIASES:
            names.add(_norm_team(_ESPN_TO_TORVIK_ALIASES[n]))
    return names


def _match_espn_to_torvik(team_obj: dict, d1_norm_map: dict[str, str]):
    for k in ("location", "shortDisplayName", "displayName", "abbreviation"):
        val = _norm_team(team_obj.get(k, ""))
        if val in d1_norm_map:
            return d1_norm_map[val]
    return None


def sync_new_espn_games():
    """Append newly scheduled D-I games (e.g. MTE / tournament bracket pairings) from ESPN into 2027_super_sked.json."""
    sked_path = DATA_DIR / "2027_super_sked.json"
    teams_path = DATA_DIR / "2027_team_results.json"
    sked = json.loads(sked_path.read_text())
    teams = json.loads(teams_path.read_text())

    d1_norm_map = {_norm_team(r[1]): r[1] for r in teams}
    d1_norm_map.update(_ESPN_TO_TORVIK_ALIASES)

    existing = set()
    for g in sked:
        if g[6] == 99:
            continue
        try:
            dt = datetime.strptime(str(g[1]), "%m/%d/%y").date()
        except ValueError:
            continue
        existing.add((dt, frozenset((str(g[8]), str(g[14])))))

    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    window_dates = [today_et + timedelta(days=offset) for offset in range(-5, 4)]

    added = 0
    for dt in window_dates:
        ymd = dt.strftime("%Y%m%d")
        sb_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={ymd}&groups=50&limit=300"
        try:
            req = urllib.request.Request(sb_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            sb_data = json.loads(urllib.request.urlopen(req, timeout=15).read())
        except Exception as e:
            print(f"  ! ESPN schedule sync failed for {ymd}: {e}")
            continue

        for ev in sb_data.get("events", []):
            st_name = ev.get("status", {}).get("type", {}).get("name", "")
            if st_name in ("STATUS_POSTPONED", "STATUS_CANCELED"):
                continue
            comp = ev["competitions"][0]
            c0, c1 = comp["competitors"][0], comp["competitors"][1]
            away_c = c0 if c0.get("homeAway") == "away" else c1
            home_c = c1 if c0.get("homeAway") == "away" else c0

            t1 = _match_espn_to_torvik(away_c["team"], d1_norm_map)
            t2 = _match_espn_to_torvik(home_c["team"], d1_norm_map)
            if not t1 or not t2 or t1 == t2:
                continue

            pair = frozenset((t1, t2))
            if any((dt + timedelta(days=d), pair) in existing for d in (-1, 0, 1)):
                continue

            row = [None] * 55
            row[0] = f"{t1}{t2}{dt.strftime('%m-%d')}"
            row[1] = f"{dt.month}/{dt.day}/{str(dt.year)[-2:]}"
            row[4] = ""
            row[6] = 0
            row[7] = 1 if comp.get("neutralSite", False) else 0
            row[8] = t1
            row[14] = t2
            row[24] = ""
            row[25] = 0.0
            row[50] = ""
            sked.append(row)
            existing.add((dt, pair))
            added += 1

    if added > 0:
        sked_path.write_text(json.dumps(sked))
        print(f"✓ Added {added} newly scheduled D-I games (MTE/tournament pairings) via ESPN API.")
    else:
        print("✓ ESPN schedule check complete (no missing D-I matchups in window).")


def _parse_made_att(val: str):
    if "-" in str(val):
        a, b = str(val).split("-", 1)
        return float(a or 0), float(b or 0)
    return 0.0, 0.0


def _extract_espn_team_box(stats_list, score_pts: float):
    smap = {s.get("name", ""): s.get("displayValue", "0") for s in stats_list}
    fgm, fga = _parse_made_att(smap.get("fieldGoalsMade-fieldGoalsAttempted", "0-0"))
    tpm, tpa = _parse_made_att(smap.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted", "0-0"))
    ftm, fta = _parse_made_att(smap.get("freeThrowsMade-freeThrowsAttempted", "0-0"))
    orb = float(smap.get("offensiveRebounds", 0) or 0)
    drb = float(smap.get("defensiveRebounds", 0) or 0)
    reb = float(smap.get("totalRebounds", orb + drb) or (orb + drb))
    ast = float(smap.get("assists", 0) or 0)
    stl = float(smap.get("steals", 0) or 0)
    blk = float(smap.get("blocks", 0) or 0)
    tov = float(smap.get("totalTurnovers", smap.get("turnovers", 0)) or 0)
    pf = float(smap.get("fouls", 0) or 0)
    return [fgm, fga, tpm, tpa, ftm, fta, orb, drb, reb, ast, stl, blk, tov, pf, float(score_pts)]


def backfill_from_espn():
    """Backfill any newly completed games up through today using ESPN's public scoreboard & boxscore API."""
    sked_path = DATA_DIR / "2027_super_sked.json"
    teams_path = DATA_DIR / "2027_team_results.json"
    sked = json.loads(sked_path.read_text())
    teams = json.loads(teams_path.read_text())

    today_et = datetime.now(ZoneInfo("America/New_York")).date()

    pending_by_date = {}
    for idx, g in enumerate(sked):
        if g[6] == 99:
            continue
        if isinstance(g[50], list) and len(g[50]) >= 35:
            continue
        try:
            dt = datetime.strptime(str(g[1]), "%m/%d/%y").date()
        except ValueError:
            continue
        if dt <= today_et:
            pending_by_date.setdefault(dt, []).append(idx)

    updated_games = 0
    for dt, game_indices in sorted(pending_by_date.items()):
        ymd = dt.strftime("%Y%m%d")
        sb_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={ymd}&groups=50&limit=300"
        try:
            req = urllib.request.Request(sb_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            sb_data = json.loads(urllib.request.urlopen(req, timeout=15).read())
        except Exception as e:
            print(f"  ! ESPN scoreboard fetch failed for {ymd}: {e}")
            continue

        espn_events = []
        for ev in sb_data.get("events", []):
            if not ev.get("status", {}).get("type", {}).get("completed", False):
                continue
            comp = ev["competitions"][0]
            c0, c1 = comp["competitors"][0], comp["competitors"][1]
            n0 = _espn_name_set(c0["team"])
            n1 = _espn_name_set(c1["team"])
            ot_periods = max(0, int(ev.get("status", {}).get("period", 2) or 2) - 2)
            player_mins = 200.0 + 25.0 * ot_periods
            espn_events.append((ev["id"], n0, n1, c0, c1, player_mins, ot_periods))

        if not espn_events:
            continue

        for idx in game_indices:
            g = sked[idx]
            t1_raw, t2_raw = str(g[8]), str(g[14])
            t1_n, t2_n = _norm_team(t1_raw), _norm_team(t2_raw)

            matches = [e for e in espn_events if (t1_n in e[1] and t2_n in e[2]) or (t1_n in e[2] and t2_n in e[1])]
            if not matches:
                matches = [e for e in espn_events if t1_n in e[1] or t1_n in e[2] or t2_n in e[1] or t2_n in e[2]]
            if not matches:
                continue

            ev_id, n0, n1, c0, c1, player_mins, ot_periods = matches[0]
            if t1_n in n0 or t2_n in n1:
                comp1, comp2 = c0, c1
            elif t1_n in n1 or t2_n in n0:
                comp1, comp2 = c1, c0
            else:
                comp1, comp2 = (c0, c1) if c0.get("homeAway") == "away" else (c1, c0)

            id1 = str(comp1["team"]["id"])
            id2 = str(comp2["team"]["id"])
            pts1 = float(comp1.get("score", 0) or 0)
            pts2 = float(comp2.get("score", 0) or 0)
            if pts1 <= 0 and pts2 <= 0:
                continue

            sum_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary?event={ev_id}"
            try:
                sreq = urllib.request.Request(sum_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
                sum_data = json.loads(urllib.request.urlopen(sreq, timeout=15).read())
            except Exception:
                continue

            bteams = sum_data.get("boxscore", {}).get("teams", [])
            if len(bteams) < 2:
                continue

            bmap = {str(bt.get("team", {}).get("id", "")): bt.get("statistics", []) for bt in bteams}
            if id1 not in bmap or id2 not in bmap:
                continue

            stats1 = _extract_espn_team_box(bmap[id1], pts1)
            stats2 = _extract_espn_team_box(bmap[id2], pts2)
            if stats1[1] <= 0 or stats2[1] <= 0:
                continue

            poss1 = stats1[1] - stats1[6] + stats1[12] + 0.475 * stats1[5]
            poss2 = stats2[1] - stats2[6] + stats2[12] + 0.475 * stats2[5]
            poss = round(0.5 * (poss1 + poss2), 4)

            winner = t1_raw if pts1 > pts2 else t2_raw
            loser = t2_raw if pts1 > pts2 else t1_raw
            hi_pts, lo_pts = int(max(pts1, pts2)), int(min(pts1, pts2))
            ot_suffix = f" ({ot_periods}OT)" if ot_periods > 1 else (" (OT)" if ot_periods == 1 else "")

            box_arr = (
                [str(g[1]), player_mins, t1_raw, t2_raw]
                + stats1
                + stats2
                + [poss, "", winner, loser]
            )
            g[24] = f"{winner}, {hi_pts}-{lo_pts}{ot_suffix}"
            g[25] = poss
            g[50] = box_arr
            updated_games += 1

    if updated_games > 0:
        wl = {r[1]: [0, 0] for r in teams}
        for g in sked:
            if isinstance(g[50], list) and len(g[50]) >= 35:
                t1, t2 = g[8], g[14]
                p1, p2 = float(g[50][18]), float(g[50][33])
                if t1 in wl:
                    wl[t1][0 if p1 > p2 else 1] += 1
                if t2 in wl:
                    wl[t2][0 if p2 > p1 else 1] += 1
        for r in teams:
            if r[1] in wl:
                r[3] = f"{wl[r[1]][0]}-{wl[r[1]][1]}"

        sked_path.write_text(json.dumps(sked))
        teams_path.write_text(json.dumps(teams))
        print(f"✓ Backfilled {updated_games} completed games & updated W-L records via ESPN API.")
    else:
        print("✓ ESPN API check complete (all completed games through today are already recorded).")


def sync_vegas_spreads():
    """Sync DraftKings/Vegas spreads from ESPN pickcenter for recent and upcoming games."""
    vegas_path = DATA_DIR / "vegas_lines_2027.json"
    vegas_map = json.loads(vegas_path.read_text()) if vegas_path.exists() else {}
    sked = json.loads((DATA_DIR / "2027_super_sked.json").read_text())

    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    # Sync window: past 3 days + next 2 days
    window_dates = [today_et + timedelta(days=offset) for offset in range(-3, 3)]

    all_events = []
    for dt in window_dates:
        ymd = dt.strftime("%Y%m%d")
        d_iso = dt.strftime("%Y-%m-%d")
        u = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={ymd}&groups=50&limit=300"
        try:
            sb = json.loads(urllib.request.urlopen(u, timeout=15).read())
            for ev in sb.get("events", []):
                comp = ev["competitions"][0]
                c0, c1 = comp["competitors"][0], comp["competitors"][1]
                home_c = c0 if c0.get("homeAway") == "home" else c1
                away_c = c1 if c0.get("homeAway") == "home" else c0
                hn = _espn_name_set(home_c["team"])
                an = _espn_name_set(away_c["team"])
                all_events.append((d_iso, ev["id"], an, hn))
        except Exception:
            continue

    def _fetch_ev_odds(item):
        d_iso, ev_id, an, hn = item
        try:
            u = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary?event={ev_id}"
            d = json.loads(urllib.request.urlopen(u, timeout=10).read())
            pc = d.get("pickcenter", [])
            if pc and pc[0].get("spread") is not None:
                p0 = pc[0]
                return {
                    "date": d_iso,
                    "away_names": list(an),
                    "home_names": list(hn),
                    "details": p0.get("details", ""),
                    "spread": float(p0["spread"]),
                    "overUnder": float(p0["overUnder"]) if p0.get("overUnder") is not None else None,
                    "away_fav": bool(p0.get("awayTeamOdds", {}).get("favorite", False)),
                    "home_fav": bool(p0.get("homeTeamOdds", {}).get("favorite", False)),
                }
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=20) as ex:
        odds_list = [r for r in ex.map(_fetch_ev_odds, all_events) if r]

    target_isos = {dt.strftime("%Y-%m-%d") for dt in window_dates}
    added = 0
    for g in sked:
        if g[6] == 99:
            continue
        try:
            d_iso = datetime.strptime(str(g[1]), "%m/%d/%y").strftime("%Y-%m-%d")
        except ValueError:
            continue
        if d_iso not in target_isos:
            continue
        t1, t2 = str(g[8]), str(g[14])
        v_key = f"{d_iso}|{t1}|{t2}"
        # Once a game's Vegas spread is locked on or before game day, preserve the published morning line
        if d_iso <= today_et.strftime("%Y-%m-%d") and v_key in vegas_map:
            continue
        t1_n, t2_n = _norm_team(t1), _norm_team(t2)
        day_odds = [o for o in odds_list if o["date"] == d_iso]
        hit = [o for o in day_odds if (t1_n in o["away_names"] and t2_n in o["home_names"]) or (t1_n in o["home_names"] and t2_n in o["away_names"])]
        if not hit:
            hit = [o for o in day_odds if t1_n in o["away_names"] or t2_n in o["home_names"] or t1_n in o["home_names"] or t2_n in o["away_names"]]
        if hit:
            o = hit[0]
            abs_spr = abs(o["spread"])
            t2_is_espn_home = (t2_n in o["home_names"]) or (t1_n in o["away_names"])
            if o["home_fav"]:
                v_fav = t2 if t2_is_espn_home else t1
            elif o["away_fav"]:
                v_fav = t1 if t2_is_espn_home else t2
            else:
                v_fav = t2 if o["spread"] <= 0 else t1
            vegas_map[v_key] = {
                "fav": v_fav,
                "spread": abs_spr,
                "details": o["details"],
                "ou": o["overUnder"],
            }
            added += 1

    vegas_path.write_text(json.dumps(vegas_map, separators=(",", ":")))
    print(f"✓ Synced Vegas spreads ({len(vegas_map)} total games cached).")


def fetch_latest_2027_data():
    """Download latest 2026-27 schedule/box scores from Bart Torvik, with automatic ESPN API fallback."""
    urls = [
        ("https://barttorvik.com/2027_super_sked.json", DATA_DIR / "2027_super_sked.json"),
        ("https://barttorvik.com/2027_team_results.json", DATA_DIR / "2027_team_results.json"),
    ]
    headers = {
        "User-Agent": "HodgesIndex/1.0 (+https://ethanlhodges.github.io/hodges-index/)",
        "Accept": "application/json",
    }
    try:
        for url, dest in urls:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
                if len(data) > 1000:
                    dest.write_bytes(data)
        print("✓ Downloaded latest 2026-27 game logs & team records from Bart Torvik.")
    except Exception as exc:
        print(f"! Notice: Bart Torvik returned ({exc}); running ESPN schedule & boxscore sync...")

    sync_new_espn_games()
    backfill_from_espn()
    sync_vegas_spreads()


if __name__ == "__main__":
    fetch_latest_2027_data()
    meta_27, games_27 = load_season_games(2027)
    avg_games = (2.0 * len(games_27)) / max(1, len(meta_27))
    auto_prior_w = max(
        0.0,
        PRODUCTION_CONFIG["prior_max_weight"]
        * (1.0 - avg_games / PRODUCTION_CONFIG["prior_fadeout_games"]),
    )
    print(f"✓ Season Status: {len(games_27):,} D-I games completed ({avg_games:.1f} avg games/team).")
    print(f"✓ Dynamic Preseason Prior Weight: w_prior = {auto_prior_w:.2f} (fades to 0.0 at 14.0 games/team).")
    subprocess.run([sys.executable, str(DATA_DIR / "build_digestible_site.py")], check=True)
    subprocess.run([sys.executable, str(DATA_DIR / "render_site.py")], check=True)
    print("✓ Rebuilt live rankings site & daily slate projections!")
