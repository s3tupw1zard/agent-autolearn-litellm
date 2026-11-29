# A15 — Test matrix for the LiteLLM path

This document inventories the automated coverage of every requirement that A02–A14
introduced, names the test that carries each requirement, and marks what cannot be
executed without deployed infrastructure.

**Status of the whole matrix: synthetic only.** Every test below runs against the
fake proxy in `skills/autolearn/scripts/litellm_test_support.py`, local temporary
directories and synthetic archives. A15 performed no request against a real LiteLLM
instance, no staging deployment and no production account. The three live tests in
`test_litellm_live_staging.py` are compiled but **skipped by default** and were not
executed for this package.

## Status vocabulary

| Status | Meaning |
| --- | --- |
| `synthetic` | Deterministic test with a fake upstream; runs in the gate below. |
| `synthetic (gated)` | Deterministic assertions about the live gate itself; the live case behind it is skipped unless a confirmed staging target is provided by environment. |
| `live-open` | Not executable locally; requires a deployed, restricted staging instance and an owner decision. No assertion exists. |

## Runners

| Runner | Command | Result at A15 |
| --- | --- | --- |
| Python scripts | `uv run --no-project --with pytest --with pyyaml --with python-slugify --with cryptography --with keyring --with keyrings.alt --with requests --with flask pytest -q skills/autolearn/scripts` | 446 passed, 3 skipped, 62 subtests, 6 errors (`test_sync_e2e.py`, `bun` missing — pre-existing) |
| Approver | `uv run --no-project --with pytest pytest -q approver` | 84 passed |
| Shared plugin | `node plugin/test_curator_trigger.mjs` | 60 passed, 0 failed |
| V2 recall plugin | `node plugin/test_recall.mjs` | 5 passed, 0 failed |
| V2 lifecycle plugin | `node plugin/test_v2_lifecycle.mjs` | 23 passed, 0 failed |

Collected Python cases per LiteLLM-relevant file: transport 24, memory 15, skills 26,
skill sync 29, skill manifest 28, decisions 19, decisions integration 8, recall 10,
memory operations 20, memory queue 3, retention 6, learning lifecycle 17, storage 18,
config 58, efficiency 12, knowledge scope 2, live staging 4.

## 1. Local compatibility and configuration

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Default backend stays local and creates no files (`configuration.md`) | `test_local_defaults_do_not_create_files` | `test_config.py` | synthetic |
| Local budget defaults unchanged by A14 (`efficiency.md`) | `test_local_defaults_are_unchanged` | `test_efficiency.py` | synthetic |
| Precedence: typed file > legacy flat keys > env | `test_precedence_and_legacy_flat_keys` | `test_config.py` | synthetic |
| Legacy values outside the typed schema never block local calls | `test_legacy_values_outside_the_typed_schema_do_not_block_local_calls` | `test_config.py` | synthetic |
| Unknown/invalid configuration fails closed with a typed error | `test_invalid_configuration` | `test_config.py` | synthetic |
| Empty environment override is an error, not a silent default | `test_empty_environment_override_is_an_error` | `test_config.py` | synthetic |
| Secret references resolve out of band and stay redacted | `test_secret_reference_resolution_is_separate_and_redacted` | `test_config.py` | synthetic |
| Invalid secret input never appears in the exception chain | `test_invalid_secret_inputs_are_absent_even_from_exception_chain` | `test_config.py` | synthetic |
| Inference key is separate from the storage key (`decisions.md`) | `test_decisions_configuration_and_inference_secret_separation` | `test_config.py` | synthetic |
| `read_cache` policy, TTL and loopback origin | `test_read_cache_policy_with_explicit_ttl_and_loopback_origin` | `test_config.py` | synthetic |
| Local memory/skill stores are never touched in litellm mode (`knowledge-scope.md`) | `test_memory_family_commands_never_touch_local_stores`, `test_local_knowledge_families_stay_local_in_litellm_mode` | `test_knowledge_scope.py` | synthetic |
| Remote selection fails closed before local initialisation | `test_remote_selection_fails_closed_without_affecting_other_backend`, `test_cli_remote_failure_precedes_local_initialization` | `test_storage.py` | synthetic |
| Local backends keep their original semantics | `test_local_memory_backend_preserves_registry_semantics`, `test_local_skills_backend_preserves_content_and_usage`, `test_cli_default_uses_existing_persona_files` | `test_storage.py` | synthetic |

## 2. Transport and client (`transport.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Origin, path joining, separate query, role-scoped Bearer | `test_origin_path_query_and_role_scoped_auth` | `test_litellm_transport.py` | synthetic |
| Path/header injection rejected before any socket work | `test_rejects_invalid_paths_and_header_injection_before_network` | same | synthetic |
| IPv6 origin gets its default port | `test_ipv6_origin_uses_default_port_when_omitted` | same | synthetic |
| Missing credential fails; resolution is lazy per attempt | `test_missing_config_fails_and_resolution_is_lazy_per_attempt` | same | synthetic |
| Redirects are not followed and produce no second request | `test_redirect_never_makes_second_request` | same | synthetic |
| Error shape: kind, status, error type, redaction | `test_http_status_and_error_metadata_are_distinct` | same | synthetic |
| Retry/backoff and Retry-After (seconds and HTTP date) | `test_retry_backoff_and_retry_after_seconds_and_date` | same | synthetic |
| Retry-After beyond the wait budget is not retried early | `test_retry_after_beyond_wait_budget_is_not_retried_early` | same | synthetic |
| No retry on 4xx, unmarked mutations or uploads | `test_no_retry_on_other_4xx_or_on_unmarked_mutations_or_upload` | same | synthetic |
| Connection failures retry; TLS failures do not | `test_failed_connection_retries_and_tls_failure_does_not` | same | synthetic |
| TLS trust: platform store, `CERT_REQUIRED`, hostname check, ALPN http/1.1, no pinning, no SSLKEYLOGFILE | `test_https_uses_the_platform_trust_store_without_pinning_or_keylog` | same | synthetic |
| Connect timeout is bounded separately from the read timeout | `test_connect_phase_uses_connect_timeout_and_is_bounded` | same | synthetic |
| Read timeout is typed and retried | `test_read_timeout_is_structured_and_retried` | same | synthetic |
| Protocol, truncation, oversize and JSON parse errors are distinct | `test_json_protocol_truncation_size_and_parse_errors` | same | synthetic |
| Stream cap and early close | `test_stream_has_a_distinct_cap_and_can_close_early` | same | synthetic |
| A stream never replays after exposing body bytes | `test_stream_never_replays_after_exposing_body_bytes` | same | synthetic |
| Keep-alive reuse and explicit close | `test_keep_alive_reuses_socket_and_close_opens_a_new_one` | same | synthetic |
| Parallel JSON requests share one serialized connection | `test_parallel_json_requests_share_a_connection` | same | synthetic |
| Logs/errors never expose key, body, headers, query or dynamic path | `test_logs_and_errors_never_expose_key_body_headers_query_or_dynamic_path` | same | synthetic |
| Numbered pagination stops at the empty page and keeps the query | `test_numbered_pagination_stops_at_empty_page_and_preserves_query` | same | synthetic |
| Offset pagination honours `next_offset`, empty page, `null` | `test_offset_pagination_honors_next_offset_and_stops_on_empty_or_none` | same | synthetic |
| Pagination cannot loop or silently truncate | `test_pagination_never_loops_and_does_not_silently_truncate` | same | synthetic |
| Pagination rejects bad bounds, controls and shapes | `test_pagination_rejects_bad_bounds_controls_and_shape` | same | synthetic |
| `read_cache` never hides an offline error | `test_read_cache_mode_does_not_hide_offline_error` | same | synthetic |
| Whole-request deadline is typed `DEADLINE` and never retried (`efficiency.md`) | `test_slow_stream_hits_the_deadline_without_retrying`, `test_deadline_stops_a_retry_that_cannot_finish` | `test_efficiency.py` | synthetic |

## 3. Memory API (`memory.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| CRUD roundtrip, derived keys, byte length, exact metadata | `test_roundtrip_keys_and_diff_save` | `test_litellm_memory.py` | synthetic |
| Immutable text/type/topics and unknown fields survive a diff `save` | `test_roundtrip_keys_and_diff_save` | same | synthetic |
| Retain-only mutation: incompatible text update conflicts | `test_roundtrip_keys_and_diff_save` (immutable field case) | same | synthetic |
| A04 never issues PUT/PATCH; mutations are POST events | `test_roundtrip_keys_and_diff_save`, `test_retention_scoring_and_eviction_write_remote_events` | same | synthetic |
| Pagination, scope filtering, dedupe, poisoned rows | `test_paginated_scope_filtering_and_deduplication` | same | synthetic |
| Persona/project namespaces follow the identity mapping | `test_namespaces_follow_identity_mapping` | same | synthetic |
| Team scope: everyone reads, only the owner mutates | `test_team_reads_same_team_and_only_owner_mutates` | same | synthetic |
| POST 409 requires an authorized canonical read-back | `test_post_conflict_requires_authorized_canonical_readback` | same | synthetic |
| Reinforcement replay, stale field heads, explicit remove | `test_reinforcement_replay_stale_fields_and_explicit_remove` | same | synthetic |
| Concurrent updates: disjoint heads merge, incompatible heads conflict | `test_concurrent_event_heads_merge_or_conflict` | same | synthetic |
| HTTP errors stay distinct and redacted | `test_http_errors_remain_distinct_and_redacted` | same | synthetic |
| 429 retry bounds, no offline fallback into memory | `test_429_retry_bounds_and_no_offline_fallback` | same | synthetic |
| CLI uses the project scope without local initialisation | `test_cli_uses_project_scope_without_local_initialization` | same | synthetic |
| Retention scoring/eviction writes back through immutable events | `test_retention_scoring_and_eviction_write_remote_events` | same | synthetic |
| Retention math itself (age, reinforcement, tiers, grace) | `test_score_decreases_with_age`, `test_reinforcement_boosts_score`, `test_tier_boundaries`, `test_score_all_writes_back`, `test_eviction_respects_grace`, `test_curve_points_ascending_and_bounded` | `test_retention.py` | synthetic |
| Offline journal, ack, compaction, limits, replay ordering (`migration.md`) | 14 tests, e.g. `test_queue_persists_across_processes_and_replays_exact_events_in_order`, `test_queue_limits_fail_visibly_and_keep_pending_entries`, `test_interrupted_append_is_repaired_without_dropping_entries` | `test_memory_operations.py` | synthetic |
| Journal format: limits and incomplete append | `test_journal_limits_and_incomplete_append`, `test_transient_head_preserves_fifo_across_flushes` | `test_memory_queue.py` | synthetic |
| Import/export: dry-run, resume, conflict, no deletion, no clobber | `test_dry_run_import_resume_and_no_remote_deletion`, `test_import_conflict_and_malformed_rows_do_not_overwrite`, `test_export_roundtrip_and_no_clobber` | `test_memory_operations.py` | synthetic |
| Flush never redirects scope or overwrites newer causal heads | `test_queue_never_redirects_scope_or_overwrites_newer_causal_heads` | same | synthetic |
| Permanent rejection is not repeated; expired entries are acked | `test_flush_does_not_repeat_permanent_rejection`, `test_expired_entries_are_acknowledged_without_replay` | same | synthetic |

## 4. Recall and composition (`recall.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Ordering, status/visibility filtering, dedupe by ID | `test_live_recall_orders_filters_and_deduplicates` | `test_recall.py` | synthetic |
| Team-global preferences are owner-only | `test_team_global_preferences_are_owner_only` | same | synthetic |
| Snapshot cache keyed by project, credential and global mapping | `test_snapshot_isolates_project_credential_and_global_mapping` | same | synthetic |
| Sanitisation, char/token budgets, pinned fence | `test_sanitization_and_hard_budgets` | same | synthetic |
| Failure/expiry/policy matrix, no partial publish | `test_snapshot_failures_expiry_and_policy` | same | synthetic |
| Hard page limit | `test_recall_stops_at_hard_page_limit` | same | synthetic |
| A write invalidates a concurrent generation | `test_cross_process_generation_prevents_publishing_after_a_write` | same | synthetic |
| Local composition ranking, budgets, header format | `test_relevance_jaccard`, `test_compose_empty_minimal`, `test_pinned_always_included_over_budget`, `test_ranking_by_relevance_times_retention`, `test_no_context_falls_back_to_retention`, `test_format_header_exact` | `test_composer.py` | synthetic |
| Shared sanitizer strips paths, URLs and secrets | `test_shared_sanitizer_removes_paths_urls_and_secrets` | `test_efficiency.py` | synthetic |
| V2 recall: once per section, compaction boundary, stale never published | 5 tests including `recall injects exactly once per session section and strips carried local instructions`, `compaction during recall cannot publish an older result into the new section`, `a replayed compaction after restart cannot inject a second recall block` | `plugin/test_recall.mjs` | synthetic |

## 5. Learning lifecycle (`learning-lifecycle.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Policy: one-off → memory, threshold/decision → skill, existing → patch | `test_policy_one_off_is_memory`, `test_policy_threshold_creates_skill`, `test_policy_existing_skill_is_patched` | `test_learning_lifecycle.py` | synthetic |
| Local mode unchanged, ignores the evidence flag | `test_local_skill_create_is_unchanged`, `test_local_skill_create_ignores_evidence_flag` | same | synthetic |
| litellm mode requires evidence and rejects one-off promotion | `test_litellm_skill_create_requires_evidence`, `test_litellm_one_off_skill_is_rejected_as_memory` | same | synthetic |
| Promotion cap per review | `test_litellm_promotion_caps_skills_per_run`, `test_local_promotion_is_uncapped` | same | synthetic |
| Local escalation writes `AGENTS.md`; litellm escalates as a proposal only | `test_local_escalation_writes_agents_md`, `test_litellm_escalation_is_proposal_only` | same | synthetic |
| Unconfigured litellm never writes locally | `test_unconfigured_litellm_memory_never_writes_locally`, `test_unconfigured_litellm_skills_never_write_locally` | same | synthetic |
| Decisions are advisory and never change the deterministic gate (`decisions.md`) | `test_advisory_cannot_change_the_deterministic_gate`, `test_append_decision_has_no_model_calls` | same + `test_litellm_decisions_integration.py` | synthetic |
| Decisions fallback matrix | `test_disabled_records_only_the_deterministic_decision`, `test_local_mode_never_calls_decisions`, `test_http_failures_fall_back_to_the_deterministic_decision`, `test_timeout_falls_back_to_the_deterministic_decision`, `test_not_configured_falls_back_without_a_request`, `test_outside_the_borderline_no_advisory_is_requested` | `test_litellm_decisions_integration.py` | synthetic |

## 6. Decisions client (`decisions.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Disabled/not configured never send a request | `test_disabled_makes_no_request`, `test_not_configured_is_explicit_and_makes_no_request` | `test_litellm_decisions.py` | synthetic |
| Choice/score answers, predicate and refusal typing | `test_choice_score_answers_and_inference_auth`, `test_predicate_and_refusal_are_typed` | same | synthetic |
| Base URL override and separate inference key | `test_decisions_base_url_can_override_the_proxy_origin`, `test_separate_inference_key_reference_is_used` | same | synthetic |
| Response validation | `test_invalid_response_is_an_error`, `test_systemone_invalid_answer_is_an_error` | same | synthetic |
| Request limits enforced before the call | `test_request_limits_reject_before_the_call` | same | synthetic |
| System One roundtrip | `test_systemone_round_trip` | same | synthetic |
| Retry, exhaustion and timeout | `test_retry_429_then_success`, `test_5xx_exhaustion_is_a_transport_error`, `test_timeout_is_a_transport_error` | same | synthetic |
| Daily/per-run budgets, shared run key, UTC rollover, corrupt state | `test_daily_and_per_run_budgets`, `test_shared_run_key_caps_calls_across_clients`, `test_daily_budget_rolls_over_with_the_utc_date`, `test_corrupt_budget_state_fails_closed` | same | synthetic |
| Logs exclude input, answers and credentials | `test_logs_exclude_input_answers_and_credentials` | same | synthetic |
| Review need stays advisory | `test_review_need_is_advisory_only` | same | synthetic |

## 7. Skills Hub client (`skills-hub.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Catalog pagination uses the hub cursor, never `/v1/skills` | `test_list_skills_walks_its_own_cursor_and_never_uses_the_v1_prefix` | `test_litellm_skills.py` | synthetic |
| Submissions paginate by offset + page length | `test_list_submissions_uses_offset_plus_page_length_not_next_offset` | same | synthetic |
| Duplicate submission IDs are a protocol error | `test_duplicate_submission_ids_are_a_protocol_error` | same | synthetic |
| Upload builds a deterministic archive | `test_upload_builds_a_deterministic_markdown_archive` | same | synthetic |
| Create → pending review leaves local authoring untouched | `test_pending_create_keeps_local_authoring_and_install_roots_untouched` | same | synthetic |
| Create collision is `FileExistsError` | `test_create_collision_is_a_file_exists_error` | same | synthetic |
| Update sends the read revision; 409 never overwrites | `test_replace_sends_the_read_revision_and_a_conflict_never_overwrites` | same | synthetic |
| Read and missing skill | `test_read_and_missing_skill` | same | synthetic |
| Versions paginate; version archives match their ETag | `test_versions_paginate_and_archives_match_their_etag` | same | synthetic |
| Version pagination guards: repeats, empty pages, bad shape | `test_version_pagination_guards_repeats_empty_pages_and_bad_shapes` | same | synthetic |
| Downloads listing and non-UTF-8 content are typed | `test_downloads_and_invalid_utf8_content_are_typed` | same | synthetic |
| A digest-less archive ETag fails closed | `test_archive_without_a_digest_etag_fails_closed` | same | synthetic |
| Submission edit/archive replacement bind the exact revision | `test_submission_edits_and_archive_replacement_bind_the_revision` | same | synthetic |
| Multipart fields reject header injection before sending | `test_multipart_fields_reject_header_injection_before_sending` | same | synthetic |
| Download by digest verifies ETag and validates the archive | `test_download_with_a_digest_filter_and_archive_validation` | same | synthetic |
| Archive is local-only and never calls an admin route | `test_archive_is_local_only_and_never_calls_an_admin_route` | same | synthetic |
| Manual/foreign skills are never published or replaced | `test_manual_skills_are_never_published_or_replaced` | same | synthetic |
| Admin routes refused without the isolated flag | `test_admin_routes_are_refused_without_the_isolated_flag` | same | synthetic |
| Approval/withdraw/edit/reject/restore bind the exact revision | `test_admin_approval_sends_the_exact_reviewed_revision`, `test_withdraw_sends_the_revision_and_stale_revisions_conflict`, `test_metadata_edit_is_revision_checked`, `test_admin_reject_records_the_reason_and_exact_revision`, `test_admin_restore_binds_the_exact_base_and_version` | same | synthetic |
| GET retries 429, uploads do not | `test_get_retries_429_but_an_upload_does_not` | same | synthetic |
| Errors never log the key or a skill name | `test_errors_never_log_the_key_or_a_skill_name` | same | synthetic |
| CLI remote create reports review and writes no local skill | `test_cli_remote_create_reports_review_and_writes_no_local_skill` | same | synthetic |

## 8. Archives and quarantine (`skills-hub.md`, `approver.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Projection keeps body and supported frontmatter | `test_projection_keeps_the_body_and_the_supported_frontmatter` | `test_skill_manifest.py` | synthetic |
| Projection without `verify` is still deterministic | `test_projection_without_verify_is_still_deterministic` | same | synthetic |
| Unpublished frontmatter, name mismatch, long description rejected | `test_projection_rejects_unpublished_frontmatter`, `test_projection_rejects_a_mismatched_expected_name_and_long_description` | same | synthetic |
| Archive reproducible, root manifest only | `test_archive_is_reproducible_and_contains_only_the_root_manifest` | same | synthetic |
| Supporting files accepted; managed installs keep only the manifest | `test_extract_accepts_supporting_files_but_managed_installs_do_not` | same | synthetic |
| Traversal, absolute path, backslash, drive letter, `//` rejected | `test_extract_rejects_unsafe_or_oversized_archives` | same | synthetic |
| Root `SKILL.md` required (empty, nested-only, directory-only) | `test_extract_requires_a_root_manifest` | same | synthetic |
| Declared unpacked size above 50 MiB rejected before decompression | `test_extract_rejects_a_declared_unpacked_size_above_fifty_mebibytes` | same | synthetic |
| Symlink, encryption and entry-count limits | `test_extract_rejects_symlinks_encryption_and_too_many_entries` | same | synthetic |
| Compressed archive above 10 MiB rejected before parsing | `test_extract_rejects_more_than_ten_mebibytes_before_parsing` | same | synthetic |
| Approver catalog: clean content, static findings, risky verify not executed, policy paths | `test_clean_skill_is_publishable`, `test_content_findings_are_static_and_detected`, `test_risky_verify_command_is_flagged_but_not_executed`, `test_benign_verify_command_is_accepted`, `test_policy_file_path_is_flagged`, `test_findings_never_repeat_reviewed_content` | `approver/tests/test_catalog.py` | synthetic |
| Approver manifest: frontmatter forms, unknown/duplicate fields, binaries, symlink, unsafe paths, policy/executable extras, compression ratio, entry count, oversize, missing/extra entries, duplicate names | 13 tests in `test_manifest.py` | `approver/tests/` | synthetic |
| Quarantine: unsafe archives rejected without publishing; missing archive rejected; foreign/manual base and stale base held | `test_unsafe_archives_are_rejected_without_publishing`, `test_missing_archive_is_rejected`, `test_foreign_or_manual_base_is_held`, `test_stale_base_is_held` | `approver/tests/test_service.py` | synthetic |
| Approval boundaries: exact revision, allowlist skip, stale conflict, unconfirmed/missing approve response | `test_valid_markdown_is_approved_at_the_exact_revision`, `test_non_allowlisted_submission_is_skipped_without_mutation`, `test_stale_approval_conflict_never_publishes`, `test_unconfirmed_approve_response_is_an_error`, `test_missing_skill_in_approve_response_is_verified_with_submitter`, `test_unverifiable_approved_skill_is_an_error` | same | synthetic |
| Idempotence, digest cache, bounded concurrency, dry run | `test_repeated_run_is_idempotent`, `test_digest_cache_avoids_a_second_review`, `test_concurrency_is_bounded`, `test_dry_run_makes_no_mutation_or_state` | same | synthetic |
| Approver config: redaction, unsafe origins, loopback, admin namespace, distinct refs, bounded overrides, default-empty allowlist, corrupt state, advisor off | 12 tests in `test_config.py` | `approver/tests/` | synthetic |
| Approver CLI: config check without credentials, sanitized summary, offline review exit code, exact restore base, allowlist scope | `approver/tests/test_cli.py` (5 tests) | `approver/tests/` | synthetic |
| Approver logs contain no content or credentials | `test_logs_contain_no_content_or_credentials` | `approver/tests/test_service.py` | synthetic |

## 9. Skill sync and rollback (`skill-sync.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| First install + discovery link | `test_first_download_installs_and_links` | `test_skill_sync.py` | synthetic |
| No-op when digest, version and revision match (no download) | `test_unchanged_run_is_a_noop_without_download` | same | synthetic |
| Catalog fallback to skill detail for a missing digest | `test_detail_metadata_supplies_missing_list_digest` | same | synthetic |
| Content change with unchanged metadata updates | `test_unchanged_metadata_with_changed_content_digest_updates` | same | synthetic |
| New revision with identical content is metadata-only | `test_new_revision_with_same_content_is_metadata_only` | same | synthetic |
| Digest mismatch / malformed catalog digest / bad ETag fail closed | `test_digest_mismatch_fails_closed_and_keeps_last_good`, `test_malformed_catalog_digest_is_rejected_without_download`, `test_etag_mismatch_fails_closed` | same | synthetic |
| ETag change with matching body still updates | `test_etag_change_with_matching_body_updates` | same | synthetic |
| Atomic swap: broken update and rename failure restore the previous install | `test_broken_update_keeps_last_good`, `test_rename_failure_restores_previous_install` | same | synthetic |
| Archived skill is deactivated, last good preserved | `test_archived_skill_is_deactivated_with_last_good` | same | synthetic |
| Manual and foreign skills are never replaced; discovery shadowing blocks install | `test_manual_skill_is_never_overwritten`, `test_foreign_discovery_entry_blocks_install` | same | synthetic |
| Archive traversal/symlink rejected before any write | `test_archive_path_traversal_is_rejected_before_write`, `test_archive_symlink_entry_is_rejected` | same | synthetic |
| Manifest size limit | `test_manifest_size_limit_is_rejected` | same | synthetic |
| Pagination installs every authorized skill | `test_pagination_installs_every_authorized_skill` | same | synthetic |
| Rate limit, offline flag, unreachable hub keep last good | `test_rate_limit_is_transient_and_keeps_last_good`, `test_offline_flag_uses_last_good_without_contact`, `test_unreachable_hub_keeps_last_good` | same | synthetic |
| Project allowlist and `--allow` persistence | `test_project_scope_is_enforced_by_the_allowlist`, `test_allow_flag_persists_project_assignment` | same | synthetic |
| Dry run writes nothing | `test_dry_run_writes_nothing` | same | synthetic |
| Legacy sync must be stopped; local backend refused | `test_legacy_sync_must_be_stopped`, `test_local_backend_is_refused` | same | synthetic |
| Lock prevents parallel runs | `test_lock_prevents_parallel_runs` | same | synthetic |
| No admin routes, no secret in output | `test_no_admin_routes_and_no_secret_in_output` | same | synthetic |
| Missing local copy is reinstalled | `test_missing_local_copy_is_reinstalled` | same | synthetic |

## 10. V2 lifecycle plugin (`v2-lifecycle.md`)

| Requirement | Test | File | Status |
| --- | --- | --- | --- |
| Both `session.created` shapes normalise to one info | `createdInfo normalises the native and V1-compat session.created shapes` | `plugin/test_v2_lifecycle.mjs` | synthetic |
| Children fold into the root and never trigger a review | `child turns are bundled into the root session and never trigger their own review`, `lead bundling covers nested subsessions` | same | synthetic |
| Dangling `parentID` is not invented into a hierarchy | `a dangling parentID is not invented into a hierarchy` | same | synthetic |
| Worktree sessions are separate units | `worktree sessions stay separate review units` | same | synthetic |
| Dedupe: inbox item and slice reviewed once | `duplicate delivery of the same inbox item and the same slice is reviewed once` | same | synthetic |
| Compaction opens a new section; replay ignored | `compaction opens a new section; replayed sequences are ignored`, `the same content may be reviewed again only in a new section` | same | synthetic |
| Restart does not re-review a slice | `a restarted service does not review the same slice again` | same | synthetic |
| `session.deleted` forgets buffered state and checkpoint entry | `session.deleted forgets buffered state and its checkpoint entry` | same | synthetic |
| Abort semantics: user/system vs inactivity | `user/system aborts do not review; inactivity does` | same | synthetic |
| Reviewer/curator exclusion, late promotion | `reviewer and curator sessions are excluded, including their children`, `a session that becomes a reviewer later is cleared` | same | synthetic |
| Parallel buffers stay independent | `parallel sessions keep independent buffers and one is never reviewed twice` | same | synthetic |
| Lead with a running child waits | `a lead with a running child is not reviewed until the child settles` | same | synthetic |
| Threshold counts root user messages only | `threshold triggers count root user messages only` | same | synthetic |
| Fork does not re-review copied history | `a forked session does not re-review the copied history before compaction` | same | synthetic |
| LRU eviction keeps a lead over its child | `LRU eviction keeps a lead over its child` | same | synthetic |
| Turn before `session.created` is folded in later | `a turn that arrives before session.created is folded into the root later` | same | synthetic |
| Mid-stream first sighting opens a recall section | `compaction for a session first seen mid-stream still opens a recall section` | same | synthetic |
| Slice hash is stable and content-sensitive | `sliceHash is stable and content-sensitive` | same | synthetic |
| Byte ceiling caps the buffer and keeps the newest turn | `A14 byte ceiling caps the buffered conversation and keeps the newest turn`, `A14 byte ceiling still bounds one oversized message` | same | synthetic |
| Curator trigger: interval, cooldown, state, spawn, single-flight, gate reclaim | 60 checks in `plugin/test_curator_trigger.mjs` (sections A–G) | `plugin/test_curator_trigger.mjs` | synthetic |
| Review ledger, per-location cap, slot claim, truncation footer, sanitized audit, subscription filter (`efficiency.md`) | checks in the same file, e.g. `same location hits the per-location daily cap`, `ledger contains no conversation text`, `second parallel review is paused`, `truncated review keeps the action footer`, `subscription excludes unrelated event types` | same | synthetic |

## 11. Live/staging (skipped by default)

`skills/autolearn/scripts/test_litellm_live_staging.py` contains one always-on
deterministic test of the gate plus three live cases. **None of the live cases were
executed for A15.**

| Requirement | Test | Gate | Status |
| --- | --- | --- | --- |
| Gate refuses production, unconfirmed and non-HTTPS targets | `test_staging_gate_refuses_production_and_unconfirmed_targets` | always runs | synthetic |
| Identity/scoping via `/key/info` on a real proxy | `test_live_identity_is_scoped_to_a_user_or_team` | `AUTOLEARN_LITELLM_STAGING=1`, `…_BASE_URL`, `…_CONFIRM`, `…_KEY_REF=env:NAME` | live-open (skipped) |
| Memory CRUD against a real proxy | `test_live_memory_crud_roundtrip_in_the_confirmed_scope` | same gate | live-open (skipped) |
| Skills catalog and archive digest/ETag | `test_live_skills_catalog_and_archive_are_read_only` | same gate | live-open (skipped) |

The gate refuses a target whose hostname contains `prod`, `production` or `live`,
requires an HTTPS origin (HTTP only for loopback), the exact confirmed hostname and an
`env:`-backed key reference, so a test run cannot reach production by accident.

## Gaps closed by A15

| Gap | Test added |
| --- | --- |
| TLS trust was only exercised through a patched `SSLError`; no assertion that verification is on, hostname checking is on, ALPN is `http/1.1`, CA set equals the platform default and no keylog/pinning hook exists | `test_https_uses_the_platform_trust_store_without_pinning_or_keylog` (transport) |
| Retention scoring/eviction was only tested against the local registry, never against the remote immutable-event backend | `test_retention_scoring_and_eviction_write_remote_events` (memory) |
| Total declared unpacked size was unbounded in tests (ZIP bomb across entries) | `test_extract_rejects_a_declared_unpacked_size_above_fifty_mebibytes` |
| Drive-letter and `//` member paths, empty archive, nested-only manifest untested | `test_extract_rejects_unsafe_or_oversized_archives`, `test_extract_requires_a_root_manifest` |
| Submission edit and archive replacement (revision binding, stale conflict) untested; `downloads()`, non-UTF-8 content, digest-less ETag, version cursor repeats untested; a fixture bug made plain submission edits raise `IndexError` | `test_submission_edits_and_archive_replacement_bind_the_revision`, `test_downloads_and_invalid_utf8_content_are_typed`, `test_archive_without_a_digest_etag_fails_closed`, `test_version_pagination_guards_repeats_empty_pages_and_bad_shapes` |
| Multipart field injection (CRLF in version/timestamp) untested | `test_multipart_fields_reject_header_injection_before_sending` |
| `session.deleted` buffer/checkpoint cleanup had no test | `session.deleted forgets buffered state and its checkpoint entry` |
| No env-gated, fail-closed live contract module existed | `test_litellm_live_staging.py` |

## Deliberately not testable locally (live-only)

These require a deployed instance, real credentials or account state. They are not
claimed as verified anywhere in the A01–A15 docs.

1. Whether the deployed LiteLLM release actually returns the documented shapes for
   `/v1/memory`, `/skill-hub/*`, `/v1/decisions` and `/v1/systemone` (source-pin only).
2. Real `GET /key/info` scoping for a restricted virtual key: `user_id`/`team_id`
   presence, model allowlist and route grants.
3. Real `429`/`503` behaviour of the proxy's limiter and database layer, and actual
   `Retry-After` values.
4. Real TLS chain of the deployment (private CA, hostname, proxy in front).
5. Real archive bytes produced by the hub (`/archive?digest=…`), the hub's own ETag
   semantics and its size accounting.
6. Real approval/restore effects in the hub, including whether a rejected submission
   stays quarantined and whether the admin surface is reachable with the approver key.
7. Concurrency of two writers against the same record in a real deployment
   (409 semantics under the proxy, not under the fake).
8. V2 harness behaviour under a real OpenCode 2.4.2 runtime with a live session tree
   (plugin tests replay recorded event shapes).
9. Deadline, slot and day-boundary behaviour under real load and a real clock.
10. Legacy encrypted sync end-to-end (the 6 `bun`-dependent errors are unrelated to A15
    and remain pre-existing).

## Open risks

- All numbers above come from synthetic fakes that were built from the pinned source,
  not from captured live payloads; a diverging deployment would not be caught.
- `test_sync_e2e.py` cannot run here (no `bun`); it stays as 6 collection-time errors.
- The staging module depends on an operator to provide a non-production target; without
  authorization it stays skipped and provides no signal.
- Retention scoring on the remote backend is covered for scoring/eviction only; the
  proxy-side ordering of the returned collection is still assumed.
- The V2 plugin tests model compaction and restart with recorded shapes; timing races in
  the real harness remain unproven.

## A16 handoff

1. Document the environment contract of the staging gate (variables, refusal rules) next
   to the deployment instructions, so an operator can enable it deliberately.
2. Decide whether a restricted staging instance is provisioned; if yes, run the three
   live cases and record the executed output, converting the corresponding matrix rows
   from `live-open` to `synthetic + live`.
3. Record the `bun` dependency for `test_sync_e2e.py` in the verification section (still
   not installed by design).
4. Keep the A14 open items (staging deadline/slot/day-boundary, tokenizer comparison,
   V1/pi flat-config adapters) visible; A15 did not change production code and therefore
   could not test them.
5. Re-state in the deployment docs that every LiteLLM claim in this matrix is
   source-pinned and synthetic, not production-verified.
