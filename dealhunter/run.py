"""Bordeaux: one scan -> a short e-mail of real deals (Telegram copy optional).

--mode deep  : miles + cash (Skiplagged week-ends, Kiwi SkyTeam). ~15 min, once a day.
--mode quick : miles only, cash re-used from the last deep scan. ~7 min.
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from . import deals as D
from . import digest, emailer, notify
from . import links as L
from . import names
from . import partner
from .hotels import Hotels
from .montage import Montage
from .names import n as n_
from .config import ROOT, Config
from .kiwi import KiwiSkyTeam
from .models import Leg, RoundTrip
from .seats import SeatsAero
from .skiplagged import Skiplagged, choose_flight
from .store import Store

log = logging.getLogger("dealhunter")


def far_list(cfg: Config) -> list[str]:
    only = cfg.awards.get("home_destinations", {}).get(cfg.home, [])
    return [a for a in only if cfg.distance_km(cfg.home, a) >= float(cfg.awards.get("longhaul_min_km", 3000))]


def award_jobs(cfg: Config, network: list[str]) -> list[tuple[list[str], list[str], str]]:
    aw = cfg.awards
    min_km = float(aw.get("longhaul_min_km", 3000))
    homes = cfg.home_group
    home_airports = {a for h in homes for a in cfg.expand(h)}
    far = [a for a in network if a not in home_airports
           and min_km <= cfg.distance_km("PAR", a) < float("inf")]
    chunk = int(aw.get("chunk", 15))
    jobs = []
    for cabin in aw.get("cabins", ["economy", "business"]):
        only = aw.get("home_destinations", {})      # seats.aero only searches routes it tracks
        for h in homes:
            origins = cfg.expand(h)
            dests = [a for a in far if a in only[h]] if h in only else far
            for i in range(0, len(dests), chunk):
                part = dests[i:i + chunk]
                jobs += [(origins, part, cabin), (part, origins, cabin)]
    if cfg.weekend.get("enabled", True):
        eu = [a for c in cfg.weekend.get("destinations", []) for a in cfg.expand(c)][:100]
        only = aw.get("home_destinations", {})
        if cfg.home in only:
            eu = [a for a in eu if a in only[cfg.home]]
        home = cfg.expand(cfg.home)
        if eu:
            jobs += [(home, eu, "economy"), (eu, home, "economy")]
    log.info("awards: %d long-haul destinations, %d jobs", len(far), len(jobs))
    return jobs


def weekend_pairs(cfg: Config):
    w = cfg.weekend
    return ([(cfg.home, d, list(w.get("out_days", [3, 4]))) for d in w.get("destinations", [])] +
            [(d, cfg.home, list(w.get("back_days", [6, 0]))) for d in w.get("destinations", [])])


def hhmm(t: str) -> str:
    """'09:50' -> '9h50'"""
    h, m = t.split(":")
    return f"{int(h)}h{m}"


def rt_to_dict(t: RoundTrip) -> dict:
    d = t.__dict__.copy()
    d["out_date"], d["back_date"] = t.out_date.isoformat(), t.back_date.isoformat()
    return d


def rt_from_dict(d: dict) -> RoundTrip:
    d = dict(d)
    d["out_date"], d["back_date"] = dt.date.fromisoformat(d["out_date"]), dt.date.fromisoformat(d["back_date"])
    d["segments"] = [tuple(s) for s in d["segments"]]
    return RoundTrip(**d)


def run_fb_alert(cfg: Config, store: Store, args) -> int:
    """Daily: Flying Blue round trips from Bordeaux that clearly beat the market -> e-mail now."""
    from . import fbalert
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    today = now.date().isoformat()
    if args.once_a_day:
        row = store.db.execute("SELECT run_day FROM cache WHERE name='fb_alert_day'").fetchone()
        if row and row[0] == today:
            print("Alerte Flying Blue du jour déjà faite : rien à faire.")
            return 0
    alerts = fbalert.Mayday(cfg).scan(store, now)
    store.put_cache("fb_alert_day", [], now.date())
    if not alerts:
        print("(pas de deal Flying Blue exceptionnel aujourd'hui)")
        return 0
    alerts.sort(key=lambda a: a["price"] / (a["usual"] or a["price"]))
    deals = [fbalert.to_deal(cfg, a) for a in alerts[:3]]
    dg = cfg.digest
    hc = cfg.raw.get("hotels", {})
    if hc.get("enabled", True):
        ho = Hotels(float(hc.get("min_rating", 8.0)), int(hc.get("min_reviews", 100)), float(hc.get("max_km", 3.0)),
                    int(dg.get("travellers", 2)))
        for d in deals:
            m = d.meta
            d.hotels = ho.suggest(m["city"], dt.date.fromisoformat(m["checkin"]),
                                  dt.date.fromisoformat(m["checkout"]), int(hc.get("count", 2)))
    greeting = os.getenv("EMAIL_GREETING") or dg.get("greeting", "")
    base = os.getenv("EMAIL_SUBJECT") or dg.get("subject", "Coup de bambou au départ de Bordeaux")
    top = deals[0]
    dest = top.title.split(" · ")[0].split(" ⇄ ")[-1]
    subject = f"{base} · Air France : {dest} à {n_(top.price_eur)} €" + \
        (f" (et {len(deals) - 1} autre{'s' if len(deals) > 2 else ''})" if len(deals) > 1 else "")
    html_body, text_body = emailer.render({"cash": deals}, now, greeting, int(dg.get("travellers", 2)),
                                          title="Coup de bambou Air France", home=cfg.city_name(cfg.home))
    if args.dry_run:
        print(subject)
        print(text_body)
        return 0
    if emailer.send(subject, html_body, text_body):
        for a in alerts[:3]:
            store.mark_alerted(a["key"], a["price"], now)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dealhunter", description="SkyTeam / Flying Blue deal hunter")
    ap.add_argument("--config", default=str(ROOT / "config.toml"))
    ap.add_argument("--db", default=str(ROOT / "state" / "history.sqlite"))
    ap.add_argument("--report", default=str(ROOT / "reports" / "latest.md"))
    ap.add_argument("--mode", choices=["deep", "quick"], default="deep")
    ap.add_argument("--dry-run", action="store_true", help="n'envoie rien, affiche le message")
    ap.add_argument("--all", action="store_true", help="ignore l'anti-doublon")
    ap.add_argument("--test-telegram", action="store_true", help="envoie un message de test et s'arrête")
    ap.add_argument("--test-email", action="store_true", help="renvoie le dernier e-mail généré et s'arrête")
    ap.add_argument("--once-a-day", action="store_true", help="ne fait rien si le scan du jour a déjà tourné")
    ap.add_argument("--fb-alert", action="store_true", help="alerte Flying Blue quotidienne (e-mail immédiat)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.test_telegram:
        ok = notify.telegram(["<b>SkyTeam Deal Hunter</b> est bien connecté. Les deals arriveront ici."])
        print("Telegram OK" if ok else "Telegram KO (voir l'erreur ci-dessus)")
        return 0 if ok else 1

    if args.test_email:
        path = os.path.join(os.path.dirname(args.report), "email.html")
        body = open(path).read() if os.path.exists(path) else "<p>Test Bordeaux Deal Hunter</p>"
        subj = os.getenv("EMAIL_SUBJECT") or "Coup de bambou au départ de Bordeaux"
        ok = emailer.send(subj, body, "Coups de bambou au départ de Bordeaux")
        print("E-mail OK" if ok else "E-mail KO (voir l'erreur ci-dessus)")
        return 0 if ok else 1

    cfg = Config(args.config)
    store = Store(args.db)
    if args.fb_alert:
        rc = run_fb_alert(cfg, store, args)
        store.close()
        return rc
    if args.once_a_day:
        row = store.db.execute("SELECT run_day FROM cache WHERE name='weekend_cash'").fetchone()
        if row and row[0] == dt.datetime.now(dt.timezone.utc).date().isoformat():
            print("Scan du jour déjà fait : rien à faire.")
            store.close()
            return 0
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    today = now.date()
    deep = args.mode == "deep"

    sa = SeatsAero(cfg)
    network = sa.network(ROOT / "state" / "network.json")
    stats: dict[str, int] = {}

    def scan_weekend_cash() -> list[Leg]:
        sk = Skiplagged(cfg)
        legs = sk.scan(weekend_pairs(cfg))
        stats["skiplagged"] = sk.calls
        return legs

    def scan_skyteam() -> list[RoundTrip]:
        kw = KiwiSkyTeam(cfg)
        trips = kw.scan(today)
        stats["kiwi"] = kw.calls
        return trips

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_week = ex.submit(scan_weekend_cash) if deep and cfg.weekend.get("enabled", True) else None
        f_sky = ex.submit(scan_skyteam) if deep and cfg.skyteam_cash.get("enabled", True) else None
        award_legs = sa.scan(award_jobs(cfg, network))
        if partner.available() and deep:
            # seats.aero Pro: the long-haul lines tracked from Bordeaux, ~1 year ahead
            only = cfg.awards.get("home_destinations", {}).get(cfg.home, [])
            far = [a for a in only if cfg.distance_km(cfg.home, a) >= float(cfg.awards.get("longhaul_min_km", 3000))]
            if far:
                ps = partner.PartnerSeats(cfg, int(cfg.awards.get("pro_max_calls", 40)))
                award_legs += ps.scan(cfg.expand(cfg.home), far, cfg.awards.get("cabins", ["economy", "business"]),
                                      int(cfg.awards.get("pro_days", 330)))
                stats["seats.aero-pro"] = ps.calls
            # seats.aero barely tracks Bordeaux (4 lines): Flying Blue awards from Paris / Amsterdam,
            # reached from Bordeaux with an Air France / KLM connection, often at the same price in miles
            hubs = cfg.awards.get("via_hubs", [])
            if hubs:
                min_km = float(cfg.awards.get("longhaul_min_km", 3000))
                hub_ap = [a for h in hubs for a in cfg.expand(h)]
                hub_far = [a for a in network if a not in hub_ap and a not in cfg.expand(cfg.home)
                           and min_km <= cfg.distance_km(cfg.home, a) < float("inf")]
                ps2 = partner.PartnerSeats(cfg, int(cfg.awards.get("pro_hub_max_calls", 150)))
                award_legs += ps2.scan(hub_ap, hub_far, cfg.awards.get("cabins", ["economy", "business"]),
                                       int(cfg.awards.get("pro_days", 330)))
                stats["seats.aero-pro-hubs"] = ps2.calls
        min_ahead = int(cfg.awards.get("min_days_ahead", 0))
        if min_ahead:
            soon = today + dt.timedelta(days=min_ahead)
            min_km = float(cfg.awards.get("longhaul_min_km", 3000))
            award_legs = [l for l in award_legs
                          if l.date >= soon or cfg.distance_km(l.origin_city, l.dest_city) < min_km]
        stats["seats.aero"] = sa.calls
        week_cash = f_week.result() if f_week else None
        sky = f_sky.result() if f_sky else None

    # cash results are cached so the quick runs can reuse them
    if week_cash:
        store.put_cache("weekend_cash", [l.to_dict() for l in week_cash], today)
    else:
        week_cash = [Leg.from_dict(x) for x in (store.get_cache("weekend_cash") or [])]
    cached_sky = [rt_from_dict(x) for x in (store.get_cache("skyteam_rt", max_age_days=3) or [])]
    if sky is not None:
        scanned = {t.dest_city for t in sky}
        sky = sky + [t for t in cached_sky if t.dest_city not in scanned]
        store.put_cache("skyteam_rt", [rt_to_dict(t) for t in sky], today)
    else:
        sky = cached_sky

    found = {
        "awards": D.award_deals(cfg, award_legs, store, today),
        "cash": D.cash_deals(cfg, sky, store, today, record=deep),
        "weekend": D.weekend_deals(cfg, award_legs + week_cash, store, today, record=deep),
    }
    store.prune(cfg.history_days)

    dg = cfg.digest
    caps = {"awards": int(dg.get("max_awards", 3)), "cash": int(dg.get("max_cash", 3)),
            "weekend": int(dg.get("max_weekends", 3))}
    imp, resend = float(dg.get("min_improvement_pct", 10)), int(dg.get("resend_after_days", 10))
    new = {s: [d for d in found[s] if args.all or store.should_alert(d.key, d.value, imp, resend, now)][:caps[s]]
           for s in found}
    # keep only the very best few overall (exceptional first, then biggest gap to the usual price)
    max_total = int(dg.get("max_total", 99))
    # Air France / KLM / SkyTeam cash first (Flying Blue XP), then the rest by size of the discount
    ranked = sorted(((s != "cash", d.strong is False, d.ratio, s, i)
                     for s in new for i, d in enumerate(new[s])))[:max_total]
    keep = {(s, i) for *_, s, i in ranked}
    new = {s: [d for i, d in enumerate(new[s]) if (s, i) in keep] for s in new}

    notes = ["Miles : données seats.aero en cache, 60 jours maximum. Vérifie sur airfrance.fr avant de transférer "
             "des points (Amex France → Flying Blue 5:4) ; Flying Blue peut mettre un billet en attente.",
             "Cash SkyTeam : Kiwi, aller-retour, jusqu'à 10 mois. Week-ends : prix les plus bas du jour, "
             "bagage cabine non garanti sur les low-cost."]
    report = digest.markdown({s: found[s][:10] for s in found}, now, stats, notes)
    os.makedirs(os.path.dirname(args.report), exist_ok=True)
    with open(args.report, "w") as f:
        f.write(report)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(report)

    # miles: outbound award + best way back (award or cash one-way), valued against the cost of a mile
    if new.get("awards") and cfg.awards.get("montage", True):
        mc = Montage(cfg)
        new["awards"] = mc.apply(new["awards"], 100 * cfg.mile_value,
                                 float(cfg.awards.get("min_cents_per_mile", 1.1)))
        stats["kiwi-montage"] = mc.calls

    # short trips: the cheapest flights of the day (times shown for information) and the airline;
    # only for the few deals actually sent (2 calls each)
    if new.get("weekend"):
        sk = Skiplagged(cfg)
        for d in new["weekend"]:
            m = d.meta
            d1_, d2_ = dt.date.fromisoformat(m["d1"]), dt.date.fromisoformat(m["d2"])
            # Bordeaux: always the cheapest flight of the day (any time); the times are only shown
            out, _ = choose_flight(sk.flight_options(m["src"], m["dst"], d1_), "00:00", "23:59", 0, 0)
            back, _ = choose_flight(sk.flight_options(m["dst"], cfg.home, d2_), "00:00", "23:59", 0, 0)
            found_names = [x["airline"] for x in (out, back) if x and x.get("airline")]
            if not found_names:
                d.badge_kind, d.badge = "lowcost", "Compagnie à vérifier sur Google Vols"
                continue
            d.badge_kind, d.badge = names.carrier_badge(found_names)
            d.meta["airline"] = names.airline_label(found_names)
            codes = names.airline_codes(found_names)
            if codes:   # Google Vols: only these airlines, dates and 1 passenger already set
                d.links = [("Voir ce vol sur Google Vols", L.google_flights(m["src"], m["dst"], d1_, d2_,
                                                                         airlines=codes))]
            if codes == ["U2"]:
                d.alt = ("easyjet.com", L.easyjet(m["src"], m["dst"], d1_, d2_))
            elif codes == ["FR"]:
                d.alt = ("ryanair.com", L.ryanair(m["src"], m["dst"], d1_, d2_))
            elif codes and set(codes) <= {"AF", "KL"}:
                d.alt = ("airfrance.fr", L.afkl(m["src"], m["dst"], d1_, d2_))
            # replace the price line with the price of the flights actually suggested, if they differ
            if out and back:
                d.meta["times"] = (f"Départ {hhmm(out['dep'])} (arrivée {hhmm(out['arr'])}) · "
                                   f"retour {hhmm(back['dep'])} (arrivée {hhmm(back['arr'])})")
                total = round(out["price"] + back["price"])
                if total > d.price_eur + 5:
                    d.meta["times"] += f" · {n_(total)} € avec ces horaires"

    # where to sleep: 2-3 cheap, well-reviewed places near the centre (2 Trivago calls per deal)
    hc = cfg.raw.get("hotels", {})
    if hc.get("enabled", True):
        ho = Hotels(float(hc.get("min_rating", 8.0)), int(hc.get("min_reviews", 100)), float(hc.get("max_km", 3.0)),
                    int(dg.get("travellers", 2)))
        for sec in ("cash", "weekend"):
            for d in new.get(sec, []):
                m = d.meta
                if m.get("city") and m.get("checkin"):
                    d.hotels = ho.suggest(m["city"], dt.date.fromisoformat(m["checkin"]),
                                          dt.date.fromisoformat(m["checkout"]), int(hc.get("count", 3)))
        stats["trivago"] = ho.calls

    total = sum(map(len, new.values()))
    log.info("mode %s | found %s | new %s | calls %s", args.mode,
             {s: len(v) for s, v in found.items()}, {s: len(v) for s, v in new.items()}, stats)
    greeting = os.getenv("EMAIL_GREETING") or dg.get("greeting", "")
    base = os.getenv("EMAIL_SUBJECT") or dg.get("subject", "Coup de bambou au départ de Bordeaux")
    teaser = next((d for sec in ("cash", "awards", "weekend") for d in new.get(sec, [])), None)
    subject = base
    if teaser:
        dest = teaser.title.split(" · ")[0]          # the whole route, in the order of travel
        price = f"{n_(teaser.price_eur)} €" if teaser.price_eur else ""
        subject += f" : {dest}" + (f" à {price}" if price else "") + \
            (f" (et {total - 1} autre{'s' if total > 2 else ''})" if total > 1 else "")
    html_body, text_body = emailer.render(new, now, greeting, int(dg.get("travellers", 2)), home=cfg.city_name(cfg.home))
    with open(os.path.join(os.path.dirname(args.report), "email.html"), "w") as f:
        f.write(html_body)
    if total == 0:
        print("(rien de nouveau à envoyer)")
    elif args.dry_run:
        print(subject)
        print(text_body)
    else:
        sent = emailer.send(subject, html_body, text_body)
        notify.telegram(digest.telegram(new, now))   # optional copy, if Telegram secrets exist
        if sent:
            for items in new.values():
                for d in items:
                    store.mark_alerted(d.key, d.value, now)
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
