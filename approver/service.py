"""Approval workflow: list, review, bind to a revision, and decide.

The service never uploads, replaces, publishes, or edits a skill.  Its only
mutations are approve, reject and the explicitly requested restore command.
Rejected updates therefore leave the last good published version untouched.
"""

from __future__ import annotations

import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .advisor import Advisor, build_advisor
from .catalog import CATALOG_VERSION, ReviewResult, review_archive
from .config import Settings
from .errors import ApproverError, ConfigError, ConflictError
from .findings import Finding
from .hub import SkillsHub, SubmissionDetail
from .manifest import NAME_RE
from .state import StateStore

MAX_REJECTION_REASON = 500


@dataclass(frozen=True)
class Decision:
    submission_id: str
    skill_name: str
    revision: int | None
    digest: str | None
    action: str
    reasons: tuple[str, ...] = ()
    mutated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "skill_name": self.skill_name,
            "revision": self.revision,
            "digest": self.digest,
            "action": self.action,
            "reasons": list(self.reasons),
            "mutated": self.mutated,
        }


@dataclass
class RunReport:
    decisions: list[Decision] = field(default_factory=list)
    dry_run: bool = False

    def counts(self) -> dict[str, int]:
        return dict(Counter(decision.action for decision in self.decisions))

    def has_errors(self) -> bool:
        return any(decision.action == "error" for decision in self.decisions)


def _reason_for(codes: Iterable[str]) -> str:
    unique = sorted({code for code in codes if code})
    if not unique:
        unique = ["review_failed"]
    reason = "auto-reject: " + ",".join(unique)
    return reason[:MAX_REJECTION_REASON]


class Approver:
    """The isolated auto-approval service."""

    def __init__(
        self,
        settings: Settings,
        allowlist: frozenset[str] | set[str],
        state: StateStore,
        *,
        hub_factory: Callable[[str], SkillsHub] | None = None,
        advisor: Advisor | None = None,
        logger: logging.Logger | None = None,
        review_func: Callable[..., ReviewResult] | None = None,
    ) -> None:
        self.settings = settings
        self.allowlist = frozenset(allowlist)
        self.state = state
        self._hub_factory = hub_factory or (lambda role: SkillsHub(settings, role))
        self.advisor = build_advisor(settings, advisor)
        self.logger = logger or logging.getLogger("approver")
        self._review = review_func or review_archive

    # ------------------------------------------------------------------ public
    def run(
        self,
        *,
        max_submissions: int | None = None,
        dry_run: bool | None = None,
    ) -> RunReport:
        maximum = (
            self.settings.max_submissions
            if max_submissions is None
            else max(0, int(max_submissions))
        )
        effective_dry_run = self.settings.dry_run if dry_run is None else bool(dry_run)
        submitter = self._hub_factory("submitter")
        try:
            pending = submitter.list_pending(
                page_limit=self.settings.page_limit,
                max_submissions=maximum,
            )
        finally:
            submitter.close()

        ids: list[str] = []
        seen: set[str] = set()
        for submission in pending:
            submission_id = submission["id"]
            if submission_id not in seen:
                seen.add(submission_id)
                ids.append(submission_id)

        self.logger.info(
            "run_start pending=%d dry_run=%s concurrency=%d",
            len(ids),
            effective_dry_run,
            self.settings.max_concurrency,
        )
        if not ids:
            return RunReport([], effective_dry_run)

        workers = max(1, min(self.settings.max_concurrency, len(ids)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="approver") as pool:
            decisions = list(
                pool.map(
                    lambda submission_id: self._safe_process_one(
                        submission_id, effective_dry_run
                    ),
                    ids,
                )
            )
        report = RunReport(decisions, effective_dry_run)
        counts = report.counts()
        self.logger.info(
            "run_complete total=%d approved=%d rejected=%d held=%d skipped=%d "
            "conflict=%d error=%d unchanged=%d would_approve=%d would_reject=%d",
            len(decisions),
            counts.get("approved", 0),
            counts.get("rejected", 0),
            counts.get("held", 0),
            counts.get("skipped", 0),
            counts.get("conflict", 0),
            counts.get("error", 0),
            counts.get("unchanged", 0),
            counts.get("would_approve", 0),
            counts.get("would_reject", 0),
        )
        return report

    # --------------------------------------------------------------- internals
    def _safe_process_one(self, submission_id: str, dry_run: bool) -> Decision:
        try:
            result = self._process_one(submission_id, dry_run)
            self._log_decision(result)
            return result
        except ApproverError as exc:
            self.logger.warning(
                "submission=%s decision=error code=%s error_type=%s",
                submission_id,
                exc.code,
                type(exc).__name__,
            )
            return Decision(submission_id, "", None, None, "error", (exc.code,))
        except Exception as exc:  # defensive fail-closed boundary
            self.logger.warning(
                "submission=%s decision=error code=internal_error error_type=%s",
                submission_id,
                type(exc).__name__,
            )
            return Decision(
                submission_id, "", None, None, "error", ("internal_error",)
            )

    @staticmethod
    def _base_problem(
        detail: SubmissionDetail,
        operation: Any,
        name: str,
    ) -> str | None:
        current = detail.current_skill
        if operation == "create":
            return "base_mismatch" if current is not None else None
        if operation == "update":
            if not isinstance(current, dict):
                return "missing_base"
            if current.get("name") != name:
                return "base_mismatch"
            if current.get("created_by") != "autolearn":
                return "unmanaged_base"
            if current.get("archived") is True:
                return "archived_base"
            submission = detail.submission
            if (
                submission.get("base_skill_id") != current.get("id")
                or submission.get("base_updated_at") != current.get("updated_at")
            ):
                return "stale_base"
            return None
        return "unknown_operation"

    def _existing_problem(
        self,
        hub: SkillsHub,
        detail: SubmissionDetail,
        operation: Any,
        name: str,
    ) -> str | None:
        """Check the published skill, not only the submission's base snapshot."""

        existing = hub.get_skill(name)
        if operation == "create":
            if existing is None:
                return None
            if existing.get("created_by") == "autolearn":
                return "existing_skill"
            return "unmanaged_existing"
        if operation == "update":
            if not isinstance(existing, dict):
                return "missing_base"
            if existing.get("name") != name:
                return "base_mismatch"
            if existing.get("created_by") != "autolearn":
                return "unmanaged_base"
            if existing.get("archived") is True:
                return "archived_base"
            submission = detail.submission
            if (
                submission.get("base_skill_id") != existing.get("id")
                or submission.get("base_updated_at") != existing.get("updated_at")
            ):
                return "stale_base"
            return None
        return "unknown_operation"

    def _reload_quietly(self, hub: SkillsHub, submission_id: str) -> None:
        try:
            fresh = hub.get_submission(submission_id)
        except ApproverError as exc:
            self.logger.info(
                "submission=%s reload_failed code=%s", submission_id, exc.code
            )
            return
        self.logger.info(
            "submission=%s reloaded status=%s revision=%s",
            submission_id,
            fresh.submission.get("status"),
            fresh.submission.get("revision"),
        )

    def _log_decision(self, decision: Decision) -> None:
        digest = decision.digest or "-"
        if len(digest) > 15:
            digest = digest[:15]
        self.logger.info(
            "submission=%s skill=%s revision=%s digest=%s decision=%s reasons=%s",
            decision.submission_id,
            decision.skill_name or "-",
            decision.revision if decision.revision is not None else "-",
            digest,
            decision.action,
            ",".join(decision.reasons) or "-",
        )

    def _reject_mutation(
        self,
        admin_hub: Callable[[], SkillsHub],
        *,
        hub: SkillsHub,
        decision: Decision,
        reason_codes: tuple[str, ...],
    ) -> Decision:
        try:
            admin_hub().reject(
                decision.submission_id,
                int(decision.revision or 0),
                _reason_for(reason_codes),
            )
        except ConflictError:
            self._reload_quietly(hub, decision.submission_id)
            return Decision(
                decision.submission_id,
                decision.skill_name,
                decision.revision,
                decision.digest,
                "conflict",
                ("stale_revision",),
            )
        digest = decision.digest or "unavailable"
        self.state.record_submission(
            decision.submission_id,
            int(decision.revision or 0),
            digest,
            "rejected",
            reason_codes,
        )
        if decision.digest:
            self.state.remember_review(
                decision.digest,
                "rejected",
                reason_codes,
                decision.skill_name,
                CATALOG_VERSION,
            )
        rejected = Decision(
            decision.submission_id,
            decision.skill_name,
            decision.revision,
            decision.digest,
            "rejected",
            reason_codes,
            True,
        )
        return rejected

    def _process_one(self, submission_id: str, dry_run: bool) -> Decision:
        hub = self._hub_factory("submitter")
        admin: SkillsHub | None = None

        def admin_hub() -> SkillsHub:
            nonlocal admin
            if admin is None:
                admin = self._hub_factory("admin")
            return admin

        try:
            detail = hub.get_submission(submission_id)
            submission = detail.submission
            name = submission["skill_name"]
            revision = int(submission["revision"])

            def decision(
                action: str,
                reasons: tuple[str, ...] = (),
                digest: str | None = None,
                mutated: bool = False,
            ) -> Decision:
                return Decision(
                    submission_id,
                    name,
                    revision,
                    digest,
                    action,
                    reasons,
                    mutated,
                )

            if submission["status"] != "pending":
                return decision("skipped", ("not_pending",))
            if not NAME_RE.fullmatch(name) or len(name) > 64:
                return decision("held", ("invalid_skill_name",))
            if name not in self.allowlist:
                return decision("skipped", ("not_allowlisted",))

            submitted_by = submission.get("submitted_by")
            if not isinstance(submitted_by, str) or not submitted_by:
                return decision("held", ("missing_identity",))
            if (
                self.settings.expected_submitter is not None
                and submitted_by != self.settings.expected_submitter
            ):
                return decision("skipped", ("foreign_submitter",))

            operation = submission.get("operation")
            problem = self._base_problem(detail, operation, name)
            if problem is not None:
                return decision("held", (problem,))

            previous = self.state.get_submission(submission_id, revision)
            if previous is not None and previous.get("decision") in {
                "approved",
                "rejected",
            }:
                return decision(
                    "unchanged", (f"already_{previous['decision']}",)
                )

            existing_problem = self._existing_problem(
                hub, detail, operation, name
            )
            if existing_problem is not None:
                return decision("held", (existing_problem,))

            if not submission.get("has_archive", False):
                if dry_run:
                    return decision("would_reject", ("missing_archive",))
                result = self._reject_mutation(
                    admin_hub,
                    hub=hub,
                    decision=decision("pending", ("missing_archive",)),
                    reason_codes=("missing_archive",),
                )
                return result

            archive = hub.submission_archive(submission_id)
            digest = archive.digest

            # Bind the decision to the exact submission revision by reloading
            # immediately before the review is accepted or actioned.
            fresh = hub.get_submission(submission_id)
            if (
                int(fresh.submission["revision"]) != revision
                or fresh.submission["status"] != "pending"
            ):
                return decision("conflict", ("stale_revision",), digest)
            fresh_problem = self._base_problem(fresh, operation, name)
            if fresh_problem is not None:
                return decision("held", (fresh_problem,), digest)

            cached = self.state.cached_review(digest, name, CATALOG_VERSION)
            document = None
            findings: list[Finding]
            if cached is None:
                review = self._review(archive.body, expected_name=name)
                findings = list(review.findings)
                review_ok = review.ok and not findings
                document = review.document
            else:
                if cached.decision == "approved":
                    findings = []
                    review_ok = True
                else:
                    findings = [
                        Finding(code, "cached review finding")
                        for code in cached.reasons
                    ]
                    review_ok = False

            if review_ok and document is not None:
                try:
                    extra = self.advisor.review(document, digest)
                except Exception as exc:
                    self.logger.warning(
                        "submission=%s decision=held code=advisor_error error_type=%s",
                        submission_id,
                        type(exc).__name__,
                    )
                    return decision("held", ("advisor_error",), digest)
                if not isinstance(extra, (list, tuple)):
                    return decision("held", ("advisor_error",), digest)
                for finding in extra:
                    if not isinstance(finding, Finding):
                        return decision("held", ("advisor_error",), digest)
                    findings.append(finding)
                if findings:
                    review_ok = False

            if not review_ok:
                codes = tuple(sorted({finding.code for finding in findings})) or (
                    "review_failed",
                )
                if dry_run:
                    return decision("would_reject", codes, digest)
                result = self._reject_mutation(
                    admin_hub,
                    hub=hub,
                    decision=decision("pending", codes, digest),
                    reason_codes=codes,
                )
                return result

            if dry_run:
                return decision("would_approve", (), digest)

            try:
                outcome = admin_hub().approve(submission_id, revision)
            except ConflictError:
                self._reload_quietly(hub, submission_id)
                return decision("conflict", ("stale_revision",), digest)

            if outcome.submission.get("skill_name") != name:
                return decision("error", ("unverified_approval",), digest)
            verified = outcome.skill
            if verified is None or verified.get("created_by") != "autolearn":
                verified = hub.get_skill(name)
            if (
                verified is None
                or verified.get("name") != name
                or verified.get("created_by") != "autolearn"
            ):
                return decision("error", ("unverified_approval",), digest)

            self.state.record_submission(
                submission_id, revision, digest, "approved", ()
            )
            self.state.remember_review(
                digest, "approved", (), name, CATALOG_VERSION
            )
            return decision("approved", (), digest, True)
        finally:
            hub.close()
            if admin is not None:
                admin.close()
