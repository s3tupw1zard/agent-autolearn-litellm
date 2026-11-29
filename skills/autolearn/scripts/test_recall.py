import json
from copy import deepcopy
from dataclasses import replace

import pytest

import recall
from config import load_config
from litellm_transport import ErrorKind, LiteLLMError
from recall_cache import RecallCache
from registry import new_record
from test_litellm_memory import KEY, KEY_ENV, make_backend


def config_for(proxy, home, **overrides):
    return load_config(home, environ={
        "AUTOLEARN_MEMORY_BACKEND": "litellm",
        "AUTOLEARN_LITELLM_BASE_URL": f"http://127.0.0.1:{proxy.server_port}",
        "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
        **overrides,
    })


def records_from(output):
    if not output:
        return []
    lines = output.splitlines()
    assert lines[1] == "```jsonl"
    assert lines[-1] == "```"
    return [json.loads(line) for line in lines[2:-1]]


def test_live_recall_orders_filters_and_deduplicates(make_backend, tmp_path):
    proxy, make = make_backend
    project = make(project="work")
    global_ = make()
    make(project="other").add("Unrelated project")
    make(persona="other").add("Unrelated persona")
    project.save([
        new_record("Project pinned", "memory", pinned=True),
        new_record("Compiler project", "memory"),
        new_record("Unrelated project item", "memory"),
        new_record("Duplicate", "memory"),
    ])
    global_.save([
        new_record("Global pinned", "memory", pinned=True, topics=["compiler"]),
        new_record("Preference", "user"),
        new_record("Persona default", "memory"),
        new_record("Duplicate", "user"),
        new_record("Other type", "other"),
    ])
    # The fake serves rows outside the requested prefix and a same-prefix row
    # from another principal, even though the real endpoint normally filters.
    rows = list(proxy.rows.values())
    forged = deepcopy(next(row for row in rows if row["value"] == "Compiler project"))
    forged.update(team_id="foreign-team")
    proxy.list_override = lambda query: [forged, *rows] if query["page"] == ["1"] else []
    proxy.calls.clear()
    config = config_for(proxy, tmp_path)
    result, stale = recall.compose_remote(config, tmp_path, "default", "work", None, "compiler")
    assert not stale
    lines = records_from(result)
    assert lines[:2] == ["Global pinned", "Project pinned"]
    assert set(lines[2:4]) == {"Preference", "Duplicate"}
    assert lines[4:] == ["Compiler project", "Unrelated project item", "Persona default", "Other type"]
    assert len(proxy.calls) == 5
    rows.reverse()
    assert recall.compose_remote(config, tmp_path, "default", "work", None, "compiler") == (result, False)


def test_team_global_preferences_are_owner_only(make_backend, tmp_path):
    proxy, make = make_backend
    proxy.team = "team"
    proxy.user = "other-user"
    make(scope="team").add("Team member private preference", "user")
    make(scope="team", project="work").add("Shared project rule")
    make(scope="team").add("Shared persona note")
    proxy.user = "server-user"
    make(scope="team").add("Own global preference", "user")
    config = config_for(proxy, tmp_path, AUTOLEARN_MEMORY_SCOPE="team")
    output, _ = recall.compose_remote(config, tmp_path, "default", "work", "s", "")
    assert records_from(output) == ["Own global preference", "Shared project rule", "Shared persona note"]


def test_snapshot_isolates_project_credential_and_global_mapping(make_backend, tmp_path, monkeypatch):
    proxy, make = make_backend
    make(project="work").add("Work memory")
    make(project="other").add("Other project memory")
    make().add("Default persona global preference", "user")
    config = config_for(proxy, tmp_path)

    def compose(project, settings=config):
        return records_from(recall.compose_remote(settings, tmp_path, "default", project, "s", "")[0])

    assert compose("work") == ["Default persona global preference", "Work memory"]
    assert compose("other") == ["Default persona global preference", "Other project memory"]
    mapped = replace(config, identity=replace(config.identity, projects={"global": "other"}))
    assert compose("work", mapped) == ["Work memory"]
    monkeypatch.setenv(KEY_ENV, "synthetic-rotated-key")
    with pytest.raises(LiteLLMError) as error:
        compose("work")
    assert error.value.status == 401


def test_sanitization_and_hard_budgets(make_backend, tmp_path):
    proxy, make = make_backend
    text = (
        f"synthetic.example https://private.example/name C:\\private\\path ~/my/private "
        f"/home/name/private nested/private www.private.test token=privatevalue {KEY}\n"
        "``` overlooked \u202e\t ordinary"
    )
    backend = make()
    backend.save([new_record(text, "memory", pinned=True)])
    config = config_for(proxy, tmp_path)
    output, _ = recall.compose_remote(config, tmp_path, "default", "global", "s", "")
    sanitized, = records_from(output)
    assert sanitized.endswith("``` overlooked ordinary")
    assert output.count("```") == 2
    cache = RecallCache(tmp_path)
    disk = cache.path.read_bytes()
    for fragment in ("private.example/name", "C:\\private", "~/my/private", "/home/name",
                     "nested/private", "www.private", "privatevalue", KEY):
        assert fragment not in output and fragment.encode() not in disk
    small = replace(config, budgets=replace(config.budgets, context_budget_tokens=120))
    assert recall.compose_remote(small, tmp_path, "default", "global", "s", "") == ("", False)
    small = replace(config, budgets=replace(config.budgets, context_budget_chars=120))
    assert recall.compose_remote(small, tmp_path, "default", "global", "s", "") == ("", False)
    records = [("project", new_record(f"Memory {i}", "memory", pinned=True)) for i in range(30)]
    result = recall._compose(recall._snapshot(records, ()), "", config, False)
    assert len(records_from(result)) == 24
    assert len(result.encode()) <= 1500 and len(result) <= 3000


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_snapshot_failures_expiry_and_policy(make_backend, tmp_path, monkeypatch, status):
    proxy, make = make_backend
    make().add("Cached record")
    now = [1_000.0]
    monkeypatch.setattr(recall, "time", type("Clock", (), {
        "time": staticmethod(lambda: now[0]), "monotonic": staticmethod(recall.time.monotonic),
    }))
    config = config_for(proxy, tmp_path, AUTOLEARN_LITELLM_OFFLINE="read_cache",
                        AUTOLEARN_LITELLM_CACHE_TTL_SECONDS="10")

    def compose(session="s", *, persona="default", project="global", settings=config):
        return recall.compose_remote(settings, tmp_path, persona, project, session, "")

    proxy.calls.clear()
    assert records_from(compose()[0]) == ["Cached record"]
    assert len(proxy.calls) == 3
    assert records_from(compose()[0]) == ["Cached record"]
    assert len(proxy.calls) == 3
    assert records_from(compose("new-session")[0]) == ["Cached record"]
    assert compose(persona="other") == ("", False)
    assert len(proxy.calls) == 8
    now[0] += 11
    proxy.calls.clear()
    proxy.replies.append(("GET", "/key/info", status, False))
    if status >= 429:
        result, stale = compose()
        assert stale and "STALE CACHE" in result and records_from(result) == ["Cached record"]
    else:
        with pytest.raises(LiteLLMError) as e:
            compose()
        assert e.value.status == status
    assert len(proxy.calls) == 1

    fail = replace(config, litellm=replace(config.litellm, offline="fail"))
    proxy.replies.append(("GET", "/key/info", 503, False))
    with pytest.raises(LiteLLMError):
        compose(settings=fail)
    now[0] += 10
    proxy.replies.append(("GET", "/key/info", 429, False))
    with pytest.raises(LiteLLMError):
        compose()


def test_recall_stops_at_hard_page_limit(make_backend, tmp_path):
    proxy, make = make_backend
    make(project="work").add("Record")
    row, = proxy.rows.values()
    proxy.list_override = lambda query: [row] * 16
    proxy.calls.clear()
    with pytest.raises(LiteLLMError) as e:
        recall.compose_remote(config_for(proxy, tmp_path), tmp_path, "default", "work", "s", "")
    assert e.value.kind == ErrorKind.PAGINATION_LIMIT
    assert len(proxy.calls) == 17
    proxy.list_override = None
    proxy.calls.clear()
    output, _ = recall.compose_remote(config_for(proxy, tmp_path), tmp_path, "default", "work", "s", "")
    assert records_from(output) == ["Record"]
    assert len(proxy.calls) == 4  # failed scan published no cache entry


def test_cross_process_generation_prevents_publishing_after_a_write(tmp_path):
    reader = RecallCache(tmp_path)
    writer = RecallCache(tmp_path)
    generation, entry = reader.read("key", 10)
    assert entry is None
    writer.invalidate()
    assert not reader.store("key", generation, 10, 20, "[]")
    assert reader.read("key", 10) == (generation + 1, None)
