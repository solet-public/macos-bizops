from ananta.config.core_schema_actions import ActionSchemas
from ananta.config.core_schema_conversations import ConversationSchemas
from ananta.config.core_schema_jobs import JobSchemas
from ananta.config.core_schema_processes import ProcessSchemas
from ananta.config.core_schema_records import RecordSchemas
from ananta.types.schema_types import SchemaDefinition


class CoreSchemaDefinitions(JobSchemas, ProcessSchemas, ConversationSchemas, ActionSchemas, RecordSchemas):
    @staticmethod
    def get_all_core_schemas() -> list[SchemaDefinition]:
        # Deferred imports to avoid circular imports with ananta.services / ananta.llm
        from ananta.llm.session_ledger.schema import (
            get_session_ledger_schema,
            get_session_ledger_summary_embeddings_schema,
        )
        from ananta.services.context_management.schema import ContextManagementSchemas
        from ananta.services.inference_service.completion_request_schema import (
            get_inference_completion_request_schema,
        )
        from ananta.services.inference_service.schema import (
            get_inference_deferred_vertex_schema,
        )
        from ananta.services.lifecycle_management_service.deployment_record_schema import (
            get_deployment_record_schema,
        )

        return [
            CoreSchemaDefinitions.get_schema_registry_schema(),  # MUST be first - other schemas depend on it
            CoreSchemaDefinitions.get_job_schema(),
            CoreSchemaDefinitions.get_job_payload_schema(),
            CoreSchemaDefinitions.get_asynchronous_jobs_schema(),
            CoreSchemaDefinitions.get_process_registry_schema(),
            CoreSchemaDefinitions.get_key_value_store_schema(),
            CoreSchemaDefinitions.get_logs_schema(),
            CoreSchemaDefinitions.get_sessions_schema(),
            CoreSchemaDefinitions.get_flows_schema(),
            CoreSchemaDefinitions.get_flow_tokens_schema(),
            CoreSchemaDefinitions.get_action_events_schema(),
            CoreSchemaDefinitions.get_action_results_schema(),
            CoreSchemaDefinitions.get_result_processing_violations_schema(),
            CoreSchemaDefinitions.get_orchestrator_state_schema(),
            CoreSchemaDefinitions.get_workflow_patterns_schema(),
            CoreSchemaDefinitions.get_process_chains_schema(),
            CoreSchemaDefinitions.get_event_bus_events_schema(),
            CoreSchemaDefinitions.get_usage_stats_schema(),
            CoreSchemaDefinitions.get_testing_schemas(),
            CoreSchemaDefinitions.get_memory_events_schema(),
            CoreSchemaDefinitions.get_plan_step_schema(),
            # Context management schemas
            *ContextManagementSchemas.get_all_context_schemas(),
            # LLM session ledger (sources / sessions / events / quarantines / deployments)
            get_session_ledger_schema(),
            # M6 summary-vector store. Separate namespace so search_sessions
            # results aren't polluted by memory_service vectors that live
            # under the pgvector_service_plugin namespace.
            get_session_ledger_summary_embeddings_schema(),
            # INF-01 per-flow deferred-vertex NO-LOSS durable queue (replaces
            # the in-memory last-writer-per-role OrderedDict register).
            get_inference_deferred_vertex_schema(),
            # INF-02 autonomic-routed completion requests (durable
            # request/response queue; separate per-type table — the drain
            # shares the MECHANISM, never the deferred-vertex table).
            get_inference_completion_request_schema(),
            # The solet's own record of its deployments (record + event tables).
            get_deployment_record_schema(),
        ]
