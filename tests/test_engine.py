"""Engine tests — no Home Assistant needed (stdlib + PyYAML only)."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from .fake_config import build

ENGINE = Path(__file__).resolve().parent.parent / "custom_components" / "ha_audit" / "engine.py"
spec = importlib.util.spec_from_file_location("ha_audit_engine", ENGINE)
engine = importlib.util.module_from_spec(spec)
sys.modules["ha_audit_engine"] = engine
spec.loader.exec_module(engine)


@pytest.fixture()
def cfg(tmp_path):
    return build(tmp_path, with_db=True)


def ids(report, key):
    sec = next(s for s in report["sections"] if s["key"] == key)
    return {i["id"] for i in sec["items"]}


def test_report_is_json_serialisable(cfg):
    report, _ = engine.run_audit(cfg)
    json.dumps(report)


def test_hacs_cards_use_real_custom_elements(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "fe") == {"x/unused-card"}          # mushroom & card-mod are used


def test_hacs_integrations_and_archived(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "int") == {"x/archived-int"}
    assert ids(report, "arch") == {"x/archived-int"}


def test_resources_and_leftovers(cfg):
    report, _ = engine.run_audit(cfg)
    assert "missing:/hacsfiles/gone/gone.js" in ids(report, "res")
    assert ids(report, "cc") == {"leftover"}
    assert ids(report, "bp") == {"automation/test/bp1.yaml"}


def test_orphans_respect_area_targets_templates_and_diagnostic(cfg):
    report, _ = engine.run_audit(cfg)
    ent = ids(report, "ent")
    assert "sensor.temp_b" in ent
    assert "sensor.living_room_lux" not in ent     # used via area_id target
    assert "sensor.temp_a" not in ent              # used in dashboard + template
    assert "sensor.rssi" not in ent                # diagnostic skipped
    assert report["meta"]["diagnostic_skipped"] == 1


def test_helpers_ghosts_disabled_refs(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "help") == {"input_boolean.unused_ui", "input_boolean.yaml_flag"}
    assert ids(report, "ghost") == {"light.missing_one", "script.missing_script"}   # action: script.x
    assert ids(report, "disref") == {"switch.disabled_sw"}


def test_registry_duplicates_unavailable(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "reg") == {"sensor.gone_entry"}
    assert ids(report, "dup") == {"sensor.temp_b_2"}
    assert ids(report, "unavail") == {"sensor.dead_unavail"}


def test_automations_scripts(cfg):
    report, _ = engine.run_audit(cfg)
    a = ids(report, "auto")
    assert "off:automation.off_one" in a and "dupalias:Light on" in a
    assert "stale:automation.light_on" in a
    assert ids(report, "scr") == {"script.old_script"}


def test_devices_and_entries(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "ce") == {"e2"}
    assert ids(report, "dev") == {"d2", "d3"}


def test_recorder(cfg):
    report, _ = engine.run_audit(cfg)
    assert "sensor.temp_a" in ids(report, "noisy")
    assert "sensor.temp_b" in ids(report, "stale")
    assert report["meta"]["recorder"]["rows"] == 525


def test_recorder_can_be_disabled(cfg):
    report, _ = engine.run_audit(cfg, {"analyze_db": False})
    assert "rows" not in report["meta"]["recorder"]


def test_new_diff(cfg):
    r1, prev = engine.run_audit(cfg)
    assert r1["summary"]["new"] == r1["summary"]["total"] > 0
    r2, _ = engine.run_audit(cfg, previous_ids=prev)
    assert r2["summary"]["new"] == 0


def test_items_new_first_then_alphabetical(cfg):
    _, prev = engine.run_audit(cfg)
    sec0 = next(s for s in engine.run_audit(cfg)[0]["sections"] if s["key"] == "ent")
    assert len(sec0["items"]) >= 2
    newest = max(sec0["items"], key=lambda i: engine._alpha(i["text"]))   # alphabetically last
    r, _ = engine.run_audit(cfg, previous_ids=[p for p in prev if p != f"ent|{newest['id']}"])
    for sec in r["sections"]:
        if sec["ranked"]:
            continue
        keys = [(not i["new"], engine._alpha(i["text"])) for i in sec["items"]]
        assert keys == sorted(keys), sec["key"]
    items = next(s for s in r["sections"] if s["key"] == "ent")["items"]
    assert items[0]["id"] == newest["id"] and items[0]["new"]


def test_truncation_keeps_new_findings(cfg):
    _, prev = engine.run_audit(cfg)
    full = next(s for s in engine.run_audit(cfg)[0]["sections"] if s["key"] == "ent")["items"]
    last = full[-1]["id"]
    r, _ = engine.run_audit(cfg, options={"max_items": 1},
                            previous_ids=[p for p in prev if p != f"ent|{last}"])
    sec = next(s for s in r["sections"] if s["key"] == "ent")
    assert [i["id"] for i in sec["items"]] == [last] and sec["truncated"] == len(full) - 1


def test_markdown_groups_new_first():
    rep = {"sections": [{"items": [{"text": "a", "group": "zeta", "new": True},
                                   {"text": "b", "group": "alpha", "new": False},
                                   {"text": "c", "group": "", "new": False}]}]}
    sec = rep["sections"][0]
    from collections import defaultdict
    groups = defaultdict(list)
    for i in sec["items"]:
        groups[i["group"]].append(i)
    assert [g for g, _ in sorted(groups.items(), key=engine.group_key)] == ["zeta", "alpha", ""]


def test_broken_yaml_reported_not_fatal(cfg):
    (cfg / "broken.yaml").write_text("foo: [unclosed\n  bar: {\n")
    report, _ = engine.run_audit(cfg)
    assert "broken.yaml" in ids(report, "yerr")


def test_live_states_with_datetimes(cfg):
    from datetime import datetime, timedelta, timezone
    states = [{"entity_id": "automation.light_on", "state": "on",
               "attributes": {"friendly_name": "Light on",
                              "last_triggered": datetime.now(timezone.utc) - timedelta(days=100)},
               "last_changed": datetime.now(timezone.utc)},
              {"entity_id": "light.missing_one", "state": "off", "attributes": {}, "last_changed": None}]
    report, _ = engine.run_audit(cfg, states=states)
    assert report["live"] is True
    assert "light.missing_one" not in ids(report, "ghost")      # exists live → not a ghost
    assert "stale:automation.light_on" in ids(report, "auto")


def test_ignore_file(cfg):
    (cfg / "ha_audit_ignore.yaml").write_text("entities: ['sensor.temp_b*']\nhacs: ['x/unused-card']\n")
    report, _ = engine.run_audit(cfg)
    assert "sensor.temp_b" not in ids(report, "ent")
    assert ids(report, "fe") == set()


def test_markdown_renders(cfg):
    report, _ = engine.run_audit(cfg)
    md = engine.render_markdown(report)
    assert "# 🏠 HA Audit Report" in md and "sensor.temp_b" in md


def test_missing_storage_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        engine.run_audit(tmp_path)


# ── robustness: hostile / malformed input must never crash the audit ─────────────────────────

def _run(cfg, **kw):
    report, _ = engine.run_audit(cfg, **kw)
    return report


def test_cyclic_yaml_alias_does_not_crash(cfg):
    (cfg / "cyc.yaml").write_text("a: &x [*x]\nb: &y {k: *y}\n")
    _run(cfg)


@pytest.mark.parametrize("content", [
    "- just\n- a list\n",
    "entities: {a: b}\nhacs: 5\ndomains: null\nplatforms: [1, null, {x: y}]\n",
    "{{{ not yaml",
])
def test_ignore_file_with_wrong_shape(cfg, content):
    (cfg / "ha_audit_ignore.yaml").write_text(content)
    _run(cfg)


@pytest.mark.parametrize("name,content", [
    ("lovelace", "[1,2,3]"),
    ("core.device_registry", '{"data": {"devices": "nope"}}'),
    ("core.config_entries", '{"data": null}'),
    ("core.entity_registry", "[]"),
    ("core.entity_registry", '{"data": {"entities": [null, 5, {"x": 1}, {"entity_id": null}]}}'),
    ("core.restore_state", '{"data": [1, "x", {"state": 5}, {"state": {"no_entity": 1}}]}'),
    ("hacs.repositories", '{"data": null}'),
    ("hacs.repositories", '{"data": [1, {"installed": true, "category": "plugin"}]}'),
    ("hacs.repositories", '{"data": {"repositories": {"1": {"installed": true, "category": "plugin", "name": null}}}}'),
    ("core.area_registry", '{"data": {"areas": [{"id": 5}, "x"]}}'),
])
def test_malformed_storage_files(cfg, name, content):
    (cfg / ".storage" / name).write_text(content)
    _run(cfg)


def test_invalid_json_is_reported_not_fatal(cfg):
    (cfg / ".storage" / "lovelace").write_text("{ not json")
    assert any(i["id"].endswith("lovelace") for i in _run(cfg)["sections"][-1]["items"]
               ) or "yerr" in {s["key"] for s in _run(cfg)["sections"]}


def test_empty_storage(tmp_path):
    (tmp_path / ".storage").mkdir()
    assert _run(tmp_path)["summary"]["total"] == 0


def test_odd_yaml_files(cfg):
    (cfg / "automations.yaml").write_text("just a string")
    (cfg / "scripts.yaml").write_text("[1, 2]")
    (cfg / "scenes.yaml").write_text("{1: 2, null: 3}")
    (cfg / "tabs.yaml").write_text("a:\n\t- b\n")
    assert "tabs.yaml" in ids(_run(cfg), "yerr")


def test_deeply_nested_dashboard(cfg):
    (cfg / ".storage" / "lovelace").write_text('{"data":' + "[" * 3000 + "]" * 3000 + "}")
    _run(cfg)


def test_junk_live_states(cfg):
    states = [
        {"entity_id": "automation.x", "state": "on", "attributes": {"last_triggered": "not-a-date"},
         "last_changed": "garbage"},
        {"entity_id": "scene.y", "state": "weird", "attributes": None, "last_changed": None},
        {"entity_id": "sensor.z", "state": "unavailable", "attributes": {}, "last_changed": None},
    ]
    assert "sensor.z" in ids(_run(cfg, states=states), "unavail")


def test_unicode_and_html_in_names(cfg):
    (cfg / "automations.yaml").write_text(
        "- alias: 'Φως <img src=x onerror=alert(1)>'\n  trigger: []\n  action:\n    - entity_id: light.καλημέρα\n", encoding="utf-8")
    _run(cfg)


def test_a_failing_check_is_reported_not_fatal(cfg, monkeypatch):
    monkeypatch.setattr(engine, "check_devices", lambda ctx: 1 / 0)
    report = _run(cfg)
    assert "check: devices" in ids(report, "yerr")
    assert ids(report, "fe")                      # other checks still produced results


def test_recorder_wal_db_with_live_writer_and_odd_path(tmp_path):
    import sqlite3
    import time
    root = tmp_path / "dir with #hash and space"
    root.mkdir()
    build(root)
    c = sqlite3.connect(root / "home-assistant_v2.db")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE states_meta(metadata_id INTEGER PRIMARY KEY, entity_id TEXT)")
    c.execute("CREATE TABLE states(state_id INTEGER PRIMARY KEY, metadata_id INTEGER, last_updated_ts REAL)")
    c.execute("INSERT INTO states_meta VALUES (1, 'sensor.temp_a')")
    c.executemany("INSERT INTO states(metadata_id, last_updated_ts) VALUES (1, ?)", [(time.time(),)] * 50)
    c.commit()
    c.execute("INSERT INTO states(metadata_id, last_updated_ts) VALUES (1, ?)", (time.time(),))  # open write txn
    try:
        rec = _run(root)["meta"]["recorder"]
    finally:
        c.close()
    assert rec.get("rows") == 50, rec


def test_version_is_single_sourced():
    manifest = json.loads((ENGINE.parent / "manifest.json").read_text())
    assert manifest["version"] == engine.VERSION


def section(report, key):
    return next((s for s in report["sections"] if s["key"] == key), None)


def test_dashboard_links_to_missing_views(cfg):
    report, _ = engine.run_audit(cfg)
    # /lovelace/home exists, /config/... is not a dashboard → only the two broken ones
    assert ids(report, "nav") == {"/lovelace/nope#x", "/dashboard-gone/a"}
    by_id = {i["id"]: i for i in section(report, "nav")["items"]}
    assert by_id["/lovelace/nope#x"]["link"] == "/lovelace"


def test_old_syntax_only_for_legacy_automations(cfg):
    report, _ = engine.run_audit(cfg)
    dep = {i["id"]: i for i in section(report, "dep")["items"]}
    assert set(dep) == {"automation:a1", "automation:a2"}           # a3 uses the new syntax
    assert "`service:` → `action:` ×2" in dep["automation:a1"]["text"]
    assert "`platform:` → `trigger:`" in dep["automation:a1"]["text"]
    assert dep["automation:a1"]["link"] == "/config/automation/edit/a1"
    assert not section(report, "dep")["counts"]                       # info only


def test_old_syntax_ignores_data_and_blueprints():
    doc = {"triggers": [{"trigger": "state"}],
           "actions": [{"action": "notify.x", "data": {"service": "not-a-call"}}]}
    assert not engine._old_syntax("automation", doc)
    assert not engine._old_syntax("automation", {"use_blueprint": {"path": "x"}, "action": []})


def test_unused_areas_floors_labels_zones(cfg):
    report, _ = engine.run_audit(cfg)
    assert ids(report, "unused") == {"area:garage", "floor:attic", "label:old_lbl", "zone:zone.work"}


def test_recorder_exclude_snippet_only_for_unused(cfg):
    report, _ = engine.run_audit(cfg)
    noisy = section(report, "noisy")
    assert noisy["snippet"].splitlines() == ["recorder:", "  exclude:", "    entities:", "      - sensor.temp_b"]
    assert "exclude" not in report["meta"]["recorder"]
    assert "```yaml" in engine.render_markdown(report)


def test_items_carry_links(cfg):
    report, _ = engine.run_audit(cfg)
    links = {i["id"]: i["link"] for s in report["sections"] for i in s["items"]}
    assert links["sensor.temp_b"] == "sensor.temp_b"                  # entity → more-info dialog
    assert links["d3"] == "/config/devices/device/d3"
    assert links["script.old_script"] == "/config/script/edit/old_script"
    assert links["x/unused-card"] == "https://github.com/x/unused-card"


def test_ignored_findings_move_and_stop_counting(cfg):
    r1, prev = engine.run_audit(cfg)
    total = r1["summary"]["total"]
    r2, ids2 = engine.run_audit(cfg, previous_ids=prev, ignored=["ent|sensor.temp_b"])
    assert "sensor.temp_b" not in ids(r2, "ent")
    ign = section(r2, "ignored")["items"]
    assert [i["id"] for i in ign] == ["ent|sensor.temp_b"] and ign[0]["sec"] == "ent"
    assert r2["summary"]["total"] == total - 1
    assert "ent|sensor.temp_b" in ids2                     # un-ignoring later won't mark it NEW


def test_ignore_file_findings_patterns(cfg):
    (cfg / "ha_audit_ignore.yaml").write_text("findings: ['unused|zone:*']\n", encoding="utf-8")
    report, _ = engine.run_audit(cfg)
    assert "zone:zone.work" not in ids(report, "unused")
    assert "unused|zone:zone.work" in ids(report, "ignored")


def test_set_ignored_round_trip(cfg):
    report, prev = engine.run_audit(cfg)
    before = json.loads(json.dumps(report))
    new_before = report["summary"]["new"]
    assert engine.set_ignored(report, "fe|x/unused-card", True)
    assert section(report, "fe")["total"] == 0 and report["summary"]["counts"]["fe"] == 0
    assert report["summary"]["total"] == before["summary"]["total"] - 1
    assert report["summary"]["new"] == new_before - 1
    assert "fe|x/unused-card" in ids(report, "ignored")
    assert not engine.set_ignored(report, "fe|x/unused-card", True)          # already moved
    assert engine.set_ignored(report, "fe|x/unused-card", False)
    assert ids(report, "fe") == {"x/unused-card"} and not ids(report, "ignored")
    assert report["summary"]["total"] == before["summary"]["total"]
    assert not engine.set_ignored(report, "bogus|x", True)


def test_set_ignored_restores_hidden_section_in_order(cfg):
    report, _ = engine.run_audit(cfg, ignored=["fe|x/unused-card"])
    report["sections"] = [s for s in report["sections"] if s["key"] != "fe"]   # as if it had been empty
    assert engine.set_ignored(report, "fe|x/unused-card", False)
    assert report["sections"][0]["key"] == "fe" and ids(report, "fe") == {"x/unused-card"}


# ── 0.2.2 ────────────────────────────────────────────────────────────────────

def _ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def _after_restart(**attrs):
    """Live states one hour after a restart: HA reset every last_changed."""
    return [{"entity_id": "sun.sun", "state": "up", "attributes": {}, "last_changed": _ago(hours=1)},
            {"entity_id": "sensor.dead_unavail", "state": "unavailable", "attributes": attrs,
             "last_changed": _ago(minutes=58)}]


def _recorder(root, rows):
    """rows: (entity_id, state, days ago)"""
    import sqlite3
    db = root / "home-assistant_v2.db"
    db.unlink(missing_ok=True)
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE states_meta(metadata_id INTEGER PRIMARY KEY, entity_id TEXT)")
    c.execute("CREATE TABLE states(state_id INTEGER PRIMARY KEY, metadata_id INTEGER, state TEXT, last_updated_ts REAL)")
    names = sorted({r[0] for r in rows})
    c.executemany("INSERT INTO states_meta VALUES(?,?)", list(enumerate(names)))
    now = datetime.now(timezone.utc).timestamp()
    c.executemany("INSERT INTO states(metadata_id,state,last_updated_ts) VALUES(?,?,?)",
                  [(names.index(e), st, now - d * 86400) for e, st, d in rows])
    c.commit()
    c.close()


def test_unavailable_survives_restart_via_recorder(cfg):
    _recorder(cfg, [("sensor.dead_unavail", "21", 9), ("sensor.dead_unavail", "unavailable", 8),
                    ("sensor.dead_unavail", "unavailable", 0.04)])
    r, _ = engine.run_audit(cfg, states=_after_restart())
    sec = section(r, "unavail")
    assert [i["id"] for i in sec["items"]] == ["sensor.dead_unavail"]
    assert "unavailable for 8d" in sec["items"][0]["text"]


def test_recently_lost_entity_with_old_last_value_is_not_flagged(cfg):
    """A sensor that sat unchanged for weeks and dropped out an hour ago is not 'unavailable for weeks'."""
    _recorder(cfg, [("sensor.dead_unavail", "21", 30), ("sensor.dead_unavail", "unavailable", 0.04)])
    r, _ = engine.run_audit(cfg, states=_after_restart())
    assert ids(r, "unavail") == set()


def test_unavailable_survives_restart_via_memory_without_db(cfg):
    memory = {}
    opts = {"analyze_db": False}
    r, _ = engine.run_audit(cfg, opts, states=_after_restart(), memory=memory)
    assert ids(r, "unavail") == set() and "sensor.dead_unavail" in memory["unavailable"]
    memory["unavailable"]["sensor.dead_unavail"] = _ago(days=5)           # first seen five days ago
    r, _ = engine.run_audit(cfg, opts, states=_after_restart(), memory=memory)
    assert ids(r, "unavail") == {"sensor.dead_unavail"}
    json.dumps(memory)

    # it came back and dropped out again long after startup → the old memory no longer counts
    states = _after_restart()
    states[0]["last_changed"] = _ago(days=4)
    states[1]["last_changed"] = _ago(hours=1)
    r, _ = engine.run_audit(cfg, opts, states=states, memory=memory)
    assert ids(r, "unavail") == set()
    # available again → forgotten
    states[1]["state"] = "5"
    engine.run_audit(cfg, opts, states=states, memory=memory)
    assert memory["unavailable"] == {}


def test_leftover_update_entity_is_reported_but_a_normal_one_is_not(cfg):
    states = [{"entity_id": e, "state": "unavailable", "attributes": a, "last_changed": _ago(days=9)}
              for e, a in (("update.gone", {"restored": True}), ("update.offline", {}))]
    r, _ = engine.run_audit(cfg, {"analyze_db": False}, states=states)
    assert ids(r, "unavail") == {"update.gone"}


def _edit_storage(cfg, name, fn):
    p = cfg / ".storage" / name
    data = json.loads(p.read_text(encoding="utf-8"))
    fn(data["data"])
    p.write_text(json.dumps(data), encoding="utf-8")


def test_ignored_discovery_is_not_an_empty_config_entry(cfg):
    _edit_storage(cfg, "core.config_entries", lambda d: d["entries"].append(
        {"entry_id": "ig", "domain": "led_ble", "title": "Triones", "source": "ignore"}))
    r, _ = engine.run_audit(cfg)
    assert ids(r, "ce") == {"e2"} and "ig" not in ids(r, "ceoff")


def test_disabled_orphans_are_info_only(cfg):
    _edit_storage(cfg, "core.entity_registry", lambda d: d["entities"].append(
        {"entity_id": "sensor.off_by_default", "id": "u99", "platform": "goodint", "config_entry_id": "e1",
         "disabled_by": "integration"}))
    r, _ = engine.run_audit(cfg)
    assert "sensor.off_by_default" not in ids(r, "ent")
    sec = section(r, "entoff")
    assert "sensor.off_by_default" in ids(r, "entoff") and not sec["counts"]
    assert "entoff" not in r["summary"]["counts"]


@pytest.mark.parametrize("path,text", [
    ("pyscript/apps/x.py", "state.get('sensor.temp_b')"),
    ("python_scripts/x.py", "hass.states.get('sensor.temp_b')"),
    ("custom_templates/t.jinja", "{% macro m() %}{{ states('sensor.temp_b') }}{% endmacro %}"),
    ("custom_templates/u.jinja", "{{ states.sensor.temp_b.state }}"),
])
def test_entities_used_in_code_are_not_orphans(cfg, path, text):
    assert "sensor.temp_b" in ids(engine.run_audit(cfg)[0], "ent")
    (cfg / path).parent.mkdir(parents=True, exist_ok=True)
    (cfg / path).write_text(text + "\nservice.call('notify.phone')", encoding="utf-8")
    r, _ = engine.run_audit(cfg)
    assert "sensor.temp_b" not in ids(r, "ent")
    assert "notify.phone" not in ids(r, "ghost")


def test_automations_and_scripts_in_packages(cfg):
    (cfg / "packages").mkdir()
    (cfg / "packages" / "p.yaml").write_text("""
automation porch:
  - alias: Pkg old
    trigger: {platform: sun, event: sunset}
    action: [{service: script.pkg_script}]
script:
  pkg_script:
    sequence:
      - wait_for_trigger: [{platform: state, entity_id: light.kitchen}]
""", encoding="utf-8")
    r, _ = engine.run_audit(cfg)
    dep = {i["id"]: i for i in section(r, "dep")["items"]}
    assert "in `packages/p.yaml`" in dep["automation:Pkg old"]["text"]
    assert dep["automation:Pkg old"]["link"] is None                # HA's editor can't open it
    assert "`platform:` → `trigger:`" in dep["script:pkg_script"]["text"]      # wait_for_trigger
    assert "script.pkg_script" not in ids(r, "ghost")               # defined in the package


def test_finding_ids_are_unique(cfg):
    (cfg / "automations.yaml").write_text(
        "- {alias: Same, trigger: [], action: []}\n- {alias: Same, trigger: [], action: []}\n", encoding="utf-8")
    r, _ = engine.run_audit(cfg)
    for s in r["sections"]:
        found = [i["id"] for i in s["items"]]
        assert len(found) == len(set(found)), s["key"]


def test_newly_added_check_is_not_flagged_new(cfg):
    memory = {}
    _, prev = engine.run_audit(cfg, memory=memory)
    prev = [p for p in prev if not p.startswith(("nav|", "ent|sensor.temp_b_2"))]
    memory["sections"].remove("nav")                                # the last run had no such check
    r, _ = engine.run_audit(cfg, previous_ids=prev, memory=memory)
    assert section(r, "nav")["new"] == 0 and section(r, "nav")["total"] == 2
    assert section(r, "ent")["new"] == 1                            # real news still shows
    assert "nav" in memory["sections"]


# ── 0.2.3 ────────────────────────────────────────────────────────────────────

def _package(cfg, text):
    (cfg / "packages").mkdir(exist_ok=True)
    (cfg / "packages" / "p.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("tpl", [
    "{{ states('sensor.temp_' ~ room) }}",
    "{{ states('sensor.temp' + n) }}",
    "{{ states('sensor.temp_%s' % room) }}",
    "{{ states('sensor.temp_{}'.format(room)) }}",
])
def test_id_built_in_a_template_is_not_missing_and_counts_as_use(cfg, tpl):
    assert "sensor.temp_b" in ids(engine.run_audit(cfg)[0], "ent")
    _package(cfg, f'script:\n  s:\n    sequence:\n      - variables: {{x: "{tpl}"}}\n')
    r, _ = engine.run_audit(cfg)
    assert not {i for i in ids(r, "ghost") if i.startswith("sensor.temp")}
    assert "sensor.temp_b" not in ids(r, "ent")


def test_id_built_from_an_unknown_prefix_is_still_reported(cfg):
    _package(cfg, """
script:
  s:
    sequence:
      - variables: {x: "{{ states('sensor.nowhere_' ~ room) }}"}
""")
    r, _ = engine.run_audit(cfg)
    it = next(i for i in section(r, "ghost")["items"] if i["id"] == "sensor.nowhere_")
    assert "no entity starts with this" in it["text"]


def test_prefix_does_not_hide_a_missing_entity_used_elsewhere(cfg):
    _package(cfg, """
script:
  a:
    sequence:
      - variables: {x: "{{ states('sensor.temp' ~ n) }}"}
  b:
    sequence:
      - {action: homeassistant.update_entity, target: {entity_id: sensor.temp}}
""")
    (cfg / "scripts.yaml").write_text("""
c:
  alias: Direct
  sequence:
    - {action: homeassistant.update_entity, target: {entity_id: sensor.temp}}
""", encoding="utf-8")
    r, _ = engine.run_audit(cfg)
    it = next(i for i in section(r, "ghost")["items"] if i["id"] == "sensor.temp")
    assert "Direct" in it["text"]


def test_recorder_exclude_glob_is_not_a_use(cfg):
    _package(cfg, "recorder:\n  exclude:\n    entity_globs: ['sensor.temp_*']\n")
    assert "sensor.temp_b" in ids(engine.run_audit(cfg)[0], "ent")


def test_scene_created_by_an_action_exists(cfg):
    _package(cfg, """
script:
  s:
    sequence:
      - action: scene.create
        data: {scene_id: before_snapshot, snapshot_entities: [light.kitchen]}
      - {action: scene.turn_on, target: {entity_id: scene.before_snapshot}}
      - {action: scene.turn_on, target: {entity_id: scene.never_created}}
""")
    found = ids(engine.run_audit(cfg)[0], "ghost")
    assert "scene.before_snapshot" not in found and "scene.never_created" in found


def test_state_that_loads_late_after_a_restart_is_not_missing(cfg):
    _package(cfg, """
script:
  s:
    sequence:
      - {action: homeassistant.update_entity, target: {entity_id: sensor.pushed}}
""")

    def live(up, *eids):
        return [{"entity_id": e, "state": "1", "attributes": {}, "last_changed": _ago(minutes=up)}
                for e in ("sun.sun", *eids)]

    memory = {}
    r, prev = engine.run_audit(cfg, states=live(300, "sensor.pushed"), memory=memory)
    assert "sensor.pushed" not in ids(r, "ghost") and "sensor.pushed" in memory["state_only"]
    for _ in range(2):                                   # two audits soon after a restart
        r, _ids = engine.run_audit(cfg, states=live(2), previous_ids=prev, memory=memory)
        assert "sensor.pushed" not in ids(r, "ghost")
    json.dumps(memory)
    r, _ids = engine.run_audit(cfg, states=live(45), previous_ids=prev, memory=memory)   # it never came back
    assert "sensor.pushed" in ids(r, "ghost") and "sensor.pushed" not in memory["state_only"]
    # never seen before → reported even right after a restart
    assert "sensor.pushed" in ids(engine.run_audit(cfg, states=live(2), memory={})[0], "ghost")
