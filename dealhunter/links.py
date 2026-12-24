"""Booking links that open with airports, dates and passengers already filled in."""
from __future__ import annotations

import base64
import datetime as dt
from urllib.parse import quote, urlencode


# --- Google Flights: the `tfs` parameter is a base64 protobuf of the search -----------------
def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num: int, wire: int, payload: bytes | int) -> bytes:
    key = _varint((num << 3) | wire)
    if wire == 0:
        return key + _varint(int(payload))
    return key + _varint(len(payload)) + payload


def _leg(date: dt.date, o: str, d: str, airlines: list[str] | None = None) -> bytes:
    out = _field(2, 2, date.isoformat().encode())
    for a in airlines or []:
        out += _field(6, 2, a.encode())              # only these airlines
    return out + _field(13, 2, _field(2, 2, o.encode())) + _field(14, 2, _field(2, 2, d.encode()))


CABIN_CODE = {"economy": 1, "premium": 2, "business": 3, "first": 4}


def google_flights(o: str, d: str, d1: dt.date, d2: dt.date | None = None, adults: int = 1,
                   cabin: str = "economy", airlines: list[str] | None = None) -> str:
    msg = _field(3, 2, _leg(d1, o, d, airlines))
    if d2:
        msg += _field(3, 2, _leg(d2, d, o, airlines))
    for _ in range(adults):
        msg += _field(8, 0, 1)                       # passenger: adult
    msg += _field(9, 0, CABIN_CODE.get(cabin, 1))    # seat class
    msg += _field(19, 0, 1 if d2 else 2)             # round trip / one way
    tfs = base64.urlsafe_b64encode(msg).decode().rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=fr&gl=FR&curr=EUR"


# --- airlines ------------------------------------------------------------------------------
def easyjet(o: str, d: str, d1: dt.date, d2: dt.date | None, adults: int = 1) -> str:
    q = {"lang": "FR", "dep": o, "dest": d, "dd": d1.isoformat(), "apax": adults, "cpax": 0, "ipax": 0,
         "isOneWay": "off" if d2 else "on"}
    if d2:
        q["rd"] = d2.isoformat()
    return "https://www.easyjet.com/deeplink?" + urlencode(q)


def ryanair(o: str, d: str, d1: dt.date, d2: dt.date | None, adults: int = 1) -> str:
    q = {"adults": adults, "teens": 0, "children": 0, "infants": 0, "dateOut": d1.isoformat(),
         "isConnectedFlight": "false", "isReturn": "true" if d2 else "false", "discount": 0,
         "originIata": o, "destinationIata": d}
    if d2:
        q["dateIn"] = d2.isoformat()
    return "https://www.ryanair.com/fr/fr/trip/flights/select?" + urlencode(q)


def afkl(o: str, d: str, d1: dt.date, d2: dt.date | None, adults: int = 1, cabin: str = "economy",
         site: str = "https://wwws.airfrance.fr", miles: bool = False) -> str:
    """Air France / KLM search with airports, dates, cabin and passengers filled in;
    miles=True opens the "Réserver avec des Miles" search (log in to the Flying Blue account first)."""
    conn = f"{o}:A-{d1:%Y%m%d}>{d}:A" + (f"-{d2:%Y%m%d}>{o}:A" if d2 else "")
    pax = f"{adults}:0:0:0:0:0:0:0"
    cab = {"economy": "ECONOMY", "premium": "PREMIUM", "business": "BUSINESS", "first": "FIRST"}.get(cabin, "ECONOMY")
    return (f"{site}/search/offers?pax={pax}&cabinClass={cab}&activeConnection=0&connections={quote(conn, safe=':')}"
            + ("&bookingFlow=REWARD" if miles else ""))


def booking_hotels(city: str, checkin: dt.date, checkout: dt.date, adults: int = 2, hotel: str = "") -> str:
    q = {"ss": f"{hotel}, {city}" if hotel else city, "checkin": checkin.isoformat(), "checkout": checkout.isoformat(),
         "group_adults": adults, "no_rooms": 1, "group_children": 0, "lang": "fr"}
    return "https://www.booking.com/searchresults.fr.html?" + urlencode(q)


MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December"]


def google_hotels(hotel: str, city_en: str, checkin: dt.date, checkout: dt.date) -> str:
    """Google Hotels on this hotel with the stay dates filled in. Dates must be written in English
    inside the query (checked in a browser: the checkin/checkout URL parameters are ignored)."""
    def d(x: dt.date) -> str:
        return f"{MONTHS_EN[x.month - 1]} {x.day} {x.year}"
    q = f"{hotel} {city_en} {d(checkin)} to {d(checkout)}"
    return "https://www.google.com/travel/search?" + urlencode({"q": q, "hl": "fr", "gl": "FR", "curr": "EUR"})
