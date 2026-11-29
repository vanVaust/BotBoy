from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from botboy.tasks import TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TaskContext
from botboy.security_context import SecurityContext
from botboy.security_authorization import AuthorizationError, require_authorized
from botboy.approval_store import ApprovalStore
from botboy.task_security import TaskSecurityStore

OPTIONAL_ROUTE_ERRORS = (
    RuntimeError,
    ValueError,
    OSError,
    LookupError,
    ImportError,
    json.JSONDecodeError,
)
BEST_EFFORT_STORE_ERRORS = (
    OSError,
    RuntimeError,
    sqlite3.Error,
)
BEST_EFFORT_ARTIFACT_ERRORS = (
    OSError,
    RuntimeError,
    sqlite3.Error,
    TypeError,
    ValueError,
    json.JSONDecodeError,
)
OPTIONAL_REFLECTION_ERRORS = OPTIONAL_ROUTE_ERRORS + (sqlite3.Error,)


from botboy.command_effects import is_destructive, mutates_state


class CommandExecutionService:
    def __init__(self, bot) -> None:
        self.bot = bot

    @staticmethod
    def _default_approval_context() -> dict:
        return {
            "granted": True,
            "explicit": False,
            "reason": "local_default",
            "source": "local",
        }

    @staticmethod
    def is_destructive_command(command: str) -> bool:
        return is_destructive(command)

    @staticmethod
    def _is_local_operator(approval_context: Optional[dict]) -> bool:
        context = approval_context or {}
        return context.get("source") == "local" and context.get("reason") == "local_default"

    _LOCAL_AUTH_SOURCES = frozenset({"local", "legacy", "task_lifecycle", "task_parent", "scheduler"})

    @staticmethod
    def contract_remote_policy(contract: Optional[dict]) -> str:
        """Remote policy declared by a skill contract ('' when undeclared)."""
        metadata = (contract or {}).get("metadata") or {}
        return str(metadata.get("remote_policy", "") or "").strip().lower()

    def _is_remote_request(self, approval_context: Optional[dict],
                           security_context: Optional[SecurityContext] = None) -> bool:
        if security_context is not None and security_context.auth_source not in self._LOCAL_AUTH_SOURCES:
            return True
        return not self._is_local_operator(approval_context)

    def _approval_required(self, command: str, approval_context: Optional[dict] = None,
                           security_context: Optional[SecurityContext] = None) -> bool:
        # Builtin history/memory deletion has no skill contract.  Keep the
        # trusted CLI default, but block gateway-originated deletion without a
        # real server-issued, scope-bound approval.
        if self.is_destructive_command(command) and not self._is_local_operator(approval_context):
            return True
        if not self.bot.skills:
            return False
        contract = self.bot.skills.get_contract_for_command(command.strip())
        if not contract:
            return False
        if contract.get("needs_approval"):
            return True
        # Skills that read the workspace or reach the network declare
        # remote_policy: approval. The local operator chose the workspace and
        # typed the command; a remote caller must hold a server-issued grant.
        return (
            self.contract_remote_policy(contract) == "approval"
            and self._is_remote_request(approval_context, security_context)
            and not self._is_operator_started_agent_step(approval_context, security_context)
        )

    _OPERATOR_ROOTS = frozenset({"local", "operator"})

    def _is_operator_started_agent_step(self, approval_context: Optional[dict],
                                        security_context: Optional[SecurityContext] = None) -> bool:
        """A secure-agent step inside a run the local operator started.

        Such steps may use remote_policy: approval skills (workspace, data,
        repo, sqlite, archive, fetch) like the operator could by typing them:
        the agent's label policy still keeps untrusted data out of their
        selectors and URLs, and their output stays untrusted. Only this
        gate is relaxed; destructive commands and needs_approval contracts
        are decided above and are unaffected. Every field checked here is
        set server-side (the agent route copies the outer context's source
        into ``root_source``); gateway payloads cannot supply them.
        """
        if security_context is not None and security_context.auth_source not in self._LOCAL_AUTH_SOURCES:
            return False
        from botboy.intelligence_route_support import operator_rooted_agent_step

        return operator_rooted_agent_step(approval_context)

    @staticmethod
    def _has_server_approval(approval_context: dict) -> bool:
        return bool(
            approval_context.get("granted")
            and approval_context.get("explicit")
            and approval_context.get("source") == "approval_store"
            and str(approval_context.get("approval_id", "")).strip()
            and approval_context.get("approval_scope") == "task.execute"
        )

    def _authorization_failure(
        self,
        output: str,
        *,
        task_ctx: Optional[TaskContext],
        trace_ctx,
        root_span_id: str,
        trace_token,
        principal_id: str,
        request_id: str,
    ) -> dict:
        result = {"success": False, "output": output, "type": "authorization_error"}
        result = self.bot._decorate_with_task(result, task_ctx, TASK_STATUS_FAILED)
        if self.bot.task_store and task_ctx:
            self.bot.task_store.update_status(
                task_ctx.task_id,
                status=TASK_STATUS_FAILED,
                summary=output[:256],
                result=result,
                run_id=trace_ctx.run_id if trace_ctx else "",
                principal=principal_id,
                request_id=request_id,
                event_type="authorization_denied",
                message=output[:256],
                payload_ref="approval",
            )
        if trace_ctx:
            self.bot._finish_trace_run(
                trace_ctx,
                root_span_id,
                trace_token,
                status="error",
                cmd_type="authorization_error",
                summary=output[:256],
                payload_ref="approval",
            )
        return result

    @staticmethod
    def _cache_security_scope(security_context: SecurityContext) -> str:
        """Stable scope boundary for cached command results.

        At minimum, cached results must not cross principal/tenant boundaries.
        A future authorization-version change can invalidate old scopes by
        changing the version carried in SecurityContext.
        """
        return json.dumps({
            "version": security_context.authorization_version,
            "org": security_context.org_id,
            "principal": security_context.principal_id,
            "source": security_context.auth_source,
            "credential_source": security_context.credential_source,
            "credential_version": security_context.credential_version,
            "roles": sorted(security_context.roles),
            "scopes": sorted(security_context.scopes),
            "capabilities": sorted(security_context.capabilities),
        }, sort_keys=True, separators=(",", ":"))

    def _cache_allowed(self, raw_command: str) -> bool:
        normalized_command = raw_command.strip().lower()
        if normalized_command.startswith(("task ", "worker ", "handoff ")):
            return False
        if self.bot.skills:
            approval_contract = self.bot.skills.get_contract_for_command(raw_command.strip())
            if approval_contract and approval_contract.get("needs_approval"):
                return False
            # Results that depend on files or the network go stale; never
            # serve them from the response cache.
            if approval_contract and (
                approval_contract.get("allow_filesystem")
                or approval_contract.get("allow_network")
                or (approval_contract.get("metadata") or {}).get("cacheable") is False
            ):
                return False
        return True

    def _mark_task_running(
        self,
        task_ctx: Optional[TaskContext],
        *,
        raw_command: str,
        principal_id: str,
        request_id: str,
        trace_ctx,
    ) -> None:
        if not self.bot.task_store or not task_ctx:
            return
        if trace_ctx:
            self.bot.task_store.attach_run(task_ctx.task_id, trace_ctx.run_id)
        self.bot.task_store.mark_running(
            task_ctx.task_id,
            run_id=trace_ctx.run_id if trace_ctx else "",
            message=raw_command[:256],
            principal=principal_id,
            request_id=request_id,
        )

    def _record_cache_hit(
        self,
        cached: dict,
        *,
        task_ctx: Optional[TaskContext],
        trace_ctx,
        root_span_id: str,
        trace_token,
        principal_id: str,
        request_id: str,
    ) -> dict:
        if self.bot.metrics:
            self.bot.metrics.record_cache(hit=True)
        if trace_ctx:
            cached_result = dict(cached)
            cached_data = dict(cached_result.get("data", {}))
            cached_data["trace"] = {"run_id": trace_ctx.run_id, "trace_id": trace_ctx.trace_id}
            cached_result["data"] = cached_data
        else:
            cached_result = cached
        cached_result = self.bot._decorate_with_task(cached_result, task_ctx, TASK_STATUS_COMPLETED)
        if self.bot.task_store and task_ctx:
            self.bot.task_store.update_status(
                task_ctx.task_id,
                status=TASK_STATUS_COMPLETED,
                summary="cache_hit",
                result=cached_result,
                run_id=trace_ctx.run_id if trace_ctx else "",
                principal=principal_id,
                request_id=request_id,
                event_type="cache_hit",
                message="Returned cached command result",
                payload_ref="cache",
            )
        if trace_ctx:
            self.bot._finish_trace_run(
                trace_ctx,
                root_span_id,
                trace_token,
                status="success",
                cmd_type=cached.get("type", "unknown"),
                summary="cache_hit",
                payload_ref="cache",
            )
        return cached_result

    def _validation_failure(
        self,
        output: str,
        *,
        task_ctx: Optional[TaskContext],
        trace_ctx,
        root_span_id: str,
        trace_token,
        principal_id: str,
        request_id: str,
    ) -> dict:
        result = {"success": False, "output": output, "type": "error"}
        result = self.bot._decorate_with_task(result, task_ctx, TASK_STATUS_FAILED)
        if self.bot.task_store and task_ctx:
            self.bot.task_store.update_status(
                task_ctx.task_id,
                status=TASK_STATUS_FAILED,
                summary=result["output"][:256],
                result=result,
                run_id=trace_ctx.run_id if trace_ctx else "",
                principal=principal_id,
                request_id=request_id,
                event_type="validation_failed",
                message=result["output"][:256],
                payload_ref="validation",
            )
        if trace_ctx:
            self.bot._finish_trace_run(
                trace_ctx,
                root_span_id,
                trace_token,
                status="error",
                cmd_type="error",
                summary=result["output"][:256],
                payload_ref="validation",
            )
        return result

    def _require_remote_command_surface(self, command: str, context: SecurityContext) -> None:
        """Keep remote commands away from legacy process-global store handlers.

        Dedicated HTTP resource endpoints enforce object and tenant scopes. The
        equivalent legacy command families cannot safely share raw bot stores.
        Local CLI/scheduler behavior remains an explicitly trusted entry point.
        """
        if context.auth_source in {"local", "legacy", "task_lifecycle", "task_parent", "scheduler"}:
            return
        first = command.strip().split(maxsplit=1)[0].lower() if command.strip() else ""
        if first in {"help", "?", "status", "version", "skills"}:
            return
        stateful = {
            "task", "tasks", "history", "remember", "store", "save", "search", "forget",
            "delete", "memories", "memstats", "worker", "workers", "schedule", "handoff",
            "a2a", "reflect", "reflection", "performance", "eval", "evals", "skilllib",
            "skilllibrary", "skillroute", "contract", "contracts", "system",
            "plan", "think", "agent", "archetypes", "intent", "hsearch", "hybrid-search",
        }
        if first in stateful:
            raise AuthorizationError("Use the authorized resource API for this command family")
        contract = self.bot.skills.get_contract_for_command(command) if self.bot.skills else None
        if not contract:
            raise AuthorizationError("Remote command has no explicit skill contract")
        if "system-info" in (contract.get("capabilities") or []):
            raise AuthorizationError("System introspection requires an authorized system endpoint")

    def require_final_authorization(
        self, command: str, *, principal_id: str, approval_context: dict,
        task_ctx: Optional[TaskContext], security_context: Optional[SecurityContext] = None,
        claim_execution: bool = False, check_approval: bool = True,
    ) -> None:
        """Transport-independent check immediately before a command can act."""
        store = getattr(self.bot, "task_store", None)
        lifecycle = getattr(self.bot, "lifecycle_service", None)

        def security_store():
            return lifecycle.task_security_store if lifecycle is not None else TaskSecurityStore(store)

        if security_context is not None:
            self._require_remote_command_surface(command, security_context)
            if task_ctx is None or store is None:
                raise AuthorizationError("Execution security context is unavailable")
            require_authorized(security_context, required_capability="task.execute",
                               principal_id=principal_id, org_id=task_ctx.org_id,
                               task_id=task_ctx.task_id)
            if task_ctx.principal != principal_id:
                raise AuthorizationError("task_principal_mismatch")
            persisted = security_store().load(task_ctx.task_id)
            if persisted is None:
                raise AuthorizationError("Persisted security context is missing")
            require_authorized(persisted, principal_id=principal_id, org_id=task_ctx.org_id,
                               task_id=task_ctx.task_id)
            if persisted.authorization_version != security_context.authorization_version:
                raise AuthorizationError("authorization_version_mismatch")
            if persisted.credential_source and (
                persisted.credential_source != security_context.credential_source
                or persisted.credential_version != security_context.credential_version
            ):
                raise AuthorizationError("task_credential_binding_changed")
            if not persisted.capabilities.issuperset(security_context.capabilities):
                raise AuthorizationError("capabilities_expanded")
            if not persisted.roles.issuperset(security_context.roles):
                raise AuthorizationError("roles_expanded")
            if not persisted.scopes.issuperset(security_context.scopes):
                raise AuthorizationError("scopes_expanded")
        if not check_approval or not self._approval_required(command, approval_context, security_context):
            return
        if store is None or task_ctx is None or not self._has_server_approval(approval_context):
            raise AuthorizationError("Server-issued approval required at final execution boundary")
        if task_ctx.principal != principal_id:
            raise AuthorizationError("task_principal_mismatch")
        context = security_store().load(task_ctx.task_id)
        if context is None:
            raise AuthorizationError("Persisted security context is missing")
        # Approval is a separately persisted grant, not a capability supplied by
        # request JSON. Legacy tasks can acquire an approval but not a new owner.
        require_authorized(context, principal_id=principal_id, org_id=task_ctx.org_id,
                           task_id=task_ctx.task_id)
        if security_context and context.authorization_version != security_context.authorization_version:
            raise AuthorizationError("authorization_version_mismatch")
        approvals = lifecycle.approval_store if lifecycle is not None else ApprovalStore(store)
        verify = approvals.claim_execution_if_valid if claim_execution else approvals.get_consumed_if_valid
        grant = verify(str(approval_context.get("approval_id", "")),
                       task_id=task_ctx.task_id, principal_id=principal_id,
                       org_id=context.org_id, command=command, capability="task.execute",
                       authorization_version=int(context.authorization_version))
        if grant is None:
            raise AuthorizationError("Approval grant is invalid, expired, or already executed")

    async def _run_route(
        self,
        command: str,
        *,
        principal_id: str,
        roles: list[str],
        approval_context: dict,
        request_id: str,
        task_ctx: Optional[TaskContext],
        trace_ctx,
        root_span_id: str,
        trace_token,
        security_context: Optional[SecurityContext] = None,
    ) -> dict:
        self.require_final_authorization(
            command, principal_id=principal_id, approval_context=approval_context,
            task_ctx=task_ctx, security_context=security_context, claim_execution=True,
        )
        if self.bot.trace_store and trace_ctx:
            route_span_id = self.bot.trace_store.start_span(
                trace_ctx,
                component="router",
                event_type="route",
                parent_span_id=root_span_id or "",
                payload_ref=command[:256],
            )
        else:
            route_span_id = None

        try:
            result = await self.bot._route(
                command,
                principal=principal_id,
                roles=roles,
                approval_context=approval_context,
                request_id=request_id,
            )
            if route_span_id and self.bot.trace_store:
                self.bot.trace_store.finish_span(route_span_id, status="success")
            return result
        except Exception as exc:
            if self.bot.task_store and task_ctx:
                self.bot.task_store.update_status(
                    task_ctx.task_id,
                    status=TASK_STATUS_FAILED,
                    summary=str(exc)[:256],
                    result={"success": False, "error": str(exc)},
                    run_id=trace_ctx.run_id if trace_ctx else "",
                    principal=principal_id,
                    request_id=request_id,
                    event_type="route_exception",
                    message=str(exc)[:256],
                    payload_ref="route",
                )
            if route_span_id and self.bot.trace_store:
                self.bot.trace_store.finish_span(route_span_id, status="error", payload_ref=str(exc)[:256])
            if trace_ctx:
                self.bot._finish_trace_run(
                    trace_ctx,
                    root_span_id,
                    trace_token,
                    status="error",
                    cmd_type="error",
                    summary=str(exc)[:256],
                    payload_ref="route",
                )
            raise

    def _record_archetype_outcome(self, command: str, result: dict) -> None:
        if not self.bot.archetypes:
            return
        try:
            match = self.bot.archetypes.match_intent(command)
            self.bot.archetypes.record_outcome(
                command=command,
                archetype=match.archetype,
                confidence=match.confidence,
                matched_via=match.matched_via,
                success=result.get("success", False),
            )
        except BEST_EFFORT_STORE_ERRORS:
            pass

    async def _apply_reflection(self, command: str, result: dict, trace_ctx, root_span_id: str) -> dict:
        # Agent results are excluded: an LLM rewrite would drop the execution
        # report and the untrusted-content marker while data.answer_trust stays.
        if not (self.bot.reflection and self.bot.llm and result.get("success") and result.get("type") not in ("error", "llm", "agent")):
            return result
        reflection_span = None
        try:
            if self.bot.trace_store and trace_ctx:
                reflection_span = self.bot.trace_store.start_span(
                    trace_ctx,
                    component="reflection",
                    event_type="llm_reflection",
                    parent_span_id=root_span_id or "",
                )
            reflection = await self.bot.reflection.reflect(command, result.get("output", ""))
            if reflection.refined:
                result["output"] = reflection.final
                result["_reflected"] = True
            if reflection_span and self.bot.trace_store:
                self.bot.trace_store.finish_span(reflection_span, status="success")
        except OPTIONAL_REFLECTION_ERRORS:
            if self.bot.trace_store and trace_ctx and reflection_span:
                self.bot.trace_store.finish_span(reflection_span, status="error", payload_ref="reflection_failed")
        return result

    def _record_history_and_metrics(
        self,
        *,
        command: str,
        result: dict,
        latency_ms: float,
        principal_id: str,
        request_id: str,
        task_ctx: Optional[TaskContext],
    ) -> None:
        cmd_type = result.get("type", "unknown")
        if self.bot.monitor:
            self.bot.monitor.record("command.total", latency_ms, principal=principal_id, request_id=request_id)
            self.bot.monitor.record(f"command.{cmd_type}", latency_ms, principal=principal_id, request_id=request_id)
        if self.bot.history:
            try:
                self.bot.history.record(
                    command=command,
                    output=result.get("output", "")[:512],
                    success=result.get("success", False),
                    cmd_type=cmd_type,
                    latency_ms=latency_ms,
                    principal=principal_id,
                    request_id=request_id,
                    task_id=task_ctx.task_id if task_ctx else "",
                    org_id=task_ctx.org_id if task_ctx else "default",
                )
            except BEST_EFFORT_STORE_ERRORS:
                pass
        if self.bot.metrics:
            self.bot.metrics.record_command(
                cmd_type=cmd_type,
                success=result.get("success", False),
                duration_s=latency_ms / 1000,
                principal=principal_id,
                request_id=request_id,
            )

    def _write_eval_artifact(self, result: dict, *, task_ctx: Optional[TaskContext]) -> None:
        if not (self.bot.task_store and task_ctx and result.get("type") == "evals"):
            return
        try:
            self.bot.task_store.write_artifact(
                task_ctx.task_id,
                category="eval_report",
                label="Eval report",
                filename="eval_report.json",
                content=json.dumps(result.get("data", {}), indent=2, sort_keys=True) + "\n",
                media_type="application/json",
            )
        except BEST_EFFORT_ARTIFACT_ERRORS:
            pass

    async def process_command(
        self,
        raw_command: str,
        *,
        principal: str = "anonymous",
        request_id: str = "",
        roles: Optional[list[str]] = None,
        approval_context: Optional[dict] = None,
        task_context: Optional[TaskContext] = None,
        security_context: Optional[SecurityContext] = None,
    ) -> dict:
        if not raw_command or not raw_command.strip():
            return {"success": False, "output": "Empty command.", "type": "error"}

        start_time = time.perf_counter()
        stripped_command = raw_command.strip()
        principal_id = principal or (task_context.principal if task_context else "") or "anonymous"
        trace_request_id = request_id or (task_context.request_id if task_context else "") or ""
        roles = roles or []
        explicit_security_context = security_context is not None
        if security_context is not None:
            try:
                require_authorized(security_context, required_capability="task.execute")
                self._require_remote_command_surface(stripped_command, security_context)
                if task_context:
                    require_authorized(security_context, principal_id=task_context.principal, org_id=task_context.org_id)
                    if security_context.task_id and security_context.task_id != task_context.task_id:
                        raise AuthorizationError("task_mismatch")
            except AuthorizationError as exc:
                return {"success": False, "output": str(exc), "type": "authorization_error"}
        security_context = security_context or SecurityContext.from_legacy(
            principal=principal_id,
            org_id=task_context.org_id if task_context else "default",
            roles=roles,
            request_id=trace_request_id,
            task_id=task_context.task_id if task_context else "",
            parent_task_id=task_context.parent_task_id if task_context else "",
            auth_source="legacy",
        )
        principal_id = security_context.principal_id
        trace_request_id = security_context.request_id or trace_request_id
        cache_scope = self._cache_security_scope(security_context)

        effective_approval_context = dict(approval_context or {})
        if approval_context is None:
            effective_approval_context = self._default_approval_context()
        cache_allowed = self._cache_allowed(stripped_command)

        task_ctx = self.bot._create_task_context(
            stripped_command,
            principal=principal_id,
            request_id=trace_request_id,
            task_context=task_context,
            org_id=security_context.org_id,
            security_context=security_context if explicit_security_context else None,
        )
        security_context = security_context.with_task(
            task_ctx.task_id if task_ctx else security_context.task_id,
            task_ctx.parent_task_id if task_ctx else security_context.parent_task_id,
        )
        if explicit_security_context:
            try:
                self.require_final_authorization(
                    stripped_command, principal_id=principal_id, approval_context={}, task_ctx=task_ctx,
                    security_context=security_context, check_approval=False,
                )
            except (AuthorizationError, ValueError) as exc:
                return {"success": False, "output": str(exc), "type": "authorization_error"}
        self._mark_task_running(
            task_ctx,
            raw_command=stripped_command,
            principal_id=principal_id,
            request_id=trace_request_id,
            trace_ctx=None,
        )

        trace_ctx, root_span_id, trace_token = self.bot._start_trace_run(
            stripped_command,
            principal_id,
            trace_request_id,
            task_ctx.task_id if task_ctx else "",
        )
        self._mark_task_running(
            task_ctx,
            raw_command=stripped_command,
            principal_id=principal_id,
            request_id=trace_request_id,
            trace_ctx=trace_ctx,
        )

        if self.bot.cache and cache_allowed:
            cached = self.bot.cache.get(raw_command, security_scope=cache_scope)
            if cached is not None:
                return self._record_cache_hit(
                    cached,
                    task_ctx=task_ctx,
                    trace_ctx=trace_ctx,
                    root_span_id=root_span_id,
                    trace_token=trace_token,
                    principal_id=principal_id,
                    request_id=trace_request_id,
                )
            if self.bot.metrics:
                self.bot.metrics.record_cache(miss=True)

        if self.bot.validator:
            validation = self.bot.validator.validate_command(raw_command)
            if not validation.valid:
                return self._validation_failure(
                    f"Invalid input: {'; '.join(validation.errors)}",
                    task_ctx=task_ctx,
                    trace_ctx=trace_ctx,
                    root_span_id=root_span_id,
                    trace_token=trace_token,
                    principal_id=principal_id,
                    request_id=trace_request_id,
                )
            command = validation.sanitized
        else:
            command = stripped_command

        if self._approval_required(command, effective_approval_context, security_context) and not self._has_server_approval(effective_approval_context):
            return self._authorization_failure(
                "Server-issued approval required for this command.",
                task_ctx=task_ctx,
                trace_ctx=trace_ctx,
                root_span_id=root_span_id,
                trace_token=trace_token,
                principal_id=principal_id,
                request_id=trace_request_id,
            )

        try:
            result = await self._run_route(
                command,
                principal_id=principal_id,
                roles=list(security_context.roles),
                approval_context=effective_approval_context,
                request_id=trace_request_id,
                task_ctx=task_ctx,
                trace_ctx=trace_ctx,
                root_span_id=root_span_id,
                trace_token=trace_token,
                security_context=security_context if explicit_security_context else None,
            )
        except AuthorizationError as exc:
            return self._authorization_failure(
                str(exc), task_ctx=task_ctx, trace_ctx=trace_ctx, root_span_id=root_span_id,
                trace_token=trace_token, principal_id=principal_id, request_id=trace_request_id,
            )

        self._record_archetype_outcome(command, result)
        result = await self._apply_reflection(command, result, trace_ctx, root_span_id)

        latency_ms = (time.perf_counter() - start_time) * 1000
        cmd_type = result.get("type", "unknown")
        task_status = self.bot._infer_task_status(result)

        if self.bot.cache and mutates_state(command):
            # Coarse but correct: any write empties the read cache, so no reader
            # (in any security scope) sees a pre-write result.
            self.bot.cache.clear()
        elif self.bot.cache and cache_allowed:
            self.bot.cache.set(raw_command, result, security_scope=cache_scope)

        self._record_history_and_metrics(
            command=command,
            result=result,
            latency_ms=latency_ms,
            principal_id=principal_id,
            request_id=trace_request_id,
            task_ctx=task_ctx,
        )

        if trace_ctx:
            result.setdefault("data", {})
            result["data"].setdefault("trace", {"run_id": trace_ctx.run_id, "trace_id": trace_ctx.trace_id})
        result = self.bot._decorate_with_task(result, task_ctx, task_status)
        self._write_eval_artifact(result, task_ctx=task_ctx)

        if self.bot.task_store and task_ctx:
            self.bot.task_store.update_status(
                task_ctx.task_id,
                status=task_status,
                summary=result.get("output", "")[:256],
                result=result,
                run_id=trace_ctx.run_id if trace_ctx else "",
                principal=principal_id,
                request_id=trace_request_id,
                event_type="command_result",
                message=result.get("output", "")[:256],
                payload_ref=result.get("type", "unknown"),
            )
        if trace_ctx:
            self.bot._finish_trace_run(
                trace_ctx,
                root_span_id,
                trace_token,
                status="success" if result.get("success", False) else "error",
                cmd_type=cmd_type,
                summary=result.get("output", "")[:256],
                payload_ref=result.get("type", "unknown"),
            )
        return result


async def process_command(
    bot,
    raw_command: str,
    *,
    principal: str = "anonymous",
    request_id: str = "",
    roles: Optional[list[str]] = None,
    approval_context: Optional[dict] = None,
    task_context: Optional[TaskContext] = None,
    security_context: Optional[SecurityContext] = None,
) -> dict:
    return await CommandExecutionService(bot).process_command(
        raw_command,
        principal=principal,
        request_id=request_id,
        roles=roles,
        approval_context=approval_context,
        task_context=task_context,
        security_context=security_context,
    )
