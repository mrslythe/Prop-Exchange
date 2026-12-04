"""DOUBLE DOWN: two NBA 2-leg parlays a day, built from two simple rules.

PRA parlay ("top usage vs a bad defense")
  1. Each team's top-usage player today (usage % from this season's box scores: shots, free-throw
     trips and turnovers per minute on the floor; 8+ games, 20+ minutes a game, not injured).
  2. Tonight's opponent must be bottom 5 in the league at guarding his position (most points +
     rebounds + assists allowed per game to guards, forwards or centers).
  3. The alt PRA line: the highest line he cleared in 90%+ of his games this season AND 90%+ of
     his games against bottom-5 defenses at his position (3+ such games).
  The two best qualifiers (highest of the lower of those two hit rates) make the parlay.

1+ three parlay ("3-point leader vs a bad 3-point defense")
  1. Each team's leader in 3-pointers made per game (8+ games, not injured).
  2. Tonight's opponent must be bottom 10 in 3-pointers allowed per game.
  3. The bet: 1+ made three. His season hit rate and his hit rate against bottom-10 3-point
     defenses (3+ games) must both beat the sportsbook's implied chance of 1+ three.
  The two biggest edges make the parlay.

No price cap: these legs are near-locks and are usually priced -1000 or shorter, so the parlays pay
very little. Set MAX_FAV to skip legs shorter than a given price.

Prices: 1+ three uses the real over-0.5 price when the books post it; otherwise, and for every alt
PRA line (we only scrape main lines), the price is an estimate from the player's main line (normal
curve for PRA, Poisson for threes) plus a typical 4.5% bookmaker cut. Estimates are marked "est."
"""
import math

from penalty import american_odds

OUT = {"Out", "Injured Reserve", "Doubtful", "Suspension"}
MIN_GAMES, MIN_MPG = 8, 20
HIT = 0.90          # PRA: season and matchup hit rates must both be at least this
MATCH_MIN = 3       # games vs the bad defenses needed to judge the matchup hit rate
CUT = 1.045         # typical bookmaker overround for an estimated price
MAX_FAV = None      # no price cap (the user removed the -1000 cap Dec 4 2026); a number N skips legs shorter than -N
POS = {"G": "guards", "F": "forwards", "C": "centers"}


def _phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def _phi_inv(p):
    lo, hi = -6.0, 6.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if _phi(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _implied(odds):
    o = str(odds or "").strip().lower()
    if o in ("even", "ev", "+100", "100"):
        return 0.5
    try:
        v = float(o.replace("+", ""))
    except ValueError:
        return None
    if not v:
        return None
    return -v / (-v + 100) if v < 0 else 100 / (v + 100)


def _dec(odds):
    p = _implied(odds)
    return round(1 / p, 3) if p else None


def _no_vig(prop):
    o = _implied((prop.get("over") or {}).get("odds"))
    u = _implied((prop.get("under") or {}).get("odds"))
    if o and u:
        return o / (o + u)
    return o / CUT if o else (1 - u / CUT if u else None)


def _est_price(p):
    """A book price for a true chance p: add the cut, cap at 98% implied."""
    imp = min(0.98, max(0.02, p * CUT))
    return american_odds(1 / imp), round(1 / imp, 3), imp


def _rate(vals, line):
    return sum(1 for v in vals if v > line), len(vals)


def _poisson_over(lam, line):
    k = math.floor(line)
    cdf = sum(math.exp(-lam) * lam ** i / math.factorial(i) for i in range(k + 1))
    return 1 - cdf


def _lambda_for(line, q):
    lo, hi = 0.01, 15.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _poisson_over(mid, line) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _too_short(dec):
    """True when there is no price, or a cap is set and the leg is shorter than -MAX_FAV."""
    if not dec:
        return True
    return MAX_FAV is not None and dec < 1 + 100 / MAX_FAV


def build(games, extra):
    nbx = (extra or {}).get("nbx")
    if not nbx:
        return []
    names = extra.get("names") or {}
    threes = extra.get("threes") or {}
    injuries = extra.get("injuries") or {}
    board_props = {}  # pid -> {stat: prop} from today's board
    for g in games:
        if g.get("league") != "NBA":
            continue
        for pl in g.get("players", []):
            if pl.get("pid"):
                board_props[str(pl["pid"])] = {x["stat"]: x for x in pl.get("props", [])}
    three_def = nbx.threes_allowed()
    pra_rank_cache = {}

    def ok_player(pid, team):
        if (injuries.get(str(pid)) or {}).get("status") in OUT:
            return None
        rows = nbx.season_rows(pid, team)
        if len(rows) < MIN_GAMES or sum(r["min"] for r in rows) / len(rows) < MIN_MPG:
            return None
        return rows

    pra_legs, three_legs = [], []
    for g in games:
        if g.get("league") != "NBA" or not g.get("espnAway") or not g.get("espnHome"):
            continue
        a, h = (g.get("teams") or {}).get("away") or {}, (g.get("teams") or {}).get("home") or {}
        label = f"{a.get('name', '')} @ {h.get('name', '')}"
        for team, opp, opp_name in ((str(g["espnAway"]), str(g["espnHome"]), h.get("name")),
                                    (str(g["espnHome"]), str(g["espnAway"]), a.get("name"))):
            roster = {p["id"] for b in nbx.by_team.get(team, [])[:10] for p in b["players"]
                      if p["team"] == team and not p["dnp"] and nbx.team.get(p["id"]) == team}
            players = []
            for pid in roster:
                if pid not in names:
                    continue  # no props tonight: probably not playing
                rows = ok_player(pid, team)
                if rows:
                    players.append((pid, rows))
            base = {"team": None, "game": label, "gameId": g.get("id"), "event": g.get("espnEvent"),
                    "start": g.get("start"), "opp": opp_name}
            # ---- PRA: top usage vs bottom-5 position defense
            usage = [(nbx.usage(pid, team), pid, rows) for pid, rows in players]
            usage = [u for u in usage if u[0] is not None]
            if usage:
                usg, pid, rows = max(usage)
                pos = nbx.position(pid)
                if pos:
                    if pos not in pra_rank_cache:
                        pra_rank_cache[pos] = nbx.pra_ranks(pos)
                    ranks = pra_rank_cache[pos]
                    r = ranks.get(opp)
                    if r and r["rank"] > r["of"] - 5:
                        bad = {d for d, x in ranks.items() if x["rank"] > x["of"] - 5}
                        vals = [x["pts"] + x["reb"] + x["ast"] for x in rows]
                        mvals = [x["pts"] + x["reb"] + x["ast"] for x in rows if x["opp"] in bad]
                        if len(mvals) >= MATCH_MIN:
                            line = None
                            top = math.floor(max(vals))
                            for k in range(top, -1, -1):
                                L = k + 0.5
                                sh, sn = _rate(vals, L)
                                mh, mn = _rate(mvals, L)
                                if sh / sn >= HIT and mh / mn >= HIT:
                                    line = L
                                    break
                            if line is not None and line >= 5:
                                main = (board_props.get(pid) or {}).get("Pts+Reb+Ast")
                                mean = sum(vals) / len(vals)
                                sd = max(4.0, math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals)))
                                q = _no_vig(main) if main else None
                                mu = main["line"] + sd * _phi_inv(q) if main and q else mean
                                p_alt = 1 - _phi((line - mu) / sd)
                                am, dec, imp = _est_price(p_alt)
                                sh, sn = _rate(vals, line)
                                mh, mn = _rate(mvals, line)
                                if not _too_short(dec):
                                  pra_legs.append({**base, "pid": pid, "name": names[pid],
                                                 "team": (a if team == str(g["espnAway"]) else h).get("name"),
                                                 "stat": "Pts+Reb+Ast", "line": line, "usage": usg,
                                                 "pos": POS.get(pos, pos), "oppRank": r,
                                                 "mainLine": main["line"] if main else None,
                                                 "season": {"hit": sh, "n": sn}, "match": {"hit": mh, "n": mn},
                                                 "odds": am, "dec": dec, "implied": round(100 * imp, 1), "est": True,
                                                 "_score": (min(sh / sn, mh / mn), usg)})
            # ---- 1+ three: team 3PM leader vs bottom-10 3-point defense
            shooters = [(sum(x["fg3"] for x in rows) / len(rows), pid, rows) for pid, rows in players]
            if shooters:
                avg3, pid, rows = max(shooters)
                r = three_def.get(opp)
                if r and r["rank"] > r["of"] - 10 and avg3 >= 1:
                    bad = {d for d, x in three_def.items() if x["rank"] > x["of"] - 10}
                    vals = [x["fg3"] for x in rows]
                    mvals = [x["fg3"] for x in rows if x["opp"] in bad]
                    if len(mvals) >= MATCH_MIN:
                        sh, sn = _rate(vals, 0.5)
                        mh, mn = _rate(mvals, 0.5)
                        raw = threes.get(pid)
                        if raw and raw.get("line") == 0.5 and (raw.get("over") or {}).get("odds"):
                            odds = raw["over"]["odds"]
                            imp, dec, est = _implied(odds), _dec(odds), False
                        else:
                            main = raw or (board_props.get(pid) or {}).get("3PM")
                            q = _no_vig(main) if main else None
                            lam = _lambda_for(main["line"], q) if main and q else avg3
                            odds, dec, imp = _est_price(1 - math.exp(-lam))
                            est = True
                        if imp and sh / sn > imp and mh / mn > imp and not _too_short(dec):
                            three_legs.append({**base, "pid": pid, "name": names[pid],
                                               "team": (a if team == str(g["espnAway"]) else h).get("name"),
                                               "stat": "3PM", "line": 0.5, "avg3": round(avg3, 1), "oppRank": r,
                                               "season": {"hit": sh, "n": sn}, "match": {"hit": mh, "n": mn},
                                               "odds": odds, "dec": dec, "implied": round(100 * imp, 1), "est": est,
                                               "_score": (min(sh / sn, mh / mn) - imp, sh / sn)})
    out = []
    for cid, title, legs, rule in (
        ("DD-PRA", "Top usage vs bad defense", pra_legs,
         "Each team's top-usage player facing a bottom-5 defense at his position, on the highest alt PRA line he cleared in 90%+ of his games this season and 90%+ vs bottom-5 defenses."),
        ("DD-3PM", "1+ three vs bad 3-pt defense", three_legs,
         "Each team's 3-pointers-made leader facing a bottom-10 3-point defense, to hit 1+ three, where his season and bottom-10 hit rates both beat the book's implied chance."),
    ):
        legs = sorted(legs, key=lambda l: l["_score"], reverse=True)
        pick, seen = [], set()
        for l in legs:
            if l["pid"] in seen:
                continue
            seen.add(l["pid"])
            pick.append({k: v for k, v in l.items() if k != "_score"})
            if len(pick) == 2:
                break
        card = {"id": cid, "league": "NBA", "title": title, "rule": rule, "legs": pick,
                "qualifiers": len(legs)}
        if len(pick) == 2:
            dec = pick[0]["dec"] * pick[1]["dec"]
            card.update(dec=round(dec, 2), american=american_odds(dec),
                        est=any(l["est"] for l in pick),
                        chance=round(100 * (pick[0]["season"]["hit"] / pick[0]["season"]["n"]) *
                                     (pick[1]["season"]["hit"] / pick[1]["season"]["n"]), 1))
        out.append(card)
    return out


def grade_leg(box, leg):
    """'hit', 'miss', 'void' (did not play) or None (box not found)."""
    if not box:
        return None
    me = next((p for p in box.get("players", []) if p["id"] == str(leg["pid"])), None)
    if not me or me.get("dnp"):
        return "void"
    v = me["fg3"] if leg["stat"] == "3PM" else me["pts"] + me["reb"] + me["ast"]
    leg["a"] = v
    return "hit" if v > leg["line"] else "miss"
