"""Results tracker for the Prop Exchange board.

Every run:
  1. record_picks: saves each prop's call (line, projected %, green or red) for games that have
     not started, in data/picks/<game date>.json. Later runs overwrite a game's picks until it
     starts, so the last call before kickoff or tip-off is the one that gets graded.
  2. grade: once a game is over, looks up each player's real stat in his ESPN game log and marks
     the pick: over (went over the line), under, push (exactly the line), or dnp (did not play).
  3. summarize: writes data/record.json, the track record the site shows.
"""
import datetime as dt
import glob
import json
import os
from zoneinfo import ZoneInfo

from build_board import ESPN_SPORT, get, num, stat_value

ET = ZoneInfo("America/New_York")
GRADE_AFTER = dt.timedelta(hours=4)   # a game is treated as finished this long after its start
GIVE_UP_AFTER = dt.timedelta(days=3)  # no stat line by then: the player did not play
OUT_STATUSES = {"Out", "Injured Reserve", "Doubtful", "Suspension"}


STAKE = 10  # the profit tracker bets $10 on every call


def _dec(odds=None, implied=None):
    """Decimal odds from American odds ("-110", "+150", "even"), else from the implied % (vig included)."""
    o = str(odds or "").strip().lower()
    if o in ("even", "ev", "+100", "100"):
        return 2.0
    v = num(o.replace("+", "")) if o else None
    if v:
        return 1 + (v / 100 if v > 0 else 100 / -v)
    if implied and 0 < implied < 100:
        return 100 / implied
    return None


def _profit(p, side):
    """$10 on this pick's side at its saved price: win pays the odds, a loss costs $10."""
    dec = _dec(p.get("oo"), p.get("vg")) if side == "over" else _dec(p.get("uo"), p.get("vu"))
    if not dec:
        return None
    return round(STAKE * (dec - 1), 2) if p["r"] == side else -STAKE


def _start(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"picks": {}}


def _save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, separators=(",", ":"), sort_keys=True)


def record_picks(board, data_dir, now):
    """Save the current call for every prop in a game that has not started yet."""
    os.makedirs(f"{data_dir}/picks", exist_ok=True)
    files = {}
    for g in board.get("games", []):
        start = _start(g.get("start"))
        if not start or start <= now or not g.get("espnEvent"):
            continue
        day = start.astimezone(ET).date().isoformat()
        a, h = (g.get("teams") or {}).get("away", {}), (g.get("teams") or {}).get("home", {})
        label = f"{a.get('name', '')} @ {h.get('name', '')}"
        path = f"{data_dir}/picks/{day}.json"
        data = files.setdefault(path, _load(path))
        for pl in g.get("players", []):
            if not pl.get("pid"):
                continue
            inj = (pl.get("injury") or {}).get("status")
            for x in pl.get("props", []):
                key = f"{g['league']}|{g['espnEvent']}|{pl['pid']}|{x['stat']}"
                old = data["picks"].get(key)
                if old and old.get("r"):
                    continue  # already graded
                data["picks"][key] = {
                    "lg": g["league"], "ev": g["espnEvent"], "gl": label, "st": g["start"],
                    "n": pl["name"], "pid": pl["pid"], "s": x["stat"], "k": x.get("keys", []),
                    "line": x["line"], "proj": x["proj"], "call": x["call"], "vg": x.get("vegas"),
                    "inj": inj, "r": None, "a": None,
                    # v3 (Nov 12 2026): green over, yellow lean, red under (thresholds in calib.py)
                    "v": 3, "form": x.get("form"), "vu": x.get("vegasU"), "strong": x.get("strong", False),
                    "oo": (x.get("over") or {}).get("odds"), "uo": (x.get("under") or {}).get("odds"),
                    "ol": (x.get("open") or {}).get("line"), "mv": x.get("move"),
                }
    for path, data in files.items():
        _save(path, data)
    return sum(len(d["picks"]) for d in files.values())


def record_parlays(board, data_dir, now):
    """Save each Penalty Stocks parlay under the date of its first leg, until that leg starts."""
    os.makedirs(f"{data_dir}/parlays", exist_ok=True)
    saved = 0
    for par in board.get("parlays", []):
        legs = par.get("legs") or []
        starts = [_start(l.get("start")) for l in legs]
        if not legs or any(s is None for s in starts) or not all(l.get("event") and l.get("pid") for l in legs):
            continue
        first = min(starts)
        if first <= now:
            continue  # already under way: keep the version saved before it started
        day = first.astimezone(ET).date().isoformat()
        path = f"{data_dir}/parlays/{day}.json"
        data = _load(path)
        data.setdefault("parlays", {})
        data["parlays"][par["id"]] = {
            "id": par["id"], "lg": par["league"], "s": par["stat"], "first": first.isoformat(),
            "american": par.get("american"), "proj": par.get("proj"), "implied": par.get("implied"),
            "legs": [{"key": f"{par['league']}|{l['event']}|{l['pid']}|{par['stat']}", "n": l["name"],
                      "side": l.get("side", "over"), "line": l["line"], "odds": l["odds"], "proj": l["proj"]}
                     for l in legs],
        }
        _save(path, {"picks": data.get("picks", {}), "parlays": data["parlays"]})
        saved += 1
    return saved


def _parlay_results(data_dir):
    """Grade saved parlays from their legs' pick results. A push or did-not-play leg drops out,
    as sportsbooks do; the parlay wins if every remaining leg landed on its side (over or under)."""
    results = {}
    for path in sorted(glob.glob(f"{data_dir}/picks/*.json")):
        for key, p in _load(path)["picks"].items():
            results[key] = p
    out = []
    for path in sorted(glob.glob(f"{data_dir}/parlays/*.json")):
        day = os.path.basename(path)[:-5]
        for par in (_load(path).get("parlays") or {}).values():
            legs = [results.get(l["key"]) for l in par["legs"]]
            rs = [(p or {}).get("r") for p in legs]
            sides = [l.get("side", "over") for l in par["legs"]]
            if any(r in ("over", "under") and r != sd for r, sd in zip(rs, sides)):
                res = "lost"
            elif any(r is None for r in rs):
                res = "pending"
            else:
                live = [r for r in rs if r in ("over", "under")]
                res = "won" if live else "void"
            out.append({"d": day, "id": par["id"], "lg": par["lg"], "s": par["s"], "american": par.get("american"),
                        "proj": par.get("proj"), "res": res,
                        "legs": [{"n": l["n"], "side": l.get("side", "over"), "line": l["line"], "r": r, "a": (p or {}).get("a")}
                                 for l, p, r in zip(par["legs"], legs, rs)]})
    return out


def _write_players(data_dir, now, days=30, keep=15):
    """data/players.json: each player's graded props from the last 30 days, for the Blue Chips tab."""
    since = (now.astimezone(ET).date() - dt.timedelta(days=days)).isoformat()
    out = {}
    for path in sorted(glob.glob(f"{data_dir}/picks/*.json")):
        day = os.path.basename(path)[:-5]
        if day < since:
            continue
        for p in _load(path)["picks"].values():
            if p.get("r") not in ("over", "under"):
                continue
            k = f"{p['lg']}|{p['n']}"
            e = out.setdefault(k, {"n": 0, "over": 0, "gN": 0, "gHit": 0, "recent": []})
            e["n"] += 1
            e["over"] += p["r"] == "over"
            if p["call"] in ("hit", "miss"):  # calls the board got right, over or under
                e["gN"] += 1
                e["gHit"] += p["r"] == ("over" if p["call"] == "hit" else "under")
            e["recent"].append({"d": day, "s": p["s"], "line": p["line"], "a": p["a"], "r": p["r"], "call": p["call"]})
    for e in out.values():
        e["recent"] = sorted(e["recent"], key=lambda x: x["d"], reverse=True)[:keep]
    with open(f"{data_dir}/players.json", "w") as f:
        json.dump({"updatedAt": now.isoformat(timespec="seconds"), "days": days, "players": out},
                  f, separators=(",", ":"))


def _season_log(league, pid):
    """eventId -> stats for a player's current season (regular season and playoffs)."""
    url = (f"https://site.web.api.espn.com/apis/common/v3/sports/{ESPN_SPORT[league]}/{league}"
           f"/athletes/{pid}/gamelog")
    try:
        d = json.loads(get(url))
    except Exception:
        return None
    names = d.get("names") or []
    out = {}
    for st in d.get("seasonTypes", []):
        label = st.get("displayName", "")
        if "Regular" not in label and "Postseason" not in label:
            continue
        for cat in st.get("categories", []):
            for e in cat.get("events", []):
                vals = {}
                for n, v in zip(names, e.get("stats", [])):
                    if "-" in n and isinstance(v, str) and "-" in v[1:]:
                        a, b = n.split("-", 1)
                        x, y = v.split("-", 1)
                        vals[a], vals[b] = num(x), num(y)
                    else:
                        vals.setdefault(n, num(v))
                out[str(e.get("eventId"))] = vals
    return out


def grade(data_dir, now, days_back=14):
    """Fill in results for finished games from the last couple of weeks."""
    import concurrent.futures as cf
    todo = {}
    for path in sorted(glob.glob(f"{data_dir}/picks/*.json"))[-days_back:]:
        data = _load(path)
        for key, p in data["picks"].items():
            start = _start(p.get("st"))
            if p.get("r") or not start or now - start < GRADE_AFTER:
                continue
            todo.setdefault((p["lg"].lower(), p["pid"]), []).append((path, key))
    if not todo:
        return 0
    with cf.ThreadPoolExecutor(8) as ex:
        logs = dict(zip(todo, ex.map(lambda k: _season_log(*k), todo)))
    files, graded = {}, 0
    for who, items in todo.items():
        log = logs.get(who)
        if log is None:
            continue  # ESPN did not answer: try again next run
        for path, key in items:
            data = files.setdefault(path, _load(path))
            p = data["picks"][key]
            stats = log.get(str(p["ev"]))
            if stats is None:
                if now - _start(p["st"]) > GIVE_UP_AFTER:
                    p["r"] = "dnp"
                    graded += 1
                continue
            val = stat_value(stats, p.get("k") or [], p.get("s", ""))
            if val is None:
                p["r"] = "dnp"
            else:
                p["a"] = val
                p["r"] = "over" if p["a"] > p["line"] else ("push" if p["a"] == p["line"] else "under")
            graded += 1
    for path, data in files.items():
        _save(path, data)
    return graded


def summarize(data_dir, now):
    """Build data/record.json from every graded pick."""
    def blank():
        return {"gN": 0, "gHit": 0, "rN": 0, "rHit": 0}

    def money(b, k, p, side):
        pr = _profit(p, side)
        if pr is not None:
            b[k + "P"] = round(b.get(k + "P", 0) + pr, 2)
            b[k + "B"] = b.get(k + "B", 0) + 1  # bets that had a price

    def add(b, p):
        if p["call"] == "miss" and p["s"] == "Anytime TD":
            return  # no "no TD" bet on the board: a red TD call is not an Under pick
        side = "over" if p["call"] in ("hit", "lean") else "under"
        if p.get("v", 1) >= 3 and p["call"] in ("hit", "miss", "lean"):
            money(b, {"hit": "g", "miss": "r", "lean": "l"}[p["call"]], p, side)
            if p.get("strong"):
                money(b, "s", p, side)
        if p["call"] == "hit":
            b["gN"] += 1
            b["gHit"] += p["r"] == "over"
        elif p["call"] == "miss":
            b["rN"] += 1
            b["rHit"] += p["r"] == "under"
        elif p["call"] == "lean":
            b["lN"] = b.get("lN", 0) + 1
            b["lHit"] = b.get("lHit", 0) + (p["r"] == "over")
        if p.get("strong"):
            b["sN"] = b.get("sN", 0) + 1
            b["sHit"] = b.get("sHit", 0) + (p["r"] == ("over" if p["call"] == "hit" else "under"))

    v1 = blank()  # earlier versions (Nov 6-12 2026), kept for comparison

    total, by_league, by_stat, days = blank(), {}, {}, []
    buckets = {k: {"n": 0, "over": 0} for k in ("0-29", "30-45", "46-57", "58-69", "70-100")}
    # calendar weeks, Monday to Sunday (by the game's Eastern date); "week" is the current one
    week_of = lambda day: (dt.date.fromisoformat(day) - dt.timedelta(days=dt.date.fromisoformat(day).weekday())).isoformat()
    this_week = week_of(now.astimezone(ET).date().isoformat())
    weeks = {}
    latest = None
    pending = 0
    for path in sorted(glob.glob(f"{data_dir}/picks/*.json")):
        day = os.path.basename(path)[:-5]
        dayb = blank()
        graded_today = []
        for p in _load(path)["picks"].values():
            if not p.get("r"):
                pending += 1
                continue
            if p["r"] in ("dnp", "push") or p.get("inj") in OUT_STATUSES or p["call"] == "out":
                continue  # no action: not counted either way
            if p.get("v") == 4:
                continue  # the edge-based model (Nov 27, retired Nov 28): not counted
            if p.get("v", 1) < 3:
                add(v1, p)
                continue
            for b in (total, dayb, by_league.setdefault(p["lg"], blank()), by_stat.setdefault(f"{p['lg']} {p['s']}", blank())):
                add(b, p)
            add(weeks.setdefault(week_of(day), blank()), p)
            pr = p["proj"]
            bk = "0-29" if pr < 30 else "30-45" if pr < 46 else "46-57" if pr < 58 else "58-69" if pr < 70 else "70-100"
            buckets[bk]["n"] += 1
            buckets[bk]["over"] += p["r"] == "over"
            graded_today.append(p)
        if dayb["gN"] or dayb["rN"]:
            days.append({"d": day, **dayb})
            latest = (day, graded_today)
    rec = {
        "updatedAt": now.isoformat(timespec="seconds"),
        "total": total, "week": weeks.get(this_week, blank()), "weekStart": this_week, "pending": pending,
        "weeks": [{"w": w, **weeks[w]} for w in sorted(weeks, reverse=True)][:26],
        "byLeague": by_league,
        "byStat": dict(sorted(by_stat.items(), key=lambda kv: -kv[1]["gN"])),
        "buckets": buckets,
        "days": days[-30:],
        "latest": None,
        "v1": v1,
    }
    if latest:
        day, picks = latest
        calls = sorted((p for p in picks if p["call"] in ("hit", "miss")
                        and not (p["call"] == "miss" and p["s"] == "Anytime TD")), key=lambda p: -abs(p["proj"] - 50))  # green and red calls
        rec["latest"] = {"d": day, "picks": [
            {"n": p["n"], "lg": p["lg"], "gl": p["gl"], "s": p["s"], "line": p["line"], "call": p["call"],
             "strong": p.get("strong", False), "a": p["a"], "proj": p["proj"], "r": p["r"]} for p in calls]}
    pars = _parlay_results(data_dir)
    done = [p for p in pars if p["res"] in ("won", "lost")]
    rec["parlays"] = {
        "n": len(done), "won": sum(p["res"] == "won" for p in done),
        "pending": sum(p["res"] == "pending" for p in pars),
        "recent": [p for p in pars if p["res"] != "pending"][-15:][::-1],
        # $10 on every parlay at its saved price (a leg that pushed or did not play is not repriced)
        "profit": round(sum(STAKE * ((_dec(p.get("american")) or 1) - 1) if p["res"] == "won" else -STAKE
                            for p in done), 2),
    }
    pw = {}
    for p in done:
        b = pw.setdefault(week_of(p["d"]), {"n": 0, "won": 0, "profit": 0.0})
        b["n"] += 1
        b["won"] += p["res"] == "won"
        b["profit"] = round(b["profit"] + (STAKE * ((_dec(p.get("american")) or 1) - 1) if p["res"] == "won" else -STAKE), 2)
    rec["parlays"]["week"] = pw.get(this_week, {"n": 0, "won": 0, "profit": 0.0})
    rec["parlays"]["weeks"] = {w: pw[w] for w in sorted(pw, reverse=True)[:26]}
    rec["games"] = summarize_games(data_dir, this_week)
    rec["bluechips"] = summarize_bluechips(data_dir, week_of, this_week)
    rec["doubledown"] = summarize_doubledown(data_dir, week_of, this_week)
    with open(f"{data_dir}/record.json", "w") as f:
        json.dump(rec, f, separators=(",", ":"))
    return rec


# ---------------- game lines (totals and spreads) ----------------
def record_games(board, data_dir, now):
    """Save each game's total and spread call (data/gamepicks/<date>.json) until the game starts."""
    os.makedirs(f"{data_dir}/gamepicks", exist_ok=True)
    files = {}
    for g in board.get("games", []):
        start = _start(g.get("start"))
        ln = g.get("lines") or {}
        if not ln or not start or start <= now or not g.get("espnEvent"):
            continue
        day = start.astimezone(ET).date().isoformat()
        path = f"{data_dir}/gamepicks/{day}.json"
        data = files.setdefault(path, _load(path))
        a, h = (g.get("teams") or {}).get("away", {}), (g.get("teams") or {}).get("home", {})
        base = {"lg": g["league"], "ev": g["espnEvent"], "gl": f"{a.get('name', '')} @ {h.get('name', '')}",
                "st": g["start"], "home": g.get("espnHome"), "r": None, "a": None}
        t = ln.get("total")
        if t:
            data["picks"][f"{g['league']}|{g['espnEvent']}|Total"] = {
                **base, "s": "Total", "line": t["line"], "proj": t["proj"], "call": t["call"], "strong": t["strong"],
                "side": "under" if t["call"] == "miss" else "over",
                "odds": t["underOdds"] if t["call"] == "miss" else t["overOdds"],
                "vg": t["vegasU"] if t["call"] == "miss" else t["vegas"]}
        s = ln.get("spread")
        if s:
            data["picks"][f"{g['league']}|{g['espnEvent']}|Spread"] = {
                **base, "s": "Spread", "line": s["line"], "proj": s["chance"], "call": s["call"], "strong": s["strong"],
                "side": s["side"], "pick": s["pick"],
                "odds": s["awayOdds"] if s["side"] == "away" else s["homeOdds"],
                "vg": s["vegas"] if s["side"] == "away" else None}
    for path, data in files.items():
        _save(path, data)


def grade_games(data_dir, now):
    """Grade game picks from final scores: r = over/under/push (total) or away/home/push (spread)."""
    import gamelines
    cache, graded = {}, 0
    for path in sorted(glob.glob(f"{data_dir}/gamepicks/*.json"))[-14:]:
        data, changed = _load(path), False
        for p in data["picks"].values():
            start = _start(p.get("st"))
            if p.get("r") or not start or now - start < GRADE_AFTER:
                continue
            sc = gamelines.final_score(p["lg"], p["ev"], p["home"], cache)
            if sc is None:
                if now - start > GIVE_UP_AFTER:
                    p["r"] = "void"
                    changed = True
                continue
            aw, hm = sc
            if p["s"] == "Total":
                tot = aw + hm
                p["a"] = tot
                p["r"] = "over" if tot > p["line"] else "under" if tot < p["line"] else "push"
            else:
                m = aw - hm + p["line"]  # away margin plus the away side's points
                p["a"] = f"{aw:g}-{hm:g}"
                p["r"] = "away" if m > 0 else "home" if m < 0 else "push"
            changed = True
            graded += 1
        if changed:
            _save(path, data)
    return graded


def summarize_games(data_dir, this_week=None):
    """Record for game-line calls: per market and color, hits and $10 profit (all time and this week)."""
    out, wk = {}, {}
    recent = []
    for path in sorted(glob.glob(f"{data_dir}/gamepicks/*.json")):
        day = os.path.basename(path)[:-5]
        for p in _load(path)["picks"].values():
            if p.get("r") in (None, "push", "void"):
                continue
            if p.get("v") == 2:
                continue  # the power-rating version (Nov 27, retired Nov 28): not counted
            won = p["r"] == p["side"]
            d0 = dt.date.fromisoformat(day)
            in_week = this_week and (d0 - dt.timedelta(days=d0.weekday())).isoformat() == this_week
            dec = _dec(p.get("odds"), p.get("vg"))
            for tgt in ((out, wk) if in_week else (out,)):
                b = tgt.setdefault(p["s"], {}).setdefault(p["call"], {"n": 0, "hit": 0, "P": 0.0, "B": 0})
                b["n"] += 1
                b["hit"] += won
                if dec:
                    b["P"] = round(b["P"] + (STAKE * (dec - 1) if won else -STAKE), 2)
                    b["B"] += 1
            recent.append({"d": day, "lg": p["lg"], "gl": p["gl"], "s": p["s"], "call": p["call"],
                           "pick": p.get("pick") or f"{p['side'].title()} {p['line']:g}", "proj": p["proj"],
                           "a": p["a"], "won": won})
    return {"by": out, "week": wk, "recent": recent[-20:][::-1]}


# ---------------- Blue Chips (big lines that went over last game) ----------------
def record_bluechips(board, data_dir, now):
    """Save each Blue Chips qualifier under its game's date until the game starts."""
    os.makedirs(f"{data_dir}/bluechips", exist_ok=True)
    files = {}
    for card in board.get("bluechips", []):
        for l in card.get("legs", []):
            start = _start(l.get("start"))
            if not start or start <= now or not l.get("event") or not l.get("pid"):
                continue
            day = start.astimezone(ET).date().isoformat()
            path = f"{data_dir}/bluechips/{day}.json"
            data = files.setdefault(path, _load(path))
            data.setdefault("legs", {})
            key = f"{card['league']}|{l['event']}|{l['pid']}|{card['stat']}"
            data["legs"][key] = {"lg": card["league"], "s": card["stat"], "n": l["name"], "line": l["line"],
                                 "odds": l["odds"], "margin": l["margin"], "last": l["last"], "st": l["start"]}
    for path, data in files.items():
        _save(path, {"picks": data.get("picks", {}), "legs": data["legs"]})


def summarize_bluechips(data_dir, week_of, this_week):
    """Each qualifier as its own $10 over bet, plus each day's all-qualifiers parlay per stat."""
    results = {}
    for path in sorted(glob.glob(f"{data_dir}/picks/*.json")):
        for key, p in _load(path)["picks"].items():
            results[key] = p.get("r")
    blank = lambda: {"n": 0, "hit": 0, "P": 0.0}
    tot, wk, by_stat, pars, recent = blank(), blank(), {}, [], []
    for path in sorted(glob.glob(f"{data_dir}/bluechips/*.json")):
        day = os.path.basename(path)[:-5]
        legs = _load(path).get("legs") or {}
        groups = {}
        for key, l in legs.items():
            r = results.get(key)
            groups.setdefault((l["lg"], l["s"]), []).append((l, r))
            if r not in ("over", "under"):
                continue
            won = r == "over"
            dec = _dec(l.get("odds"))
            pr = STAKE * (dec - 1) if (won and dec) else (0 if won else -STAKE)
            for b in [tot, by_stat.setdefault(f"{l['lg']} {l['s']}", blank())] + ([wk] if week_of(day) == this_week else []):
                b["n"] += 1
                b["hit"] += won
                b["P"] = round(b["P"] + pr, 2)
        for (lg, s), items in groups.items():
            rs = [r for _, r in items]
            if len(items) < 2:
                continue
            if any(r == "under" for r in rs):
                res = "lost"
            elif any(r is None for r in rs):
                res = "pending"
            else:
                res = "won" if any(r == "over" for r in rs) else "void"
            dec = 1.0
            for l, r in items:
                if r == "over":
                    dec *= _dec(l.get("odds")) or 1
            pars.append({"d": day, "lg": lg, "s": s, "legs": len(items), "res": res,
                         "profit": round(STAKE * (dec - 1), 2) if res == "won" else (-STAKE if res == "lost" else 0)})
    done = [p for p in pars if p["res"] in ("won", "lost")]
    return {"legs": tot, "week": wk, "byStat": by_stat,
            "parlays": {"n": len(done), "won": sum(p["res"] == "won" for p in done),
                        "profit": round(sum(p["profit"] for p in done), 2),
                        "recent": [p for p in pars if p["res"] != "pending"][-12:][::-1]}}


# ---------------- Double Down (two NBA 2-leg parlays a day) ----------------
def record_doubledown(board, data_dir, now):
    """Save each Double Down parlay under its first leg's date until that leg starts."""
    os.makedirs(f"{data_dir}/doubledown", exist_ok=True)
    for card in board.get("doubledown", []):
        legs = card.get("legs") or []
        if len(legs) < 2 or not all(l.get("event") and l.get("pid") for l in legs):
            continue
        starts = [_start(l.get("start")) for l in legs]
        if any(s is None for s in starts) or min(starts) <= now:
            continue  # under way: keep the version saved before it started
        day = min(starts).astimezone(ET).date().isoformat()
        path = f"{data_dir}/doubledown/{day}.json"
        data = _load(path)
        data.setdefault("cards", {})
        old = data["cards"].get(card["id"])
        if old and old.get("res"):
            continue
        data["cards"][card["id"]] = {
            "id": card["id"], "title": card["title"], "american": card.get("american"), "dec": card.get("dec"),
            "est": card.get("est"), "res": None,
            "legs": [{"pid": l["pid"], "n": l["name"], "event": str(l["event"]), "stat": l["stat"], "line": l["line"],
                      "odds": l["odds"], "est": l.get("est"), "st": l["start"], "r": None, "a": None} for l in legs],
        }
        _save(path, {"picks": {}, "cards": data["cards"]})


def grade_doubledown(data_dir, now):
    """Grade Double Down legs from the cached NBA box scores (data/nba_box/<event>.json)."""
    import doubledown
    graded = 0
    for path in sorted(glob.glob(f"{data_dir}/doubledown/*.json"))[-14:]:
        data, changed = _load(path), False
        for c in (data.get("cards") or {}).values():
            if c.get("res"):
                continue
            for l in c["legs"]:
                if l.get("r"):
                    continue
                start = _start(l.get("st"))
                if not start or now - start < GRADE_AFTER:
                    continue
                try:
                    with open(f"{data_dir}/nba_box/{l['event']}.json") as f:
                        box = json.load(f)
                except (OSError, ValueError):
                    box = None
                r = doubledown.grade_leg(box, l)
                if r is None and now - start > GIVE_UP_AFTER:
                    r = "void"
                if r:
                    l["r"] = r
                    changed = True
            rs = [l.get("r") for l in c["legs"]]
            if "miss" in rs:
                c["res"] = "lost"
            elif all(rs):
                c["res"] = "won" if "hit" in rs else "void"  # a leg that did not play drops out
            if c.get("res"):
                graded += 1
                changed = True
        if changed:
            _save(path, data)
    return graded


def summarize_doubledown(data_dir, week_of, this_week):
    """Each Double Down parlay as a $10 bet at its saved price (a void leg drops out of the price)."""
    blank = lambda: {"n": 0, "won": 0, "P": 0.0}
    tot, wk, by, recent = blank(), blank(), {}, []
    for path in sorted(glob.glob(f"{data_dir}/doubledown/*.json")):
        day = os.path.basename(path)[:-5]
        for c in (_load(path).get("cards") or {}).values():
            if c.get("res") not in ("won", "lost"):
                continue
            won = c["res"] == "won"
            dec = 1.0
            for l in c["legs"]:
                if l.get("r") == "hit":
                    dec *= _dec(l.get("odds")) or 1
            pr = round(STAKE * (dec - 1), 2) if won else -STAKE
            for b in [tot, by.setdefault(c["id"], blank())] + ([wk] if week_of(day) == this_week else []):
                b["n"] += 1
                b["won"] += won
                b["P"] = round(b["P"] + pr, 2)
            recent.append({"d": day, "id": c["id"], "title": c["title"], "res": c["res"], "profit": pr,
                           "legs": [{"n": l["n"], "stat": l["stat"], "line": l["line"], "a": l.get("a"), "r": l.get("r")}
                                    for l in c["legs"]]})
    return {"total": tot, "week": wk, "by": by, "recent": recent[-10:][::-1]}
