"""Home Assistant source: one "House" page with bins, departures, room
temperatures and anything in the house that needs attention.

Reads from Home Assistant's REST API with a long-lived access token. It only
ever *reads* (GET requests), so a token from a non-admin user is enough.

Settings
  HA_ENABLED   "true" to include the page (web UI → Settings → Home Assistant)
  HA_URL       e.g. http://homeassistant.local:8123 (web UI or env)
  HA_TOKEN     long-lived access token: a secret, so .env / Unraid template only

What goes on the page is set in config/home_assistant.yml, which you edit in
the web UI. Every part is optional: leave a part out and it isn't printed.
See app/sources/home_assistant.example.yml for the format, with comments.

Like the other sources, a failure never stops the paper. If Home Assistant
can't be reached the page says so; if one entity is missing, that line says so.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
import yaml

from app import config_loader as cfg

logger = logging.getLogger(__name__)

CONFIG_PATH = Path("/app/config/home_assistant.yml")
EXAMPLE_PATH = Path(__file__).with_name("home_assistant.example.yml")

_TIMEOUT = 10
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GONE = ("unavailable", "unknown", "none", "")

# Entities in these domains are often "unknown" or "unavailable" by design
# (a button has no state until pressed), so they never count as broken.
_QUIET_DOMAINS = {"button", "event", "scene", "notify", "tts", "stt", "conversation",
                  "image", "input_button", "wake_word", "assist_satellite", "group",
                  "persistent_notification", "zone"}


# ── Entry point ──────────────────────────────────────────────────────────────

def fetch() -> list[dict]:
    if cfg.get("HA_ENABLED", "false").lower() != "true":
        return []

    url = cfg.get("HA_URL", "").rstrip("/")
    token = os.environ.get("HA_TOKEN", "")
    if not url or not token:
        return [_error("not_configured",
                       "Home Assistant isn't set up yet: HA_URL and HA_TOKEN are both needed.")]

    try:
        layout = load_config()
    except Exception as exc:
        logger.error("home_assistant.yml is not valid: %s", exc)
        return [_error("config", f"config/home_assistant.yml could not be read: {exc}")]

    client = _Client(url, token)
    try:
        states = client.states()
    except Exception as exc:
        logger.error("Home Assistant unreachable: %s", exc)
        return [_error("unavailable", f"Home Assistant could not be reached ({_short(exc)}).")]

    now = datetime.now().astimezone()
    meta: dict = {"printed": now.strftime("%H:%M")}

    # Each part is built on its own so one bad part can't sink the page.
    parts = [
        ("bins", lambda: _bins(layout.get("bins"), states, now)),
        ("departures", lambda: _departures(layout.get("departures"), states, now)),
        ("rooms", lambda: _rooms(layout.get("temperatures"), states, client, now)),
        ("attention", lambda: _attention(layout.get("attention"), states)),
    ]
    for key, build in parts:
        try:
            meta[key] = build()
        except Exception as exc:
            logger.exception("Home Assistant part '%s' failed", key)
            meta[key] = {"error": _short(exc)}

    return [{
        "type": "house",
        "source": "Home Assistant",
        "title": layout.get("title") or "The House",
        "body": "",
        "published": None,
        "meta": meta,
    }]


# ── Config ───────────────────────────────────────────────────────────────────

def load_config() -> dict:
    """Return the page layout. Falls back to an empty layout (nothing printed
    but the header) when no file exists yet."""
    if not CONFIG_PATH.exists():
        return {}
    data = yaml.safe_load(CONFIG_PATH.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError("the top level must be a set of 'name: value' lines")
    return data


def read_config_text() -> str:
    """For the settings page: the user's file, or the commented example."""
    if CONFIG_PATH.exists():
        return CONFIG_PATH.read_text()
    return EXAMPLE_PATH.read_text() if EXAMPLE_PATH.exists() else ""


def save_config_text(text: str) -> None:
    """Validate then save. Raises ValueError with a readable message."""
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise ValueError(f"That isn't valid YAML: {exc}") from exc
    if data is not None and not isinstance(data, dict):
        raise ValueError("The top level must be a set of 'name: value' lines.")
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(text)


# ── Home Assistant client ────────────────────────────────────────────────────

class _Client:
    def __init__(self, url: str, token: str):
        self.url = url
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}",
                                     "Content-Type": "application/json"})

    def _get(self, path: str, params: dict | None = None):
        resp = self.session.get(f"{self.url}{path}", params=params, timeout=_TIMEOUT)
        if resp.status_code == 401:
            raise RuntimeError("the token was refused")
        resp.raise_for_status()
        return resp.json()

    def states(self) -> dict[str, dict]:
        """Every entity's current state, keyed by entity ID."""
        return {s["entity_id"]: s for s in self._get("/api/states")}

    def history(self, entity_ids: list[str], start: datetime, end: datetime) -> dict[str, list]:
        """State history between start and end: {entity_id: [state dicts]}."""
        if not entity_ids:
            return {}
        data = self._get(
            f"/api/history/period/{quote(start.isoformat())}",
            params={
                "filter_entity_id": ",".join(entity_ids),
                "end_time": end.isoformat(),
                "minimal_response": "",
                "no_attributes": "",
            },
        )
        out: dict[str, list] = {}
        for series in data or []:
            if series:
                # With minimal_response only the first entry carries entity_id.
                out[series[0]["entity_id"]] = series
        return out


# ── Bins ─────────────────────────────────────────────────────────────────────

def _bins(conf, states: dict, now: datetime) -> dict | None:
    """Next collections.

    Works with the two common shapes of bin sensor:
      - dates as attribute keys, e.g. {"2026-12-31": "Recycling", ...}
        (Waste Collection Schedule's "upcoming" format and similar)
      - a state that is a date, with the bin type in an attribute or the name
    Anything else prints the sensor's state as text.
    """
    if not conf:
        return None
    entity = conf.get("entity") if isinstance(conf, dict) else conf
    show = int(conf.get("show", 2)) if isinstance(conf, dict) else 2
    st = states.get(entity)
    if not st:
        return {"error": f"{entity} not found"}

    today = now.date()
    items: list[tuple[date, str]] = []
    for key, value in (st.get("attributes") or {}).items():
        if _ISO_DATE.match(str(key)):
            d = date.fromisoformat(key)
            if d >= today:
                items.append((d, _as_text(value)))
    if not items:
        d = _parse_date(st.get("state"))
        if d and d >= today:
            label = (st.get("attributes") or {}).get("type") or _name(st)
            items.append((d, _as_text(label)))

    if not items:
        return {"text": st.get("state"), "next": []}

    items.sort()
    upcoming = [{"when": _relative_day(d, today), "date": d.strftime("%a %-d %b"),
                 "what": what, "days": (d - today).days} for d, what in items[:show]]
    return {"next": upcoming, "soon": upcoming[0]["days"] <= 1}


# ── Departures ───────────────────────────────────────────────────────────────

def _departures(conf, states: dict, now: datetime) -> list[dict] | None:
    """Next departures per line, from sensors that hold one departure each.

    Each departure sensor needs a time: an attribute (default
    estimated_departure_utc, then scheduled_departure_utc, as the PTV
    integration provides) or a timestamp state.
    """
    if not conf:
        return None
    lines = []
    for line in conf:
        ids = list(line.get("entities") or [])
        if line.get("prefix"):
            ids += [f"{line['prefix']}{i}" for i in range(int(line.get("count", 5)))]
        live_attr = line.get("live_attribute", "estimated_departure_utc")
        sched_attr = line.get("scheduled_attribute", "scheduled_departure_utc")
        show = int(line.get("show", 3))

        times = []
        missing = 0
        for eid in ids:
            st = states.get(eid)
            if not st:
                missing += 1
                continue
            attrs = st.get("attributes") or {}
            live = _parse_dt(attrs.get(live_attr))
            sched = _parse_dt(attrs.get(sched_attr))
            t = live or sched or _parse_dt(st.get("state"))
            if not t:
                continue
            t = t.astimezone(now.tzinfo)
            if t < now - timedelta(minutes=1):
                continue
            late = round((live - sched).total_seconds() / 60) if live and sched else 0
            times.append({"time": _clock(t), "mins": max(0, int((t - now).total_seconds() // 60)),
                          "live": live is not None, "late": late, "_t": t})

        times.sort(key=lambda x: x["_t"])
        for x in times:
            x.pop("_t")
        entry = {"name": line.get("name", "Departures"), "from": line.get("from", ""),
                 "times": times[:show]}
        if not times and missing == len(ids):
            entry["error"] = "sensors not found"
        lines.append(entry)
    return lines


# ── Room temperatures ────────────────────────────────────────────────────────

def _rooms(conf, states: dict, client: _Client, now: datetime) -> dict | None:
    """Current temperature per room, plus last night's low and high."""
    if not conf:
        return None
    rooms = conf.get("rooms") or []
    window = str(conf.get("overnight", "22:00-06:00"))
    start_s, end_s = [s.strip() for s in window.split("-", 1)]
    end = _at_time(now, end_s)
    if end > now:
        end -= timedelta(days=1)
    start = _at_time(end, start_s)
    if start >= end:
        start -= timedelta(days=1)

    ids = [r["entity"] for r in rooms if r.get("entity")]
    try:
        hist = client.history(ids, start, end)
        hist_error = None
    except Exception as exc:
        logger.warning("Home Assistant history failed: %s", exc)
        hist, hist_error = {}, _short(exc)

    unit = ""
    out = []
    for r in rooms:
        eid = r.get("entity")
        st = states.get(eid)
        if not st:
            out.append({"name": r.get("name", eid), "now": None, "error": "not found"})
            continue
        unit = unit or (st.get("attributes") or {}).get("unit_of_measurement", "")
        values = [_num(h.get("state")) for h in hist.get(eid, [])]
        values = [v for v in values if v is not None]
        out.append({
            "name": r.get("name") or _name(st),
            "now": _num(st.get("state")),
            "low": min(values) if values else None,
            "high": max(values) if values else None,
        })
    return {"rooms": out, "window": f"{start_s}–{end_s}", "unit": unit or "°",
            "error": hist_error}


# ── Needs attention ──────────────────────────────────────────────────────────

def _attention(conf, states: dict) -> dict | None:
    """Things that have quietly gone wrong: offline entities, flat batteries,
    pending updates and any 'watch' rules from the config."""
    if conf is None or conf is False:
        return None
    conf = conf if isinstance(conf, dict) else {}
    ignore = list(conf.get("ignore") or [])
    max_items = int(conf.get("max_items", 12))
    battery_below = conf.get("battery_below", 20)

    def ignored(eid: str) -> bool:
        return any(fnmatch.fnmatch(eid, pat) for pat in ignore)

    items: list[dict] = []

    # Watch rules first: these are the ones you chose, so they lead.
    for rule in conf.get("watch") or []:
        st = states.get(rule.get("entity"))
        if not st:
            continue
        bad = rule.get("when")
        state = st.get("state")
        hit = False
        if isinstance(bad, list):
            hit = state in [str(b) for b in bad]
        elif isinstance(bad, str) and bad[:1] in "<>" and _num(state) is not None:
            limit = float(bad[1:])
            hit = _num(state) < limit if bad[0] == "<" else _num(state) > limit
        elif bad is not None:
            hit = state == str(bad)
        if hit:
            items.append({"kind": "watch", "label": rule.get("label") or _name(st),
                          "detail": _state_text(st)})

    if conf.get("offline", True):
        offline = []
        for eid, st in states.items():
            domain = eid.split(".", 1)[0]
            if st.get("state") != "unavailable" or domain in _QUIET_DOMAINS or ignored(eid):
                continue
            offline.append(_name(st))
        for name in sorted(set(offline)):
            items.append({"kind": "offline", "label": name, "detail": "offline"})

    if battery_below not in (None, False):
        for eid, st in states.items():
            attrs = st.get("attributes") or {}
            if attrs.get("device_class") != "battery" or ignored(eid):
                continue
            level = _num(st.get("state"))
            if level is not None and level < float(battery_below):
                items.append({"kind": "battery", "label": _name(st), "detail": f"{level:.0f}% battery"})

    updates = []
    if conf.get("updates", True):
        updates = sorted(_name(st) for eid, st in states.items()
                         if eid.startswith("update.") and st.get("state") == "on" and not ignored(eid))

    return {
        "items": items[:max_items],
        "more": max(0, len(items) - max_items),
        "offline_total": sum(1 for i in items if i["kind"] == "offline"),
        "updates": updates,
    }


# ── Small helpers ────────────────────────────────────────────────────────────

def _error(reason: str, message: str) -> dict:
    return {"type": "source_error", "source": "home_assistant", "title": "The House",
            "reason": reason, "body": message}


def _short(exc: Exception) -> str:
    """A one-line reason a person can act on, never a stack of URLs."""
    if isinstance(exc, requests.Timeout):
        return f"no answer within {_TIMEOUT}s"
    if isinstance(exc, requests.ConnectionError):
        return "couldn't connect; check HA_URL and that Home Assistant is running"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"Home Assistant answered HTTP {exc.response.status_code}"
    text = str(exc)
    # Never echo a URL that might carry a token in a query string.
    text = re.sub(r"https?://\S+", "the server", text)
    return text[:120]


def _name(st: dict) -> str:
    return (st.get("attributes") or {}).get("friendly_name") or st["entity_id"]


def _as_text(value) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def _state_text(st: dict) -> str:
    unit = (st.get("attributes") or {}).get("unit_of_measurement", "")
    return f"{st.get('state')}{unit}" if unit else str(st.get("state"))


def _num(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return round(v, 1)


def _parse_dt(value) -> datetime | None:
    if not value or str(value).lower() in _GONE:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_date(value) -> date | None:
    if not value:
        return None
    s = str(value)[:10]
    return date.fromisoformat(s) if _ISO_DATE.match(s) else None


def _at_time(day: datetime, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def _clock(t: datetime) -> str:
    return t.strftime("%-I:%M").lstrip("0") + t.strftime("%p").lower()


def _relative_day(d: date, today: date) -> str:
    days = (d - today).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Tomorrow"
    if days < 7:
        return d.strftime("%A")
    return d.strftime("%-d %b")
