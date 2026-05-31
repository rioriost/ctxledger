from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ..memory.service import (
    GetMemoryContextRequest,
    MemoryService,
    MemoryServiceError,
    RememberEpisodeRequest,
    SearchMemoryRequest,
    UnitOfWorkEpisodeRepository,
    UnitOfWorkMemoryEmbeddingRepository,
    UnitOfWorkMemoryItemRepository,
    UnitOfWorkMemorySummaryMembershipRepository,
    UnitOfWorkMemorySummaryRepository,
    UnitOfWorkWorkflowLookupRepository,
    UnitOfWorkWorkspaceLookupRepository,
)
from ..workflow.service import (
    CompleteWorkflowInput,
    CreateCheckpointInput,
    RegisterWorkspaceInput,
    StartWorkflowInput,
    VerifyStatus,
    WorkflowError,
    WorkflowInstanceStatus,
)

if TYPE_CHECKING:
    from ..runtime.types import McpToolResponse
    from ..server import CtxLedgerServer


logger = logging.getLogger(__name__)


def _mcp_tool_response_cls() -> type[McpToolResponse]:
    from ..runtime.types import McpToolResponse

    return McpToolResponse


def build_mcp_success_response(result: dict[str, Any]) -> McpToolResponse:
    response_cls = _mcp_tool_response_cls()
    return response_cls(
        payload={
            "ok": True,
            "result": result,
        }
    )


def build_mcp_error_response(
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> McpToolResponse:
    response_cls = _mcp_tool_response_cls()
    return response_cls(
        payload={
            "ok": False,
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
            },
        }
    )


def _parse_required_uuid_argument(
    arguments: dict[str, Any],
    field_name: str,
) -> UUID | McpToolResponse:
    raw_value = arguments.get(field_name)
    if not isinstance(raw_value, str) or not raw_value.strip():
        return build_mcp_error_response(
            code="invalid_request",
            message=f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )

    try:
        return UUID(raw_value)
    except ValueError:
        return build_mcp_error_response(
            code="invalid_request",
            message=f"{field_name} must be a valid UUID",
            details={"field": field_name},
        )


def _parse_required_string_argument(
    arguments: dict[str, Any],
    field_name: str,
) -> str | McpToolResponse:
    raw_value = arguments.get(field_name)
    if not isinstance(raw_value, str) or not raw_value.strip():
        return build_mcp_error_response(
            code="invalid_request",
            message=f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    return raw_value.strip()


def _parse_optional_string_argument(
    arguments: dict[str, Any],
    field_name: str,
) -> str | None | McpToolResponse:
    raw_value = arguments.get(field_name)
    if raw_value is None:
        return None
    if not isinstance(raw_value, str):
        return build_mcp_error_response(
            code="invalid_request",
            message=f"{field_name} must be a string when provided",
            details={"field": field_name},
        )
    return raw_value


def _parse_optional_dict_argument(
    arguments: dict[str, Any],
    field_name: str,
) -> dict[str, Any] | McpToolResponse:
    raw_value = arguments.get(field_name)
    if raw_value is None:
        return {}
    if not isinstance(raw_value, dict):
        return build_mcp_error_response(
            code="invalid_request",
            message=f"{field_name} must be an object when provided",
            details={"field": field_name},
        )
    return dict(raw_value)


def _merge_top_level_checkpoint_fields(
    arguments: dict[str, Any],
    checkpoint_json: dict[str, Any],
) -> dict[str, Any] | McpToolResponse:
    merged = dict(checkpoint_json)
    for field_name in (
        "current_objective",
        "next_intended_action",
        "verify_target",
        "resume_hint",
        "blocker_or_risk",
        "failure_guard",
        "root_cause",
        "recovery_pattern",
        "what_remains",
    ):
        field_value = _parse_optional_string_argument(arguments, field_name)
        if isinstance(field_value, _mcp_tool_response_cls()):
            return field_value
        if field_value is not None:
            merged[field_name] = field_value
    return merged


def _parse_optional_verify_status_argument(
    arguments: dict[str, Any],
) -> VerifyStatus | None | McpToolResponse:
    raw_value = arguments.get("verify_status")
    if raw_value is None:
        return None
    if not isinstance(raw_value, str) or not raw_value.strip():
        return build_mcp_error_response(
            code="invalid_request",
            message="verify_status must be a non-empty string when provided",
            details={"field": "verify_status"},
        )
    try:
        return VerifyStatus(raw_value.strip())
    except ValueError:
        return build_mcp_error_response(
            code="invalid_request",
            message="verify_status must be a supported verification status",
            details={
                "field": "verify_status",
                "allowed_values": [status.value for status in VerifyStatus],
            },
        )


def _parse_required_workflow_status_argument(
    arguments: dict[str, Any],
) -> WorkflowInstanceStatus | McpToolResponse:
    raw_value = arguments.get("workflow_status")
    if not isinstance(raw_value, str) or not raw_value.strip():
        return build_mcp_error_response(
            code="invalid_request",
            message="workflow_status must be a non-empty string",
            details={"field": "workflow_status"},
        )
    try:
        return WorkflowInstanceStatus(raw_value.strip())
    except ValueError:
        return build_mcp_error_response(
            code="invalid_request",
            message="workflow_status must be a supported workflow status",
            details={
                "field": "workflow_status",
                "allowed_values": [status.value for status in WorkflowInstanceStatus],
            },
        )


def _map_workflow_error_to_mcp_response(
    exc: Exception,
    *,
    default_message: str,
) -> McpToolResponse:
    if isinstance(exc, WorkflowError):
        code = exc.code
        if code in {
            "validation_error",
            "authentication_error",
            "active_workflow_exists",
            "workspace_registration_conflict",
            "invalid_state_transition",
            "workflow_attempt_mismatch",
        }:
            mapped_code = "invalid_request"
        elif code in {
            "workspace_not_found",
            "workflow_not_found",
            "attempt_not_found",
            "not_found",
        }:
            mapped_code = "not_found"
        else:
            mapped_code = "server_error"
        return build_mcp_error_response(
            code=mapped_code,
            message=str(exc) or default_message,
            details=getattr(exc, "details", {}),
        )

    message = str(exc) or default_message
    lowered = message.lower()
    if "not found" in lowered:
        code = "not_found"
    elif "invalid" in lowered or "mismatch" in lowered or "already" in lowered:
        code = "invalid_request"
    else:
        code = "server_error"

    return build_mcp_error_response(
        code=code,
        message=message,
        details={},
    )


def build_resume_workflow_tool_handler(
    server: CtxLedgerServer,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        workflow_instance_id = _parse_required_uuid_argument(
            arguments,
            "workflow_instance_id",
        )
        if isinstance(workflow_instance_id, _mcp_tool_response_cls()):
            return workflow_instance_id

        response = server.build_workflow_resume_response(workflow_instance_id)
        if response.status_code != 200:
            error = response.payload.get("error", {})
            raw_details = error.get("details", {})
            details = raw_details if isinstance(raw_details, dict) else {}
            return build_mcp_error_response(
                code=str(error.get("code", "server_error")),
                message=str(error.get("message", "failed to resume workflow")),
                details=details,
            )

        return build_mcp_success_response(response.payload)

    return _handler


def build_workspace_register_tool_handler(
    server: CtxLedgerServer,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        repo_url = _parse_required_string_argument(arguments, "repo_url")
        if isinstance(repo_url, _mcp_tool_response_cls()):
            return repo_url

        canonical_path = _parse_required_string_argument(arguments, "canonical_path")
        if isinstance(canonical_path, _mcp_tool_response_cls()):
            return canonical_path

        default_branch = _parse_required_string_argument(arguments, "default_branch")
        if isinstance(default_branch, _mcp_tool_response_cls()):
            return default_branch

        raw_workspace_id = arguments.get("workspace_id")
        workspace_id: UUID | None
        if raw_workspace_id is None:
            workspace_id = None
        elif not isinstance(raw_workspace_id, str) or not raw_workspace_id.strip():
            return build_mcp_error_response(
                code="invalid_request",
                message="workspace_id must be a non-empty string when provided",
                details={"field": "workspace_id"},
            )
        else:
            try:
                workspace_id = UUID(raw_workspace_id)
            except ValueError:
                return build_mcp_error_response(
                    code="invalid_request",
                    message="workspace_id must be a valid UUID",
                    details={"field": "workspace_id"},
                )

        metadata = _parse_optional_dict_argument(arguments, "metadata")
        if isinstance(metadata, _mcp_tool_response_cls()):
            return metadata

        if server.workflow_service is None:
            return build_mcp_error_response(
                code="server_not_ready",
                message="workflow service is not initialized",
                details={},
            )

        try:
            workspace = server.workflow_service.register_workspace(
                RegisterWorkspaceInput(
                    workspace_id=workspace_id,
                    repo_url=repo_url,
                    canonical_path=canonical_path,
                    default_branch=default_branch,
                    metadata=metadata,
                )
            )
        except Exception as exc:
            return _map_workflow_error_to_mcp_response(
                exc,
                default_message="failed to register workspace",
            )

        return build_mcp_success_response(
            {
                "workspace_id": str(workspace.workspace_id),
                "repo_url": workspace.repo_url,
                "canonical_path": workspace.canonical_path,
                "default_branch": workspace.default_branch,
                "metadata": workspace.metadata,
                "created_at": workspace.created_at.isoformat(),
                "updated_at": workspace.updated_at.isoformat(),
            }
        )

    return _handler


def build_workflow_start_tool_handler(
    server: CtxLedgerServer,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        workspace_id = _parse_required_uuid_argument(arguments, "workspace_id")
        if isinstance(workspace_id, _mcp_tool_response_cls()):
            return workspace_id

        ticket_id = _parse_required_string_argument(arguments, "ticket_id")
        if isinstance(ticket_id, _mcp_tool_response_cls()):
            return ticket_id

        metadata = _parse_optional_dict_argument(arguments, "metadata")
        if isinstance(metadata, _mcp_tool_response_cls()):
            return metadata

        if server.workflow_service is None:
            return build_mcp_error_response(
                code="server_not_ready",
                message="workflow service is not initialized",
                details={},
            )

        try:
            result = server.workflow_service.start_workflow(
                StartWorkflowInput(
                    workspace_id=workspace_id,
                    ticket_id=ticket_id,
                    metadata=metadata,
                )
            )
        except Exception as exc:
            return _map_workflow_error_to_mcp_response(
                exc,
                default_message="failed to start workflow",
            )

        return build_mcp_success_response(
            {
                "workflow_instance_id": str(
                    result.workflow_instance.workflow_instance_id
                ),
                "attempt_id": str(result.attempt.attempt_id),
                "workspace_id": str(result.workflow_instance.workspace_id),
                "ticket_id": result.workflow_instance.ticket_id,
                "workflow_status": result.workflow_instance.status.value,
                "attempt_status": result.attempt.status.value,
                "created_at": result.workflow_instance.created_at.isoformat(),
            }
        )

    return _handler


def build_workflow_checkpoint_tool_handler(
    server: CtxLedgerServer,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        workflow_instance_id = _parse_required_uuid_argument(
            arguments,
            "workflow_instance_id",
        )
        if isinstance(workflow_instance_id, _mcp_tool_response_cls()):
            return workflow_instance_id

        attempt_id = _parse_required_uuid_argument(arguments, "attempt_id")
        if isinstance(attempt_id, _mcp_tool_response_cls()):
            return attempt_id

        step_name = _parse_required_string_argument(arguments, "step_name")
        if isinstance(step_name, _mcp_tool_response_cls()):
            return step_name

        summary = _parse_optional_string_argument(arguments, "summary")
        if isinstance(summary, _mcp_tool_response_cls()):
            return summary

        checkpoint_json = _parse_optional_dict_argument(arguments, "checkpoint_json")
        if isinstance(checkpoint_json, _mcp_tool_response_cls()):
            return checkpoint_json

        checkpoint_json = _merge_top_level_checkpoint_fields(arguments, checkpoint_json)
        if isinstance(checkpoint_json, _mcp_tool_response_cls()):
            return checkpoint_json

        verify_status = _parse_optional_verify_status_argument(arguments)
        if isinstance(verify_status, _mcp_tool_response_cls()):
            return verify_status

        raw_verify_report = arguments.get("verify_report")
        if raw_verify_report is None:
            verify_report = None
        elif isinstance(raw_verify_report, dict):
            verify_report = dict(raw_verify_report)
        else:
            return build_mcp_error_response(
                code="invalid_request",
                message="verify_report must be an object when provided",
                details={"field": "verify_report"},
            )

        if server.workflow_service is None:
            return build_mcp_error_response(
                code="server_not_ready",
                message="workflow service is not initialized",
                details={},
            )

        try:
            result = server.workflow_service.create_checkpoint(
                CreateCheckpointInput(
                    workflow_instance_id=workflow_instance_id,
                    attempt_id=attempt_id,
                    step_name=step_name,
                    summary=summary,
                    checkpoint_json=checkpoint_json,
                    verify_status=verify_status,
                    verify_report=verify_report,
                )
            )
        except Exception as exc:
            return _map_workflow_error_to_mcp_response(
                exc,
                default_message="failed to create checkpoint",
            )

        return build_mcp_success_response(
            {
                "checkpoint_id": str(result.checkpoint.checkpoint_id),
                "workflow_instance_id": str(
                    result.workflow_instance.workflow_instance_id
                ),
                "attempt_id": str(result.attempt.attempt_id),
                "step_name": result.checkpoint.step_name,
                "created_at": result.checkpoint.created_at.isoformat(),
                "latest_verify_status": (
                    result.verify_report.status.value
                    if result.verify_report is not None
                    else (
                        result.attempt.verify_status.value
                        if result.attempt.verify_status is not None
                        else None
                    )
                ),
                "warnings": [
                    {
                        "code": warning.code,
                        "message": warning.message,
                        "details": warning.details,
                    }
                    for warning in result.warnings
                ],
                "auto_memory_details": result.auto_memory_details,
            }
        )

    return _handler


def build_workflow_complete_tool_handler(
    server: CtxLedgerServer,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        workflow_instance_id = _parse_required_uuid_argument(
            arguments,
            "workflow_instance_id",
        )
        if isinstance(workflow_instance_id, _mcp_tool_response_cls()):
            return workflow_instance_id

        attempt_id = _parse_required_uuid_argument(arguments, "attempt_id")
        if isinstance(attempt_id, _mcp_tool_response_cls()):
            return attempt_id

        workflow_status = _parse_required_workflow_status_argument(arguments)
        if isinstance(workflow_status, _mcp_tool_response_cls()):
            return workflow_status

        summary = _parse_optional_string_argument(arguments, "summary")
        if isinstance(summary, _mcp_tool_response_cls()):
            return summary

        verify_status = _parse_optional_verify_status_argument(arguments)
        if isinstance(verify_status, _mcp_tool_response_cls()):
            return verify_status

        raw_verify_report = arguments.get("verify_report")
        if raw_verify_report is None:
            verify_report = None
        elif isinstance(raw_verify_report, dict):
            verify_report = dict(raw_verify_report)
        else:
            return build_mcp_error_response(
                code="invalid_request",
                message="verify_report must be an object when provided",
                details={"field": "verify_report"},
            )

        failure_reason = _parse_optional_string_argument(arguments, "failure_reason")
        if isinstance(failure_reason, _mcp_tool_response_cls()):
            return failure_reason

        logger.info(
            "workflow_complete MCP handler invoked",
            extra={
                "workflow_instance_id": str(workflow_instance_id),
                "attempt_id": str(attempt_id),
                "workflow_status": workflow_status.value,
                "has_summary": summary is not None,
                "has_verify_status": verify_status is not None,
                "has_verify_report": verify_report is not None,
                "has_failure_reason": failure_reason is not None,
                "workflow_service_initialized": server.workflow_service is not None,
                "workflow_service_type": (
                    type(server.workflow_service).__name__
                    if server.workflow_service is not None
                    else None
                ),
                "has_workflow_memory_bridge": bool(
                    getattr(server.workflow_service, "_workflow_memory_bridge", None)
                )
                if server.workflow_service is not None
                else False,
                "workflow_memory_bridge_type": (
                    type(server.workflow_service._workflow_memory_bridge).__name__
                    if getattr(server.workflow_service, "_workflow_memory_bridge", None)
                    is not None
                    else None
                )
                if server.workflow_service is not None
                else None,
            },
        )

        if server.workflow_service is None:
            return build_mcp_error_response(
                code="server_not_ready",
                message="workflow service is not initialized",
                details={},
            )

        try:
            result = server.workflow_service.complete_workflow(
                CompleteWorkflowInput(
                    workflow_instance_id=workflow_instance_id,
                    attempt_id=attempt_id,
                    workflow_status=workflow_status,
                    summary=summary,
                    verify_status=verify_status,
                    verify_report=verify_report,
                    failure_reason=failure_reason,
                )
            )
        except Exception as exc:
            logger.info(
                "workflow_complete MCP handler failed",
                extra={
                    "workflow_instance_id": str(workflow_instance_id),
                    "attempt_id": str(attempt_id),
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
            )
            return _map_workflow_error_to_mcp_response(
                exc,
                default_message="failed to complete workflow",
            )

        logger.info(
            "workflow_complete MCP handler succeeded",
            extra={
                "workflow_instance_id": str(
                    result.workflow_instance.workflow_instance_id
                ),
                "attempt_id": str(result.attempt.attempt_id),
                "workflow_status": result.workflow_instance.status.value,
                "attempt_status": result.attempt.status.value,
                "auto_memory_details": result.auto_memory_details,
                "warning_count": len(result.warnings),
            },
        )

        return build_mcp_success_response(
            {
                "workflow_instance_id": str(
                    result.workflow_instance.workflow_instance_id
                ),
                "attempt_id": str(result.attempt.attempt_id),
                "workflow_status": result.workflow_instance.status.value,
                "attempt_status": result.attempt.status.value,
                "finished_at": (
                    result.attempt.finished_at.isoformat()
                    if result.attempt.finished_at is not None
                    else None
                ),
                "latest_verify_status": (
                    result.verify_report.status.value
                    if result.verify_report is not None
                    else (
                        result.attempt.verify_status.value
                        if result.attempt.verify_status is not None
                        else None
                    )
                ),
                "warnings": [
                    {
                        "code": warning.code,
                        "message": warning.message,
                        "details": warning.details,
                    }
                    for warning in result.warnings
                ],
                "auto_memory_details": result.auto_memory_details,
            }
        )

    return _handler


def build_memory_remember_episode_tool_handler(
    memory_service: MemoryService,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        try:
            response = memory_service.remember_episode(
                RememberEpisodeRequest(
                    workflow_instance_id=str(arguments.get("workflow_instance_id", "")),
                    summary=str(arguments.get("summary", "")),
                    attempt_id=(
                        str(arguments["attempt_id"])
                        if arguments.get("attempt_id") is not None
                        else None
                    ),
                    metadata=(
                        arguments["metadata"]
                        if isinstance(arguments.get("metadata"), dict)
                        else {}
                    ),
                )
            )
            from ..runtime.serializers import serialize_remember_episode_response

            return build_mcp_success_response(
                serialize_remember_episode_response(response)
            )
        except MemoryServiceError as exc:
            return build_mcp_error_response(
                code=exc.code.value,
                message=exc.message,
                details=exc.details,
            )

    return _handler


def build_file_work_record_tool_handler(
    memory_service: MemoryService,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        workflow_instance_id = arguments.get("workflow_instance_id")
        if (
            not isinstance(workflow_instance_id, str)
            or not workflow_instance_id.strip()
        ):
            return build_mcp_error_response(
                code="invalid_request",
                message="workflow_instance_id must be a non-empty string",
                details={"field": "workflow_instance_id"},
            )

        summary = arguments.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return build_mcp_error_response(
                code="invalid_request",
                message="summary must be a non-empty string",
                details={"field": "summary"},
            )

        file_path = arguments.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            return build_mcp_error_response(
                code="invalid_request",
                message="file_path must be a non-empty string",
                details={"field": "file_path"},
            )

        file_operation = arguments.get("file_operation")
        if not isinstance(file_operation, str) or not file_operation.strip():
            return build_mcp_error_response(
                code="invalid_request",
                message="file_operation must be a non-empty string",
                details={"field": "file_operation"},
            )

        attempt_id = arguments.get("attempt_id")
        if attempt_id is not None and not isinstance(attempt_id, str):
            return build_mcp_error_response(
                code="invalid_request",
                message="attempt_id must be a string when provided",
                details={"field": "attempt_id"},
            )

        file_name = arguments.get("file_name")
        if file_name is not None and not isinstance(file_name, str):
            return build_mcp_error_response(
                code="invalid_request",
                message="file_name must be a string when provided",
                details={"field": "file_name"},
            )

        purpose = arguments.get("purpose")
        if purpose is not None and not isinstance(purpose, str):
            return build_mcp_error_response(
                code="invalid_request",
                message="purpose must be a string when provided",
                details={"field": "purpose"},
            )

        metadata = _parse_optional_dict_argument(arguments, "metadata")
        if isinstance(metadata, _mcp_tool_response_cls()):
            return metadata

        normalized_file_path = file_path.strip()
        normalized_file_name = (
            file_name.strip()
            if isinstance(file_name, str) and file_name.strip()
            else normalized_file_path.rsplit("/", 1)[-1]
        )
        normalized_file_operation = file_operation.strip()
        normalized_purpose = (
            purpose.strip() if isinstance(purpose, str) and purpose.strip() else None
        )

        bounded_metadata = {
            **metadata,
            "memory_origin": "file_work_record",
            "interaction_role": "agent",
            "interaction_kind": "file_work_record",
            "file_path": normalized_file_path,
            "file_name": normalized_file_name,
            "file_operation": normalized_file_operation,
        }
        if normalized_purpose is not None:
            bounded_metadata["purpose"] = normalized_purpose

        try:
            response = memory_service.remember_episode(
                RememberEpisodeRequest(
                    workflow_instance_id=workflow_instance_id.strip(),
                    summary=summary.strip(),
                    attempt_id=(
                        attempt_id.strip()
                        if isinstance(attempt_id, str) and attempt_id.strip()
                        else None
                    ),
                    metadata=bounded_metadata,
                )
            )
            from ..runtime.serializers import serialize_remember_episode_response

            payload = serialize_remember_episode_response(response)
            if isinstance(payload.get("details"), dict):
                payload["details"] = {
                    **payload["details"],
                    "file_work_recorded": True,
                    "file_path": normalized_file_path,
                    "file_name": normalized_file_name,
                    "file_operation": normalized_file_operation,
                    "purpose": normalized_purpose,
                }
            return build_mcp_success_response(payload)
        except MemoryServiceError as exc:
            return build_mcp_error_response(
                code=exc.code.value,
                message=exc.message,
                details=exc.details,
            )

    return _handler


def build_memory_search_tool_handler(
    memory_service: MemoryService,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        try:
            response = memory_service.search(
                SearchMemoryRequest(
                    query=str(arguments.get("query", "")),
                    workspace_id=(
                        str(arguments["workspace_id"])
                        if arguments.get("workspace_id") is not None
                        else None
                    ),
                    limit=(
                        arguments["limit"]
                        if isinstance(arguments.get("limit"), int)
                        else 10
                    ),
                    filters=(
                        arguments["filters"]
                        if isinstance(arguments.get("filters"), dict)
                        else {}
                    ),
                )
            )
            from ..runtime.serializers import serialize_search_memory_response

            return build_mcp_success_response(
                serialize_search_memory_response(response)
            )
        except MemoryServiceError as exc:
            return build_mcp_error_response(
                code=exc.code.value,
                message=exc.message,
                details=exc.details,
            )

    return _handler


def build_memory_get_context_tool_handler(
    memory_service: MemoryService,
):
    def _handler(arguments: dict[str, Any]) -> McpToolResponse:
        try:
            response = memory_service.get_context(
                GetMemoryContextRequest(
                    query=(
                        str(arguments["query"])
                        if arguments.get("query") is not None
                        else None
                    ),
                    workspace_id=(
                        str(arguments["workspace_id"])
                        if arguments.get("workspace_id") is not None
                        else None
                    ),
                    workflow_instance_id=(
                        str(arguments["workflow_instance_id"])
                        if arguments.get("workflow_instance_id") is not None
                        else None
                    ),
                    ticket_id=(
                        str(arguments["ticket_id"])
                        if arguments.get("ticket_id") is not None
                        else None
                    ),
                    limit=(
                        min(arguments["limit"], 5)
                        if isinstance(arguments.get("limit"), int)
                        else 5
                    ),
                    include_episodes=(
                        arguments["include_episodes"]
                        if isinstance(arguments.get("include_episodes"), bool)
                        else True
                    ),
                    include_memory_items=(
                        arguments["include_memory_items"]
                        if isinstance(arguments.get("include_memory_items"), bool)
                        else True
                    ),
                    include_summaries=(
                        arguments["include_summaries"]
                        if isinstance(arguments.get("include_summaries"), bool)
                        else True
                    ),
                    primary_only=(
                        arguments["primary_only"]
                        if isinstance(arguments.get("primary_only"), bool)
                        else True
                    ),
                )
            )
            from ..runtime.serializers import serialize_get_context_response

            return build_mcp_success_response(serialize_get_context_response(response))
        except MemoryServiceError as exc:
            return build_mcp_error_response(
                code=exc.code.value,
                message=exc.message,
                details=exc.details,
            )

    return _handler


def build_workflow_backed_memory_service(
    server: CtxLedgerServer | None,
) -> MemoryService:
    if server is None or server.workflow_service is None:
        return MemoryService()

    uow_factory = getattr(server.workflow_service, "_uow_factory", None)
    if uow_factory is None:
        return MemoryService()

    return MemoryService(
        episode_repository=UnitOfWorkEpisodeRepository(uow_factory),
        memory_item_repository=UnitOfWorkMemoryItemRepository(uow_factory),
        memory_summary_repository=UnitOfWorkMemorySummaryRepository(uow_factory),
        memory_summary_membership_repository=UnitOfWorkMemorySummaryMembershipRepository(
            uow_factory
        ),
        memory_embedding_repository=UnitOfWorkMemoryEmbeddingRepository(uow_factory),
        workflow_lookup=UnitOfWorkWorkflowLookupRepository(uow_factory),
        workspace_lookup=UnitOfWorkWorkspaceLookupRepository(uow_factory),
    )
