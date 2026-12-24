"""HTML e-mail for the parents: few deals, big prices, one button each. Inline CSS only
(e-mail clients ignore <style> blocks), table layout, 600 px wide, readable on a phone."""
from __future__ import annotations

import datetime as dt
import html
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from . import links as L
from .models import Deal

log = logging.getLogger(__name__)

# Sections are chosen by WHO flies (the parents care about Flying Blue vs low-cost), not by data source.
SECTIONS = [
    ("skyteam", "Avec Air France · KLM", "Billets payés : ils rapportent des miles et des XP Flying Blue."),
    ("lowcost", "Petits prix low-cost", "easyJet, Volotea, Ryanair… Très bon marché, mais sans miles Flying Blue et avec le bagage en supplément."),
    ("miles", "Avec les miles Flying Blue", "Rare. Un billet Prime peut être réservé pour un proche avec ses miles."),
]
BADGE = {"skyteam": ("#eef2fa", "#14213d"), "lowcost": ("#f7f1e8", "#7a5a2e"), "miles": ("#eef5f0", "#2f5d46")}
# airline name colour at the top of each card
AIRLINE_COLOUR = {"easyjet": "#e0610e", "ryanair": "#0d3a8c", "volotea": "#b0187a", "vueling": "#b8860b",
                  "transavia": "#00a16b", "air france": "#0b2f7a", "klm": "#0a7ec2"}
KIND_COLOUR = {"skyteam": "#0b2f7a", "lowcost": "#c2570c", "miles": "#2f5d46"}
# Quiet, premium palette: deep navy ink, one blue for destinations, a thin gold line for detail.
INK, MUTED, LINE, BG, CARD, BUTTON, HOT = "#14213d", "#5c6475", "#e6e2d8", "#f4f3ef", "#ffffff", "#14213d", "#9c2f2f"
DEST = "#1f5fbf"
GOLD = "#b39256"
FONT = "Georgia,'Times New Roman',serif"
SANS = "-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def _date(now: dt.datetime) -> str:
    return f"{JOURS_LONG[now.weekday()]} {now.day} {MOIS_LONG[now.month - 1]} {now.year}"


JOURS_LONG = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS_LONG = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
             "novembre", "décembre"]


def _esc(x: str) -> str:
    return html.escape(x, quote=False)


def _money(x: float) -> str:
    return f"{x:,.0f}".replace(",", "\u202f")


def group(deals: dict[str, list[Deal]]) -> dict[str, list[Deal]]:
    out: dict[str, list[Deal]] = {"skyteam": [], "lowcost": [], "miles": []}
    for sec in ("cash", "weekend", "awards"):
        for d in deals.get(sec) or []:
            out[d.badge_kind if d.badge_kind in out else "lowcost"].append(d)
    return out


def _hotels_block(h: dict | None, travellers: int, stay: tuple | None = None) -> str:
    if not h or not h.get("picks"):
        return ""
    head = "Où dormir pas cher (notes des voyageurs)"
    if h.get("deal") and h.get("avg3"):
        head += f" · nettement sous le prix moyen d'un 3 étoiles ici (~{_money(h['avg3'])} € la nuit)"
    rows = "".join(
        f'<div style="margin-top:3px">• <a href="{html.escape(_booking(p, stay, travellers))}" style="color:{INK};text-decoration:underline">'
        f'{_esc(p["name"])}</a> — {str(p["rating"]).replace(".", ",")}/10 ({_money(p["reviews"])} avis), '
        f'{_money(p["night"])} € la nuit pour {"vous deux" if travellers == 2 else str(travellers) + " personnes"}'
        + (f', à {str(p["km"]).replace(".", ",")} km du centre' if p.get("km") is not None else "") + '</div>'
        for p in h["picks"])
    return (f'<div style="font-family:{SANS};font-size:13px;color:{MUTED};line-height:1.45;margin-top:16px;'
            f'padding-top:12px;border-top:1px dashed {LINE}"><div style="font-weight:600;color:{INK}">{_esc(head)}</div>'
            f'{rows}</div>')


def _booking(p: dict, stay: tuple | None, travellers: int) -> str:
    """Google Hotels on this place, dates filled in (Booking.com links lose the hotel and the dates)."""
    if not stay or len(stay) < 3:
        return p.get("url", "")
    return L.google_hotels(p["name"], stay[2], stay[0], stay[1])


def _title(d: Deal, home: str) -> str:
    """'Bordeaux – Faro' in one face and size, the destination in blue; cabin as a small caption."""
    head, _, rest = d.title.partition(" · ")
    sep = " ⇄ " if " ⇄ " in head else (" → " if " → " in head else None)
    origin, dest = (head.split(sep)[0], head.split(sep)[-1]) if sep else (home, head)
    cabin = (f'<div style="font-family:{SANS};font-size:12px;letter-spacing:.12em;text-transform:uppercase;'
             f'color:{MUTED};margin-top:4px">{_esc(rest)}</div>' if rest else "")
    return (f'<div style="font-family:{FONT};font-size:26px;line-height:1.2;color:{INK};margin-top:14px">'
            f'{_esc(origin)} <span style="color:{GOLD}">{(sep or " ⇄ ").strip()}</span> '
            f'<span style="color:{DEST}">{_esc(dest)}</span></div>{cabin}')


def _airline_row(d: Deal) -> str:
    """'EASYJET · low-cost, sans miles' — the airline in its colour, then what it means."""
    m = d.meta or {}
    rest = d.badge.split(" · ")[-1] if d.badge else ""
    name = m.get("airline") or (d.badge.rsplit(" · ", 1)[0] if " · " in d.badge else d.badge)
    low = name.lower()
    colour = next((c for k, c in AIRLINE_COLOUR.items() if k in low), KIND_COLOUR.get(d.badge_kind, INK))
    if not name:
        return ""
    return (f'<div style="font-family:{SANS};font-size:13px;letter-spacing:.06em">'
            f'<span style="font-weight:800;text-transform:uppercase;color:{colour}">{_esc(name)}</span>'
            + (f' <span style="color:{MUTED}">· {_esc(rest)}</span>' if rest and rest != name else "") + '</div>')


def _dates_block(d: Deal, line: str | None) -> str:
    """The dates, big enough to be seen at a glance; the flight times right under them."""
    m = d.meta or {}
    stay = _stay(d)
    if stay:
        a, b = stay[0], stay[1]
        main = f"{_day_cap(a)} → {_day_cap(b)}"
        nights = (b - a).days
        sub = ("Exemple de dates · " if m.get("example_dates") else "") + \
              f"{nights} nuit{'s' if nights > 1 else ''} sur place"
    elif line:
        main, sub = line, ""
    else:
        return ""
    times = m.get("times", "")
    return (f'<div style="margin-top:14px;padding:10px 14px;background:#f7f6f2;border-left:3px solid {GOLD}">'
            f'<div style="font-family:{SANS};font-size:17px;font-weight:700;color:{INK}">{_esc(main)}</div>'
            + (f'<div style="font-family:{SANS};font-size:13px;color:{MUTED};margin-top:2px">{_esc(sub)}</div>' if sub else "")
            + (f'<div style="font-family:{SANS};font-size:14px;color:{INK};margin-top:6px">{_esc(times)}</div>' if times else "")
            + '</div>')


def _day_cap(x: dt.date) -> str:
    j = ["Lun.", "Mar.", "Mer.", "Jeu.", "Ven.", "Sam.", "Dim."][x.weekday()]
    mo = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
    return f"{j} {x.day} {mo[x.month - 1]}"


def _card(d: Deal, travellers: int, home: str = "Bordeaux") -> str:
    first, rest = (d.lines[0], d.lines[1:]) if d.lines else ("", [])
    hot = first.startswith("Prix exceptionnel") or first.startswith("Anomalie")
    first = first.replace("Prix exceptionnel — ", "").replace("Anomalie — ", "")
    price, _, detail = first.partition(" (")
    detail = detail[:-1] if detail.endswith(")") else detail
    date_line = next((x for x in rest if x.startswith("Du ") or x.startswith("Par exemple du ")), None)
    rest = [x for x in rest if x != date_line and not x.startswith("Vols les moins chers")]
    hot_tag = (f'<div style="font-family:{SANS};font-size:12px;font-weight:700;color:{HOT};margin-top:6px">'
               f'Prix rarement vu</div>' if hot else "")
    price = price.replace(" par personne", "")
    per = "par personne" + (f" · {_money(d.price_eur * travellers)} € pour vous deux" if d.price_eur and travellers > 1 else "")
    both = (f'<div style="font-family:{SANS};font-size:14px;color:{INK};margin-top:2px">{_esc(per)}</div>'
            if d.price_eur else "")
    rows = "".join(f'<div style="font-family:{SANS};font-size:14px;color:{MUTED};line-height:1.5;margin-top:6px">'
                   f'{_esc(x)}</div>' for x in rest if x)
    buttons = "".join(
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:16px"><tr><td '
        f'style="background:{BUTTON};border-radius:2px"><a href="{html.escape(u)}" style="display:inline-block;'
        f'font-family:{SANS};font-size:13px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;'
        f'color:#ffffff;text-decoration:none;padding:12px 22px">{_esc(lbl)}</a></td></tr></table>'
        for lbl, u in d.links if u)
    alt = (f'<div style="font-family:{SANS};font-size:13px;color:{MUTED};margin-top:6px">ou directement sur '
           f'<a href="{html.escape(d.alt[1])}" style="color:{BUTTON}">{_esc(d.alt[0])}</a></div>' if d.alt else "")
    return (f'<tr><td style="background:{CARD};border:1px solid {LINE};border-top:2px solid {GOLD};border-radius:2px;'
            f'padding:24px 26px 26px">'
            f'{_airline_row(d)}{hot_tag}{_title(d, home)}'
            f'<div style="font-family:{SANS};font-size:21px;font-weight:600;color:{INK};margin-top:12px">{_esc(price)}</div>{both}'
            f'<div style="font-family:{SANS};font-size:13px;color:{MUTED};margin-top:2px">{_esc(detail)}</div>'
            f'{_dates_block(d, date_line)}{rows}{buttons}{alt}{_hotels_block(d.hotels, travellers, _stay(d))}</td></tr>'
            f'<tr><td style="height:14px"></td></tr>')


def _stay(d: Deal):
    m = d.meta or {}
    try:
        from .hotels import centres
        city_en = centres().get(m.get("city", ""), {}).get("q", "")
        return dt.date.fromisoformat(m["checkin"]), dt.date.fromisoformat(m["checkout"]), city_en
    except (KeyError, ValueError):
        return None


def render(deals: dict[str, list[Deal]], now: dt.datetime, greeting: str = "", travellers: int = 2,
           title: str = "Les coups de bambou de la semaine", home: str = "Bordeaux") -> tuple[str, str]:
    """Returns (html, plain text)."""
    groups = group(deals)
    total = sum(map(len, groups.values()))
    hello = f"Bonjour {greeting}," if greeting else "Bonjour,"
    intro = ("Voici " + ("le petit coup de bambou repéré" if total == 1 else f"les {total} coups de bambou repérés")
             + " au départ de Bordeaux. Les prix bougent vite : si quelque chose vous tente, mieux vaut regarder "
               "dans la journée.")
    parts, text = [], [hello, "", intro, ""]
    for key, name, sub in SECTIONS:
        items = groups[key]
        if not items:
            continue
        parts.append(f'<tr><td style="padding:30px 2px 12px"><div style="font-family:{SANS};font-size:12px;'
                     f'font-weight:600;letter-spacing:.16em;text-transform:uppercase;color:{GOLD}">{_esc(name)}</div>'
                     f'<div style="font-family:{SANS};font-size:14px;color:{MUTED};margin-top:5px;line-height:1.5">'
                     f'{_esc(sub)}</div></td></tr>')
        parts += [_card(d, travellers, home) for d in items]
        text += [name.upper(), sub, ""]
        for d in items:
            text += [d.title, d.badge, *[x for x in d.lines if x]]
            if d.price_eur and travellers > 1:
                text.append(f"{_money(d.price_eur * travellers)} € pour vous deux")
            text += [f"{lbl} : {u}" for lbl, u in d.links if u]
            if d.alt:
                text.append(f"ou directement sur {d.alt[0]} : {d.alt[1]}")
            if d.hotels and d.hotels.get("picks"):
                text.append("Où dormir : " + " ; ".join(f"{p['name']} {p['rating']}/10, {_money(p['night'])} €/nuit"
                                                       for p in d.hotels["picks"]))
            text.append("")
    summary = " · ".join(
        f"{d.title.split(' · ')[0].split(' ⇄ ')[-1].split(' → ')[-1]} {_money(d.price_eur)} €"
        for key, _, _ in SECTIONS for d in groups[key] if d.price_eur)
    bye = "Bons voyages !"
    foot = f"Prix par personne, relevés le {_date(now)}. Tarifs les plus bas, souvent sans bagage en soute."
    body = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{_esc(title)}</title></head>
<body style="margin:0;padding:0;background:{BG}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{BG}">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px">
<tr><td style="padding:0 2px">
<div style="font-family:{SANS};font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:{MUTED}">{_esc(_date(now))}</div>
<div style="font-family:{FONT};font-size:30px;color:{INK};margin-top:6px;line-height:1.2">{_esc(title)}</div>
<div style="width:48px;height:2px;background:{GOLD};margin-top:14px"></div>
<div style="font-family:{SANS};font-size:16px;color:{INK};margin-top:16px">{_esc(hello)}</div>
<div style="font-family:{SANS};font-size:16px;color:{INK};margin-top:6px;line-height:1.55">{_esc(intro)}</div>
{f'<div style="font-family:{SANS};font-size:15px;font-weight:600;color:{DEST};margin-top:10px">{_esc(summary)}</div>' if summary else ''}
</td></tr>
{''.join(parts)}
<tr><td style="padding:8px 2px 0;border-top:1px solid {LINE}">
<div style="font-family:{FONT};font-size:17px;color:{INK};margin-top:14px">{_esc(bye)}</div>
<div style="font-family:{SANS};font-size:12px;color:{MUTED};margin-top:10px">{_esc(foot)}</div>
</td></tr>
</table></td></tr></table></body></html>"""
    if summary:
        text.insert(3, summary)
    text += [bye, "", foot]
    return body, "\n".join(text)


def send(subject: str, html_body: str, text_body: str) -> bool:
    host, user, pwd, to = (os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO"))
    if not all((host, user, pwd, to)):
        log.info("E-mail not configured (SMTP_HOST / SMTP_USER / SMTP_PASSWORD / ALERT_EMAIL_TO)")
        return False
    recipients = [x.strip() for x in to.split(",") if x.strip()]
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, os.getenv("SMTP_FROM", user), ", ".join(recipients)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT") or 465), timeout=30) as s:
            s.login(user, pwd)
            s.send_message(msg, to_addrs=recipients)
        log.info("E-mail sent to %d recipient(s)", len(recipients))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("E-mail failed: %s", e)
        return False
