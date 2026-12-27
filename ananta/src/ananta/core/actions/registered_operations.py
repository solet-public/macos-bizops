"""The finite selections of operations that run through a registered owner."""

from typing import Final

from ananta.core.state.registered_job_operations import THINKING_REGISTERED_OPERATIONS

# Raw delivery envelopes must stay byte-identical to their producer's result.
# Keep the bridge literals byte-identical to
# agent_messaging_plugin.process_submission.DELIVER_RESULT_PROCESS_KEY and
# DELIVER_ERROR_PROCESS_KEY; the completion literal matches
# job_completion_route.COMPLETION_DELIVERY_PROCESS_KEY. The opaque-relay smoke
# detects drift; core must not import a plugin for a runtime cross-check.
OPAQUE_RELAY_PROCESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "plugin::agent_messaging_plugin::deliver_result",
        "plugin::agent_messaging_plugin::deliver_error",
        "plugin::agent_messaging_plugin::deliver_job_completion",
    }
)

# Actual operation names, never an ``is_async`` policy.
# ``get_job`` is absent on purpose: a bounded point read.
REGISTERED_JOB_OPERATIONS: Final[dict[str, frozenset[str]]] = {
    "thinking_service": THINKING_REGISTERED_OPERATIONS,
    "blob_storage_service": frozenset({"retrieve_blob_by_name", "store_blob", "store_blob_from_file"}),
    "context_service": frozenset({"assemble_agent_context"}),
    "discovery_service": frozenset({"get_service_health", "query_process_registry", "execute_embeddings_search"}),
    "embedding_service": frozenset({"generate_embeddings"}),
    "flow_service": frozenset({"archive_closed_action_history", "prune_archived_action_history"}),
    "inference_service": frozenset({"qualify", "process_error", "process_results"}),
    "memory_service": frozenset(
        {
            "audit_pinned_notes",
            "cleanup_orphaned_vectors",
            "consolidate",
            "consolidate_cron",
            "delete_memories_by_ids",
            "delete_memories_by_tag",
            "ensure_schedules",
            "forget",
            "get_memories_by_tag",
            "get_recent_memory",
            "get_recent_memory_structured",
            "import_memories",
            "ingest_session",
            "learn",
            "list_memories",
            "list_memorizing",
            "memorize",
            "memorize_by_tag",
            "memory_stats",
            "populate_memory_vectors",
            "process_memorization_queue",
            "process_memorization_queue_cron",
            "purge_memories",
            "recall",
            "recompute_strengths",
            "recompute_strengths_cron",
            "reindex_orphaned_vectors",
            "remember",
            "review_blocked_intents",
            "store_compaction_summary",
        }
    ),
    "job_service": frozenset({"get_latest_job", "list_unreached_job_completions", "detect_unresolved_completion_tokens", "sweep_stale_jobs"}),
    "knowledge_service": frozenset({"archive_file", "browse", "create_file", "delete_file", "edit_file", "ingest", "install", "purge_orphaned_chunks", "read_file", "refresh_plugin_process", "refresh_plugin_processes", "search", "search_planning_references", "test_retrieval", "uninstall", "update"}),
    "plugin_schema_service": frozenset({"install_plugin_schema", "update_plugin_schema", "uninstall_plugin_schema", "purge_plugin_schema", "get_installed_schema"}),
    "quality_service": frozenset(
        {
            "clear_smoke_proof",
            "correct_smoke_proof",
            "get_smoke_proof",
            "get_smoke_proof_history",
            "list_gates",
            "list_smoke_proofs",
            "predict_gate_smokes_merge",
            "reinstate_smoke_proof",
            "retire_smoke_proof",
            "run_gate",
            "run_selected_smokes",
            "run_test",
            "select_smokes",
            "verify_hash_manifest",
        }
    ),
    "repo_service": frozenset({"git_diff", "git_status", "list_files", "propose_patch", "read_file", "search"}),
    "lifecycle_management_service": frozenset({"apply_manifest", "install_plugin_from_path", "list_available_plugins", "reload_plugin_config", "reload_python_module", "set_plugin_enabled", "set_plugin_priority", "start_service_via_interface", "stop_service", "update_platform_config"}),
    "state_service": frozenset({"count", "delete_records", "execute_sql", "read_state", "write_state"}),
    # ``exists`` and ``export_encrypted`` stay synchronous.
    "vault_service": frozenset(
        {
            "delete",
            "ensure_encryption_keypair",
            "get_public_key",
            "import_encrypted",
            "list",
            "oauth_client_list",
            "qualify_keychain",
            "qualify_round_trip",
            "rename",
            "status",
            "store_from_env",
            "store_from_file",
            "store_from_keychain",
            "store_from_kv_file",
            "store_random",
            "unlock",
            "vault_create_recovery",
            "vault_rotate_passphrase",
        }
    ),
    "vector_service": frozenset({"delete_vectors", "get_namespace_stats", "search_similar", "store_vectors"}),
    "session_ledger_service": frozenset(
        {
            "census",
            "corpus_counts",
            "delete_old_conversations",
            "event_embedding_coverage",
            "ingest_raw_chunk",
            "list_active_sessions",
            "list_canonical_contributors",
            "list_sessions",
            "list_sources",
            "search_event_content",
            "search_sessions",
            "session_usage_totals",
            "poll_source",
            "backfill_event_external_ids",
            "backfill_event_source_denormalization",
            "backfill_export_blob_identity",
            "reclaim_orphan_event_text_blobs",
            "backfill_first_last_event_at_repair",
            "backfill_orphan_running_batches_for_source",
            "backfill_session_source_kinds",
            "backfill_session_summary_states",
            "backfill_summary_embedding_vector_ids",
            "get_event_embedding_exclusions",
            "set_event_embedding_exclusions",
            "embed_missing_event_content",
            "ensure_periodic_embed_schedule",
            "ensure_periodic_poll_schedule",
            "ensure_periodic_summarize_schedule",
            "lift_canonical_pointer_for_duplicate_sessions",
            "lift_codex_stage1_summaries",
            "push_session_summary_chunk",
            "qualify_selected_sources",
            "register_source",
            "reset_ingest_state",
            "reset_source_cursor",
            "retire_duplicate_source",
        }
    ),
}
REGISTERED_OWNER_ALIASES: Final[dict[str, frozenset[str]]] = {
    "scheduling_service": frozenset({"get_schedules_by_tag", "list_schedules", "execute_in_seconds", "get_schedule_binding_history", "recover_scheduled_action"}),
    "local_self_deployment_service": frozenset({"attest_runtime_code", "complete_swap", "cutover_release", "install_autostart", "rollback_release", "status_autostart", "swap_rollback", "swap_status", "uninstall_autostart"}),
    "self_deployment_service": frozenset({"restart_with_manifest", "stop_self"}),
}
DEFERRED_SCHEDULER_OPERATIONS: Final = frozenset({"execute_in_seconds", "get_schedule_binding_history", "recover_scheduled_action"})
REGISTERED_WORKER_LANES: Final = {
    ("knowledge_service", "search"): "search",
    ("knowledge_service", "search_planning_references"): "search",
}


def deferred_registered_action(provider_type: str, provider: str, method_name: str) -> bool:
    if provider_type == "service_interface" and provider in {"knowledge_service", "quality_service", "repo_service", "plugin_schema_service", "vault_service"}:
        return method_name in REGISTERED_JOB_OPERATIONS[provider]
    return method_name in DEFERRED_SCHEDULER_OPERATIONS and (provider_type, provider) in {("plugin", "default_scheduling_plugin"), ("service_interface", "scheduling_service")}
