"""K2 Rebuildable Experience Link View (Project Iris Ch.00.2 / Ch.02.9 / Ch.04.2 / Ch.04.12).

A pure, deterministic, rebuildable relationship projection over existing
versioned source/work/receipt identifiers.

Invariants:
- NEVER duplicates message/artwork body text.
- Scope-first filtering: invisible/unauthorized members leave ZERO count,
  placeholder, edge name, or thumbnail traces in caller slices.
- Transitive ancestor-dependency revocation (Ch.02.9 Diamond Dependency / #98):
  if ANY ancestor source in a member's or edge's lineage is revoked, every
  derived branch (desk card, diary link, MRI edge) is immediately blocked,
  while independently authorized nodes/text remain intact.
- Deterministic double-rebuild idempotency (Matrix #76): rebuilding twice from
  the same source records yields identical ordered member and edge sets.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from .turn_view import TurnScope

MemberRole = Literal[
    "origin",
    "version",
    "selected_by_owner",
    "preferred_by_companion",
    "latest_generated",
    "desk_card",
    "diary_bookmark",
    "delivery_receipt",
    "reply_turn",
    "followup_item",
    "dream_view",
    "music_track",
    "independent_note",
]

EdgeRelation = Literal[
    "replied_to",
    "rescheduled_to",
    "superseded_by",
    "selected_as",
    "preferred_as",
    "cancelled_by",
    "delivered_to",
    "next_version_of",
    "derived_from",
    "corrected_to",
    "quoted_in",
]


@dataclass(frozen=True, slots=True)
class ExperienceMember:
    """One source/version participating in an experience without copying content."""

    domain: str
    experience_key: str
    source_kind: str
    source_key: str
    revision: str
    role: str
    occurred_at: float
    visibility: str = "domain_private"
    actor: str = ""
    ancestor_deps: tuple[tuple[str, str], ...] = ()

    def member_id(self) -> tuple[str, str, str, str]:
        return (self.source_kind, self.source_key, self.revision, self.role)

    def dependency_closure(self) -> frozenset[tuple[str, str]]:
        own = (self.source_key, self.revision)
        return frozenset((own, *self.ancestor_deps))


@dataclass(frozen=True, slots=True)
class ExperienceEdge:
    """A proven, versioned, permission-scoped relation between two members."""

    experience_key: str
    left_key: str
    left_revision: str
    relation: str
    right_key: str
    right_revision: str
    proof_ref: str
    domain: str
    visibility: str = "domain_private"
    valid_from: float | None = None
    valid_to: float | None = None
    ancestor_deps: tuple[tuple[str, str], ...] = ()

    def edge_id(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.left_key,
            self.left_revision,
            self.relation,
            self.right_key,
            self.right_revision,
            self.proof_ref,
        )


@dataclass(frozen=True, slots=True)
class ExperienceSlice:
    """Audience-filtered, hop-bounded projection of an experience."""

    experience_key: str
    members: tuple[ExperienceMember, ...]
    edges: tuple[ExperienceEdge, ...]
    owner_selected: tuple[ExperienceMember, ...]
    companion_preferred: tuple[ExperienceMember, ...]
    latest_generated: tuple[ExperienceMember, ...]


class ExperienceGraph:
    """Deterministic in-memory projection rebuilt purely from authoritative records."""

    def __init__(self) -> None:
        self._members: dict[tuple[str, str, str, str, str], ExperienceMember] = {}
        self._edges: dict[tuple[str, str, str, str, str, str, str], ExperienceEdge] = {}
        # Reverse index: (source_key, revision) -> set of dependent keys
        self._rev_members: dict[tuple[str, str], set[tuple[str, str, str, str, str]]] = {}
        self._rev_edges: dict[tuple[str, str], set[tuple[str, str, str, str, str, str, str]]] = {}
        self._revoked_sources: set[tuple[str, str]] = set()
        self._revoked_source_ids: set[str] = set()
        self._revoked_cross_grants: set[tuple[str, str]] = set()  # (source_key, target_domain)
        self._source_home_domains: dict[str, str] = {}

    @classmethod
    def rebuild(
        cls,
        *,
        members: Iterable[ExperienceMember],
        edges: Iterable[ExperienceEdge],
        revoked_sources: Iterable[tuple[str, str]] = (),
        revoked_source_ids: Iterable[str] = (),
        revoked_cross_grants: Iterable[tuple[str, str]] = (),
    ) -> ExperienceGraph:
        """Deterministically build an ExperienceGraph from raw records (idempotent)."""
        graph = cls()
        for m in sorted(
            members,
            key=lambda x: (
                x.experience_key,
                x.occurred_at,
                x.source_kind,
                x.source_key,
                x.revision,
                x.role,
            ),
        ):
            graph.add_member(m)
        for e in sorted(
            edges,
            key=lambda x: (
                x.experience_key,
                x.left_key,
                x.left_revision,
                x.relation,
                x.right_key,
                x.right_revision,
                x.proof_ref,
            ),
        ):
            graph.add_edge(e)
        for src_key, rev in revoked_sources:
            graph.revoke_source(src_key, rev)
        for src_id in revoked_source_ids:
            graph.revoke_source_id(src_id)
        for src_key, target_domain in revoked_cross_grants:
            graph.revoke_cross_domain_grant(src_key, target_domain)
        return graph

    def add_member(self, member: ExperienceMember) -> None:
        key = (
            member.experience_key,
            member.source_kind,
            member.source_key,
            member.revision,
            member.role,
        )
        self._members[key] = member
        self._source_home_domains.setdefault(member.source_key, member.domain)
        for dep in member.dependency_closure():
            self._rev_members.setdefault(dep, set()).add(key)

    def add_edge(self, edge: ExperienceEdge) -> None:
        key = (
            edge.experience_key,
            edge.left_key,
            edge.left_revision,
            edge.relation,
            edge.right_key,
            edge.right_revision,
            edge.proof_ref,
        )
        self._edges[key] = edge
        deps = {
            (edge.left_key, edge.left_revision),
            (edge.right_key, edge.right_revision),
            *edge.ancestor_deps,
        }
        for dep in deps:
            self._rev_edges.setdefault(dep, set()).add(key)

    def revoke_source(self, source_key: str, revision: str = "") -> None:
        """Immediately block a source version (or all revisions if revision=='')."""
        if not revision:
            self._revoked_source_ids.add(source_key)
        else:
            self._revoked_sources.add((source_key, revision))

    def revoke_source_id(self, source_key: str) -> None:
        """Immediately block all revisions of source_key and every transitive dependent."""
        self._revoked_source_ids.add(source_key)

    def revoke_cross_domain_grant(self, source_key: str, target_domain: str) -> None:
        """Revoke cross-domain access (e.g. desk->DM grant) while keeping home domain intact."""
        self._revoked_cross_grants.add((source_key, target_domain))

    def _deps_revoked(
        self,
        deps: Iterable[tuple[str, str]],
        *,
        viewer_domain: str,
        home_domain: str = "",
    ) -> bool:
        for src_key, rev in deps:
            if src_key in self._revoked_source_ids:
                return True
            if (src_key, rev) in self._revoked_sources:
                return True
            if not rev and any(k == src_key for k, _ in self._revoked_sources):
                return True
            dep_home = self._source_home_domains.get(src_key, home_domain)
            if (src_key, viewer_domain) in self._revoked_cross_grants and dep_home != viewer_domain:
                return True
        return False

    def _transitive_deps(
        self, seed_deps: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Walk multi-hop parent dependencies across both member ancestor_deps and edges."""
        visited: set[tuple[str, str]] = set()
        queue: list[tuple[str, str]] = list(seed_deps)
        # Pre-index source_key -> direct parent deps from registered members and edges
        parents_by_key: dict[str, set[tuple[str, str]]] = {}
        for member in self._members.values():
            p_set = parents_by_key.setdefault(member.source_key, set())
            for dep in member.ancestor_deps:
                p_set.add(dep)
        _DERIVATION_RELATIONS = frozenset(
            {"derived_from", "replied_to", "reply_to", "child_of"}
        )
        for edge in self._edges.values():
            if edge.relation in _DERIVATION_RELATIONS:
                p_set = parents_by_key.setdefault(edge.right_key, set())
                p_set.add((edge.left_key, edge.left_revision))
                for dep in edge.ancestor_deps:
                    p_set.add(dep)

        while queue:
            cur = queue.pop()
            if cur in visited:
                continue
            visited.add(cur)
            cur_key = cur[0]
            for parent_dep in parents_by_key.get(cur_key, ()):
                if parent_dep not in visited:
                    queue.append(parent_dep)
        return visited

    def _member_visible(self, m: ExperienceMember, scope: TurnScope) -> bool:
        if not scope.allows_visibility(m.visibility, origin_domain=m.domain):
            # Also permit cross-domain owner-private desk->DM only if owner verified & not revoked
            if not (
                m.visibility == "owner_private"
                and scope.owner_verified
                and scope.viewer_kind == "owner_private"
            ):
                return False
        closure = self._transitive_deps(m.dependency_closure())
        if self._deps_revoked(
            closure, viewer_domain=scope.domain, home_domain=m.domain
        ):
            return False
        return True

    def _edge_visible(
        self,
        e: ExperienceEdge,
        scope: TurnScope,
        visible_node_pairs: set[tuple[str, str]],
        as_of: float | None,
    ) -> bool:
        if not scope.allows_visibility(e.visibility, origin_domain=e.domain):
            return False
        if as_of is not None:
            if e.valid_from is not None and as_of < e.valid_from:
                return False
            if e.valid_to is not None and as_of >= e.valid_to:
                return False
        if (e.left_key, e.left_revision) not in visible_node_pairs:
            return False
        if (e.right_key, e.right_revision) not in visible_node_pairs:
            return False
        all_deps = self._transitive_deps(
            (
                (e.left_key, e.left_revision),
                (e.right_key, e.right_revision),
                *e.ancestor_deps,
            )
        )
        if self._deps_revoked(all_deps, viewer_domain=scope.domain, home_domain=e.domain):
            return False
        return True

    def query_experience(
        self,
        experience_key: str,
        scope: TurnScope,
        *,
        seed_source_key: str | None = None,
        max_hops: int = 2,
        as_of: float | None = None,
        limit: int = 64,
    ) -> ExperienceSlice:
        """Read scope-filtered, hop-bounded experience slice without leaking invisible nodes."""
        visible_members = [
            m
            for m in self._members.values()
            if m.experience_key == experience_key and self._member_visible(m, scope)
        ]
        visible_members.sort(
            key=lambda x: (x.occurred_at, x.source_kind, x.source_key, x.revision, x.role)
        )
        visible_pairs = {(m.source_key, m.revision) for m in visible_members}
        visible_edges = [
            e
            for e in self._edges.values()
            if e.experience_key == experience_key
            and self._edge_visible(e, scope, visible_pairs, as_of)
        ]
        visible_edges.sort(
            key=lambda x: (
                x.left_key,
                x.left_revision,
                x.relation,
                x.right_key,
                x.right_revision,
                x.proof_ref,
            )
        )

        if seed_source_key is not None:
            reachable_keys: set[str] = {
                m.source_key for m in visible_members if m.source_key == seed_source_key
            }
            frontier: deque[tuple[str, int]] = deque((k, 0) for k in reachable_keys)
            while frontier:
                cur, depth = frontier.popleft()
                if depth >= max_hops:
                    continue
                for e in visible_edges:
                    nxt = None
                    if e.left_key == cur:
                        nxt = e.right_key
                    elif e.right_key == cur:
                        nxt = e.left_key
                    if nxt and nxt not in reachable_keys:
                        reachable_keys.add(nxt)
                        frontier.append((nxt, depth + 1))
            visible_members = [m for m in visible_members if m.source_key in reachable_keys]
            visible_edges = [
                e
                for e in visible_edges
                if e.left_key in reachable_keys and e.right_key in reachable_keys
            ]

        bounded_members = tuple(visible_members[: max(0, limit)])
        bounded_pairs = {(m.source_key, m.revision) for m in bounded_members}
        bounded_edges = tuple(
            e
            for e in visible_edges
            if (e.left_key, e.left_revision) in bounded_pairs
            and (e.right_key, e.right_revision) in bounded_pairs
        )

        return ExperienceSlice(
            experience_key=experience_key,
            members=bounded_members,
            edges=bounded_edges,
            owner_selected=tuple(
                m for m in bounded_members if m.role == "selected_by_owner"
            ),
            companion_preferred=tuple(
                m for m in bounded_members if m.role == "preferred_by_companion"
            ),
            latest_generated=tuple(
                m for m in bounded_members if m.role == "latest_generated"
            ),
        )

    def reverse_dependents(self, source_key: str, revision: str) -> dict[str, int]:
        """Count indexed reverse dependents (for internal maintenance/diagnostics only)."""
        return {
            "members": len(self._rev_members.get((source_key, revision), ())),
            "edges": len(self._rev_edges.get((source_key, revision), ())),
        }

    def snapshot_signature(self) -> tuple[tuple[ExperienceMember, ...], tuple[ExperienceEdge, ...]]:
        """Deterministic tuple representation for double-rebuild idempotency verification."""
        return (
            tuple(
                sorted(
                    self._members.values(),
                    key=lambda x: (
                        x.experience_key,
                        x.occurred_at,
                        x.source_kind,
                        x.source_key,
                        x.revision,
                        x.role,
                    ),
                )
            ),
            tuple(
                sorted(
                    self._edges.values(),
                    key=lambda x: (
                        x.experience_key,
                        x.left_key,
                        x.left_revision,
                        x.relation,
                        x.right_key,
                        x.right_revision,
                        x.proof_ref,
                    ),
                )
            ),
        )
