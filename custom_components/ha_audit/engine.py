"""
HA Audit engine — READ-ONLY audit of a Home Assistant config directory.

Pure Python (stdlib + PyYAML). Used both by the Home Assistant integration
(custom_components/ha_audit) and by the standalone CLI (scripts/ha_audit_cli.py).
It never modifies anything and never writes any file: it returns a report dict.

What it checks
  HACS        unused cards (matched via real custom elements inside the JS), unused
              integrations, archived repos, broken dashboard resources,
              leftover custom_components, unused blueprints
  Entities    orphaned entities, unused helpers, references to missing / disabled
              entities, registry leftovers, duplicates (_2), unavailable entities
  Dashboards  navigation_path links to missing views / dashboards
  Automations disabled / broken / never-triggered / stale automations, duplicate
              aliases, unreferenced scripts & scenes, old (still working) syntax
  Devices     empty config entries, dead devices, devices without area, unused
              areas / floors / labels / zones
  Recorder    DB size, noisiest entities (+ recorder exclude suggestion), silent
              entities (read-only SQLite)
"""
from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml

VERSION = "0.2.3"

_LOGGER = logging.getLogger(__name__)
MAX_DEPTH = 80          # guards against cyclic YAML aliases / absurdly nested JSON

# ══ Constants ════════════════════════════════════════════════════════════════

HELPER_DOMAINS = {
    "input_boolean", "input_number", "input_text", "input_select",
    "input_datetime", "input_button", "timer", "counter", "schedule",
}

# Infrastructure / self-managing domains: skipped by the orphan check
SKIP_DOMAINS = {
    "persistent_notification", "group", "scene", "automation", "script",
    "zone", "person", "sun", "homeassistant", "device_tracker", "update",
    "conversation", "stt", "tts", "wake_word", "number", "select", "button",
    "event", "assist_satellite",
}

COMMON_DOMAINS = HELPER_DOMAINS | SKIP_DOMAINS | {
    "alarm_control_panel", "binary_sensor", "calendar", "camera", "climate",
    "cover", "date", "datetime", "fan", "humidifier", "image", "lawn_mower",
    "light", "lock", "media_player", "notify", "remote", "sensor", "siren",
    "switch", "text", "time", "todo", "vacuum", "valve", "water_heater",
    "weather",
}

# Domains whose entities may legitimately exist without a registry entry
SOFT_DOMAINS = {
    "zone", "person", "sun", "device_tracker", "persistent_notification",
    "tts", "stt", "conversation", "update", "group",
}
ALWAYS_KNOWN = {"zone.home", "sun.sun"}

SERVICE_NAMES = {
    "turn_on", "turn_off", "toggle", "reload", "set_value", "press", "trigger",
    "select_option", "set_temperature", "send_message", "play_media", "restart",
    "stop", "start", "update_entity", "reload_all", "check_config",
}

YAML_DEF_DOMAINS = HELPER_DOMAINS | {"group"}

STRICT_KEYS = {"entity_id", "entity", "entities", "entity_ids", "source",
               "source_entity"}
AREA_KEYS = {"area_id", "area", "floor_id", "label_id"}

# Config entries that legitimately have no entities/devices
EMPTY_OK = {
    "hassio", "backup", "cloud", "hacs", "go2rtc", "google_translate",
    "radio_browser", "bluetooth", "thread", "otbr", "analytics",
    "assist_pipeline", "homeassistant_hardware", "homeassistant_yellow",
    "homeassistant_green", "homeassistant_sky_connect", "homeassistant_alerts",
    "met", "sun", "default_config",
}

EXCLUDE_DIRS = {
    "custom_components", "www", "deps", "__pycache__", "node_modules",
    "backups", "tts", "blueprints", "esphome", "themes", "venv", ".venv",
    "image", "media", "share", "ssl", "addons",
}
EXCLUDE_FILES = {"secrets.yaml", "known_devices.yaml"}

ENTITY_RE = re.compile(r"\b([a-z_]+)\.([a-z0-9_]+)\b")
FULL_ENTITY_RE = re.compile(r"^([a-z_]+)\.([a-z0-9_]+)$")
UUID_RE = re.compile(r"\b[0-9a-f]{32}\b")
TPL_QUOTED_RE = re.compile(r"""['"]([a-z_]+\.[a-z0-9_]+)['"]""")
TPL_STATES_RE = re.compile(r"\bstates\.([a-z_]+)\.([a-z0-9_]+)")
# The first part of an id that is completed at run time: 'sensor.x_' ~ n, sensor.x_{{ n }}, f"sensor.x_{n}",
# 'sensor.x_%s', 'sensor.x' + n. (Globs such as sensor.x_* are left out: recorder excludes use them.)
PREFIX_RES = (re.compile(r"""\b([a-z_]+\.[a-z0-9_]*_)(?=['"{%$])"""),
              re.compile(r"""['"]([a-z_]+\.[a-z0-9_]+)['"]\s*[~+]"""))
# Actions that create an entity while they run → (domain, field holding its object id)
CREATING_ACTIONS = {"scene.create": ("scene", "scene_id"), "group.set": ("group", "object_id")}
JS_DEFINE_RE = re.compile(
    r"""customElements\.define\(\s*["']([a-z][a-z0-9]*(?:-[a-z0-9]+)+)["']""")
JS_CARDS_RE = re.compile(
    r"""customCards[\s\S]{0,300}?\btype\s*:\s*["']([a-z0-9-]+)["']""")


# ══ Generic helpers ══════════════════════════════════════════════════════════

class _Loader(yaml.SafeLoader):
    """SafeLoader that tolerates HA tags (!include, !secret, !input, ...)."""


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


_Loader.add_multi_constructor("!", _any_tag)


def dget(obj, *keys, default=None):
    """Safe nested get: returns `default` if any level is missing or not a dict."""
    for k in keys:
        if not isinstance(obj, dict):
            return default
        obj = obj.get(k)
    return default if obj is None else obj


def as_list(x):
    return x if isinstance(x, list) else []


def as_dict(x):
    return x if isinstance(x, dict) else {}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def slugify_name(s: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", str(s).lower())).strip("_")


def parse_ts(v):
    if v in (None, "", 0):
        return None
    try:
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v, timezone.utc)
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def age_days(ts, now):
    return None if ts is None else (now - ts).total_seconds() / 86400.0


def fmt_age(d):
    if d is None:
        return "never"
    if d < 1:
        return f"{d * 24:.0f}h"
    return f"{d:.0f}d"


def short_list(items, n=3):
    items = sorted(items)
    s = ", ".join(items[:n])
    return s + (f" (+{len(items) - n})" if len(items) > n else "")


# ══ Context: files, registries, states ═══════════════════════════════════════

class Ctx:
    def __init__(self, config_dir, opts, states=None, unavail_memory=None):
        self.args = opts                  # option namespace (see make_options)
        self.unavail_memory = as_dict(unavail_memory)   # entity_id → iso time first seen unavailable
        self.gone_since = {}              # entity_id → datetime, see unavailable_since()
        self.late_states = set()
        self._states_in = states          # live states list (from HA) or None
        self.config = Path(config_dir)
        self.storage = self.config / ".storage"
        self.now = datetime.now(timezone.utc)
        self.errors = []          # YAML parse problems
        self.notes = []           # info lines for the report header
        self.ignore = as_dict(self.yload(self.config / "ha_audit_ignore.yaml"))

        # registries
        self.entities = {e["entity_id"]: e for e in as_list(
            dget(self.jload("core.entity_registry"), "data", "entities"))
            if isinstance(e, dict) and isinstance(e.get("entity_id"), str)}
        self.entity_by_uuid = {e["id"]: eid for eid, e in self.entities.items()
                               if e.get("id")}
        dev = as_dict(dget(self.jload("core.device_registry"), "data"))
        self.devices = {d["id"]: d for d in as_list(dev.get("devices"))
                        if isinstance(d, dict) and isinstance(d.get("id"), str)}
        self.deleted_devices = as_list(dev.get("deleted_devices"))
        self.areas = {a["id"]: a for a in
                      as_list(dget(self.jload("core.area_registry"), "data", "areas"))
                      if isinstance(a, dict) and isinstance(a.get("id"), str)}
        ce = as_list(dget(self.jload("core.config_entries"), "data", "entries"))
        self.entries = {e["entry_id"]: e for e in ce
                        if isinstance(e, dict) and isinstance(e.get("entry_id"), str)}
        self.ce_domains = {e.get("domain", "") for e in self.entries.values()}
        self.platforms = {e.get("platform") for e in self.entities.values()}

        self.ents_by_device = defaultdict(list)
        self.ents_by_entry = defaultdict(list)
        for eid, e in self.entities.items():
            if e.get("device_id"):
                self.ents_by_device[e["device_id"]].append(eid)
            if e.get("config_entry_id"):
                self.ents_by_entry[e["config_entry_id"]].append(eid)

        # states: live (preferred) or restore_state
        self.live = False
        self.states = {}
        self._load_states()

        self.known_domains = (COMMON_DOMAINS
                              | {i.split(".")[0] for i in self.entities}
                              | {i.split(".")[0] for i in self.states})
        self.resources = [i for i in as_list(dget(self.jload("lovelace_resources"), "data", "items"))
                          if isinstance(i, dict)]

    # ---- file readers ------------------------------------------------------
    def jload(self, name):
        """Read a .storage JSON file; always returns a dict ({} if missing/invalid)."""
        p = self.storage / name
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            return {}
        except Exception as ex:  # noqa: BLE001
            self.errors.append((str(p), f"JSON: {type(ex).__name__}: {str(ex)[:100]}"))
            return {}
        return data if isinstance(data, dict) else {}

    def yload(self, p: Path):
        try:
            if p.stat().st_size > 5_000_000:
                return {}
            return yaml.load(p.read_text(encoding="utf-8", errors="replace"), Loader=_Loader) or {}
        except FileNotFoundError:
            return {}
        except Exception as ex:
            try:
                rel = p.relative_to(self.config)
            except ValueError:
                rel = p
            self.errors.append((str(rel), str(ex).splitlines()[0][:120]))
            return None

    # ---- states ------------------------------------------------------------
    def _load_states(self):
        if self._states_in is not None:
            for s in self._states_in:
                self.states[s["entity_id"]] = s
            self.live = True
            self.notes.append(f"Live states from Home Assistant ({len(self.states)} entities)")
            return
        for rec in as_list(dget(self.jload("core.restore_state"), "data")):
            s = rec.get("state") if isinstance(rec, dict) else None
            if isinstance(s, dict) and "entity_id" in s:
                self.states[s["entity_id"]] = s
        if self.states:
            self.notes.append(f"States from core.restore_state ({len(self.states)} entities; "
                              "approximate — live states give better results)")

    # ---- ignore file -------------------------------------------------------
    def _match(self, kind, *values):
        pats = self.ignore.get(kind)
        if isinstance(pats, str):
            pats = [pats]
        elif not isinstance(pats, (list, tuple, set)):
            pats = []
        for v in values:
            if v is None:
                continue
            for p in pats:
                if isinstance(p, (str, int, float)) and fnmatch.fnmatch(str(v).lower(), str(p).lower()):
                    return True
        return False

    def ig_entity(self, eid):
        e = self.entities.get(eid, {})
        return (self._match("entities", eid) or
                self._match("domains", eid.split(".")[0]) or
                self._match("platforms", e.get("platform")))


# ══ Reference collection ═════════════════════════════════════════════════════

class Refs:
    def __init__(self):
        self.loose = defaultdict(set)         # every entity-id-looking string
        self.strict = defaultdict(set)        # ids in entity_id/entity/... keys & templates
        self.prefixes = defaultdict(set)      # first part of ids built at run time ('sensor.x_' ~ n)
        self.created = set()                  # entities made by an action (scene.create, group.set)
        self.custom_types = defaultdict(set)  # custom:xxx card/element types
        self.keys = set()                     # all dict keys (card_mod, kiosk_mode, ...)
        self.uuids = set()
        self.areas, self.labels, self.floors = set(), set(), set()
        self.blueprints = set()
        self.yaml_defined = set()             # entities defined in YAML (no registry entry)
        self.yaml_domains = set()             # keys / platforms seen in config YAML
        self.res_urls = set()
        self.auto_items = []                  # (alias, id) for automations
        self.auto_docs = []                   # (kind, name, doc, key, file) automations/scripts, for syntax checks
        self.nav = []                         # (label, navigation_path) found in dashboards/cards
        self.dash_views = {}                  # dashboard url_path → set of view paths/indexes (None = unknown)
        self.db_url = ""
        self.docs = 0


def _strict_add(refs, label, s):
    if isinstance(s, str) and FULL_ENTITY_RE.match(s.strip()):
        refs.strict[s.strip()].add(label)


def _strict_collect(refs, label, v):
    if isinstance(v, str):
        if "{{" in v or "{%" in v:
            return
        for part in re.split(r"[,\s]+", v.strip()):
            _strict_add(refs, label, part)
    elif isinstance(v, list):
        for i in v:
            _strict_collect(refs, label, i)


def _area_collect(refs, key, v):
    target = {"area_id": refs.areas, "area": refs.areas,
              "floor_id": refs.floors, "label_id": refs.labels}[key]
    if isinstance(v, str) and "{{" not in v:
        target.add(v)
    elif isinstance(v, list):
        for i in v:
            if isinstance(i, str) and "{{" not in i:
                target.add(i)


def _prefix_collect(refs, label, s, kd):
    for rx in PREFIX_RES:
        for m in rx.finditer(s):
            if m.group(1).split(".", 1)[0] in kd:
                refs.prefixes[m.group(1)].add(label)


def _created_collect(refs, d):
    act = d.get("action") or d.get("service")
    if not isinstance(act, str) or act.strip() not in CREATING_ACTIONS:
        return
    dom, field = CREATING_ACTIONS[act.strip()]
    obj = as_dict(d.get("data")).get(field)
    if isinstance(obj, str):
        obj = re.split(r"\{[{%]", obj)[0].strip()      # templated id → its fixed first part
        if obj:
            refs.created.add(f"{dom}.{obj}")


def scan_doc(label, obj, refs, kd, parent=None, _depth=0):
    """Walk any nested YAML/JSON structure and collect every kind of reference."""
    if _depth > MAX_DEPTH:
        return
    if isinstance(obj, dict):
        _created_collect(refs, obj)
        for k, v in obj.items():
            k = str(k)
            refs.keys.add(k)
            if parent == "entities" or FULL_ENTITY_RE.match(k):
                m = FULL_ENTITY_RE.match(k)
                if m and m.group(1) in kd:
                    refs.strict[k].add(label)
                    refs.loose[k].add(label)
            if k in STRICT_KEYS:
                _strict_collect(refs, label, v)
            elif k in AREA_KEYS:
                _area_collect(refs, k, v)
            elif k == "type" and isinstance(v, str) and v.startswith("custom:"):
                refs.custom_types[v[7:]].add(label)
            elif k == "use_blueprint" and isinstance(v, dict) and v.get("path"):
                refs.blueprints.add(str(v["path"]).replace("\\", "/"))
            elif k == "navigation_path" and isinstance(v, str) and "{{" not in v:
                refs.nav.append((label, v.strip()))
            elif k in ("service", "action") and isinstance(v, str):
                m = FULL_ENTITY_RE.match(v.strip())     # `action: script.foo` calls the script directly
                if m and m.group(1) == "script" and m.group(2) not in SERVICE_NAMES:
                    refs.strict[v.strip()].add(label)
            scan_doc(label, v, refs, kd, k, _depth + 1)
    elif isinstance(obj, list):
        for i in obj:
            scan_doc(label, i, refs, kd, parent, _depth + 1)
    elif isinstance(obj, str):
        s = obj
        if s.startswith(("/hacsfiles/", "/local/")):
            refs.res_urls.add(s.split("?")[0])
        for m in ENTITY_RE.finditer(s):
            if m.group(1) in kd:
                refs.loose[m.group(0)].add(label)
        _prefix_collect(refs, label, s, kd)
        for m in UUID_RE.finditer(s):
            refs.uuids.add(m.group(0))
        if "{{" in s or "{%" in s:
            for m in TPL_QUOTED_RE.finditer(s):
                d, o = m.group(1).split(".", 1)
                if d in kd and o not in SERVICE_NAMES:
                    refs.strict[m.group(1)].add(label)
            for m in TPL_STATES_RE.finditer(s):
                if m.group(1) in kd:
                    refs.strict[f"{m.group(1)}.{m.group(2)}"].add(label)


def yaml_defs(obj, refs, _depth=0):
    """Find entities defined in YAML (they have no registry entry) + config keys."""
    if _depth > MAX_DEPTH:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            k = str(k)
            refs.yaml_domains.add(k.split(" ")[0])
            if k in YAML_DEF_DOMAINS and isinstance(v, dict):
                for key in v:
                    refs.yaml_defined.add(f"{k}.{key}")
            if k in COMMON_DOMAINS and isinstance(v, list):
                for it in v:
                    if not isinstance(it, dict):
                        continue
                    plat = it.get("platform")
                    if isinstance(plat, str):
                        refs.yaml_domains.add(plat)
                    n = it.get("name")
                    if isinstance(n, str) and "{{" not in n:
                        refs.yaml_defined.add(f"{k}.{slugify_name(n)}")
                    if plat == "template":
                        for sv in it.values():
                            if isinstance(sv, dict):
                                for key in sv:
                                    refs.yaml_defined.add(f"{k}.{key}")
            if k == "lovelace" and isinstance(v, dict) and isinstance(v.get("dashboards"), dict):
                for url_path in v["dashboards"]:
                    refs.dash_views.setdefault(str(url_path), None)     # views unknown → not checked
            if k == "recorder" and isinstance(v, dict) and isinstance(v.get("db_url"), str):
                refs.db_url = v["db_url"]
            yaml_defs(v, refs, _depth + 1)
    elif isinstance(obj, list):
        for i in obj:
            yaml_defs(i, refs, _depth + 1)


def _is_automation(d):
    return isinstance(d, dict) and ("use_blueprint" in d or (
        ("trigger" in d or "triggers" in d) and ("action" in d or "actions" in d)))


def embedded_docs(obj, _depth=0):
    """(kind, key, doc) of automations/scripts written inside configuration.yaml or a package."""
    if _depth > 4 or not isinstance(obj, dict):
        return
    for k, v in obj.items():
        base = str(k).split(" ")[0]           # `automation kitchen:` is valid too
        if base == "automation" and isinstance(v, (list, dict)):
            for d in v if isinstance(v, list) else [v]:
                if _is_automation(d):
                    yield "automation", str(d.get("id") or ""), d
        elif base == "script" and isinstance(v, dict):
            for key, d in v.items():
                if isinstance(d, dict) and ("sequence" in d or "use_blueprint" in d):
                    yield "script", str(key), d
        elif isinstance(v, dict):
            yield from embedded_docs(v, _depth + 1)


CODE_DIRS = {"pyscript": "*.py", "python_scripts": "*.py", "appdaemon": "*.py", "custom_templates": "*.jinja"}


def scan_code_files(ctx, refs, kd):
    """Python scripts and Jinja macros use entities too — otherwise those look orphaned."""
    for folder, pattern in CODE_DIRS.items():
        base = ctx.config / folder
        if not base.is_dir():
            continue
        for f in sorted(base.rglob(pattern)):
            try:
                if f.stat().st_size > 2_000_000:
                    continue
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            label = f"code: {f.relative_to(ctx.config).as_posix()}"
            refs.docs += 1
            # "used" only: in code, `notify.phone` may be a service, so never report these as missing
            for m in ENTITY_RE.finditer(text):
                if m.group(1) in kd:
                    refs.loose[m.group(0)].add(label)
            _prefix_collect(refs, label, text, kd)
            for m in TPL_STATES_RE.finditer(text):
                if m.group(1) in kd:
                    refs.loose[f"{m.group(1)}.{m.group(2)}"].add(label)


def iter_yaml_files(root: Path):
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in EXCLUDE_DIRS and not d.startswith(".")]
        for f in sorted(fns):
            if f.endswith((".yaml", ".yml")) and f not in EXCLUDE_FILES:
                yield Path(dp) / f


def collect_refs(ctx: Ctx) -> Refs:
    r, kd = Refs(), ctx.known_domains

    def scan_items(kind, obj, rel):
        """Label every automation/script/scene individually."""
        if kind == "automation" and _is_automation(obj):
            obj = [obj]                                   # one automation per file (!include_dir_list)
        if kind == "script" and isinstance(obj, dict):
            for key, v in obj.items():
                r.yaml_defined.add(f"script.{key}")
                name = v.get("alias", key) if isinstance(v, dict) else key
                if isinstance(v, dict):
                    r.auto_docs.append(("script", str(name), v, str(key), rel.as_posix()))
                scan_doc(f"script: {name}", v, r, kd)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                if isinstance(v, dict):
                    name = v.get("alias") or v.get("name") or v.get("id") or f"#{i + 1}"
                    if kind == "automation":
                        r.auto_items.append((str(v.get("alias", "")), str(v.get("id", "")), str(rel)))
                        r.auto_docs.append(("automation", str(name), v, str(v.get("id") or ""), rel.as_posix()))
                    scan_doc(f"{kind}: {name}", v, r, kd)
        elif isinstance(obj, dict):
            scan_doc(f"{kind}: {rel}", obj, r, kd)

    for p in iter_yaml_files(ctx.config):
        try:
            rel = p.relative_to(ctx.config)
            parts, name = rel.parts, p.name
            obj = ctx.yload(p)
            if obj is None:
                continue
            r.docs += 1
            top = len(parts) == 1
            kind = None
            if (top and name.startswith("automation")) or parts[0] in ("automation", "automations"):
                kind = "automation"
            elif (top and name.startswith("script")) or parts[0] in ("script", "scripts"):
                kind = "script"
            elif (top and name.startswith("scene")) or parts[0] in ("scene", "scenes"):
                kind = "scene"
            if kind:
                scan_items(kind, obj, rel)
            elif name.startswith("ui-lovelace") or name == "lovelace.yaml" or parts[0] == "dashboards":
                scan_doc(f"dashboard: {rel}", obj, r, kd)
                if top and name.startswith("ui-lovelace"):
                    r.dash_views.setdefault("lovelace", _view_keys(obj))
            else:
                scan_doc(f"config: {rel}", obj, r, kd)
                yaml_defs(obj, r)
                for k, key, doc in embedded_docs(obj):
                    title = str(doc.get("alias") or key or "unnamed")
                    r.auto_docs.append((k, title, doc, key, rel.as_posix()))
                    if k == "script":
                        r.yaml_defined.add(f"script.{key}")
                    else:
                        r.auto_items.append((str(doc.get("alias", "")), key, str(rel)))
        except Exception as ex:  # noqa: BLE001 — one bad file must not stop the audit
            _LOGGER.debug("scan failed for %s", p, exc_info=True)
            ctx.errors.append((str(p.relative_to(ctx.config)), f"scan: {type(ex).__name__}: {str(ex)[:100]}"))

    scan_code_files(ctx, r, kd)

    # storage dashboards
    dash_meta = {i.get("id"): i for i in as_list(dget(ctx.jload("lovelace_dashboards"), "data", "items"))
                 if isinstance(i, dict)}
    if ctx.storage.is_dir():
        for p in sorted(ctx.storage.glob("lovelace*")):
            if p.name in ("lovelace_resources", "lovelace_dashboards"):
                continue
            did = p.name.split(".", 1)[1] if "." in p.name else None
            title = dash_meta.get(did, {}).get("title", did) if did else "Overview (default)"
            data = dget(ctx.jload(p.name), "data", default={})
            scan_doc(f"dashboard: {title}", data, r, kd)
            r.docs += 1
            url_path = dash_meta.get(did, {}).get("url_path") if did else "lovelace"
            if url_path:
                r.dash_views[str(url_path)] = _view_keys(dget(data, "config", default={}))
    for meta in dash_meta.values():      # dashboards without a saved config (auto-generated)
        if meta.get("url_path"):
            r.dash_views.setdefault(str(meta["url_path"]), None)

    # UI helpers / integration options (template, group, threshold, utility_meter, ...)
    for e in ctx.entries.values():
        scan_doc(f"helper/integration: {e.get('title') or e.get('domain')} ({e.get('domain')})",
                 {"data": e.get("data"), "options": e.get("options")}, r, kd)

    # energy dashboard, person, voice exposure
    scan_doc("energy dashboard", dget(ctx.jload("energy"), "data", default={}), r, kd)
    scan_doc("person", dget(ctx.jload("person"), "data", default={}), r, kd)
    exp = as_dict(dget(ctx.jload("homeassistant.exposed_entities"), "data", "exposed_entities"))
    for eid, meta in exp.items():
        ass = (meta or {}).get("assistants", {}) if isinstance(meta, dict) else {}
        if any(isinstance(v, dict) and v.get("should_expose") for v in ass.values()):
            r.loose[eid].add("voice assistant exposure")
    return r


def _view_keys(config):
    """Paths and indexes of a dashboard's views; None when they can't be known (strategy/missing)."""
    views = config.get("views") if isinstance(config, dict) else None
    if not isinstance(views, list) or not views:
        return None
    keys = set()
    for i, v in enumerate(views):
        keys.add(str(i))
        if isinstance(v, dict) and v.get("path") not in (None, ""):
            keys.add(str(v["path"]))
    return keys


def compute_used(ctx: Ctx, r: Refs):
    """All entity ids that are referenced somewhere (directly, by UUID, area, label, device)."""
    used = set(r.loose)
    # very short prefixes ('sensor.a' ~ n) say too little to call everything they match "used"
    prefixes = tuple(p for p in r.prefixes if len(p.split(".", 1)[1].rstrip("_")) >= 3)
    if prefixes:
        used.update(eid for eid in set(ctx.entities) | r.yaml_defined if eid.startswith(prefixes))
    device_ids = set()
    for u in r.uuids:
        if u in ctx.entity_by_uuid:
            used.add(ctx.entity_by_uuid[u])
        elif u in ctx.devices:
            device_ids.add(u)
    for d in device_ids:
        used.update(ctx.ents_by_device.get(d, []))
    area_ids = set(r.areas)
    for aid, a in ctx.areas.items():
        if a.get("floor_id") in r.floors:
            area_ids.add(aid)
    if area_ids or r.labels:
        for eid, e in ctx.entities.items():
            area = e.get("area_id") or ctx.devices.get(e.get("device_id"), {}).get("area_id")
            if area in area_ids or set(e.get("labels") or []) & r.labels:
                used.add(eid)
    return used


# ══ Findings container ═══════════════════════════════════════════════════════

SECTIONS = [
    # key, title, counts toward total, empty message
    ("fe", "🧩 Unused HACS frontend cards", True, "All installed cards are used in dashboards."),
    ("int", "🔌 Unused HACS integrations", True, "All installed integrations are active."),
    ("arch", "🗄️ Archived / unmaintained HACS repositories", True, "None."),
    ("res", "📦 Dashboard resource problems", True, "All resources load and all cards are registered."),
    ("cc", "🧰 Leftover custom_components (not in HACS, not used)", True, "None."),
    ("bp", "📐 Unused blueprints", True, "All blueprints are used."),
    ("ent", "👻 Orphaned entities (not in dashboards/automations/helpers/areas)", True,
     "No orphaned entities."),
    ("help", "🧮 Unused helpers (input_*, timer, counter, schedule)", True, "All helpers are used."),
    ("ghost", "🕳️ References to missing entities (broken automations/cards)", True,
     "No references to missing entities."),
    ("nav", "🧭 Dashboard links to missing views", True, "All dashboard links lead somewhere."),
    ("disref", "🚫 References to DISABLED entities", True, "None."),
    ("reg", "🧹 Registry leftovers (removed integration / orphaned)", True, "None."),
    ("dup", "👯 Likely duplicate entities (_2, _3 …)", True, "None."),
    ("unavail", "📴 Unavailable entities", True, "Nothing unavailable."),
    ("auto", "🤖 Automation health", True, "All automations look healthy."),
    ("scr", "📜 Unreferenced scripts & scenes", True, "None."),
    ("ce", "🔧 Config entries without any entity/device", True, "None."),
    ("dev", "🖥️ Dead / orphaned devices", True, "None."),
    ("unused", "🏷️ Unused areas, floors, labels & zones", True, "Everything is in use."),
    ("yerr", "⚠️ Files that failed to parse", True, "All files parsed."),
    ("dep", "🕰️ Old automation/script syntax (still works, info)", False,
     "Everything uses the current syntax."),
    ("entoff", "🔇 Disabled entities nobody uses (info)", False, "None."),
    ("ceoff", "⏸️ Disabled config entries (info)", False, "None."),
    ("noarea", "📍 Devices without area (info)", False, "All devices have an area."),
    ("noisy", "📊 Recorder — noisiest entities (info)", False, "Recorder check skipped/unavailable."),
    ("stale", "⌛ Recorder — entities silent for a long time (info)", False, "None."),
    ("ignored", "🙈 Ignored by you (info)", False, "Nothing ignored."),
]
SEC_META = {k: (t, c, e) for k, t, c, e in SECTIONS}


def item(id_, text, group=None, link=None):
    """One finding. `link`: an entity id (opens its dialog), an HA path (/config/…) or an https URL."""
    return {"id": id_, "text": text, "group": group, "link": link}


def section_label(title):
    """'👻 Orphaned entities (not in …)' → 'Orphaned entities'."""
    return re.sub(r"\s*\(.*?\)\s*$", "", title.split(" ", 1)[-1])


# Sections whose order is meaningful (a ranking), so they are not re-sorted alphabetically.
RANKED_SECTIONS = {"noisy"}
_MD_RE = re.compile(r"[`*]")


def _alpha(text):
    """Alphabetical sort key for an item's text, ignoring the inline markdown."""
    return _MD_RE.sub("", str(text)).strip().casefold()


def order_items(items, is_new):
    """New findings first, then everything else alphabetically."""
    return sorted(items, key=lambda i: (not is_new(i), _alpha(i["text"]), str(i["id"])))


# ══ Checks ═══════════════════════════════════════════════════════════════════

def hacs_repos(ctx):
    raw = dget(ctx.jload("hacs.repositories"), "data", default={})
    archived_names = set()
    if isinstance(raw, dict):
        archived_names = set(raw.get("archived_repositories") or [])
        if isinstance(raw.get("repositories"), (dict, list)):
            raw = raw["repositories"]
    items = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    plugins, integrations = [], []
    for r in items:
        if not isinstance(r, dict) or not r.get("installed"):
            continue
        repo = r.get("full_name") or r.get("name") or "unknown"
        short = repo.split("/")[-1]
        name = (r.get("name") or r.get("manifest_name")
                or (r.get("manifest") or {}).get("name") or short)
        rec = SimpleNamespace(
            repo=repo, short=short, name=name,
            domain=r.get("domain") or slug(name),
            archived=bool(r.get("archived")) or repo in archived_names,
            version=r.get("installed_version") or r.get("installed_commit") or "")
        if r.get("category") == "plugin":
            plugins.append(rec)
        elif r.get("category") == "integration":
            integrations.append(rec)
    return plugins, integrations


def plugin_elements(ctx, short):
    base = ctx.config / "www" / "community"
    d = base / short
    if not d.is_dir() and base.is_dir():
        for c in base.iterdir():
            if c.name.lower() == short.lower():
                d = c
                break
    out = set()
    if not d.is_dir():
        return out, False
    for n, f in enumerate(d.rglob("*.js")):
        if n >= 30:
            break
        try:
            if f.stat().st_size > 10_000_000:
                continue
            t = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        out.update(JS_DEFINE_RE.findall(t))
        out.update(JS_CARDS_RE.findall(t))
    return out, True


def _name_variants(s):
    b = slug(s)
    st = re.sub(r"^(lovelace|homeassistant|hass|ha)", "", b)
    return b, st


def check_hacs(ctx, r):
    plugins, integrations = hacs_repos(ctx)
    out = {k: [] for k in ("fe", "int", "arch", "res", "cc")}
    types = set(r.custom_types)
    type_slugs = {slug(t) for t in types}
    key_slugs = {slug(k) for k in r.keys}

    # frontend cards
    for p in plugins:
        if ctx._match("hacs", p.repo, p.name):
            continue
        elems, found_dir = plugin_elements(ctx, p.short)
        used = bool(elems & types)
        if not used:
            b, st = _name_variants(p.short)
            nb, nst = _name_variants(p.name)
            for cand in {b, st, nb, nst}:
                if len(cand) < 5:
                    continue
                if any(cand in s for s in type_slugs | key_slugs):
                    used = True
                    break
            if not used:
                cardless = re.sub(r"card$", "", st)
                if len(cardless) >= 6 and any(cardless in s for s in type_slugs):
                    used = True
        if not used:
            detail = (f"{len(elems)} element(s): {short_list(elems, 3)}" if elems
                      else ("files found, no elements detected" if found_dir else "files not found in www/community"))
            out["fe"].append(item(p.repo, f"`{p.repo}` → card **{p.name}** — {detail}", link=f"https://github.com/{p.repo}" if "/" in p.repo else None))

    # integrations
    for p in integrations:
        if ctx._match("hacs", p.repo, p.name, p.domain):
            continue
        d = p.domain
        if d in ctx.ce_domains or d in ctx.platforms or d in r.yaml_domains:
            continue
        out["int"].append(item(p.repo, f"`{p.repo}` → domain **{d}** — no config entry, entities or YAML",
                                  link=f"https://github.com/{p.repo}" if "/" in p.repo else None))

    # archived
    for p in plugins + integrations:
        if p.archived and not ctx._match("hacs", p.repo, p.name):
            out["arch"].append(item(p.repo, f"`{p.repo}` — archived on GitHub (no more updates)", link=f"https://github.com/{p.repo}" if "/" in p.repo else None))

    # resources
    urls = []
    for res in ctx.resources:
        u = (res.get("url") or "").split("?")[0]
        urls.append(u)
        pth = None
        if u.startswith("/hacsfiles/"):
            pth = ctx.config / "www" / "community" / u[len("/hacsfiles/"):]
        elif u.startswith("/local/"):
            pth = ctx.config / "www" / u[len("/local/"):]
        if pth is not None and not pth.exists():
            out["res"].append(item(f"missing:{u}", f"Resource `{u}` — file missing (404 in browser)",
                                   link="/config/lovelace/resources"))
    seen = Counter(urls)
    for u, n in seen.items():
        if n > 1:
            out["res"].append(item(f"dup:{u}", f"Resource `{u}` registered {n}× (duplicate)",
                                   link="/config/lovelace/resources"))
    all_urls = set(urls) | r.res_urls
    if all_urls:
        for p in plugins:
            if ctx._match("hacs", p.repo, p.name):
                continue
            needle = f"/hacsfiles/{p.short}/".lower()
            if (ctx.config / "www" / "community" / p.short).is_dir() and \
                    not any(needle in u.lower() for u in all_urls):
                out["res"].append(item(f"unreg:{p.repo}",
                                       f"`{p.repo}` is installed but not registered as dashboard resource (not loaded)",
                                       link="/config/lovelace/resources"))

    # leftover custom_components
    cc = ctx.config / "custom_components"
    hacs_domains = {p.domain for p in integrations} | {"hacs"}
    if cc.is_dir():
        for d in sorted(cc.iterdir()):
            if not d.is_dir() or d.name.startswith(("_", ".")) or d.name in hacs_domains:
                continue
            if d.name in ctx.ce_domains or d.name in ctx.platforms or d.name in r.yaml_domains:
                continue
            if ctx._match("hacs", d.name):
                continue
            out["cc"].append(item(d.name, f"`custom_components/{d.name}` — manually installed, never configured"))
    return out


def check_blueprints(ctx, r):
    res = []
    base = ctx.config / "blueprints"
    if not base.is_dir():
        return res
    for kind in ("automation", "script"):
        kb = base / kind
        if not kb.is_dir():
            continue
        for f in sorted(kb.rglob("*.y*ml")):
            rel = f.relative_to(kb).as_posix()
            if rel not in r.blueprints:
                res.append(item(f"{kind}/{rel}", f"`{kind}/{rel}` — no automation/script uses it",
                                link="/config/blueprint/dashboard"))
    return res


# After a restart HA sets every state's last_changed to "now"; changes this soon after the oldest
# state are treated as part of the startup, not as the moment the entity really went away.
RESTART_WINDOW = timedelta(minutes=30)


def boot_time(ctx):
    """About when Home Assistant started (the oldest live state), or None."""
    return min((t for t in (parse_ts(s.get("last_changed")) for s in ctx.states.values()) if t), default=None)


def late_states(ctx, memory):
    """Entities without a registry entry that exist but may not have reported since the restart.

    Apps and scripts that push their states show up only some time after startup. Soon after a
    restart, those an earlier audit saw still count as existing. Updates memory["state_only"]."""
    if not ctx.live:
        return set()
    now_there = set(ctx.states) - set(ctx.entities)
    boot, late = boot_time(ctx), set()
    if boot and ctx.now - boot <= RESTART_WINDOW:
        late = set(memory.get("state_only") or []) - set(ctx.states) - set(ctx.entities)
    memory["state_only"] = sorted(now_there | late)
    return late


def unavailable_since(ctx, r):
    """{entity_id: datetime | None} — since when each unavailable entity has really been gone.

    last_changed alone is useless after a restart, so it is combined with the recorder's history
    and with what earlier audits remembered (ctx.unavail_memory)."""
    changed = {eid: parse_ts(s.get("last_changed")) for eid, s in ctx.states.items()}
    gone = [eid for eid, s in ctx.states.items() if s.get("state") == "unavailable"]
    boot = boot_time(ctx)
    history = recorder_unavailable_since(ctx, r, gone)
    out = {}
    for eid in gone:
        lc = changed[eid]
        ts, exact = history.get(eid, (None, False))
        candidates = [t for t in (lc, ts) if t]
        # `exact`: the recorder saw it working before, so an older memory would be out of date
        if not exact and (lc is None or boot is None or lc - boot <= RESTART_WINDOW):
            mem = parse_ts(ctx.unavail_memory.get(eid))
            if mem:
                candidates.append(mem)
        out[eid] = min(candidates) if candidates else None
    return out


def recorder_unavailable_since(ctx, r, eids):
    """{entity_id: (datetime, exact)} from the recorder; `exact` when an earlier working state is on
    record, otherwise the time is only a lower bound. Empty when the DB can't be used."""
    out = {}
    path, skipped = recorder_path(ctx, r)
    if skipped or not eids:
        return out
    try:
        with contextlib.closing(open_recorder(ctx, path)) as con:
            cols = {row[1] for row in con.execute("PRAGMA table_info(states)")}
            if "state" not in cols:
                return out
            ts_col = "last_updated_ts" if "last_updated_ts" in cols else "last_updated"
            if list(con.execute("SELECT 1 FROM sqlite_master WHERE name='states_meta'")):
                key, ids = "metadata_id", dict(con.execute("SELECT entity_id, metadata_id FROM states_meta"))
            else:
                key, ids = "entity_id", {e: e for e in eids}
            for eid in eids:
                if eid not in ids:
                    continue
                good = con.execute(f"SELECT {ts_col} FROM states WHERE {key}=? AND state!='unavailable' "
                                   f"ORDER BY {ts_col} DESC LIMIT 1", (ids[eid],)).fetchone()
                first = con.execute(f"SELECT MIN({ts_col}) FROM states WHERE {key}=? AND state='unavailable'"
                                    + (f" AND {ts_col}>?" if good else ""),
                                    (ids[eid], good[0]) if good else (ids[eid],)).fetchone()[0]
                if parse_ts(first):
                    out[eid] = (parse_ts(first), bool(good))
    except Exception:  # noqa: BLE001 — optional precision; last_changed and the memory still work
        _LOGGER.debug("unavailable history not read", exc_info=True)
    return out


def check_entities(ctx, r, used):
    out = {k: [] for k in ("ent", "entoff", "help", "ghost", "disref", "reg", "dup", "unavail")}
    stats = {"diagnostic_skipped": 0}
    a = ctx.args

    # orphaned entities
    for eid, e in ctx.entities.items():
        dom = eid.split(".")[0]
        if dom in SKIP_DOMAINS or dom in HELPER_DOMAINS or eid in used or ctx.ig_entity(eid):
            continue
        if e.get("entity_category") and not a.include_diagnostic:
            stats["diagnostic_skipped"] += 1
            continue
        plat = e.get("platform", "?")
        if e.get("disabled_by"):      # costs nothing and is often the integration's own default
            out["entoff"].append(item(eid, f"`{eid}` *(disabled by {e['disabled_by']})*", group=plat, link=eid))
            continue
        out["ent"].append(item(eid, f"`{eid}`" + (" *(hidden)*" if e.get("hidden_by") else ""), group=plat, link=eid))

    # unused helpers
    helpers = {i for i in ctx.entities if i.split(".")[0] in HELPER_DOMAINS}
    helpers |= {i for i in r.yaml_defined if i.split(".")[0] in HELPER_DOMAINS}
    for eid in sorted(helpers):
        if eid not in used and not ctx.ig_entity(eid):
            src = "YAML" if eid not in ctx.entities else "UI"
            out["help"].append(item(eid, f"`{eid}` — {src} helper, never referenced", link=eid))

    # references to missing / disabled entities
    known = set(ctx.entities) | set(ctx.states) | r.yaml_defined | r.created | ALWAYS_KNOWN | ctx.late_states
    for eid, srcs in sorted(r.strict.items()):
        dom, obj = eid.split(".", 1)
        if dom not in ctx.known_domains or obj in SERVICE_NAMES or ctx.ig_entity(eid):
            continue
        where = short_list(srcs, 3)
        if eid in ctx.entities and ctx.entities[eid].get("disabled_by"):
            out["disref"].append(item(eid, f"`{eid}` is disabled — used in: {where}", link=eid))
        elif eid not in known and dom not in SOFT_DOMAINS:
            built = r.prefixes.get(eid, set())      # places where it is only the start of a longer id
            if built and any(k.startswith(eid) for k in known):
                srcs = srcs - built
                if not srcs:
                    continue
                where = short_list(srcs, 3)
            what = f"`{eid}…` — no entity starts with this" if eid.endswith("_") else f"`{eid}`"
            out["ghost"].append(item(eid, f"{what} — used in: {where}"))

    # registry leftovers
    for eid, e in sorted(ctx.entities.items()):
        if ctx.ig_entity(eid):
            continue
        ceid = e.get("config_entry_id")
        if e.get("orphaned_timestamp"):
            out["reg"].append(item(eid, f"`{eid}` — orphaned (integration removed), platform `{e.get('platform')}`",
                                   link=eid))
        elif ceid and ceid not in ctx.entries:
            out["reg"].append(item(eid, f"`{eid}` — config entry no longer exists, platform `{e.get('platform')}`",
                                   link=eid))

    # duplicates
    for eid, e in sorted(ctx.entities.items()):
        m = re.match(r"^(.+?)_(\d+)$", eid)
        if m and m.group(1) in ctx.entities and not e.get("disabled_by") \
                and not ctx.ig_entity(eid) and eid.split(".")[0] not in SKIP_DOMAINS:
            base = ctx.entities[m.group(1)]
            if not base.get("disabled_by") and base.get("platform") == e.get("platform"):
                out["dup"].append(item(eid, f"`{eid}` duplicates `{m.group(1)}` (platform `{e.get('platform')}`)",
                                   link=eid))

    # unavailable
    thr = a.unavail_days
    for eid, s in sorted(ctx.states.items()):
        if s.get("state") != "unavailable":
            continue
        dom = eid.split(".")[0]
        meta = ctx.entities.get(eid, {})
        attrs = s.get("attributes") or {}
        restored = bool(attrs.get("restored"))
        # update entities come and go with their source; only a leftover one is worth reporting
        if meta.get("disabled_by") or dom == "automation" or (dom == "update" and not restored) or ctx.ig_entity(eid):
            continue
        d = age_days(ctx.gone_since.get(eid) or parse_ts(s.get("last_changed")), ctx.now)
        if d is not None and d < thr:
            continue
        tag = " — its integration no longer provides it (or isn't loaded)" if restored else ""
        out["unavail"].append(item(eid, f"`{eid}` — unavailable for {fmt_age(d) if d is not None else 'an unknown time'}{tag}",
                                   group=meta.get("platform", "yaml/other"), link=eid))
    return out, stats


def _editor_link(eid, attrs):
    """Automations/scenes open by their `id` attribute, scripts by object id; else the entity dialog."""
    dom, obj = eid.split(".", 1)
    if dom == "script":
        return f"/config/script/edit/{obj}"
    if dom in ("automation", "scene") and attrs.get("id"):
        return f"/config/{dom}/edit/{attrs['id']}"
    return eid


def check_automations(ctx, r, used):
    auto, scr = [], []
    stale = ctx.args.stale_days
    for eid, s in sorted(ctx.states.items()):
        dom = eid.split(".")[0]
        if ctx.ig_entity(eid):
            continue
        attrs = s.get("attributes") or {}
        name = attrs.get("friendly_name", eid)
        lt = parse_ts(attrs.get("last_triggered"))
        link = _editor_link(eid, attrs)
        if dom == "automation":
            st = s.get("state")
            if st == "unavailable":
                auto.append(item(f"broken:{eid}", f"🔴 `{eid}` — **{name}**: unavailable (broken config / missing device)", link=link))
            elif st == "off":
                auto.append(item(f"off:{eid}", f"⏸️ `{eid}` — **{name}**: disabled", link=link))
            elif lt is None:
                auto.append(item(f"never:{eid}", f"💤 `{eid}` — **{name}**: never triggered", link=link))
            elif age_days(lt, ctx.now) > stale:
                auto.append(item(f"stale:{eid}", f"💤 `{eid}` — **{name}**: last triggered {fmt_age(age_days(lt, ctx.now))} ago", link=link))
        elif dom == "script" and eid not in used:
            if lt is None or age_days(lt, ctx.now) > stale:
                scr.append(item(eid, f"`{eid}` — **{name}**: never referenced, last run {fmt_age(age_days(lt, ctx.now)) if lt else 'never'}", link=link))
        elif dom == "scene" and eid not in used:
            lt2 = parse_ts(s.get("state"))
            if lt2 is None or age_days(lt2, ctx.now) > stale:
                scr.append(item(eid, f"`{eid}` — **{name}**: never referenced, last activated {fmt_age(age_days(lt2, ctx.now)) if lt2 else 'never'}", link=link))
    # duplicate aliases (automations.yaml)
    c = Counter(a for a, _, _ in r.auto_items if a)
    for alias, n in c.items():
        if n > 1:
            auto.append(item(f"dupalias:{alias}", f"🔁 alias **{alias}** used by {n} automations",
                              link="/config/automation/dashboard"))
    return auto, scr


def check_devices(ctx):
    ce, dev, noarea, ceoff = [], [], [], []
    for eid, e in sorted(ctx.entries.items()):
        title = f"{e.get('title') or e.get('domain')} ({e.get('domain')})"
        link = f"/config/integrations/integration/{e.get('domain')}" if e.get("domain") else None
        if e.get("source") == "ignore":     # an ignored discovery: deleting it would bring it back
            continue
        if ctx._match("config_entries", e.get("title"), e.get("domain")):
            continue
        if e.get("disabled_by"):
            ceoff.append(item(eid, f"{title} — disabled by `{e['disabled_by']}`", link=link))
            continue
        if e.get("domain") in EMPTY_OK:
            continue
        n_e = len(ctx.ents_by_entry.get(eid, []))
        n_d = sum(1 for d in ctx.devices.values() if eid in (d.get("config_entries") or []))
        if n_e == 0 and n_d == 0:
            ce.append(item(eid, f"{title} — 0 entities, 0 devices", link=link))
    via = {d.get("via_device_id") for d in ctx.devices.values() if d.get("via_device_id")}
    for did, d in sorted(ctx.devices.items(), key=lambda x: str(x[1].get("name"))):
        name = d.get("name_by_user") or d.get("name") or did[:8]
        if ctx._match("devices", name) or d.get("disabled_by"):
            continue
        ents = ctx.ents_by_device.get(did, [])
        entries = d.get("config_entries") or []
        dl = f"/config/devices/device/{did}"
        if entries and not any(x in ctx.entries for x in entries):
            dev.append(item(did, f"**{name}** — its integration/config entry was removed", link=dl))
        elif not ents and did not in via and d.get("entry_type") != "service":
            dev.append(item(did, f"**{name}** — device with no entities", link=dl))
        elif ents and not d.get("area_id") and d.get("entry_type") != "service":
            noarea.append(item(did, f"**{name}**", link=dl))
    return ce, dev, noarea, ceoff


def recorder_path(ctx, r):
    """(path, None) of the recorder's SQLite file, or (None, reason) when it can't be analysed."""
    if ctx.args.no_db:
        return None, "--no-db"
    url = r.db_url
    if url and not url.startswith("sqlite"):
        return None, "recorder uses an external DB"
    path = ctx.config / "home-assistant_v2.db"
    if url.startswith("sqlite:///"):
        path = Path(url[len("sqlite:///"):])
        if not path.is_absolute():
            path = ctx.config / path
    return (path, None) if path.exists() else (None, "database file not found")


def open_recorder(ctx, path):
    """Read-only connection whose queries are aborted after the configured timeout."""
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    t0 = time.time()
    con.set_progress_handler(lambda: 1 if time.time() - t0 > ctx.args.db_timeout else 0, 100000)
    return con


def check_recorder(ctx, r, used=frozenset()):
    noisy, stale, info = [], [], {}
    a = ctx.args
    path, skipped = recorder_path(ctx, r)
    if skipped:
        return noisy, stale, {"skipped": skipped}
    info["size_mb"] = round(path.stat().st_size / 1048576, 1)
    try:
        con = open_recorder(ctx, path)
        cols = {row[1] for row in con.execute("PRAGMA table_info(states)")}
        ts_col = "last_updated_ts" if "last_updated_ts" in cols else "last_updated"
        has_meta = bool(list(con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='states_meta'")))
        if has_meta:
            q = (f"SELECT m.entity_id, COUNT(*), MAX(s.{ts_col}) FROM states s "
                 "JOIN states_meta m ON m.metadata_id = s.metadata_id GROUP BY m.entity_id")
        else:
            q = f"SELECT entity_id, COUNT(*), MAX({ts_col}) FROM states GROUP BY entity_id"
        rows = con.execute(q).fetchall()
        con.close()
    except Exception as ex:
        return noisy, stale, {"skipped": f"query failed/timed out ({ex.__class__.__name__})", **info}
    total = sum(n for _, n, _ in rows) or 1
    info["rows"] = total
    ranked = [x for x in sorted(rows, key=lambda x: (-x[1], x[0])) if not ctx.ig_entity(x[0])]
    exclude = []
    for eid, n, _last in ranked[:a.top_noisy]:    # filter ignored first, so the list stays full
        candidate = eid not in used and n / total >= EXCLUDE_MIN_SHARE
        if candidate:
            exclude.append(eid)
        noisy.append(item(eid, f"`{eid}` — {n:,} rows ({n / total * 100:.1f}% of states table)"
                               + (" · *not used anywhere → exclude candidate*" if candidate else ""), link=eid))
    if exclude:
        info["exclude"] = exclude
    for eid, _n, last in sorted(rows, key=lambda x: x[0]):
        e = ctx.entities.get(eid)
        if not e or e.get("disabled_by") or ctx.ig_entity(eid):
            continue
        if eid.split(".")[0] not in ("sensor", "binary_sensor", "light", "switch", "climate", "cover", "media_player"):
            continue
        if e.get("entity_category"):
            continue
        ts = parse_ts(last)
        d = age_days(ts, ctx.now)
        if d is not None and d > a.stale_days:
            stale.append(item(eid, f"`{eid}` — last recorded change {fmt_age(d)} ago", group=e.get("platform"),
                              link=eid))
    return noisy, stale, info


# Share of the states table above which an unused entity is suggested for `recorder: exclude:`
EXCLUDE_MIN_SHARE = 0.01


def recorder_snippet(entities):
    """Ready-to-paste configuration.yaml block that stops recording the given entities."""
    return "\n".join(["recorder:", "  exclude:", "    entities:"] + [f"      - {e}" for e in entities])


def check_nav(ctx, r):
    """Dashboard `navigation_path`s that lead to a view or dashboard that doesn't exist."""
    bad = defaultdict(set)
    reasons = {}
    for label, path in r.nav:
        if not path.startswith("/"):
            continue
        parts = re.split(r"[?#]", path, maxsplit=1)[0].strip("/").split("/")
        dash = parts[0]
        if not dash or ctx._match("dashboards", dash):
            continue
        if dash in r.dash_views:
            views = r.dash_views[dash]
            if views is not None and len(parts) > 1 and parts[1] and parts[1] not in views:
                bad[path].add(label)
                reasons[path] = (f"view `{parts[1]}` doesn't exist in dashboard `{dash}`", f"/{dash}")
        elif dash.startswith("dashboard-"):        # HA's own naming for UI dashboards
            bad[path].add(label)
            reasons[path] = (f"dashboard `{dash}` doesn't exist", None)
    return [item(p, f"`{p}` — {reasons[p][0]} — used in: {short_list(srcs, 3)}", link=reasons[p][1])
            for p, srcs in bad.items()]


_DATA_KEYS = {"data", "data_template", "target", "variables", "response_variable", "fields"}


def _old_syntax(kind, doc):
    """Counter of legacy syntax still accepted by HA (service:, platform:, singular top-level keys)."""
    issues = Counter()
    if "use_blueprint" in doc:
        return issues                       # the blueprint author owns that syntax

    def count_platform(trig):
        for t in trig if isinstance(trig, list) else [trig]:
            if isinstance(t, dict) and "platform" in t and "trigger" not in t:
                issues["`platform:` → `trigger:`"] += 1

    def walk(obj, depth=0):
        if depth > MAX_DEPTH:
            return
        if isinstance(obj, dict):
            if isinstance(obj.get("service"), str) and "action" not in obj:
                issues["`service:` → `action:`"] += 1
            for k, v in obj.items():
                if k == "wait_for_trigger":
                    count_platform(v)
                if k not in _DATA_KEYS:
                    walk(v, depth + 1)
        elif isinstance(obj, list):
            for i in obj:
                walk(i, depth + 1)

    if kind == "automation":
        for k in ("trigger", "condition", "action"):
            if k in doc and f"{k}s" not in doc:
                issues[f"`{k}:` → `{k}s:`"] += 1
        count_platform(doc.get("triggers", doc.get("trigger")))
        walk(doc.get("actions", doc.get("action")))
    else:
        walk(doc.get("sequence"))
    return issues


def check_deprecated(ctx, r):
    out, seen = [], Counter()
    for kind, name, doc, key, rel in r.auto_docs:
        if kind == "automation" and ctx._match("entities", f"automation.{slugify_name(name)}"):
            continue
        if kind == "script" and ctx.ig_entity(f"script.{key}"):
            continue
        issues = _old_syntax(kind, doc)
        if not issues:
            continue
        what = ", ".join(f"{k}" + (f" ×{n}" if n > 1 else "") for k, n in sorted(issues.items()))
        editable = rel == f"{kind}s.yaml"           # HA's editor only handles these two files
        link = f"/config/{kind}/edit/{key}" if editable and key else None
        fid = f"{kind}:{key or name}"
        seen[fid] += 1
        if seen[fid] > 1:                            # same alias and no id: keep finding ids unique
            fid += f"#{seen[fid]}"
        out.append(item(fid, f"**{name}** — {what}" + ("" if editable else f" · in `{rel}`"), group=kind, link=link))
    return out


def check_unused(ctx, r):
    """Areas without devices/entities, floors without areas, labels and zones nobody uses."""
    out = []
    used_areas = {e.get("area_id") for e in ctx.entities.values()} | \
                 {d.get("area_id") for d in ctx.devices.values()}
    for aid, a in sorted(ctx.areas.items()):
        name = a.get("name") or aid
        if aid in used_areas or ctx._match("areas", aid, name):
            continue
        note = " (but targeted by automations/cards — they do nothing)" if aid in r.areas else ""
        out.append(item(f"area:{aid}", f"Area **{name}** — no devices or entities{note}", group="area",
                        link=f"/config/areas/area/{aid}"))

    floors = [f for f in as_list(dget(ctx.jload("core.floor_registry"), "data", "floors")) if isinstance(f, dict)]
    used_floors = {a.get("floor_id") for a in ctx.areas.values()} | r.floors
    for f in floors:
        fid, name = f.get("floor_id"), f.get("name") or f.get("floor_id")
        if fid and fid not in used_floors and not ctx._match("floors", fid, name):
            out.append(item(f"floor:{fid}", f"Floor **{name}** — no areas", group="floor",
                            link="/config/areas/dashboard"))

    labels = [x for x in as_list(dget(ctx.jload("core.label_registry"), "data", "labels")) if isinstance(x, dict)]
    used_labels = set(r.labels)
    for coll in (ctx.entities.values(), ctx.devices.values(), ctx.areas.values()):
        for x in coll:
            used_labels.update(x.get("labels") or [])
    for lb in labels:
        lid, name = lb.get("label_id"), lb.get("name") or lb.get("label_id")
        if lid and lid not in used_labels and not ctx._match("labels", lid, name):
            out.append(item(f"label:{lid}", f"Label **{name}** — not on any entity, device, area or automation",
                            group="label", link="/config/labels"))

    zones = [z for z in as_list(dget(ctx.jload("zone"), "data", "items")) if isinstance(z, dict)]
    zone_eids = {e.get("unique_id"): eid for eid, e in ctx.entities.items()
                 if eid.startswith("zone.") and e.get("platform") == "zone"}
    for z in zones:
        name = z.get("name") or z.get("id")
        eid = zone_eids.get(z.get("id")) or f"zone.{slugify_name(name)}"
        if eid in r.loose or eid in r.strict or ctx.ig_entity(eid) or ctx._match("zones", name):
            continue
        out.append(item(f"zone:{eid}", f"Zone **{name}** (`{eid}`) — no automation, script or dashboard uses it "
                                       "(still shown as a location)", group="zone", link="/config/zone"))
    return out


# ══ Public API ═══════════════════════════════════════════════════════════════

DEFAULT_OPTIONS = {
    "stale_days": 30,          # automations / entities silent this long are flagged
    "unavail_days": 3,         # min days unavailable before an entity is flagged
    "include_diagnostic": False,
    "analyze_db": True,        # recorder (SQLite) analysis
    "db_timeout": 60,          # seconds before the DB query is aborted
    "top_noisy": 15,
    "max_items": 500,          # max items per section kept in the report payload
}


def make_options(options=None):
    """Merge user options over defaults and return a namespace the checks use."""
    o = {**DEFAULT_OPTIONS, **(options or {})}
    return SimpleNamespace(
        stale_days=int(o["stale_days"]),
        unavail_days=float(o["unavail_days"]),
        include_diagnostic=bool(o["include_diagnostic"]),
        no_db=not bool(o["analyze_db"]),
        db_timeout=int(o["db_timeout"]),
        top_noisy=int(o["top_noisy"]),
        max_items=int(o["max_items"]),
    )


def run_audit(config_dir, options=None, states=None, previous_ids=None, ignored=None, memory=None):
    """Run every check. Blocking — call it from an executor inside Home Assistant.

    config_dir    path of the HA config directory
    options       dict, see DEFAULT_OPTIONS
    states        optional list of live states: [{"entity_id", "state", "attributes",
                  "last_changed"}]; without it core.restore_state is used
    previous_ids  ids returned by the previous run → enables the "new" diff
    ignored       finding ids ("<section>|<id>") the user chose to ignore; they move to the
                  "Ignored by you" section and stop counting. The ignore file's `findings:`
                  glob patterns do the same.
    memory        dict the caller keeps between runs; UPDATED IN PLACE. Holds since when each
                  entity is unavailable (HA forgets it on restart), which entities have no registry
                  entry (they may load late after a restart) and which sections the last run had,
                  so that a newly added check doesn't flag everything as new.

    Returns (report, ids). `report` is JSON-serialisable; `ids` is the list of
    finding identifiers to pass as previous_ids next time.
    """
    opts = make_options(options)
    memory = {} if memory is None else memory
    ctx = Ctx(config_dir, opts, states, memory.get("unavailable"))
    if not ctx.storage.is_dir():
        raise FileNotFoundError(f"No .storage directory in {ctx.config}")

    r = collect_refs(ctx)
    used = compute_used(ctx, r)

    def guard(name, fn, default):
        """Run one check; a failure is reported in the 'failed to parse' section, not fatal."""
        try:
            return fn()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.exception("HA Audit check %s failed", name)
            ctx.errors.append((f"check: {name}", f"{type(ex).__name__}: {str(ex)[:100]}"))
            return default

    ctx.late_states = guard("startup", lambda: late_states(ctx, memory), set())
    ctx.gone_since = guard("unavailable history", lambda: unavailable_since(ctx, r), {})
    found = dict(guard("hacs", lambda: check_hacs(ctx, r), {}))
    found["bp"] = guard("blueprints", lambda: check_blueprints(ctx, r), [])
    ent, stats = guard("entities", lambda: check_entities(ctx, r, used),
                       ({}, {"diagnostic_skipped": 0}))
    found.update(ent)
    found["nav"] = guard("dashboard links", lambda: check_nav(ctx, r), [])
    found["auto"], found["scr"] = guard("automations", lambda: check_automations(ctx, r, used), ([], []))
    found["dep"] = guard("old syntax", lambda: check_deprecated(ctx, r), [])
    found["ce"], found["dev"], found["noarea"], found["ceoff"] = guard(
        "devices", lambda: check_devices(ctx), ([], [], [], []))
    found["unused"] = guard("areas/labels/zones", lambda: check_unused(ctx, r), [])
    found["noisy"], found["stale"], dbinfo = guard(
        "recorder", lambda: check_recorder(ctx, r, used), ([], [], {"skipped": "check failed"}))
    exclude = dbinfo.pop("exclude", None)
    found["yerr"] = [item(f, f"`{f}` — {e}") for f, e in ctx.errors]

    # the "new" diff covers ignored findings too, so un-ignoring one later doesn't flag it as new
    cur = {f"{k}|{i['id']}" for k, _, c, _ in SECTIONS if c for i in found.get(k, [])}
    new_ids = cur if previous_ids is None else cur - set(previous_ids)
    known_sections = memory.get("sections")
    if previous_ids is not None and known_sections:
        new_ids = {f for f in new_ids if f.partition("|")[0] in known_sections}
    memory["sections"] = [k for k, _, c, _ in SECTIONS if c]
    memory["unavailable"] = {eid: t.isoformat() for eid, t in sorted(ctx.gone_since.items()) if t}

    exact = set(ignored or [])
    pats = ctx.ignore.get("findings")
    pats = [str(x).lower() for x in (pats if isinstance(pats, list) else [pats] if pats else [])]

    def is_ignored(fid):
        return fid in exact or any(fnmatch.fnmatch(fid.lower(), x) for x in pats)

    hidden = []
    for k, title, _c, _e in SECTIONS:
        if k == "ignored" or k not in found:
            continue
        keep = []
        for i in found[k]:
            fid = f"{k}|{i['id']}"
            if is_ignored(fid):
                hidden.append(_as_ignored(k, i))
            else:
                keep.append(i)
        found[k] = keep
    found["ignored"] = hidden
    new_ids = {f for f in new_ids if not is_ignored(f)}
    counts = {k: len(found.get(k, [])) for k, _, c, _ in SECTIONS if c}

    sections = []
    for k, title, counts_toward, empty in SECTIONS:
        its = found.get(k, [])
        if not counts_toward and not its:
            continue
        is_new = (lambda i, k=k: counts_toward and f"{k}|{i['id']}" in new_ids)
        if k not in RANKED_SECTIONS:
            its = order_items(its, is_new)       # before truncation: new findings are never cut off
        sec = {
            "key": k, "title": title, "counts": counts_toward, "empty": empty,
            "total": len(its), "truncated": max(0, len(its) - opts.max_items),
            "new": sum(1 for i in its if is_new(i)),
            "ranked": k in RANKED_SECTIONS,
            "items": [{**i, "new": bool(is_new(i))} for i in its[:opts.max_items]],
        }
        if k == "noisy" and exclude:
            sec["snippet"] = recorder_snippet(exclude)
            sec["snippet_note"] = ("Not used by any dashboard, automation or helper — add to "
                                   "configuration.yaml to stop recording them (check first):")
        sections.append(sec)

    report = {
        "version": VERSION,
        "generated": ctx.now.isoformat(),
        "live": ctx.live,
        "notes": ctx.notes,
        "summary": {"total": sum(counts.values()), "new": len(new_ids), "counts": counts},
        "meta": {
            "entities": len(ctx.entities),
            "disabled": sum(1 for e in ctx.entities.values() if e.get("disabled_by")),
            "diagnostic_skipped": stats["diagnostic_skipped"],
            "devices": len(ctx.devices), "entries": len(ctx.entries),
            "files_scanned": r.docs, "recorder": dbinfo,
        },
        "sections": sections,
    }
    return report, sorted(cur)


def _as_ignored(k, i, new=False):
    """A finding as it is listed in the 'Ignored by you' section (its id becomes '<section>|<id>')."""
    return {"id": f"{k}|{i['id']}", "text": i["text"], "group": section_label(SEC_META[k][0]),
            "link": i.get("link"), "sec": k, "orig_group": i.get("group"), "orig_id": i["id"], "new": new}


def set_ignored(report, fid, ignore):
    """Move one finding into / out of the 'Ignored by you' section of a stored report, in place,
    keeping every count right. Returns False when the finding isn't in the report (e.g. it was
    truncated or no longer exists; the next run applies the change anyway)."""
    k, _, iid = fid.partition("|")
    if k not in SEC_META or k == "ignored":
        return False
    secs = report.get("sections") or []
    by_key = {s["key"]: s for s in secs}
    ign = by_key.get("ignored")
    summ = report.setdefault("summary", {"total": 0, "new": 0, "counts": {}})
    if ignore:
        src = by_key.get(k)
        it = next((i for i in (src or {}).get("items", []) if i["id"] == iid), None)
        if it is None:
            return False
        src["items"].remove(it)
        src["total"] -= 1
        if it.get("new"):
            src["new"] -= 1
            summ["new"] = max(0, summ.get("new", 0) - 1)
        if src["counts"]:
            summ["counts"][k] = summ["counts"].get(k, 1) - 1
            summ["total"] = summ.get("total", 1) - 1
        if ign is None:
            title, _c, empty = SEC_META["ignored"]
            ign = {"key": "ignored", "title": title, "counts": False, "empty": empty, "total": 0,
                   "truncated": 0, "new": 0, "ranked": False, "items": []}
            secs.append(ign)
        ign["items"].append(_as_ignored(k, it))
        ign["items"] = order_items(ign["items"], lambda _i: False)
        ign["total"] += 1
        return True
    it = next((i for i in (ign or {}).get("items", []) if i["id"] == fid), None)
    if it is None:
        return False
    ign["items"].remove(it)
    ign["total"] -= 1
    dst = by_key.get(k)
    if dst is None:          # section was hidden because it was empty: put it back in its place
        title, counts_toward, empty = SEC_META[k]
        dst = {"key": k, "title": title, "counts": counts_toward, "empty": empty, "total": 0,
               "truncated": 0, "new": 0, "ranked": k in RANKED_SECTIONS, "items": []}
        order = [key for key, *_ in SECTIONS]
        pos = next((n for n, s in enumerate(secs) if order.index(s["key"]) > order.index(k)), len(secs))
        secs.insert(pos, dst)
    dst["items"].append({"id": iid, "text": it["text"], "group": it.get("orig_group"),
                         "link": it.get("link"), "new": False})
    if not dst.get("ranked"):
        dst["items"] = order_items(dst["items"], lambda i: i.get("new"))
    dst["total"] += 1
    if dst["counts"]:
        summ["counts"][k] = summ["counts"].get(k, 0) + 1
        summ["total"] = summ.get("total", 0) + 1
    return True


def group_key(entry):
    """Groups holding new findings first, then alphabetically; the ungrouped rest last."""
    g, gi = entry
    return (not any(i["new"] for i in gi), g == "", g.casefold())


def render_markdown(report):
    """Plain Markdown version of a report (used by the CLI)."""
    s, m = report["summary"], report["meta"]
    L = ["# 🏠 HA Audit Report",
         f"_Generated: {report['generated']} · ha_audit v{report['version']}_",
         "> ⚠️ Read-only audit — review manually before removing anything.", ""]
    L += [f"_{n}_" for n in report["notes"]]
    L += ["", "## Summary", "", "| Section | Findings | New |", "|---|---:|---:|"]
    for sec in report["sections"]:
        L.append(f"| {sec['title']} | {sec['total']} | {sec['new'] if sec['counts'] else '–'} |")
    L += ["", f"**Total: {s['total']} · new since last run: {s['new']}**",
          f"_{m['entities']} entities ({m['disabled']} disabled, {m['diagnostic_skipped']} "
          f"diagnostic skipped), {m['devices']} devices, {m['entries']} config entries · "
          f"{m['files_scanned']} files scanned_"]
    db = m.get("recorder") or {}
    if db:
        L.append("_Recorder: " + (f"{db.get('size_mb', '?')} MB, {db['rows']:,} state rows"
                                  if "rows" in db else db.get("skipped", "n/a")) + "_")
    for sec in report["sections"]:
        L += ["", f"## {sec['title']} ({sec['total']})", ""]
        if not sec["items"]:
            L.append(f"_{sec['empty']}_")
            continue
        groups = defaultdict(list)
        for i in sec["items"]:
            groups[i["group"] or ""].append(i)
        for g, gi in sorted(groups.items(), key=group_key):
            if g:
                L.append(f"**{g}** ({len(gi)})")
            L += [f"- {i['text']}{' 🆕' if i['new'] else ''}" for i in gi]
            L.append("")
        if sec["truncated"]:
            L.append(f"_…and {sec['truncated']} more_")
        if sec.get("snippet"):
            L += ["", sec.get("snippet_note", ""), "", "```yaml", sec["snippet"], "```"]
    return "\n".join(L) + "\n"
