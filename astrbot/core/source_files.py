"""Source-bound uploaded file preparation and Moonshot extraction on HostActions."""

import asyncio
import hashlib
import json
from dataclasses import dataclass

import httpx
from sqlalchemy import select, text

from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.db.po import ExternalActionJob, SourceRevision
from astrbot.core.message.components import File, Reply
from astrbot.core.source_images import OwnedResource
from astrbot.core.utils.shared_reads import SharedReads


@dataclass(frozen=True)
class OriginalFile:
    """Verified source-bound file attachment and its owned local copy."""

    source_id: str
    revision: str
    position: int
    name: str
    resource: OwnedResource


class SourceFiles:
    """Own file preparation using SourceImages and the existing HostActions ledger."""

    def __init__(self, context, *, actions, images, hooks=None):
        self.context = context
        self.actions = actions
        self.images = images
        self.sources = context.sources
        self.database = self.sources.database
        self.hooks = hooks or getattr(context, "companion_hooks", None)
        self.reads = SharedReads()
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(60.0),
        )
        self._closed = False
        self._close_task: asyncio.Task | None = None

    def _current(self, event, domain, key=None, route=None) -> bool:
        if (
            self._closed
            or getattr(self.context, "companion_files", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or self.actions._closed
        ):
            return False
        if self.hooks is not None and not self.hooks.active:
            return False
        if domain is not None and self.context.companion.domain(event) != domain:
            return False
        return True

    def _component_candidates(self, event, component: File):
        matches = []
        direct_id = str(getattr(event.message_obj, "message_id", "") or "")
        for idx, part in enumerate(getattr(event.message_obj, "message", ()) or ()):
            if part is component and direct_id:
                matches.append((direct_id, idx))
            elif isinstance(part, Reply) and part.chain:
                reply_id = str(getattr(part, "id", "") or "")
                for r_idx, item in enumerate(part.chain):
                    if item is component and reply_id:
                        matches.append((reply_id, r_idx))
        return matches

    async def resource(self, event, component) -> OriginalFile:
        """Acquire the exact verified original bytes for one File message component.

        Args:
            event: Actual incoming host event owning the source record.
            component: Actual File object in that message, never a caller path.

        Returns:
            Verified OriginalFile with source identity, revision and OwnedResource.
        """
        if self._closed:
            raise ValueError("SourceFiles owner is closed")
        candidates = (
            self._component_candidates(event, component)
            if isinstance(component, File)
            else []
        )
        if not isinstance(component, File) or len(candidates) != 1:
            raise ValueError("File has no unique original source")
        source_id, position = candidates[0]
        if not await self.sources.wait_for_source(event, source_id):
            raise ValueError("File source commit failed")
        scope = self.sources._scope(event)
        revision = await self.sources.current_revision(event, source_id)
        if not revision:
            raise ValueError("File source revision is unavailable")
        async with self.database.get_db() as session:
            row = await session.get(SourceRevision, (scope, source_id, revision))
        if row is None:
            raise ValueError("File source revision record is missing")
        payload = json.loads(row.content)
        if payload.get("source_kind") == "protocol_accepted":
            raise ValueError("Outbound delivery record is not a user file source")
        assets = [
            item
            for item in payload.get("assets", [])
            if isinstance(item, dict)
            and item.get("position") == position
            and str(item.get("kind", "")).casefold() == "file"
        ]
        if len(assets) != 1:
            raise ValueError("File asset metadata is missing from source revision")
        owned = await self.images.resource(
            event,
            source_id,
            revision,
            position,
            kind="file",
            timeout=60,
        )
        name = (
            getattr(component, "name", None)
            or assets[0].get("name")
            or owned.path.name
            or "Unknown"
        )
        return OriginalFile(
            source_id=source_id,
            revision=revision,
            position=position,
            name=str(name),
            resource=owned,
        )

    async def prepare_attachments(self, event, *, selected_persona=None):
        """Download and verify all direct and quoted File attachments for event."""
        if self._closed:
            return []
        components: list[File] = []
        for part in getattr(event.message_obj, "message", ()) or ():
            if isinstance(part, File):
                components.append(part)
            elif isinstance(part, Reply) and part.chain:
                components.extend(
                    item for item in part.chain or () if isinstance(item, File)
                )
        if not components:
            return []
        return [await self.resource(event, component) for component in components]

    async def prepare(self, event, request, configuration, *, selected_persona=None):
        """Extract verified uploaded files and append results to request.contexts.

        Args:
            event: Actual incoming host event.
            request: Original request receiving full ordered extraction contexts.
            configuration: MainAgentBuildConfig with file_extract settings.
            selected_persona: Optional active persona identity.
        """
        originals = await self.prepare_attachments(
            event, selected_persona=selected_persona
        )
        if not originals:
            return
        if not getattr(request, "prompt", None):
            request.prompt = "总结一下文件里面讲了什么？"
        route = getattr(configuration, "file_extract_prov", None)
        api_key = getattr(configuration, "file_extract_msh_api_key", "") or ""
        if route != "moonshotai":
            raise ValueError("Unsupported file extraction provider")
        if not api_key:
            raise ValueError("Moonshot file extraction is not configured")
        prepared = event.get_extra("_companion_prepared")
        domain = self.context.companion.domain(event)
        source_pairs = list(getattr(request, "context_source_ids", ()) or ())
        for original in originals:
            content = await self._extract(
                event, prepared, original, domain, api_key, route
            )
            request.contexts.append(
                {
                    "role": "system",
                    "content": (
                        "File Extract Results of user uploaded files:\n"
                        f"{content}\nFile Name: {original.name or 'Unknown'}"
                    ),
                }
            )
            source_pairs.append((original.source_id, original.revision))
        request.context_source_ids = tuple(dict.fromkeys(source_pairs))

    async def _extract(self, event, prepared, original, domain, key, route) -> str:
        """Upload once via HostActions and read extracted text from Moonshot.

        Raises:
            RuntimeError: Actual upload is unknown/rejected or content remains unavailable.
        """
        encoded = json.dumps(
            {
                "route": route,
                "sha256": original.resource.sha256,
                "name": original.name,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        signature = hashlib.sha256(key.encode()).hexdigest()
        account = self.actions._account(event)

        async def permitted(actual=event, _request=None):
            return await self._authorized(actual, original, domain, key, route)

        async def generate():
            if not await permitted():
                raise RuntimeError("File extraction authorization changed")
            job_id = None
            file_id = None
            cached_text = None
            async with self.database.get_db() as session:
                existing = (
                    await session.execute(
                        select(ExternalActionJob)
                        .where(
                            ExternalActionJob.account == account,
                            ExternalActionJob.namespace == "file_extract_upload",
                            ExternalActionJob.fingerprint == fingerprint,
                            ExternalActionJob.state == "acknowledged",
                        )
                        .order_by(ExternalActionJob.created_at)
                    )
                ).scalars().first()
                if existing is not None and existing.receipt:
                    rec = json.loads(existing.receipt)
                    if rec.get("key_sig") == signature and rec.get("file_id"):
                        job_id = existing.job_id
                        file_id = rec["file_id"]
                        cached_text = rec.get("extracted_text")
            if isinstance(cached_text, str):
                return cached_text
            if not file_id:
                if not isinstance(prepared, PreparedCompanionInput):
                    raise RuntimeError("File extraction requires a prepared input")

                async def upload():
                    if not await permitted():
                        return {"state": "not_submitted"}
                    body = await asyncio.to_thread(original.resource.path.read_bytes)
                    if hashlib.sha256(body).hexdigest() != original.resource.sha256:
                        return {"state": "not_submitted"}
                    try:
                        response = await self._client.post(
                            "https://api.moonshot.cn/v1/files",
                            headers={"Authorization": f"Bearer {key}"},
                            data={"purpose": "file-extract"},
                            files={"file": (original.name, body)},
                        )
                    except httpx.HTTPError:
                        return {"state": "unknown", "retry_allowed": False}
                    if response.status_code >= 400:
                        return {
                            "state": "rejected",
                            "status": response.status_code,
                        }
                    try:
                        data = response.json()
                    except ValueError:
                        return {"state": "unknown", "retry_allowed": False}
                    uploaded_id = data.get("id") if isinstance(data, dict) else None
                    if not isinstance(uploaded_id, str) or not uploaded_id:
                        return {"state": "unknown", "retry_allowed": False}
                    return {
                        "state": "acknowledged",
                        "file_id": uploaded_id,
                        "key_sig": signature,
                    }

                result = await self.actions.run(
                    event,
                    prepared,
                    "file_extract_upload",
                    {
                        "route": route,
                        "sha256": original.resource.sha256,
                        "name": original.name,
                        "key_sig": signature,
                    },
                    upload,
                    authorize=permitted,
                    retry_not_submitted=True,
                )
                if result.get("state") != "acknowledged" or not result.get("file_id"):
                    raise RuntimeError(
                        "File extraction upload " + result.get("state", "unknown")
                    )
                file_id = result["file_id"]
                job_id = result.get("job_id")
            if not await permitted():
                raise RuntimeError("File extraction configuration changed after upload")
            try:
                content_resp = await self._client.get(
                    f"https://api.moonshot.cn/v1/files/{file_id}/content",
                    headers={"Authorization": f"Bearer {key}"},
                )
            except httpx.HTTPError:
                raise RuntimeError("File extraction content unavailable") from None
            if content_resp.status_code != 200:
                raise RuntimeError("File extraction content unavailable")
            extracted_text = content_resp.text
            if not isinstance(extracted_text, str):
                raise RuntimeError("File extraction content incomplete")
            # The acknowledged ID survives GET errors. A complete body is saved
            # independently of a caller leaving, then checked before consumption.
            if job_id:
                async with self.database.get_db() as session:
                    await session.execute(text("BEGIN IMMEDIATE"))
                    stored = await session.get(ExternalActionJob, job_id)
                    receipt = (
                        json.loads(stored.receipt) if stored and stored.receipt else {}
                    )
                    if stored is not None:
                        receipt["extracted_text"] = extracted_text
                        stored.receipt = json.dumps(
                            receipt, ensure_ascii=False, separators=(",", ":")
                        )
                        await session.commit()
            if not await permitted():
                raise RuntimeError("File extraction authorization changed")
            return extracted_text

        async with self.reads.scope(domain):
            return await self.reads.read(
                domain, ("file_extract", account, fingerprint, signature), generate
            )

    async def _authorized(self, event, original, domain, key, route) -> bool:
        if not self._current(event, domain, key, route):
            return False
        current_rev = await self.sources.current_revision(event, original.source_id)
        if current_rev != original.revision:
            return False
        if self.hooks is not None and event.get_group_id():
            if await self.hooks.admit_group(event) is None:
                return False
        return True

    async def close(self):
        """Close admission and drain owned file extraction reads."""
        self._closed = True
        if self._close_task is None:

            async def drain():
                try:
                    await self.reads.close()
                finally:
                    await self._client.aclose()

            self._close_task = asyncio.create_task(drain())
        await asyncio.shield(self._close_task)
