"""Naming helpers: titles, years, TMDB tags, version labels, numbers."""
import calendar
import functools
import re
import time
import unicodedata

from config import C


# --------------------------------------------------------------------------- #
# Naming helpers
# --------------------------------------------------------------------------- #
_year_end_re = re.compile(r"[\s\-_.(\[]*((?:19|20)\d{2})[)\]]?\s*$")


_bad_chars = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


MAX_TITLE_BYTES = 180


def clean(s):
    s = unicodedata.normalize("NFC", str(s or ""))
    s = _bad_chars.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" .")


def title_year(name, year_field=None, strip_re=None):
    name = str(name or "").strip()
    if strip_re:
        name = strip_re.sub("", name).strip()
    year = None
    m = _year_end_re.search(name)
    if m:
        year = m.group(1)
        name = name[: m.start()].strip()
    if year_field:
        y = re.search(r"(19|20)\d{2}", str(year_field))
        if y:
            year = y.group(0)
    name = clean(name)
    if len(name.encode()) > MAX_TITLE_BYTES:  # folder and file names must stay below 255 bytes
        name = name.encode()[:MAX_TITLE_BYTES].decode("utf-8", "ignore").rstrip(" .")
    return name or "Unknown", year


def name_match(rx, name):
    """The first part of `name` the pattern matches, "" without one. Matches of nothing don't count."""
    return next((m.group(0) for m in rx.finditer(str(name or "")) if m.group(0).strip()), "") if rx else ""


@functools.lru_cache(maxsize=4)
def cam_words(words):
    """Finds "CAM, TS" as whole words, also as HDCAM, HD-TS or CAMRip."""
    alt = "|".join(re.escape(w.strip()) for w in words.split(",") if w.strip())
    return re.compile(rf"(?<![^\W\d_])(?:H[DQ][ ._-]?)?(?:{alt or '(?!)'})(?:[ ._-]?RIP)?(?![^\W\d_])", re.I)


def without_match(rx, name):
    """`name` without what the pattern matches and without brackets that are empty then."""
    return re.sub(r"\(\s*\)|\[\s*\]|\{\s*\}", " ", rx.sub(" ", str(name or ""))).strip()


def edition_tag(match):
    """'[HDTS]' -> ' {edition-HDTS}': Plex shows the title as an edition of its own (32 characters at most)."""
    return f" {{edition-{clean(re.sub(r'[][(){}]', ' ', match))[:32].strip() or 'Marked'}}}"


def base_name(title, year):
    return f"{title} ({year})" if year else title


_VER_TOKENS = re.compile(r"(?<![A-Za-z0-9])(2160p|4k|uhd|1080p|720p|480p|hdr10\+?|hdr|dolby vision|dv|"
                         r"hevc|x265|h\.?265|3d|multi|dual|omu|ov|german|deutsch|english)(?![A-Za-z0-9])", re.I)


_VER_PREFIX = re.compile(r"^\s*[\[(]?([A-Za-z]{2,3})[\])]?\s*[-|:]\s+")


_VER_NAMES = {"uhd": "4K", "2160p": "4K", "4k": "4K", "1080p": "1080p", "720p": "720p", "480p": "480p",
              "h265": "HEVC", "h.265": "HEVC", "x265": "HEVC", "dolby vision": "DV", "multi": "Multi",
              "dual": "Dual", "omu": "OmU", "ov": "OV", "german": "German", "deutsch": "German",
              "english": "English", "3d": "3D"}


def version_label(raw_name):
    """Short label for one version of a movie, from what the provider put in its name:
    'DE - Film (2020) 4K' -> 'DE 4K'. Empty when nothing tells the versions apart."""
    raw = str(raw_name or "")
    parts = []
    m = _VER_PREFIX.match(raw)
    if m:
        parts.append(m.group(1).upper())
    for t in _VER_TOKENS.findall(raw):
        t = _VER_NAMES.get(t.lower(), t.upper())
        if t not in parts:
            parts.append(t)
    return clean(" ".join(parts)) if parts else ""


def tmdb_tag(item):
    if not C.add_tmdb_tag:
        return ""
    t = str(item.get("tmdb") or "").strip()
    return f" {{tmdb-{t}}}" if t.isdigit() and t != "0" else ""


def to_ts(v):
    """Unix time from 1700000000, "1700000000" or "2023-05-01 10:00:00"; None when unknown or far ahead."""
    try:
        v = int(float(v))
    except (TypeError, ValueError):
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?", str(v or ""))
        if not m:
            return None
        try:
            t = time.strptime(f"{m.group(1)} {(m.group(2) or '00:00')[:5]}", "%Y-%m-%d %H:%M")
            v = int(calendar.timegm(t))
        except ValueError:
            return None
    if v <= 0 or v > time.time() + 86400:  # a date years ahead would stay "new" forever
        return None
    return min(v, int(time.time()))


def img_of(*vals):
    for v in vals:
        v = str(v or "").strip()
        if v.startswith(("http://", "https://")):
            return v
    return ""


def rating_of(v, five=None):
    """Rating out of 10 from 7.4, "7,4", "74" (percent) or, without one, the 5-star rating."""
    for x, scale in ((v, 1), (five, 2)):
        try:
            r = float(str(x).replace(",", ".")) * scale
        except (TypeError, ValueError):
            continue
        if 10 < r <= 100 and scale == 1:
            r /= 10
        if 0 < r <= 10:
            return round(r, 1)
    return None


def ext_of(v):
    m = re.match(r"\s*\.?([A-Za-z0-9]{2,5})(?![A-Za-z0-9])", str(v or ""))  # "mkv?token=1" -> "mkv"
    return m.group(1).lower() if m else "mp4"


def num_of(v):
    """A whole number from 3, "3", "E03", "1.0" or "Staffel 2"; None without one."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v) if v >= 0 else None
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def id_sort(x):
    return int(x["id"]) if str(x["id"]).isdigit() else 0


def html_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
