"""Request-local summary pressure without mixing archive size and billed totals."""

import hashlib
import json
from dataclasses import dataclass

from astrbot.core.agent.message import Message


def _fingerprint(value):
    """Identify canonical records and local provider views without retaining them.

    Args:
        value: Native model data or canonical persisted records.

    Returns:
        A local equality digest, never an authorization or a token count.
    """
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


@dataclass(frozen=True)
class SummaryPressure:
    """A saved record/view identity and labelled actual versus estimated pressure."""

    canonical_hash: str
    view_hash: str
    fixed_estimate: int
    actual_tokens: int

    @classmethod
    def capture(cls, records, native, response, *, tools, counter, trust_usage=True):
        """Capture the actual saved request footprint without retaining private data.

        Args:
            records: Exact successfully saved original canonical record values.
            native: Actual original runner view with the completed native tail.
            response: Final response, whose context_usage is the last call only.
            tools: Actual tools admitted for this provider, including light schemas.
            counter: Original configured local token counter.
            trust_usage: False when a projected request has no captured view.

        Returns:
            Hashes and numbers only. Fixed persona, temporary parts and tool schema
            are local estimates. Billing/AgentStats totals are never consumed.
        """
        body, fixed = [], []
        skipped_system = False
        for message in native:
            if message.role == "system" and not skipped_system:
                skipped_system = True
                fixed.append(message)
                continue
            if message.role in {"user", "assistant"} and message._no_save:
                fixed.append(message)
                continue
            data = message.model_dump()
            if isinstance(message.content, list):
                temporary = [part for part in message.content if part._no_save]
                if temporary:
                    fixed.append(Message(role=message.role, content=temporary))
                data["content"] = [
                    part.model_dump() for part in message.content if not part._no_save
                ]
            body.append(data)
        if tools:
            # Canonical tool schemas estimate the actual selected definitions;
            # this is not a claim of exact protocol/provider tokenization.
            fixed.append(
                Message(
                    role="system",
                    content=json.dumps(
                        tools.openai_schema(), ensure_ascii=False, separators=(",", ":")
                    ),
                )
            )
        usage = None
        if trust_usage and response is not None:
            usage = (
                response.context_usage
                if response.context_usage is not None
                else response.usage
            )
        return cls(
            _fingerprint(records),
            _fingerprint(body),
            counter.count_tokens(fixed),
            usage.total if usage is not None else 0,
        )

    def occupancy(self, records, projected, *, counter):
        """Choose actual last-request occupancy only for the same saved provider view.

        Args:
            records: Current complete canonical database snapshot.
            projected: Current authorized completed-summary view of that snapshot.
            counter: Original configured local estimator.

        Returns:
            Explicit last_request or local_estimate basis and its count. Appended,
            corrected or newly summarized views cannot reuse stale actual usage.
        """
        matches = self.canonical_hash == _fingerprint(records)
        if (
            matches
            and self.actual_tokens > 0
            and self.view_hash
            == _fingerprint([message.model_dump() for message in projected])
        ):
            return {"basis": "last_request", "tokens": self.actual_tokens}
        return {
            "basis": "local_estimate",
            "tokens": counter.count_tokens(projected)
            + (self.fixed_estimate if matches else 0),
        }
