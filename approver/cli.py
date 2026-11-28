"""Command line entrypoints for the isolated skills approver."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from . import __version__
from .allowlist import load_allowlist
from .catalog import review_archive
from .config import (
    Settings,
    load_settings,
    redacted_summary,
    validate_credentials,
    with_overrides,
)
from .errors import ApproverError, ConfigError
from .hub import SkillsHub
from .manifest import MAX_ARCHIVE_BYTES
from .service import Approver
from .state import StateStore

LOGGER = logging.getLogger("approver")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_ERROR = 2
EXIT_REJECTED = 3


def _configure_logging(settings: Settings | None = None) -> None:
    LOGGER.handlers.clear()
    LOGGER.setLevel(logging.DEBUG if os.environ.get("APPROVER_LOG_LEVEL") == "DEBUG" else logging.INFO)
    LOGGER.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    log_path = settings.log_path if settings is not None else None
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(fd, 0o600)
            handler = logging.StreamHandler(os.fdopen(fd, "a", encoding="utf-8"))
        except OSError as exc:
            raise ConfigError("the approver log file cannot be opened") from exc
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    LOGGER.addHandler(handler)


def _emit(payload: dict[str, object], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    for key, value in payload.items():
        print(f"{key}: {value}")


def _run(args: argparse.Namespace, environ: dict[str, str]) -> int:
    settings = load_settings(environ=environ)
    settings = with_overrides(
        settings,
        max_concurrency=args.concurrency,
        max_submissions=args.max_submissions,
    )
    if args.dry_run:
        settings = replace(settings, dry_run=True)
    validate_credentials(settings, environ)
    allowlist = load_allowlist(settings.allowlist_path)
    state = StateStore(settings.state_path, max_entries=settings.state_max_entries)
    approver = Approver(settings, allowlist, state)
    report = approver.run()
    counts = report.counts()
    _emit(
        {
            "dry_run": report.dry_run,
            "decisions": len(report.decisions),
            "counts": counts,
        },
        as_json=args.json,
    )
    for decision in report.decisions:
        _emit(
            {
                "submission_id": decision.submission_id,
                "skill_name": decision.skill_name,
                "revision": decision.revision,
                "action": decision.action,
                "reasons": ",".join(decision.reasons),
            },
            as_json=args.json,
        )
    return EXIT_ERROR if report.has_errors() else EXIT_OK


def _review_archive(args: argparse.Namespace) -> int:
    path = Path(args.archive)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ConfigError("the archive file cannot be read") from exc
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ConfigError("the archive exceeds the 10 MiB limit")
    result = review_archive(data, expected_name=args.name)
    payload: dict[str, object] = {
        "ok": result.ok,
        "digest": result.digest,
        "name": result.name,
        "findings": [
            {"code": finding.code, "message": finding.message}
            for finding in result.findings
        ],
    }
    _emit(payload, as_json=args.json)
    return EXIT_OK if result.ok else EXIT_REJECTED


def _check_config(args: argparse.Namespace, environ: dict[str, str]) -> int:
    settings = load_settings(environ=environ)
    allowlist = load_allowlist(settings.allowlist_path)
    # Reading an existing state file catches corruption without creating one.
    if settings.state_path.exists():
        StateStore(settings.state_path, max_entries=settings.state_max_entries)
    payload = redacted_summary(settings)
    payload["allowlist_entries"] = len(allowlist)
    payload["ok"] = True
    _emit(payload, as_json=args.json)
    return EXIT_OK


def _restore(args: argparse.Namespace, environ: dict[str, str]) -> int:
    settings = load_settings(environ=environ)
    validate_credentials(settings, environ)
    allowlist = load_allowlist(settings.allowlist_path)
    if args.skill not in allowlist:
        raise ConfigError("restore is limited to allowlisted skills")
    hub = SkillsHub(settings, "admin")
    try:
        response = hub.restore(
            args.skill,
            args.version_id,
            expected_skill_id=args.expected_skill_id,
            expected_updated_at=args.expected_updated_at,
            version=args.version,
        )
    finally:
        hub.close()
    _emit(
        {
            "action": "restored",
            "skill": args.skill,
            "version_id": args.version_id,
            "response_keys": ",".join(sorted(response)),
        },
        as_json=args.json,
    )
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="approver",
        description="Isolated approval service for autolearn Skills Hub submissions.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="review pending submissions once")
    run.add_argument("--dry-run", action="store_true", help="review without mutating")
    run.add_argument("--max-submissions", type=int, default=None)
    run.add_argument("--concurrency", type=int, default=None)
    run.add_argument("--json", action="store_true")

    review = sub.add_parser("review-archive", help="review one local ZIP offline")
    review.add_argument("archive")
    review.add_argument("--name", default=None)
    review.add_argument("--json", action="store_true")

    check = sub.add_parser("check-config", help="validate configuration and allowlist")
    check.add_argument("--json", action="store_true")

    restore = sub.add_parser("restore", help="restore an allowlisted skill version")
    restore.add_argument("--skill", required=True)
    restore.add_argument("--version-id", required=True)
    restore.add_argument("--expected-skill-id", required=True)
    restore.add_argument("--expected-updated-at", required=True)
    restore.add_argument("--version", default=None)
    restore.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None, environ: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if environ is None else dict(environ)
    args = _parser().parse_args(argv)
    _configure_logging()
    try:
        if args.command == "review-archive":
            return _review_archive(args)
        settings = load_settings(environ=env)
        _configure_logging(settings)
        if args.command == "run":
            return _run(args, env)
        if args.command == "check-config":
            return _check_config(args, env)
        if args.command == "restore":
            return _restore(args, env)
        raise ConfigError("unknown command")
    except ApproverError as exc:
        LOGGER.error("error code=%s", getattr(exc, "code", type(exc).__name__))
        return EXIT_CONFIG
    except KeyboardInterrupt:
        LOGGER.error("interrupted")
        return EXIT_ERROR


__all__ = ["main"]
