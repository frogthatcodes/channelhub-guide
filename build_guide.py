#!/usr/bin/env python3
"""
Channel Hub guide builder.

Downloads the same iptv-org channel lists the Roku app uses, downloads free XMLTV
TV guides for each country, matches the two, and writes one small JSON file per
country that the Roku can read quickly:

    site/<country>.json  ->  {"g": generated_unix_time,
                              "c": {"<channel key>": [[start, stop, "title", "desc"], ...]}}

Channel keys match the app: the playlist's tvg-id, or "n:<lowercase name>" when
there is no tvg-id. Only Python's standard library is needed.

Usage:  python build_guide.py            (writes ./site)
        python build_guide.py --only ca  (one country, handy for testing)
"""
import argparse
import gzip
import io
import json
import re
import sys
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

IPTV = "https://iptv-org.github.io/iptv/"
EPG = "https://epgshare01.online/epgshare01/"

FREETV = "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8"
EN = ["ca", "us", "uk", "gb", "ie", "au", "nz", "pl"]

# Keep these ids, playlists and filters in step with buildSources() in MainScene.brs.
# A playlist is a path under the iptv-org site, or {"u": full URL, "g": [group names], "cc": [tvg-id countries]}.
SOURCES = {
    "ca": {"playlists": ["countries/ca.m3u", {"u": FREETV, "g": ["canada"]}], "epg": ["epg_ripper_CA2.xml.gz"]},
    "us": {"playlists": ["countries/us.m3u", {"u": FREETV, "g": ["usa", "united states", "us"]}], "epg": ["epg_ripper_US2.xml.gz"]},
    "uk": {"playlists": ["countries/uk.m3u", "countries/gb.m3u", {"u": FREETV, "g": ["uk", "united kingdom", "great britain"]}], "epg": ["epg_ripper_UK1.xml.gz"]},
    "ie": {"playlists": ["countries/ie.m3u", {"u": FREETV, "g": ["ireland"]}], "epg": ["epg_ripper_IE1.xml.gz"]},
    "au": {"playlists": ["countries/au.m3u", {"u": FREETV, "g": ["australia"]}], "epg": ["epg_ripper_AU1.xml.gz"]},
    "nz": {"playlists": ["countries/nz.m3u", {"u": FREETV, "g": ["new zealand"]}], "epg": ["epg_ripper_NZ1.xml.gz"]},
    "pl": {"playlists": ["countries/pl.m3u", "languages/pol.m3u", {"u": FREETV, "g": ["poland", "polska"]}], "epg": ["epg_ripper_PL1.xml.gz"]},
    "mv": {"playlists": [{"u": IPTV + "categories/movies.m3u", "cc": EN},
                         {"u": IPTV + "categories/series.m3u", "cc": EN},
                         {"u": IPTV + "categories/classic.m3u", "cc": EN}],
           "epg": ["epg_ripper_US2.xml.gz", "epg_ripper_CA2.xml.gz", "epg_ripper_UK1.xml.gz",
                   "epg_ripper_AU1.xml.gz", "epg_ripper_NZ1.xml.gz", "epg_ripper_IE1.xml.gz", "epg_ripper_PL1.xml.gz"]},
}

PAST_SECS = 3 * 3600          # keep programmes that ended up to 3 h ago
AHEAD_SECS = 36 * 3600        # and anything starting in the next 36 h
MAX_DESC = 160
UA = {"User-Agent": "ChannelHub-guide/1.0"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


_CACHE = {}


def fetch(url_or_path, timeout=120):
    """Return (decompressed) bytes from a URL or local path; None on failure. Downloads each URL once."""
    if url_or_path in _CACHE:
        raw = _CACHE[url_or_path]
        return gzip.decompress(raw) if raw and raw[:2] == b"\x1f\x8b" else raw
    raw = _fetch_raw(url_or_path, timeout)
    _CACHE[url_or_path] = raw
    if raw and raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except OSError as e:
            log(f"  ! bad gzip from {url_or_path}: {e}")
            return None
    return raw


def _fetch_raw(url_or_path, timeout):
    try:
        if re.match(r"^https?://", url_or_path):
            req = urllib.request.Request(url_or_path, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
        else:
            with open(url_or_path, "rb") as f:
                data = f.read()
        return data
    except Exception as e:  # noqa: BLE001 - any failure just skips that source
        log(f"  ! could not get {url_or_path}: {e}")
        return None


# ---------------------------------------------------------------- playlists

RE_ATTR = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
RE_QUAL = re.compile(r"\s*\((\d{3,4}[pi])\)")
RE_TAG = re.compile(r"\s*\[([^\]]+)\]")


def tvg_country(tvg):
    base = tvg.lower().split("@")[0]
    return base.rsplit(".", 1)[1] if "." in base else ""


def parse_playlist(text, groups=None, codes=None):
    """Yield (key, name) per channel, using the same rules and filters as PlaylistTask.brs."""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("#EXTINF:"):
            continue
        attrs = {k.lower(): v for k, v in RE_ATTR.findall(line)}
        group = attrs.get("group-title", "").replace(";", ", ").strip().lower()
        if group == "undefined":
            group = ""
        if groups is not None and group not in groups:
            continue
        if codes is not None and tvg_country(attrs.get("tvg-id", "")) not in codes:
            continue
        last_q = line.rfind('"')
        comma = line.find(",", last_q + 1)
        name = line[comma + 1:].strip() if comma >= 0 else ""
        if not name:
            name = attrs.get("tvg-name", "")
        name = RE_TAG.sub("", RE_QUAL.sub("", name)).strip() or "Unnamed channel"
        tvg = attrs.get("tvg-id", "")
        key = tvg if tvg else "n:" + name.lower()
        yield key, name


# ---------------------------------------------------------------- matching

STOP_WORDS = re.compile(r"\b(hd|fhd|uhd|sd|4k|tv|channel)\b")


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", "and").replace("+", "plus")
    s = STOP_WORDS.sub(" ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def id_variants(i):
    """Forms of a channel id worth comparing, strongest first."""
    i = (i or "").strip().lower()
    base = i.split("@")[0]                  # iptv-org feed suffix: CBC.ca@HD
    short = norm(base.split(".")[0])        # CBCToronto.ca -> cbctoronto
    return [i, base, short]                 # always 3 items; any may be ""


def build_matcher(xml_channels):
    """xml_channels: {xml_id: [display names]} -> lookup {variant: xml_id}"""
    exact, fuzzy = {}, {}
    for xid, names in xml_channels.items():
        v = id_variants(xid)
        for cand in v[:2]:
            if cand:
                exact.setdefault(cand, xid)
        for cand in [v[2]] + [norm(n) for n in names]:
            if cand:
                fuzzy.setdefault(cand, xid)
    return exact, fuzzy


def match(key, name, exact, fuzzy):
    if not key.startswith("n:"):
        v = id_variants(key)
        for cand in v[:2]:
            if cand and cand in exact:
                return exact[cand]
        if v[2] and v[2] in fuzzy:
            return fuzzy[v[2]]
    n = norm(name)
    return fuzzy.get(n) if n else None


# ---------------------------------------------------------------- XMLTV

def parse_time(s):
    s = s.strip()
    try:
        if len(s) > 14:
            return int(datetime.strptime(s, "%Y%m%d%H%M%S %z").timestamp())
        return int(datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def first_text(elem, tag):
    for child in elem.findall(tag):
        if child.text and child.text.strip():
            return child.text.strip()
    return ""


def read_xmltv(data, wanted_cb, now):
    """
    Streams an XMLTV document. Channels come first; once the first programme
    appears we ask wanted_cb(channels) for {xml_id: [keys]} and keep only those.
    Returns {key: [[start, stop, title, desc], ...]}.
    """
    channels, wanted, out = {}, None, {}
    lo, hi = now - PAST_SECS, now + AHEAD_SECS
    for _, elem in ET.iterparse(io.BytesIO(data), events=("end",)):
        if elem.tag == "channel":
            cid = elem.get("id", "")
            if cid:
                channels[cid] = [d.text or "" for d in elem.findall("display-name")]
            elem.clear()
        elif elem.tag == "programme":
            if wanted is None:
                wanted = wanted_cb(channels)
            keys = wanted.get(elem.get("channel", ""))
            if keys:
                start, stop = parse_time(elem.get("start", "")), parse_time(elem.get("stop", ""))
                if start and stop and stop > lo and start < hi:
                    title = first_text(elem, "title") or "(no title)"
                    sub = first_text(elem, "sub-title")
                    desc = first_text(elem, "desc")
                    if sub and sub.lower() != title.lower():
                        desc = (sub + ". " + desc).strip() if desc else sub
                    if len(desc) > MAX_DESC:
                        desc = desc[:MAX_DESC - 1].rsplit(" ", 1)[0] + "..."
                    row = [start, stop, title, desc]
                    for k in keys:
                        out.setdefault(k, []).append(row)
            elem.clear()
    if wanted is None:  # file had channels but no programmes
        wanted_cb(channels)
    return out


# ---------------------------------------------------------------- main

def build_country(cc, cfg, now, playlist_base=IPTV, epg_base=EPG):
    log(f"[{cc}] channel lists")
    playlist = {}
    for p in cfg["playlists"]:
        if isinstance(p, dict):
            url, groups, codes = p["u"], p.get("g"), p.get("cc")
        else:
            url, groups, codes = playlist_base + p, None, None
        raw = fetch(url)
        if raw:
            # a channel already listed by an earlier playlist is skipped, matching the app
            for key, name in parse_playlist(raw.decode("utf-8", "replace"), groups, codes):
                playlist.setdefault(key, name)
    log(f"[{cc}] {len(playlist)} channels in playlists")
    if not playlist:
        return None

    guide = {}
    for e in cfg["epg"]:
        data = fetch(epg_base + e, timeout=300)
        if not data:
            continue
        stats = {}

        def wanted_cb(xml_channels):
            exact, fuzzy = build_matcher(xml_channels)
            wanted = {}
            for key, name in playlist.items():
                if key in guide:
                    continue  # already have data from an earlier source
                xid = match(key, name, exact, fuzzy)
                if xid:
                    wanted.setdefault(xid, []).append(key)
            stats["xml"] = len(xml_channels)
            stats["matched"] = sum(len(v) for v in wanted.values())
            return wanted

        try:
            part = read_xmltv(data, wanted_cb, now)
        except Exception as ex:  # noqa: BLE001 - a broken guide file skips, never stops the run
            log(f"[{cc}] ! skipped {e}: {ex}")
            continue
        for k, rows in part.items():
            guide.setdefault(k, rows)
        log(f"[{cc}] {e}: {stats.get('xml', 0)} guide channels, {stats.get('matched', 0)} matched, {len(part)} with programmes")

    for k in guide:
        rows = sorted({tuple(r[:2]): r for r in guide[k]}.values(), key=lambda r: r[0])
        guide[k] = rows
    return {"g": now, "c": guide}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site")
    ap.add_argument("--only", help="comma-separated country ids, e.g. ca,uk")
    args = ap.parse_args()

    import os
    os.makedirs(args.out, exist_ok=True)
    now = int(time.time())
    wanted = set(args.only.split(",")) if args.only else set(SOURCES)
    summary = {"generated": now, "countries": {}}
    for cc, cfg in SOURCES.items():
        if cc not in wanted:
            continue
        try:
            result = build_country(cc, cfg, now)
        except Exception as ex:  # noqa: BLE001 - one country failing shouldn't stop the others
            log(f"[{cc}] ! failed: {ex}")
            result = None
        if result is None:
            summary["countries"][cc] = 0
            continue
        with open(os.path.join(args.out, cc + ".json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
        summary["countries"][cc] = len(result["c"])
    with open(os.path.join(args.out, "index.json"), "w") as f:
        json.dump(summary, f, indent=1)
    with open(os.path.join(args.out, "index.html"), "w") as f:
        rows = "".join(f"<li>{k}: {v} channels with schedules</li>" for k, v in summary["countries"].items())
        f.write(f"<!doctype html><meta charset=utf-8><title>Channel Hub guide</title>"
                f"<h1>Channel Hub guide</h1><p>Updated {datetime.fromtimestamp(now, timezone.utc):%Y-%m-%d %H:%M} UTC</p><ul>{rows}</ul>")
    log(json.dumps(summary))


if __name__ == "__main__":
    main()
