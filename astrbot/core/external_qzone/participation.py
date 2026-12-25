"""Automatic QQ-space roles consume the original source and paid-stage owners."""

import inspect
import secrets
import time

_PRE_SUBMIT_REASONS = frozenset(
    {
        "unresolved_comment",
        "unresolved_comment_generation",
        "already_commented",
        "automation_changed",
        "participation_route_unavailable",
        "participation_provider_changed",
        "comment_generation_unavailable",
        "comment_evidence_changed",
        "comment_image_evidence_unavailable",
        "participation_continuity_changed",
        "completed_generation_intent_changed",
        "comment_evidence_unavailable",
    }
)


def _supports_observer(callable_obj) -> bool:
    """Return True when callable_obj accepts an ``observer`` keyword argument."""
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    return "observer" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _merge_tri_state(values: list) -> bool | None:
    """Aggregate per-stage bool/None signals without fabricating proof."""
    if not values:
        return False
    if any(v is True for v in values):
        return True
    if any(v is None for v in values):
        return None
    return False


class HostQzoneParticipation:
    """Join configured decisions and actual effects without another model loop."""

    def __init__(self, actions):
        self.actions = actions
        self.service = actions.service

    async def run(
        self,
        event,
        prepared,
        *,
        source_id,
        expected_revision,
        like_after_comment=False,
        trace: dict | None = None,
    ):
        """Decide once or use explicit roles, then publish only the final comment.

        Args:
            event: Source-bound original event; scheduled grants are checked by service.
            prepared: Original immutable source and persona authority.
            source_id: Exact complete primary post, not its forwarded author.
            expected_revision: Exact evidence version selected before generation.
            like_after_comment: A separate effect only after actual comment success.
            trace: Optional request-scoped, content-free stage observation dictionary.

        Returns:
            Actual effect receipts, voluntary silence, or a nonpublication outcome.
        """
        drafts = self.actions.drafts
        settings = self.service.configuration.get("llm", {})
        run_corr = (
            trace.get("correlation_id")
            if isinstance(trace, dict)
            and isinstance(trace.get("correlation_id"), str)
            and trace.get("correlation_id")
            else secrets.token_hex(6)
        )
        if isinstance(trace, dict):
            trace.update(
                {
                    "correlation_id": run_corr,
                    "candidate_selected": True,
                    "stage_observations": [],
                    "stages_configured": [],
                    "stages_run": [],
                    "stage_ms": {},
                    "provider_changed": False,
                    "entered_llm_generate": False,
                    "adapter_guard_passed": False,
                    "entered_adapter": False,
                    "transport_attempted": False,
                    "response_received": False,
                    "valid_result": False,
                    "decision_adopted": False,
                    "reused_receipt_count": 0,
                    "provider_attempts": 0,
                    "transmitted_to_provider": False,
                }
            )
        try:
            if (
                not isinstance(settings, dict)
                or type(settings.get("comment_pipeline_enabled", True)) is not bool
            ):
                raise ValueError("Invalid configured participation mode")
            stages = ["execution"]
            routes = {}
            if settings.get("comment_pipeline_enabled", True):
                role_keys = (
                    "comment_judgment_provider_id",
                    "comment_reasoning_provider_id",
                    "comment_execution_provider_id",
                )
                if any(
                    not isinstance(settings.get(key, ""), str)
                    for key in (*role_keys, "comment_provider_id")
                ):
                    raise ValueError("Invalid configured participation provider")
                if any(bool(settings.get(key, "")) for key in role_keys):
                    for role in ("judgment", "reasoning", "execution"):
                        definition, provider = await drafts._definition(
                            event,
                            source_id,
                            expected_revision,
                            stage=role,
                            include_continuity=False,
                        )
                        routes[role] = (definition["provider_id"], provider)
                    stages = (
                        ["decision"]
                        if len({identity for identity, _provider in routes.values()})
                        == 1
                        else ["judgment", "reasoning", "execution"]
                    )
                else:
                    definition, provider = await drafts._definition(
                        event,
                        source_id,
                        expected_revision,
                        stage="decision",
                        include_continuity=False,
                    )
                    routes["decision"] = (definition["provider_id"], provider)
                    stages = ["decision"]
            else:
                definition, provider = await drafts._definition(
                    event,
                    source_id,
                    expected_revision,
                    stage="execution",
                    include_continuity=False,
                )
                routes["execution"] = (definition["provider_id"], provider)
        except (ValueError, TypeError, KeyError, AttributeError):
            if isinstance(trace, dict):
                trace["outcome_kind"] = "route_unavailable"
                trace["transmitted_to_provider"] = False
            return {
                "state": "not_submitted",
                "reason": "participation_route_unavailable",
            }

        if isinstance(trace, dict):
            trace["stages_configured"] = list(stages)
            trace["provider_mode"] = (
                "single_call" if len(stages) == 1 else "multi_stage"
            )

        async def current_providers():
            """Do not finish a suspended pipeline with replaced original providers."""
            return all(
                self.service.context.get_provider_by_id(identity) is provider
                for identity, provider in routes.values()
            )

        accepts_observer = _supports_observer(drafts.comment)
        stage_observations: list[dict] = []

        def _sync_trace_signals():
            if not isinstance(trace, dict):
                return
            trace["stage_observations"] = list(stage_observations)
            trace["entered_llm_generate"] = any(
                obs.get("entered_llm_generate") is True for obs in stage_observations
            )
            trace["adapter_guard_passed"] = any(
                obs.get("adapter_guard_passed") is True for obs in stage_observations
            )
            trace["entered_adapter"] = _merge_tri_state(
                [obs.get("entered_adapter") for obs in stage_observations]
            )
            trace["transport_attempted"] = _merge_tri_state(
                [obs.get("transport_attempted") for obs in stage_observations]
            )
            trace["response_received"] = any(
                obs.get("response_received") is True for obs in stage_observations
            )
            trace["valid_result"] = any(
                obs.get("valid_result") is True for obs in stage_observations
            )
            trace["decision_adopted"] = any(
                obs.get("decision_adopted") is True for obs in stage_observations
            )
            trace["reused_receipt_count"] = sum(
                1 for obs in stage_observations if obs.get("reused_receipt") is True
            )
            trace["provider_attempts"] = sum(
                int(obs.get("provider_attempts") or 0) for obs in stage_observations
            )
            trace["transmitted_to_provider"] = _merge_tri_state(
                [obs.get("transmitted_to_provider") for obs in stage_observations]
            )

        previous, bindings = [], []
        for idx, stage in enumerate(stages):
            if not await current_providers():
                if isinstance(trace, dict):
                    trace["provider_changed"] = True
                    trace["outcome_kind"] = "provider_changed"
                    _sync_trace_signals()
                return {
                    "state": "not_submitted",
                    "reason": "participation_provider_changed",
                }
            stage_corr = f"{run_corr}:{idx}:{stage}"
            stage_obs: dict = {"correlation_id": stage_corr, "stage": stage}
            stage_started = time.monotonic()
            if accepts_observer:
                result = await drafts.comment(
                    event,
                    prepared,
                    source_id,
                    expected_revision,
                    stage=stage,
                    previous=previous,
                    observer=stage_obs,
                )
            else:
                result = await drafts.comment(
                    event,
                    prepared,
                    source_id,
                    expected_revision,
                    stage=stage,
                    previous=previous,
                )
            elapsed_ms = round((time.monotonic() - stage_started) * 1000, 2)
            # Never infer transmitted=True by excluding reason names.
            has_direct_proof = "stage_started" in stage_obs and (
                "transmitted_to_provider" in stage_obs
            )
            if not has_direct_proof:
                res_state = result.get("state") if isinstance(result, dict) else None
                res_reason = result.get("reason") if isinstance(result, dict) else None
                provably_not_sent = (
                    res_state in {"not_submitted", "permission_denied"}
                    or res_reason in _PRE_SUBMIT_REASONS
                )
                stage_obs.update(
                    {
                        "stage_started": True,
                        "request_assembled": None if not provably_not_sent else False,
                        "entered_llm_generate": None if not provably_not_sent else False,
                        "adapter_guard_invoked": None if not provably_not_sent else False,
                        "adapter_guard_passed": None if not provably_not_sent else False,
                        "entered_adapter": None if not provably_not_sent else False,
                        "transport_attempted": None if not provably_not_sent else False,
                        "response_received": None if not provably_not_sent else False,
                        "valid_result": res_state == "acknowledged",
                        "decision_adopted": False,
                        "reused_receipt": False,
                        "provider_attempts": 0 if provably_not_sent else None,
                        "transmitted_to_provider": False if provably_not_sent else None,
                        "stage_stopped": "unobserved",
                        "reason": res_reason if isinstance(res_reason, str) else "",
                    }
                )
            stage_obs["elapsed_ms"] = elapsed_ms
            stage_observations.append(stage_obs)
            if isinstance(trace, dict):
                trace["stages_run"].append(stage)
                trace["stage_ms"][stage] = elapsed_ms
                _sync_trace_signals()
            if result.get("state") != "acknowledged":
                if isinstance(trace, dict):
                    res_reason = result.get("reason")
                    tx = stage_obs.get("transmitted_to_provider")
                    if res_reason == "comment_evidence_changed" and tx is False:
                        trace["outcome_kind"] = "pre_submit_source_changed"
                    elif (
                        res_reason == "comment_image_evidence_unavailable"
                        and tx is False
                    ):
                        trace["outcome_kind"] = "pre_submit_media_unavailable"
                    elif (
                        res_reason == "participation_continuity_changed"
                        and tx is False
                    ):
                        trace["outcome_kind"] = "pre_submit_continuity_changed"
                    elif (
                        stage_obs.get("stage_stopped") == "adapter_guard"
                        and stage_obs.get("adapter_guard_passed") is False
                    ):
                        trace["provider_changed"] = True
                        trace["outcome_kind"] = "provider_changed"
                    elif result.get("state") in {"unknown", "requested"} or tx is None:
                        trace["outcome_kind"] = "generation_unknown"
                    else:
                        trace["outcome_kind"] = "generation_failed"
                return {
                    key: result[key]
                    for key in ("state", "reason", "job_id", "retry_allowed")
                    if key in result
                }
            bindings.append(
                {
                    "stage": stage,
                    "previous": list(previous),
                    "fingerprint": result["generation_binding"],
                }
            )
            decision = result.get("decision")
            if decision is not None and decision["action"] == "skip":
                stage_obs["decision_adopted"] = True
                if isinstance(trace, dict):
                    trace["outcome_kind"] = "skip"
                    _sync_trace_signals()
                return {"state": "skipped", "reason": decision.get("reason", "")}
            if stage in {"decision", "execution"}:
                text = (
                    decision["comment"].strip()
                    if decision is not None
                    else result["content"]
                )
                break
            stage_obs["decision_adopted"] = True
            previous.append(
                {"stage": stage, "interpretation": decision or result["content"]}
            )
        if not await current_providers():
            if isinstance(trace, dict):
                trace["provider_changed"] = True
                trace["outcome_kind"] = "provider_changed"
                _sync_trace_signals()
            return {
                "state": "not_submitted",
                "reason": "participation_provider_changed",
            }
        if stage_observations:
            stage_observations[-1]["decision_adopted"] = True
        if isinstance(trace, dict):
            trace["outcome_kind"] = "comment"
            _sync_trace_signals()
        result = await self.actions.comment(
            event,
            prepared,
            source_id=source_id,
            expected_revision=expected_revision,
            text=text,
            generation_binding={"stages": bindings},
            provider_guard=current_providers,
        )
        if isinstance(trace, dict):
            trace["comment_state"] = result.get("state")
        if not like_after_comment or result.get("state") != "acknowledged":
            return result
        liked = await self.actions.like(
            event, prepared, source_id=source_id, expected_revision=expected_revision
        )
        if isinstance(trace, dict):
            trace["like_state"] = liked.get("state")
        return {
            "state": "acknowledged"
            if liked.get("state") == "acknowledged"
            else "partial",
            "comment": result,
            "like": liked,
        }
