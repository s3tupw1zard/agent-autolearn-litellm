"""Opt-in live staging checks for the LiteLLM path.

The tests in this module talk to a real LiteLLM deployment and are skipped
unless an operator explicitly confirms an isolated staging target. They must
never run against production: the hostname has to be repeated in a second
variable, names that look like production are refused, and the target has to
be HTTPS (HTTP only for loopback).

Required environment:

    AUTOLEARN_LITELLM_STAGING=1
    AUTOLEARN_LITELLM_STAGING_BASE_URL=https://staging.example.internal
    AUTOLEARN_LITELLM_STAGING_CONFIRM=staging.example.internal
    AUTOLEARN_LITELLM_STAGING_KEY_REF=env:AUTOLEARN_LITELLM_STAGING_KEY

The restricted staging credential itself is only ever referenced through the
environment variable; these tests never read, log or store it.

Optional:

    AUTOLEARN_LITELLM_STAGING_PERSONA   (default: staging-a15)
    AUTOLEARN_LITELLM_STAGING_PROJECT   (default: staging)

None of these tests mutate published skills: the skills check is read-only,
and the memory check creates one synthetic record that it removes again.

A15 did not execute any of them. They stay marked ``live-open`` in
``docs/designs/litellm-integration/test-matrix.md`` until an operator runs
them against a restricted staging deployment.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from config import load_config
from litellm_skills import SkillsHubClient
from litellm_transport import LiteLLMTransport
from skill_manifest import archive_digest
from storage import open_remote_memory

PERSONA = os.environ.get("AUTOLEARN_LITELLM_STAGING_PERSONA", "staging-a15")
PROJECT = os.environ.get("AUTOLEARN_LITELLM_STAGING_PROJECT", "staging")
_PRODUCTION = re.compile(r"(^|[.-])(prod|production|live)([.-]|$)", re.IGNORECASE)

def gate_reason(base_url: str, confirm: str, key_ref: str, enabled: bool) -> str | None:
    """Return why the live checks may not run, or ``None`` when they may."""
    if not enabled:
        return "live staging checks are opt-in: set AUTOLEARN_LITELLM_STAGING=1"
    if not base_url or not confirm or not key_ref:
        return "live staging checks need a base URL, a confirmation and a key reference"
    try:
        parts = urlsplit(base_url)
    except ValueError:
        return "live staging base URL is not a valid origin"
    hostname = parts.hostname or ""
    if not hostname:
        return "live staging base URL has no hostname"
    loopback = hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        return "live staging checks require an HTTPS origin (HTTP only for loopback)"
    if confirm != hostname:
        return "AUTOLEARN_LITELLM_STAGING_CONFIRM must repeat the base URL hostname"
    if _PRODUCTION.search(hostname):
        return "refusing a hostname that looks like production"
    if not key_ref.startswith("env:"):
        return "AUTOLEARN_LITELLM_STAGING_KEY_REF must reference an environment variable"
    return None

_GATE = gate_reason(
    os.environ.get("AUTOLEARN_LITELLM_STAGING_BASE_URL", "").strip(),
    os.environ.get("AUTOLEARN_LITELLM_STAGING_CONFIRM", "").strip(),
    os.environ.get("AUTOLEARN_LITELLM_STAGING_KEY_REF", "").strip(),
    os.environ.get("AUTOLEARN_LITELLM_STAGING") == "1",
)
LIVE = pytest.mark.skipif(_GATE is not None, reason=_GATE or "live staging checks are enabled")

def config_for(home: Path):
    environ = {
        "AUTOLEARN_LITELLM_BASE_URL": os.environ["AUTOLEARN_LITELLM_STAGING_BASE_URL"],
        "AUTOLEARN_LITELLM_STORAGE_KEY_REF": os.environ["AUTOLEARN_LITELLM_STAGING_KEY_REF"],
    }
    return load_config(home, environ=environ)

def test_staging_gate_refuses_production_and_unconfirmed_targets():
    staging = "https://staging.example.internal"
    assert gate_reason(staging, "staging.example.internal", "env:A15_KEY", True) is None
    assert gate_reason("http://127.0.0.1:4000", "127.0.0.1", "env:A15_KEY", True) is None
    refusals = {
        (staging, "staging.example.internal", "env:A15_KEY", False): "opt-in",
        ("", "staging.example.internal", "env:A15_KEY", True): "need a base URL",
        (staging, "someone-else.example.internal", "env:A15_KEY", True): "must repeat",
        ("https://litellm.prod.example.com", "litellm.prod.example.com", "env:A15_KEY", True): "production",
        ("https://live-proxy.example.com", "live-proxy.example.com", "env:A15_KEY", True): "production",
        ("http://staging.example.internal", "staging.example.internal", "env:A15_KEY", True): "HTTPS",
        (staging, "staging.example.internal", "file:/etc/key", True): "environment variable",
    }
    for arguments, expected in refusals.items():
        reason = gate_reason(*arguments)
        assert reason is not None and expected in reason, (arguments, reason)

@LIVE
def test_live_identity_is_scoped_to_a_user_or_team(tmp_path):
    with LiteLLMTransport(config_for(tmp_path)) as transport:
        reply = transport.request_json("GET", "/key/info", versioned=False)
    info = reply.get("info") if isinstance(reply, dict) else None
    assert isinstance(info, dict), "GET /key/info must return key information"
    assert info.get("user_id") or info.get("team_id"), "the staging key must be user- or team-scoped"

@LIVE
def test_live_memory_crud_roundtrip_in_the_confirmed_scope(tmp_path):
    backend = open_remote_memory(config_for(tmp_path), tmp_path / PERSONA, project=PROJECT)
    marker = f"A15 live staging synthetic memory {uuid.uuid4().hex}"
    try:
        record = backend.add(marker)
        assert backend.get(record["id"]) == record
        assert backend.find_by_text(marker) == record
        assert [item["id"] for item in backend.load()] == [record["id"]]
        assert backend.remove(record["id"])
        assert backend.get(record["id"]) is None
    finally:
        backend.close()
    assert not (tmp_path / PERSONA).exists(), "the remote backend must not fall back to local files"

@LIVE
def test_live_skills_catalog_and_archive_are_read_only(tmp_path):
    client = SkillsHubClient(config_for(tmp_path))
    try:
        skills = client.list_skills(page_size=5)
        if not skills:
            pytest.skip("the confirmed staging hub has no published skill to read")
        archive = client.download_archive(skills[0]["name"])
    finally:
        client.close()
    assert archive.digest == archive_digest(archive.body)
    assert archive.etag.strip('"') == archive.digest
