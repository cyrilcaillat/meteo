#!/usr/bin/env python3
"""Affiche les observations d'une station Weather Underground (PWS).

Sans option : fiche dans le terminal. Avec --html : page façon "plein écran" de Wunderground.
Avec --serve : petit serveur HTTP local (http://127.0.0.1:PORT/?station=ID) qui renvoie la page.
La station par défaut, les unités, le port et la durée du cache se règlent dans le fichier meteo.conf.
"""
import argparse
import configparser
import html
import os
import re
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

CONFIG_DEFAULTS = {"station": "IPARIS18259", "units": "m", "port": "8765", "cache_seconds": "300", "html_dir": ""}
STATION_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
MAX_CACHED = 50
HEADERS = {"User-Agent": "Mozilla/5.0"}
DASHBOARD = "https://www.wunderground.com/dashboard/pws/{}"
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]

UNITS = {
    "m": dict(t="°C", s="km/h", p="hPa", r="mm", rr="mm/h"),
    "e": dict(t="°F", s="mph", p="inHg", r="in", rr="in/h"),
}

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
COLORS = dict(blue="\033[94m", cyan="\033[96m", green="\033[92m",
              yellow="\033[93m", red="\033[91m", magenta="\033[95m")


def fetch(station, units):
    page = requests.get(DASHBOARD.format(station), headers=HEADERS, timeout=20)
    page.raise_for_status()
    key = re.search(r'"API_KEY":"([a-f0-9]{32})"', page.text)
    if not key:
        raise RuntimeError("clé d'API introuvable dans la page Wunderground")
    api = "https://api.weather.com"
    params = dict(format="json", units=units, apiKey=key.group(1))

    def get(path, **extra):
        r = requests.get(f"{api}/{path}", params={**params, **extra}, headers=HEADERS, timeout=20)
        if r.status_code == 204:
            return None
        r.raise_for_status()
        return r.json()

    pws = dict(stationId=station, numericPrecision="decimal")
    cur = get("v2/pws/observations/current", extraVars=1, **pws)
    if not cur or not cur.get("observations"):
        raise RuntimeError(f"aucune observation pour la station {station}")
    obs = cur["observations"][0]
    day = (get("v2/pws/dailysummary/1day", **pws) or {}).get("summaries", [None])[0]

    # Prévisions et conditions : facultatives, la page reste utilisable sans elles.
    geo = dict(geocode=f"{obs['lat']},{obs['lon']}", language="fr-FR")
    wx = {}
    for name, path in (("forecast", "v3/wx/forecast/daily/15day"),
                       ("current", "v3/wx/observations/current")):
        try:
            wx[name] = get(path, **geo)
        except requests.RequestException:
            wx[name] = None
    try:
        wx["air"] = fetch_air(obs["lat"], obs["lon"])
    except (requests.RequestException, KeyError, ValueError):
        wx["air"] = None
    try:
        wx["sun"] = fetch_sun(obs["lat"], obs["lon"])
    except (requests.RequestException, KeyError, ValueError, IndexError):
        wx["sun"] = None
    return obs, day, wx


# Indice européen (EAQI) : bornes hautes, libellé, couleur officielle.
EAQI = [(20, "Bon", "#50f0e6"), (40, "Correct", "#50ccaa"), (60, "Moyen", "#f0e641"),
        (80, "Médiocre", "#ff5050"), (100, "Mauvais", "#960032"), (10**6, "Très mauvais", "#7d2181")]
# Pollens (grains/m³) : bornes hautes indicatives, libellé, couleur. Pas de norme officielle commune.
POLLEN_LEVELS = [(0, "Aucun", "#c8d6e5"), (10, "Faible", "#7bc043"), (50, "Modéré", "#f5b942"),
                 (200, "Élevé", "#e55039"), (10**9, "Très élevé", "#960032")]
POLLENS = [("Bouleau", "birch_pollen"), ("Aulne", "alder_pollen"), ("Graminées", "grass_pollen"),
           ("Armoise", "mugwort_pollen"), ("Ambroisie", "ragweed_pollen"), ("Olivier", "olive_pollen")]


def fetch_air(lat, lon):
    """Qualité de l'air et pollens modélisés (CAMS Europe) via Open-Meteo ; None si indisponible."""
    fields = ["european_aqi", "pm2_5", "pm10", "nitrogen_dioxide", "ozone", "sulphur_dioxide"] + [k for _, k in POLLENS]
    r = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", headers=HEADERS, timeout=20,
                     params=dict(latitude=lat, longitude=lon, timezone="auto", current=",".join(fields)))
    r.raise_for_status()
    cur = r.json().get("current") or {}
    return cur or None


def fetch_sun(lat, lon):
    """Ensoleillement prévu (aujourd'hui, hier, demain) et durée du jour, en secondes."""
    r = requests.get("https://api.open-meteo.com/v1/forecast", headers=HEADERS, timeout=20,
                     params=dict(latitude=lat, longitude=lon, timezone="auto", past_days=1, forecast_days=2,
                                 daily="sunshine_duration,daylight_duration"))
    r.raise_for_status()
    d = r.json()["daily"]
    return dict(sunshine=d["sunshine_duration"][1], daylight=d["daylight_duration"][1],
                sunshine_next=d["sunshine_duration"][2], daylight_prev=d["daylight_duration"][0])


def hours(seconds):
    m = int(round(seconds / 60))
    return f"{m // 60} h {m % 60:02d}"


def gauge_ring(frac, color):
    r = 38
    circ = 2 * 3.14159 * r
    frac = max(0, min(1, frac))
    return (f'<svg viewBox="0 0 100 100" class="gauge"><circle cx="50" cy="50" r="{r}" fill="none" '
            f'stroke="#e3e3e3" stroke-width="9"/><circle cx="50" cy="50" r="{r}" fill="none" stroke="{color}" '
            f'stroke-width="9" stroke-dasharray="{circ * frac:.1f} {circ:.1f}" transform="rotate(-90 50 50)"/></svg>')


def gauge_aqi(v, color):
    return gauge_ring((v or 0) / 120, color)


def c(text, color, bold=False):
    return f"{BOLD if bold else ''}{COLORS[color]}{text}{RESET}"


def num(v, fmt="{:.1f}"):
    return "--" if v is None else fmt.format(v)


def temp_color(t, unit):
    if t is None:
        return "cyan"
    t = (t - 32) / 1.8 if unit == "e" else t
    return "blue" if t < 5 else "cyan" if t < 15 else "green" if t < 25 else "yellow" if t < 32 else "red"


def uv_label(uv):
    if uv is None:
        return "--", "cyan"
    for limit, label, color in ((3, "Faible", "green"), (6, "Modéré", "yellow"),
                                (8, "Élevé", "yellow"), (11, "Très élevé", "red")):
        if uv < limit:
            return label, color
    return "Extrême", "magenta"


def compass(deg):
    return "--" if deg is None else COMPASS[int((deg % 360) / 22.5 + 0.5) % 16]


def arrow(deg):
    if deg is None:
        return ""
    # La flèche indique la direction vers laquelle souffle le vent.
    return "↓↙←↖↑↗→↘"[int(((deg % 360) + 22.5) // 45) % 8]


def pressure_trend(day):
    trend = (day or {}).get("pressureTrend")
    if trend is None:
        return ""
    return "↗ en hausse" if trend > 0.1 else "↘ en baisse" if trend < -0.1 else "→ stable"


def box(title, lines, width):
    inner = width - 2
    out = [f"┌─ {BOLD}{title}{RESET} " + "─" * max(0, inner - len(title) - 3) + "┐"]
    for line in lines:
        pad = inner - 1 - len(re.sub(r"\033\[[0-9;]*m", "", line))
        out.append(f"│ {line}{' ' * max(0, pad)}│")
    out.append("└" + "─" * inner + "┘")
    return out


def side_by_side(left, right, gap=2):
    height = max(len(left), len(right))
    lw = len(re.sub(r"\033\[[0-9;]*m", "", left[0]))
    left = left + [" " * lw] * (height - len(left))
    right = right + [""] * (height - len(right))
    return [l + " " * gap + r for l, r in zip(left, right)]


def render(obs, day, station, units):
    u = UNITS[units]
    key = "metric" if units == "m" else "imperial"
    m = obs.get(key, {})
    d = (day or {}).get(key, {})
    width = min(shutil.get_terminal_size((100, 24)).columns, 100)
    col = (width - 2) // 2

    temp = m.get("temp")
    wind_dir = obs.get("winddir")
    uv_text, uv_color = uv_label(obs.get("uv"))
    feels = m.get("windChill") if (temp is not None and m.get("windChill") is not None
                                   and m["windChill"] < temp) else m.get("heatIndex", temp)

    out = [c(f" {obs.get('neighborhood') or station}  ({station}) ", "cyan", True)
           + DIM + f"{obs.get('country', '')}  {obs.get('lat')}, {obs.get('lon')}  alt. "
           f"{num(m.get('elev'), '{:.0f}')} m" + RESET,
           DIM + f" Dernière mesure : {obs.get('obsTimeLocal')}" + RESET, ""]

    tiles = [
        box("TEMPÉRATURE", [
            c(f"{num(temp)} {u['t']}", temp_color(temp, units), True),
            f"Ressentie  {num(feels)} {u['t']}",
            f"Point de rosée  {num(m.get('dewpt'))} {u['t']}",
            f"Max {num(d.get('tempHigh'))}  Min {num(d.get('tempLow'))}  Moy {num(d.get('tempAvg'))}",
        ], col),
        box("HUMIDITÉ", [
            c(f"{num(obs.get('humidity'), '{:.0f}')} %", "cyan", True),
            f"Max {num((day or {}).get('humidityHigh'), '{:.0f}')} %  "
            f"Min {num((day or {}).get('humidityLow'), '{:.0f}')} %",
        ], col),
        box("VENT", [
            c(f"{num(m.get('windSpeed'))} {u['s']}", "green", True)
            + f"  {arrow(wind_dir)} {compass(wind_dir)} ({num(wind_dir, '{:.0f}')}°)",
            f"Rafales  {num(m.get('windGust'))} {u['s']}",
            f"Max jour  {num(d.get('windspeedHigh'))}  Rafale max {num(d.get('windgustHigh'))}",
        ], col),
        box("PRESSION", [
            c(f"{num(m.get('pressure'), '{:.2f}')} {u['p']}", "magenta", True),
            pressure_trend(d),
            f"Max {num(d.get('pressureMax'), '{:.2f}')}  Min {num(d.get('pressureMin'), '{:.2f}')}",
        ], col),
        box("PRÉCIPITATIONS", [
            c(f"{num(m.get('precipTotal'), '{:.2f}')} {u['r']}", "blue", True) + " aujourd'hui",
            f"Intensité  {num(m.get('precipRate'), '{:.2f}')} {u['rr']}",
        ], col),
        box("UV & SOLEIL", [
            c(f"UV {num(obs.get('uv'))}", uv_color, True) + f"  {uv_text}",
            f"Rayonnement  {num(obs.get('solarRadiation'))} W/m²",
            f"Max jour  UV {num((day or {}).get('uvHigh'))}  "
            f"{num((day or {}).get('solarRadiationHigh'))} W/m²",
        ], col),
    ]
    for i in range(0, len(tiles), 2):
        out += side_by_side(tiles[i], tiles[i + 1])
    return "\n".join(out)


# ---------------------------------------------------------------- page HTML

def weather_icon(code, night=False):
    """Pictogramme pour un iconCode weather.com."""
    if code is None:
        return "🌡️"
    if code in (3, 4, 37, 38, 47):
        return "⛈️"
    if code in (13, 14, 15, 16, 41, 42, 43, 46):
        return "❄️"
    if code in (5, 6, 7, 8, 10, 18, 35):
        return "🌨️"
    if code in (9, 11, 12, 40, 45):
        return "🌧️"
    if code in (39, 45):
        return "🌦️"
    if code in (19, 20, 21, 22):
        return "🌫️"
    if code in (23, 24):
        return "💨"
    if code in (26, 27):
        return "☁️"
    if code in (28, 29, 30):
        return "🌙" if code == 29 else "⛅"
    if code in (31, 33):
        return "🌙"
    if code in (32, 34, 36):
        return "☀️"
    return "🌤️"


def temp_hex(t, unit):
    if t is None:
        return "#f5b942"
    t = (t - 32) / 1.8 if unit == "e" else t
    stops = [(-10, "#4b7bec"), (0, "#45aaf2"), (10, "#2bcbba"), (18, "#f5b942"), (28, "#f0883e"), (38, "#e55039")]
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        if t <= b:
            return cb if t >= (a + b) / 2 else ca
    return stops[-1][1]


def hm(iso):
    return iso[11:16] if iso else "--"


def gauge_humidity(v):
    r = 38
    circ = 2 * 3.14159 * r
    frac = max(0, min(100, v or 0)) / 100
    return (f'<svg viewBox="0 0 100 100" class="gauge"><circle cx="50" cy="50" r="{r}" fill="none" '
            f'stroke="#e3e3e3" stroke-width="9"/><circle cx="50" cy="50" r="{r}" fill="none" stroke="#4aa3d8" '
            f'stroke-width="9" stroke-dasharray="{circ * frac:.1f} {circ:.1f}" transform="rotate(-90 50 50)"/></svg>')


def gauge_wind(deg):
    ticks = "".join(
        f'<line x1="50" y1="6" x2="50" y2="{12 if i % 9 == 0 else 9}" stroke="#555" stroke-width="{1.4 if i % 9 == 0 else .7}" '
        f'transform="rotate({i * 5} 50 50)"/>' for i in range(72))
    letters = "".join(f'<text x="{x}" y="{y}" font-size="7" text-anchor="middle" fill="#444">{t}</text>'
                      for t, x, y in (("N", 50, 21), ("E", 82, 53), ("S", 50, 86), ("O", 18, 53)))
    needle = ""
    if deg is not None:
        needle = (f'<g transform="rotate({deg} 50 50)"><polygon points="50,24 45,10 55,10" fill="#222"/>'
                  f'<line x1="50" y1="24" x2="50" y2="50" stroke="#bbb" stroke-width="1.5"/></g>')
    return (f'<svg viewBox="0 0 100 100" class="gauge"><circle cx="50" cy="50" r="45" fill="#fff" stroke="#ccc"/>'
            f'{ticks}{letters}{needle}</svg>')


def gauge_pressure(v, lo, hi):
    frac = 0.5 if v is None else max(0, min(1, (v - lo) / (hi - lo)))
    ang = -135 + 270 * frac
    ticks = "".join(
        f'<line x1="50" y1="12" x2="50" y2="{17 if i % 5 == 0 else 15}" stroke="#555" stroke-width=".8" '
        f'transform="rotate({-135 + i * 270 / 30} 50 50)"/>' for i in range(31))
    return (f'<svg viewBox="0 0 100 100" class="gauge"><circle cx="50" cy="50" r="46" fill="#f6f6f6" stroke="#ccc"/>'
            f'{ticks}<g transform="rotate({ang} 50 50)"><line x1="50" y1="50" x2="50" y2="18" stroke="#d0352b" '
            f'stroke-width="2.4" stroke-linecap="round"/></g><circle cx="50" cy="50" r="6" fill="#d0352b"/></svg>')


def gauge_precip(v, full):
    frac = max(0, min(1, (v or 0) / full))
    h = 60 * frac
    return (f'<svg viewBox="0 0 100 100" class="gauge"><defs><clipPath id="cyl"><path d="M28 20 v62 '
            f'a22 7 0 0 0 44 0 v-62z"/></clipPath></defs><rect x="28" y="{82 - h:.1f}" width="44" height="{h + 7:.1f}" '
            f'fill="#7fb8e0" clip-path="url(#cyl)"/><ellipse cx="50" cy="20" rx="22" ry="7" fill="#fff" stroke="#bbb"/>'
            f'<path d="M28 20 v62 a22 7 0 0 0 44 0 v-62" fill="none" stroke="#bbb" stroke-width="1.5"/></svg>')


def gauge_uv(uv):
    color = {"green": "#7bc043", "yellow": "#f5b942", "red": "#e55039", "magenta": "#9b59b6", "cyan": "#c8d6e5"}
    col = color[uv_label(uv)[1]]
    level = 0 if uv is None else min(11, uv) / 11
    bars = "".join(
        f'<rect x="{50 - 4 - i * 4.2:.1f}" y="{20 + i * 8}" width="{8 + i * 8.4:.1f}" height="5" '
        f'fill="{col if (7 - i) / 8 <= level or (uv or 0) > 0 and i == 7 else "#e5e5e5"}"/>' for i in range(8))
    return f'<svg viewBox="0 0 100 100" class="gauge">{bars}</svg>'


def gauge_solar(v):
    op = max(0.05, min(1, (v or 0) / 1000))
    return (f'<svg viewBox="0 0 100 100" class="gauge"><circle cx="50" cy="50" r="42" fill="#dce6f2" stroke="#c4d0df"/>'
            f'<circle cx="50" cy="50" r="30" fill="#f5b942" opacity="{op:.2f}"/></svg>')


def tile(title, value, unit, sub, gauge, rows):
    cells = "".join(f'<div><span class="lbl">{html.escape(a)}</span><span class="val">{b}</span></div>'
                    for a, b in rows)
    return (f'<section class="tile"><h3>{title}</h3><div class="main"><div><div class="v">{value}'
            f'<small>{unit}</small></div><div class="sub">{sub}</div></div>{gauge}</div>'
            f'<div class="rows">{cells}</div></section>')


def render_html(obs, day, wx, station, units):
    u = UNITS[units]
    key = "metric" if units == "m" else "imperial"
    m = obs.get(key, {})
    d = (day or {}).get(key, {})
    fc = (wx or {}).get("forecast") or {}
    cc = (wx or {}).get("current") or {}
    dp = (fc.get("daypart") or [{}])[0]
    e = html.escape

    temp = m.get("temp")
    big_int, big_dec = ("--", "") if temp is None else (f"{abs(temp):.1f}".split(".")[0], f"{abs(temp):.1f}".split(".")[1])
    sign = "-" if temp is not None and temp < 0 else ""
    feels = cc.get("temperatureFeelsLike")
    if feels is None and temp is not None:
        feels = m.get("windChill") if (m.get("windChill") or temp) < temp else m.get("heatIndex", temp)

    phrase = cc.get("wxPhraseLong") or ""
    narrative = (dp.get("narrative") or [None])[0] or (fc.get("narrative") or [""])[0]
    icon = weather_icon(cc.get("iconCode"))

    lo = (fc.get("temperatureMin") or [None])[0]
    hi = (fc.get("temperatureMax") or [None])[0]
    lo = d.get("tempLow") if lo is None else lo
    hi = d.get("tempHigh") if hi is None else hi
    if temp is not None:
        lo = temp if lo is None else min(lo, temp)
        hi = temp if hi is None else max(hi, temp)
    pos = 50 if None in (lo, hi, temp) or hi == lo else 100 * (temp - lo) / (hi - lo)

    p_lo, p_hi = (960, 1060) if units == "m" else (28.4, 31.4)
    p = m.get("pressure")
    change = cc.get("pressureChange")
    trend_code = cc.get("pressureTendencyCode")
    trend = {1: "▲ En hausse", 3: "▼ En baisse"}.get(trend_code,
                                                      "▬ Stable" if trend_code in (0, 2) else
                                                      pressure_trend(d).replace("↗", "▲").replace("↘", "▼").replace("→", "▬").capitalize())
    uv = obs.get("uv")
    uv_text = uv_label(uv)[0]
    protection = "Aucune nécessaire" if (uv or 0) < 3 else "Crème solaire conseillée" if (uv or 0) < 8 else "Protection renforcée"
    wd = obs.get("winddir")

    tiles = [
        tile("HUMIDITÉ", num(obs.get("humidity"), "{:.0f}"), "%", "", gauge_humidity(obs.get("humidity")),
             [("POINT DE ROSÉE", f"{num(m.get('dewpt'))}°")]),
        tile("VENT", num(m.get("windSpeed")), u["s"], f"{compass(wd)} · {num(wd, '{:.0f}')}°", gauge_wind(wd),
             [("RAFALES", f"{num(m.get('windGust'))} <small>{u['s']}</small>"),
              ("MAX AUJOURD'HUI", f"{num(d.get('windgustHigh'))} <small>{u['s']}</small>")]),
        tile("PRESSION", num(p, "{:.0f}" if units == "m" else "{:.2f}"), u["p"], "", gauge_pressure(p, p_lo, p_hi),
             [("TENDANCE", e(trend)),
              ("VARIATION 3 H", f"{num(change, '{:+.2f}')} <small>{u['p']}</small>")]),
        tile("PRÉCIPITATIONS", num(m.get("precipTotal"), "{:.1f}"), u["r"], "Aujourd'hui",
             gauge_precip(m.get("precipTotal"), 20 if units == "m" else 0.8),
             [("INTENSITÉ", f"{num(m.get('precipRate'), '{:.1f}')} <small>{u['rr']}</small>"),
              ("24 H", f"{num(cc.get('precip24Hour'), '{:.1f}')} <small>{u['r']}</small>")]),
        tile("INDICE UV", num(uv, "{:.0f}"), "", e(uv_text), gauge_uv(uv), [("PROTECTION", e(protection))]),
        tile("RAYONNEMENT SOLAIRE", num(obs.get("solarRadiation")), "W/m²", "", gauge_solar(obs.get("solarRadiation")),
             [("MAX AUJOURD'HUI", f"{num((day or {}).get('solarRadiationHigh'), '{:.0f}')} <small>W/m²</small>")]),
    ]
    air = (wx or {}).get("air") or {}
    if air.get("european_aqi") is not None:
        aqi = air["european_aqi"]
        label, acolor = next((n, c_) for lim, n, c_ in EAQI if aqi <= lim)
        pol = [("PM2,5", "pm2_5"), ("PM10", "pm10"), ("NO₂", "nitrogen_dioxide"), ("O₃", "ozone"), ("SO₂", "sulphur_dioxide")]
        tiles.append(tile("QUALITÉ DE L'AIR", num(aqi, "{:.0f}"), "", e(label), gauge_aqi(aqi, acolor),
                          [(n, f"{num(air.get(k), '{:.0f}')} <small>µg/m³</small>") for n, k in pol]))

    counts = [(n, air[k]) for n, k in POLLENS if air.get(k) is not None]
    if counts:
        top = sorted(counts, key=lambda x: -x[1])
        level, pcolor = next((n, c_) for lim, n, c_ in POLLEN_LEVELS if top[0][1] <= lim)
        tiles.append(tile("POLLENS", e(level), "", e(top[0][0]) if top[0][1] > 0 else "",
                          gauge_ring(min(top[0][1], 200) / 200, pcolor),
                          [(n, f"{num(v, '{:.0f}')} <small>gr/m³</small>") for n, v in top[:3]]))

    sun_data = (wx or {}).get("sun")
    if sun_data:
        sh, dl = sun_data["sunshine"], sun_data["daylight"]
        gain = round((dl - sun_data["daylight_prev"]) / 60)
        tiles.append(tile("ENSOLEILLEMENT", hours(sh), "", "Prévu aujourd'hui",
                          gauge_ring(sh / dl if dl else 0, "#f5b942"),
                          [("DURÉE DU JOUR", f"{hours(dl)}"), ("VS HIER", f"{gain:+d} <small>min</small>"),
                           ("DEMAIN", hours(sun_data["sunshine_next"]))]))

    days = []
    for i, name in enumerate(fc.get("dayOfWeek") or []):
        parts = [(fc["daypart"][0].get(k) or [None] * 30)[2 * i:2 * i + 2] for k in ("iconCode", "precipChance")]
        icode = parts[0][0] if parts[0][0] is not None else parts[0][1]
        chance = max([x for x in parts[1] if x is not None], default=None)
        tmax, tmin = fc["temperatureMax"][i], fc["temperatureMin"][i]
        dt = fc["validTimeLocal"][i][:10]
        days.append(
            f'<div class="day{" today" if i == 0 else ""}"><b>{"AUJ." if i == 0 else e(name[:3].upper())}</b>'
            f'<span>{int(dt[8:])}/{dt[5:7]}</span><i>{weather_icon(icode)}</i>'
            f'<div class="t"><strong>{num(tmax, "{:.0f}")}°</strong> {num(tmin, "{:.0f}")}°</div>'
            f'<em>💧 {num(chance, "{:.0f}")}%</em></div>')

    sun = ""
    if fc.get("sunriseTimeLocal"):
        sun = (f'<span>🌅 <b>Lever</b> {hm(fc["sunriseTimeLocal"][0])}</span>'
               f'<span>🌇 <b>Coucher</b> {hm(fc["sunsetTimeLocal"][0])}</span>'
               f'<span>🌙 <b>Lune</b> {e(fc["moonPhase"][0])}</span>')

    name = e(obs.get("neighborhood") or station)
    epoch = obs.get("epoch") or 0
    color = temp_hex(temp, units)
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>{name} · {station}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:#f4f4f4;color:#2b2b2b;font-family:Arial,Helvetica,sans-serif}}
.head{{display:flex;justify-content:space-between;align-items:center;background:#fff;padding:14px 40px;
border-bottom:1px solid #ddd;border-top:4px solid;border-image:linear-gradient(90deg,#e55039,#f5b942,#7bc043,#4aa3d8) 1}}
.head h1{{margin:0;font-size:30px;font-weight:400}} .head h1 span{{font-size:15px;color:#4aa3d8;letter-spacing:.06em;margin-left:10px}}
.head h1 span a{{color:inherit;text-decoration:none}} .head h1 span a:hover{{text-decoration:underline}}
.head .meta{{font-size:13px;color:#666;margin-top:6px}} .dot{{display:inline-block;width:12px;height:12px;border-radius:50%;
background:#7bc043;box-shadow:0 0 0 4px #dff0d0;vertical-align:middle;margin:0 6px 0 10px}}
.clock{{text-align:right}} .clock b{{font-size:44px;font-weight:400;display:block;line-height:1}} .clock span{{color:#555}}
.wrap{{display:grid;grid-template-columns:minmax(300px,36%) 1fr;gap:24px;padding:20px 40px 0}}
.now .temp{{font-size:190px;line-height:1;color:{color};font-weight:300;white-space:nowrap}}
.now .temp .dec{{font-size:80px}} .now .temp .u{{font-size:40px;vertical-align:top;position:relative;top:22px;margin-left:10px}}
.now .feels{{font-size:22px;color:#555}} .cond{{display:flex;gap:18px;align-items:center;margin-top:26px}}
.cond i{{font-size:64px;font-style:normal}} .cond h2{{margin:0;font-size:32px;font-weight:400}} .cond p{{margin:4px 0 0;color:#555;font-size:18px}}
.range{{margin-top:26px}} .range .lh{{display:flex;justify-content:space-between;font-size:13px;letter-spacing:.1em;color:#555;font-weight:bold}}
.bar{{position:relative;height:8px;border-radius:4px;margin-top:8px;background:linear-gradient(90deg,#8ba13b,#e9c24a,#f0a94a)}}
.bar i{{position:absolute;top:-6px;width:20px;height:20px;border-radius:50%;background:#fff;border:2px solid #f0a94a;transform:translateX(-50%)}}
.tiles{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;align-content:start}}
.tile{{background:#fff;border:1px solid #e1e1e1;border-radius:10px;padding:16px 20px;box-shadow:0 1px 3px #0001}}
.tile h3{{margin:0 0 6px;font-size:15px;letter-spacing:.14em;color:#555}}
.main{{display:flex;justify-content:space-between;align-items:center;min-height:98px;padding-bottom:10px;border-bottom:1px solid #ddd}}
.v{{font-size:54px;line-height:1.1}} .v small{{font-size:19px;color:#666;margin-left:6px;vertical-align:top;position:relative;top:6px}}
.sub{{font-size:19px;color:#555}} .gauge{{width:92px;height:92px}}
.rows{{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 12px;margin-top:10px}}
.rows .lbl{{display:block;font-size:12px;letter-spacing:.1em;color:#666}} .rows .val{{font-size:24px}} .rows small{{font-size:15px;color:#666}}
.fc{{padding:16px 40px 0}} .fc h3{{margin:0 0 8px;font-size:15px;letter-spacing:.14em;color:#555}}
.days{{display:grid;grid-template-columns:repeat(15,1fr);gap:8px}}
.day{{background:#fff;border:1px solid #e1e1e1;border-radius:8px;text-align:center;padding:8px 2px;font-size:13px}}
.day.today{{background:#e6f1fb;border-color:#7fb8e0}} .day b{{display:block;font-size:14px;color:#555}} .day span{{color:#666}}
.day i{{display:block;font-style:normal;font-size:30px;margin:4px 0}} .day .t strong{{font-size:18px;font-weight:400}} .day .t{{color:#666}}
.day em{{display:block;font-style:normal;color:#2b78b3;font-weight:bold;margin-top:4px}}
.sun{{margin:16px 40px 24px;background:#fff;border:1px solid #e1e1e1;border-radius:8px;padding:12px 20px;display:flex;gap:44px;font-size:16px}}
@media(max-width:1000px){{.wrap{{grid-template-columns:1fr}}.now .temp{{font-size:130px}}.tiles{{grid-template-columns:1fr 1fr}}
.days{{grid-template-columns:repeat(5,1fr)}}.head{{padding:12px 16px}}.wrap,.fc{{padding-left:16px;padding-right:16px}}.sun{{margin:12px 16px;flex-wrap:wrap;gap:14px}}}}
</style></head><body>
<div class="head"><div><h1>{name}<span><a href="{DASHBOARD.format(station)}" target="_blank" rel="noopener">{station}</a></span></h1>
<div class="meta">Alt. <b>{num(m.get('elev'), '{:.0f}')} m</b>, <b>{obs.get('lat')} °N {obs.get('lon')} °E</b>
<span class="dot"></span><b>CONNECTÉ</b> &nbsp; <span id="ago"></span></div></div>
<div class="clock"><b id="clock"></b><span id="date"></span></div></div>
<div class="wrap">
<div class="now"><div class="temp">{sign}{big_int}<span class="dec">.{big_dec}</span><span class="u">{u['t']}</span></div>
<div class="feels">Ressenti {num(feels, '{:.0f}')}°</div>
<div class="cond"><i>{icon}</i><div><h2>{e(phrase)}</h2><p>{e(narrative)}</p></div></div>
<div class="range"><div class="lh"><span>MIN {num(lo, '{:.0f}')}°</span><span>MAX {num(hi, '{:.0f}')}°</span></div>
<div class="bar"><i style="left:{pos:.0f}%"></i></div></div></div>
<div class="tiles">{''.join(tiles)}</div></div>
<div class="fc"><h3>PRÉVISIONS 15 JOURS</h3><div class="days">{''.join(days)}</div></div>
<div class="sun">{sun}</div>
<script>
const t0={epoch}*1000;
function tick(){{const n=new Date();
document.getElementById('clock').textContent=n.toLocaleTimeString('fr-FR',{{hour:'2-digit',minute:'2-digit'}});
document.getElementById('date').textContent=n.toLocaleDateString('fr-FR',{{weekday:'long',day:'numeric',month:'long'}});
const s=Math.max(0,Math.round((n-t0)/1000));
document.getElementById('ago').textContent='il y a '+(s<90?s+' s':s<5400?Math.round(s/60)+' min':Math.round(s/3600)+' h');}}
tick();setInterval(tick,1000);
</script></body></html>"""


def load_config(path=None):
    cfg = configparser.ConfigParser()
    cfg.read_dict({"meteo": CONFIG_DEFAULTS})
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "meteo.conf")
    if os.path.exists(path):
        cfg.read(path, encoding="utf-8")
    return cfg["meteo"]


def save_copy(directory, key, body):
    """Copie la dernière page générée : <dossier>/<STATION>_<unités>.html (écriture atomique)."""
    path = os.path.join(directory, f"{key[0]}_{key[1]}.html")
    try:
        os.makedirs(directory, exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(body)
        os.replace(path + ".tmp", path)
    except OSError as err:
        sys.stderr.write(f"copie HTML impossible ({path}) : {err}\n")


def serve(cfg):
    """Serveur HTTP local : GET /?station=ID[&units=m|e] -> page HTML, avec cache mémoire."""
    ttl = cfg.getint("cache_seconds")
    html_dir = cfg["html_dir"]
    cache, lock = {}, threading.Lock()

    def page(station, units):
        key = (station.upper(), units)
        with lock:
            hit = cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            obs, day, wx = fetch(*key)
            body = render_html(obs, day, wx, *key).encode("utf-8")
            if len(cache) >= MAX_CACHED:
                cache.pop(min(cache, key=lambda k: cache[k][0]))
            cache[key] = (time.time(), body)
            if html_dir:
                save_copy(html_dir, key, body)
            return body

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            station = (q.get("station") or [cfg["station"]])[0].strip()
            units = (q.get("units") or [cfg["units"]])[0]
            if not STATION_RE.match(station) or units not in UNITS:
                return self.reply(400, "Paramètre station ou units invalide".encode())
            try:
                self.reply(200, page(station, units), "text/html; charset=utf-8")
            except (requests.RequestException, RuntimeError) as err:
                self.reply(502, f"Station {station} indisponible : {err}".encode())

        def reply(self, code, body, ctype="text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    port = cfg.getint("port")
    print(f"écoute sur 127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("station", nargs="?", help="ID de station (défaut : meteo.conf)")
    ap.add_argument("-u", "--units", choices=["m", "e"],
                    help="m = métrique (défaut), e = impérial")
    ap.add_argument("-w", "--watch", type=int, metavar="SEC",
                    help="rafraîchit toutes les SEC secondes")
    ap.add_argument("--html", metavar="FICHIER",
                    help="écrit la page HTML (style plein écran Wunderground) au lieu du terminal")
    ap.add_argument("--serve", action="store_true",
                    help="lance le serveur HTTP local (port et cache dans meteo.conf)")
    ap.add_argument("--config", metavar="FICHIER", help="fichier de config (défaut : meteo.conf à côté du script)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    station = args.station or cfg["station"]
    units = args.units or cfg["units"]

    if args.serve:
        try:
            serve(cfg)
        except KeyboardInterrupt:
            pass
        return

    try:
        while True:
            obs, day, wx = fetch(station, units)
            if args.html:
                with open(args.html, "w", encoding="utf-8") as f:
                    f.write(render_html(obs, day, wx, station, units))
                print(f"{args.html} écrit")
            else:
                text = render(obs, day, station, units)
                if args.watch:
                    sys.stdout.write("\033[2J\033[H")
                print(text)
            if not args.watch:
                break
            time.sleep(args.watch)
    except KeyboardInterrupt:
        pass
    except (requests.RequestException, RuntimeError) as err:
        sys.exit(f"Erreur : {err}")


if __name__ == "__main__":
    main()
