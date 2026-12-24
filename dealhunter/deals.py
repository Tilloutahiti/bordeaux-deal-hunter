"""Turn raw prices into a handful of real deals.

1. Flying Blue award anomalies (long-haul, economy/business): price far below the usual
   saver floor for that distance and cabin, or far below this route's own history.
2. SkyTeam cash round trips far below the route's usual price (+ Flying Blue XP earned).
3. Week-ends from home (2-3 nights) far below the usual price for that destination.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import statistics
from collections import defaultdict

from . import names
from .config import Config
from .models import Deal, Leg, RoundTrip
from .names import SKYTEAM, n
from . import links as L
from .store import Store


AF_KL = {"AF", "KL"}

log = logging.getLogger(__name__)
CABIN_FR = {"economy": "Économie", "premium": "Premium", "business": "Business", "first": "Première"}


def round_to(x: float, step: int) -> float:
    return step * round(x / step)


# ---------------------------------------------------------------------------
# Distance model: what a saver award usually costs for a given distance and cabin
# ---------------------------------------------------------------------------
def fit_model(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    pts = [(math.log(k), math.log(v)) for k, v in points if k > 0 and v > 0 and math.isfinite(k)]
    if len(pts) < 20:
        return None
    mx = sum(x for x, _ in pts) / len(pts)
    my = sum(y for _, y in pts) / len(pts)
    var = sum((x - mx) ** 2 for x, _ in pts)
    if var == 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in pts) / var
    return math.exp(my - b * mx), b


def _best(a: Leg | None, b: Leg) -> Leg:
    return b if a is None or (b.miles, b.taxes_eur) < (a.miles, a.taxes_eur) else a


# ---------------------------------------------------------------------------
# 1. Award anomalies
# ---------------------------------------------------------------------------
def award_deals(cfg: Config, legs: list[Leg], store: Store, today: dt.date) -> list[Deal]:
    aw = cfg.awards
    program = aw.get("program", "flyingblue")
    # via_hubs: awards priced from a hub (e.g. Paris) that the home city reaches with a connection
    hubs = [h for h in aw.get("via_hubs", []) if h not in cfg.home_group]
    homes = set(cfg.home_group) | set(hubs)
    min_km = float(aw.get("longhaul_min_km", 3000))
    an = aw.get("anomaly", {})
    max_ratio = an.get("max_ratio", {})
    hist_ratio = float(an.get("history_ratio", 0.65))
    min_hist = int(an.get("min_history_days", 7))
    good_cabins = set(an.get("good_deal_cabins", ["business", "first"]))
    good_model = float(an.get("good_deal_max_ratio", 0.65))
    good_route = float(an.get("good_deal_route_ratio", 0.5))
    # nobody pays more than this for a one-way award: above it, the "usual" price is meaningless
    realistic = {"economy": 40000, "premium": 70000, "business": 120000, "first": 150000}
    realistic.update({k: int(v) for k, v in aw.get("realistic_max", {}).items()})

    # daily minimum per (cabin, direction, home city, far city, date)
    daily: dict[tuple, dict[dt.date, Leg]] = defaultdict(dict)
    for l in legs:
        if l.kind != "award" or l.program != program:
            continue
        if l.origin_city in homes and l.dest_city not in homes:
            key = (l.cabin, "out", l.origin_city, l.dest_city)
        elif l.dest_city in homes and l.origin_city not in homes:
            key = (l.cabin, "back", l.dest_city, l.origin_city)
        else:
            continue
        km = cfg.distance_km(key[2], key[3])
        if not math.isfinite(km) or km < min_km:
            continue
        daily[key][l.date] = _best(daily[key].get(l.date), l)

    # fit the saver-floor model per cabin on each route's 25th percentile
    models: dict[str, tuple[float, float]] = {}
    for cabin in {k[0] for k in daily}:
        pts = []
        for k, days in daily.items():
            if k[0] == cabin and len(days) >= 3:
                ms = sorted(l.miles for l in days.values())
                pts.append((cfg.distance_km(k[2], k[3]), ms[len(ms) // 4]))
        models[cabin] = fit_model(pts) or tuple(an.get("fallback_model", {}).get(cabin, [865.7, 0.52]))

    # score every route and remember today's minimum
    flagged: dict[tuple, dict] = {}
    for key, days in daily.items():
        cabin, direction, home, far = key
        km = cfg.distance_km(home, far)
        a, b = models[cabin]
        model = a * km ** b
        floor = min(l.miles for l in days.values())
        hist_a, hist_b = (home, far) if direction == "out" else (far, home)
        usual_hist, n_days = store.usual("award", cabin, hist_a, hist_b, today)
        store.record_min("award", cabin, hist_a, hist_b, floor, today)
        r_model = floor / model
        r_hist = floor / usual_hist if usual_hist and n_days >= min_hist else None
        prices = sorted(l.miles for l in days.values())
        route_med = statistics.median(prices) if len(prices) >= 5 else None
        r_route = floor / route_med if route_med else 1.0
        strong = r_model <= float(max_ratio.get(cabin, 0.5)) or (r_hist is not None and r_hist <= hist_ratio)
        good = (cabin in good_cabins and r_model <= good_model and r_route <= good_route)
        cap = realistic.get(cabin, 120000)
        if (strong or good) and floor <= cap:
            usual = min(max(model, usual_hist or 0, route_med or 0), cap)
            typical = min(route_med or usual, cap)
            flagged[key] = dict(floor=floor, usual=usual, ratio=floor / usual, r_hist=r_hist, n_days=n_days,
                                strong=strong, r_model=r_model, cap=cap, typical=typical,
                                hi=prices[-1], n_seen=len(prices), n_floor=sum(1 for x in prices if x <= floor * 1.02),
                                legs=sorted((l for l in days.values() if l.miles == floor), key=lambda l: l.date))

    # one deal per (cabin, far city): best home for each direction
    deals: list[Deal] = []
    groups: dict[tuple, dict] = defaultdict(dict)
    mv = cfg.mile_value
    pos = {k: float(v) for k, v in aw.get("position_cost_eur", {}).items()}

    def real_cost(home, info):   # miles at your cost + taxes + getting to that departure city
        return info["floor"] * mv + info["legs"][0].taxes_eur + (0 if home == cfg.home else pos.get(home, 0))

    for (cabin, direction, home, far), info in flagged.items():
        cur = groups[(cabin, far)].get(direction)
        if cur is None or real_cost(home, info) < real_cost(*cur):
            groups[(cabin, far)][direction] = (home, info)

    for (cabin, far), dirs in groups.items():
        out, back = dirs.get("out"), dirs.get("back")
        main_home, main = out or back
        first = main["legs"][0]
        far_name, home_name = cfg.city_name(far), cfg.city_name(main_home)
        carriers = names.airlines(first.carriers)
        if out:
            title = f"{home_name} {'⇄' if back else '→'} {far_name}"
        else:
            title = f"{far_name} → {cfg.city_name(back[0])}"
        title += f" · {CABIN_FR.get(cabin, cabin)} · {carriers}"

        # "anomaly" only if it is also far below what this very line usually costs over the year
        if main["n_seen"] >= 5 and main["floor"] > 0.75 * main["typical"]:
            main["strong"] = False
        tag = "Anomalie — " if main["strong"] else ""
        hi = (f"{n(main['cap'])}+" if main["hi"] > main["cap"] else n(round_to(main["hi"], 500)))
        typ = (f"le plus souvent plus de {n(main['cap'])}" if main["typical"] >= main["cap"]
               else f"en général ~{n(round_to(main['typical'], 500))}")
        rng = (f"sur 12 mois : de {n(main['floor'])} à {hi} miles, {typ}" if main["n_seen"] >= 5
               else f"en général ~{n(round_to(main['usual'], 500))} miles")
        lines = [f"{tag}{n(main['floor'])} miles + {n(first.taxes_eur)} € l'aller ({rng})"]
        if main["n_seen"] >= 20 and main["n_floor"] <= max(3, main["n_seen"] // 20):
            lines.append(f"Ce prix-là : {main['n_floor']} jour{'s' if main['n_floor'] > 1 else ''} sur "
                         f"{main['n_seen']} disponibles dans l'année, le plancher de la ligne")
        elif main["r_hist"] is not None and main["r_hist"] <= hist_ratio:
            lines.append(f"Le plus bas vu sur cette ligne depuis {main['n_days']} jours")
        dates = []
        if out:
            dates.append(("Aller " if back else "") + names.date_list([x.date for x in out[1]["legs"]], 6))
        if back:
            b_legs = back[1]["legs"]
            label = "Retour " if out else ""
            extra = (f" ({n(back[1]['floor'])} mi)" if out and back[1]["floor"] != main["floor"] else "")
            dates.append(label + names.date_list([x.date for x in b_legs], 6) + extra)
        lines.append(" — ".join(dates))
        tail = []
        lo, hi_n = return_window(cfg, cfg.distance_km(main_home, far))
        if out:
            d_main, comp = best_complement(cfg, daily, far, "back", [x.date for x in out[1]["legs"]], lo, hi_n, homes)
        else:
            d_main, comp = best_complement(cfg, daily, far, "out", [x.date for x in back[1]["legs"]], lo, hi_n, homes)
        main_leg = next(x for x in main["legs"] if x.date == d_main)
        if main_home in hubs:
            me = cfg.city_name(cfg.home)
            title = title.replace(home_name, f"{me} (via {home_name})", 1)
            tail.append(f"Prix en miles au départ {'d’' if home_name[:1] in 'AEIOUY' else 'de '}{home_name}"
                        f" : depuis {me}, Flying Blue facture souvent la correspondance Air France / KLM "
                        f"au même prix ou presque, à vérifier sur airfrance.fr")
        elif main_home != cfg.home:
            tr = cfg.raw.get("general", {}).get("nearby_transport", "train")
            via = (f"{tr} jusqu’{names.a(home_name)}" if out else f"Arrivée {names.a(home_name)}, puis {tr}")
            lon = daily.get((cabin, "out" if out else "back", cfg.home, far))
            if lon:
                lb = min(lon.values(), key=lambda l: (l.miles, l.taxes_eur))
                via += f" (depuis {cfg.city_name(cfg.home)} : {n(lb.miles)} miles + {n(lb.taxes_eur)} €)"
            tail.append(via)
        if tail:
            lines.append(" · ".join(tail))
        lo_, ld_ = main_leg.origin, main_leg.dest
        if main_home in hubs:          # search from home: Flying Blue often prices the connection the same
            home_ap = cfg.expand(cfg.home)[0]
            lo_, ld_ = (home_ap, ld_) if out else (lo_, home_ap)
        links = [("Réserver en miles sur airfrance.fr", L.afkl(lo_, ld_, main_leg.date, None, cabin=cabin, miles=True))]
        deals.append(Deal("awards", f"award|{cabin}|{far}|{main['floor']}", main["floor"], main["ratio"],
                          title, lines, links))
        deals[-1].badge_kind = "miles"
        deals[-1].badge = "Billet Prime Flying Blue · payé en miles"
        if set(first.carriers) - {"AF", "KL"}:
            deals[-1].badge = f"Billet Prime Flying Blue · vol {carriers}, réservable avec tes miles"
        deals[-1].meta = {"cabin": cabin, "far": far, "home": main_home, "direction": "out" if out else "back",
                          "date": d_main.isoformat(), "miles": main["floor"], "taxes": main_leg.taxes_eur,
                          "window": [lo, hi_n], "award_comp": comp,
                          "cash_home": cfg.home if main_home in hubs else main_home}
        deals[-1].strong = main["strong"]
        deals[-1].both = bool(out and back)

    # real anomalies first, then deals bookable both ways, then the rest
    deals.sort(key=lambda d: (0 if d.strong else 1, 0 if getattr(d, "both", False) else 1, d.ratio))
    log.info("award anomalies: %d routes flagged, %d deals (models %s)", len(flagged), len(deals),
             {c: (round(a, 1), round(b, 3)) for c, (a, b) in models.items()})
    return deals


def return_window(cfg: Config, km: float) -> tuple[int, int]:
    """Smart trip length: Europe / medium haul 2-21 nights, long haul 7-31 nights."""
    rw = cfg.awards.get("return_window", {})
    short, long_ = rw.get("short", [2, 21]), rw.get("long", [7, 31])
    return tuple(short) if km < float(rw.get("long_km", 4000)) else tuple(long_)


def best_complement(cfg: Config, daily, far: str, direction: str, dates: list[dt.date], lo: int, hi: int,
                    homes=None):
    """For each candidate date of the anomaly, the cheapest award leg the other way (any cabin) inside the
    trip window, valued at your cost of a mile. Returns (chosen anomaly date, complement or None)."""
    mv = cfg.mile_value
    homes = homes or set(cfg.home_group)
    best_date, best = dates[0], None
    for d0 in dates:
        if direction == "back":
            span = [d0 + dt.timedelta(days=k) for k in range(lo, hi + 1)]
        else:
            span = [d0 - dt.timedelta(days=k) for k in range(lo, hi + 1)]
        for (cab, dr, h, f), days in daily.items():
            if f != far or dr != direction or h not in homes:
                continue
            for d in span:
                l = days.get(d)
                if l and (best is None or l.miles * mv + l.taxes_eur < best["cost"]):
                    best = {"miles": l.miles, "taxes": l.taxes_eur, "date": d.isoformat(), "cabin": cab,
                            "carriers": list(l.carriers), "cost": l.miles * mv + l.taxes_eur}
                    best_date = d0
    return best_date, best


def cheapest_return(daily, cabin, far, homes, min_n=4, max_n=21):
    """Cheapest out+back combination (any home city of the group), 4-21 nights."""
    best = None
    outs: dict = {}
    backs: dict = {}
    for h in homes:
        for d, l in daily.get((cabin, "out", h, far), {}).items():
            outs[d] = _best(outs.get(d), l)
        for d, l in daily.get((cabin, "back", h, far), {}).items():
            backs[d] = _best(backs.get(d), l)
    for d1, o in outs.items():
        for d2, r in backs.items():
            if min_n <= (d2 - d1).days <= max_n:
                tot = (o.miles + r.miles, o.taxes_eur + r.taxes_eur, d1, d2)
                if best is None or tot[:2] < best[:2]:
                    best = tot
    return best


# ---------------------------------------------------------------------------
# 2. SkyTeam cash round trips
# ---------------------------------------------------------------------------
# Realistic ceiling for a round-trip "usual" price, from observed SkyTeam markets (EUR per km one-way).
# Protects against months where Kiwi only finds odd, expensive itineraries.
CAP_PER_KM = {"economy": 0.14, "premium": 0.35, "business": 0.75, "first": 1.2}


def market_cap(cfg: Config, origin_city: str, dest_city: str, cabin: str) -> float | None:
    km = cfg.distance_km(origin_city, dest_city)
    if not math.isfinite(km) or km <= 0:
        return None
    return CAP_PER_KM.get(cabin, 0.14) * km + 150


def xp_of(cfg: Config, rt: RoundTrip) -> tuple[int, int]:
    xp = uxp = 0
    for a, b, carrier, cabin in rt.segments:
        if carrier not in SKYTEAM:
            continue
        pts = cfg.xp_for(cfg.distance_km(a, b), cabin)
        xp += pts
        if carrier in ("AF", "KL"):
            uxp += pts
    return xp, uxp


def cash_deals(cfg: Config, trips: list[RoundTrip], store: Store, today: dt.date, record: bool) -> list[Deal]:
    c = cfg.skyteam_cash
    deal_ratio, error_ratio = float(c.get("deal_ratio", 0.6)), float(c.get("error_ratio", 0.4))
    prem_ratio = float(c.get("premium_deal_ratio", deal_ratio))
    max_vs_eco = {"premium": float(c.get("premium_max_vs_economy", 1.6)),
                  "business": float(c.get("business_max_vs_economy", 2.0)),
                  "first": float(c.get("business_max_vs_economy", 2.0))}
    best: dict[tuple, RoundTrip] = {}
    for t in trips:
        k = (t.cabin, t.origin_city, t.dest_city, t.window)
        if k not in best or t.price_eur < best[k].price_eur:
            best[k] = t
    by_route: dict[tuple, list[RoundTrip]] = defaultdict(list)
    for (cabin, o, d, _), t in best.items():
        by_route[(cabin, o, d)].append(t)

    usual: dict[tuple, float] = {}
    for (cabin, o, d), ts in by_route.items():
        prices = [t.price_eur for t in ts]
        usual_hist, _ = store.usual("cash_rt", cabin, o, d, today)
        if record:   # remember the TYPICAL price of the route, not its cheapest one (a deal must not become the norm)
            store.record_min("cash_rt", cabin, o, d, statistics.median(prices), today)
        ref = prices + ([usual_hist] if usual_hist else [])
        if len(ref) >= 3:
            usual[(cabin, o, d)] = statistics.median(ref)

    deals = []
    for (cabin, o, d), ts in by_route.items():
        if (cabin, o, d) not in usual:
            continue
        t = min(ts, key=lambda x: x.price_eur)
        ratio = t.price_eur / usual[(cabin, o, d)]
        # what we SAY is usual stays realistic; the deal must still be clearly under that realistic price
        cap = market_cap(cfg, o, d, cabin)
        u = min(usual[(cabin, o, d)], cap) if cap else usual[(cabin, o, d)]
        if cap and t.price_eur > 0.85 * u:
            continue
        eco_note = ""
        if cabin == "economy":
            if ratio > deal_ratio:
                continue
        else:
            eco = usual.get(("economy", o, d))
            if ratio > prem_ratio or eco is None or t.price_eur > eco * max_vs_eco.get(cabin, 1.6):
                continue
            eco_note = f", presque le prix d'un billet éco"
        xp, uxp = xp_of(cfg, t)
        tag = "Prix exceptionnel — " if ratio <= error_ratio else ""
        hubs = [s[1] for s in t.segments[:2] if s[1] not in cfg.expand(d) and s[1] != t.origin][:1]
        via = f", escale à {cfg.city_name(cfg.city_of(hubs[0]))}" if hubs else ", vol direct"
        lines = [f"{tag}{n(t.price_eur)} € aller-retour par personne (habituellement ~{n(round_to(u, 10))} € "
                 f"sur cette ligne{eco_note})",
                 f"Par exemple du {names.day(t.out_date)} au {names.day(t.back_date)} {t.back_date.year}",
                 f"{names.airlines(t.carriers)}{via}" + (f" · environ {xp} XP Flying Blue, "
                                                          f"{t.price_eur / xp:.0f} € par XP" if xp else "")]
        title = f"{cfg.city_name(o)} ⇄ {cfg.city_name(d)} · {CABIN_FR.get(cabin, cabin)}"
        deal = Deal("cash", f"cash|{cabin}|{o}|{d}|{t.window}", t.price_eur, ratio, title, lines,
                    [("Voir ce vol sur Google Vols", L.google_flights(t.origin, t.dest, t.out_date, t.back_date,
                                                                       cabin=cabin, airlines=t.carriers))])
        if set(t.carriers) <= AF_KL:
            site = "https://wwws.airfrance.fr" if "AF" in t.carriers else "https://www.klm.fr"
            deal.alt = ("airfrance.fr" if "AF" in t.carriers else "klm.fr",
                        L.afkl(t.origin, t.dest, t.out_date, t.back_date, cabin=cabin, site=site))
        deal.meta = {"city": d, "checkin": t.out_date.isoformat(), "checkout": t.back_date.isoformat(),
                     "airline": names.airlines(t.carriers), "example_dates": True}
        deal.strong = ratio <= error_ratio
        deal.haul = getattr(t, "haul", "long")
        deal.cabin = cabin
        deal.price_eur = t.price_eur
        deal.badge_kind = "skyteam"
        deal.badge = ("Air France · KLM" if set(t.carriers) <= AF_KL else "Alliance SkyTeam") + \
            " · compte pour Flying Blue"
        deals.append(deal)
    # economy first (what the parents prefer), then by size of the discount
    deals.sort(key=lambda x: (0 if x.cabin == "economy" else 1, x.ratio))
    log.info("skyteam cash: %d routes, %d deals", len(by_route), len(deals))
    return deals


# ---------------------------------------------------------------------------
# 3. Week-ends
# ---------------------------------------------------------------------------
def weekend_deals(cfg: Config, legs: list[Leg], store: Store, today: dt.date, record: bool) -> list[Deal]:
    w = cfg.weekend
    home, dests = cfg.home, set(w.get("destinations", []))
    program = cfg.awards.get("program", "flyingblue")
    mv = cfg.mile_value
    outs: dict[str, dict[dt.date, Leg]] = defaultdict(dict)
    backs: dict[str, dict[dt.date, Leg]] = defaultdict(dict)

    def cost(l: Leg) -> float:
        return l.cost_eur(mv) if l.kind == "award" else l.taxes_eur

    for l in legs:
        if l.kind == "award" and (l.program != program or l.cabin != "economy"):
            continue
        if l.origin_city == home and l.dest_city in dests:
            cur = outs[l.dest_city].get(l.date)
            if cur is None or cost(l) < cost(cur):
                outs[l.dest_city][l.date] = l
        elif l.dest_city == home and l.origin_city in dests:
            cur = backs[l.origin_city].get(l.date)
            if cur is None or cost(l) < cost(cur):
                backs[l.origin_city][l.date] = l

    deals = []
    for d in dests:
        combos = []
        for d1, o in outs.get(d, {}).items():
            if d1.weekday() not in w.get("out_days", [3, 4]):
                continue
            for d2, r in backs.get(d, {}).items():
                nights = (d2 - d1).days
                if int(w.get("min_nights", 2)) <= nights <= int(w.get("max_nights", 3)) \
                        and d2.weekday() in w.get("back_days", [6, 0]):
                    combos.append((round(cost(o) + cost(r), 2), d1, d2, o, r))
        if len(combos) < 4:
            continue
        totals = [c[0] for c in combos]
        # "usual" = median of the best price of each weekend (not of every out x back pair)
        per_weekend: dict[dt.date, float] = {}
        for t, d1, _, _, _ in combos:
            per_weekend[d1] = min(per_weekend.get(d1, t), t)
        if len(per_weekend) < 4:
            continue
        usual_hist, _ = store.usual("weekend", "economy", home, d, today)
        usual = statistics.median(list(per_weekend.values()) + ([usual_hist] if usual_hist else []))
        if record:
            store.record_min("weekend", "economy", home, d, statistics.median(list(per_weekend.values())), today)
        total, d1, d2, o, r = min(combos)
        ratio = total / usual
        if total > float(w.get("max_price_eur", 180)) or 100 * (1 - ratio) < float(w.get("min_discount_pct", 30)):
            continue

        def part(l: Leg) -> str:
            if l.kind == "award":
                return f"{n(l.miles)} miles + {n(l.taxes_eur)} € ({names.airlines(l.carriers)})"
            return f"{n(l.taxes_eur)} €"
        nights = (d2 - d1).days
        lines = [f"{n(total)} € aller-retour par personne (habituellement ~{n(round_to(usual, 5))} € sur cette ligne)",
                 f"Du {names.day(d1)} au {names.day(d2)} · {nights} nuit{'s' if nights > 1 else ''} sur place"]
        # flexibility: same departure, a longer stay for about the same price
        flex = []
        for k in range(int(w.get("max_nights", 3)) + 1, int(w.get("flex_max_nights", 5)) + 1):
            rb = backs.get(d, {}).get(d1 + dt.timedelta(days=k))
            if rb and cost(o) + cost(rb) <= total * 1.3 + 10:
                flex.append(f"{k} nuits pour {n(cost(o) + cost(rb))} €")
        if flex:
            lines.append("Ça marche aussi en " + " ou ".join(flex[:2]))
        deal = Deal("weekend", f"weekend|{d}|{d1}|{d2}", total, ratio,
                    f"{cfg.city_name(home)} ⇄ {cfg.city_name(d)}", lines,
                    [("Voir ce vol sur Google Vols", L.google_flights(o.origin, o.dest, d1, d2))])
        deal.price_eur = total
        deal.meta = {"src": o.origin, "dst": o.dest, "back_src": r.origin, "d1": d1.isoformat(),
                     "d2": d2.isoformat(), "award": o.kind == "award" or r.kind == "award",
                     "city": d, "checkin": d1.isoformat(), "checkout": d2.isoformat()}
        deals.append(deal)
    deals.sort(key=lambda x: x.ratio)
    log.info("weekends: %d deals", len(deals))
    return deals
