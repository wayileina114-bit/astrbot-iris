"""Bailian Qwen Audio 3.1 speech recognition."""

import asyncio
import base64
import copy
import inspect
import json
import mimetypes
import time
from contextlib import aclosing
from pathlib import Path
from urllib.parse import urlparse

import aiohttp

from astrbot.core.utils.media_utils import MediaResolver

from ..entities import ProviderType
from ..provider import STTProvider
from ..register import register_provider_adapter


class ASRTaskExpired(ValueError):
    """A task has an explicit terminal failure or no longer exists."""


class ASRSubmissionRejected(ValueError):
    """The API explicitly refused to create the transcription task."""


_TRANSCRIPTION_PATH = "/services/audio/asr/transcription"
DEFAULT_STT_PIPELINE_TIMEOUT_SECONDS = 60.0
_SUBMISSION_REJECTION_CODES = {
    401: {"InvalidApiKey", "invalid_api_key"},
    403: {
        "AccessDenied",
        "access_denied",
        "Arrearage",
        "isv.OUT_OF_SERVICE",
        "AllocationQuota.FreeTierOnly",
    },
    429: {"Throttling.AllocationQuota", "Throttling.RateQuota", "insufficient_quota"},
}


class _SizedAudioPayload(aiohttp.payload.AsyncIterablePayload):
    """Stream an audio file with a known Content-Length for OSS POST uploads."""

    def __init__(self, value, size: int, content_type: str):
        super().__init__(value, content_type=content_type)
        self._size = int(size)

    @property
    def size(self) -> int:
        return self._size


@register_provider_adapter(
    "qwen_audio_stt_api",
    "Bailian Qwen Audio ASR",
    provider_type=ProviderType.SPEECH_TO_TEXT,
)
class QwenAudioSTTProvider(STTProvider):
    native_file_formats = frozenset(
        {
            "aac",
            "amr",
            "avi",
            "flac",
            "flv",
            "m4a",
            "mkv",
            "mov",
            "mp3",
            "mp4",
            "mpeg",
            "ogg",
            "opus",
            "wav",
            "webm",
            "wma",
        }
    )

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.set_model(
            provider_config.get("model", "qwen-audio-3.1-asr-flash-filetrans")
        )
        keys = provider_config.get("key") or provider_config.get("api_key") or ""
        self.api_key = keys[0] if isinstance(keys, list) and keys else str(keys)
        base = provider_config.get("api_base", "https://dashscope.aliyuncs.com").rstrip(
            "/"
        )
        if not base.endswith("/api/v1"):
            base += "/api/v1"
        self.api_base = base
        raw_timeout = provider_config.get("timeout")
        try:
            parsed_timeout = float(raw_timeout) if raw_timeout is not None else 0.0
        except (TypeError, ValueError):
            parsed_timeout = 0.0
        self.pipeline_timeout: float = (
            parsed_timeout
            if parsed_timeout > 0
            else DEFAULT_STT_PIPELINE_TIMEOUT_SECONDS
        )
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()

    async def _session_for_request(self) -> aiohttp.ClientSession:
        async with self._session_lock:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=60)
                )
            return self._session

    async def terminate(self) -> None:
        async with self._session_lock:
            if self._session is not None and not self._session.closed:
                await self._session.close()
            self._session = None

    async def _request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        *,
        return_usage: bool = False,
        headers: dict | None = None,
        params: dict | None = None,
        json_body: dict | None = None,
        **kwargs,
    ):
        """Issue one authenticated Bailian DashScope JSON request.

        Raises:
            ValueError: The API explicitly rejects or cannot complete this request.
            ASRSubmissionRejected: A recognized error confirms no task was created.
            ASRTaskExpired: A previously known task no longer exists.
        """
        req_headers = {
            "Authorization": f"Bearer {self.api_key}",
            **(headers or {}),
        }
        if json_body is not None and "json" not in kwargs:
            kwargs["json"] = json_body
        url = self.api_base + path
        async with session.request(
            method, url, headers=req_headers, params=params, **kwargs
        ) as r:
            if r.status >= 400:
                if (
                    method == "GET"
                    and path.startswith("/tasks/")
                    and 400 <= r.status < 500
                    and r.status not in {408, 429}
                ):
                    if r.status == 404:
                        raise ASRTaskExpired("ASR task no longer exists")
                    raise ASRTaskExpired(f"HTTP_{r.status}")
                if (
                    method == "POST"
                    and path == _TRANSCRIPTION_PATH
                    and 400 <= r.status < 500
                ):
                    try:
                        error = await r.json()
                    except (ValueError, aiohttp.ContentTypeError):
                        error = None
                    has_task_payload = isinstance(error, dict) and any(
                        error.get(key) for key in ("output", "data", "task_id")
                    )
                    code = (
                        error.get("code")
                        if isinstance(error, dict)
                        and isinstance(error.get("code"), str)
                        else ""
                    )
                    if r.status == 429:
                        if (
                            not has_task_payload
                            and code in _SUBMISSION_REJECTION_CODES[429]
                        ):
                            raise ASRSubmissionRejected(code)
                    elif r.status != 408 and not has_task_payload:
                        raise ASRSubmissionRejected(code or f"HTTP_{r.status}")
                raise ValueError(f"Bailian ASR HTTP {r.status}")
            data = await r.json()
            if not isinstance(data, dict):
                raise ValueError("Bailian ASR rejected request")
            output = data.get("output") if "output" in data else data.get("data")
            if not isinstance(output, dict):
                raise ValueError("Bailian ASR rejected request")
            if return_usage:
                return output, data.get("usage")
            return output

    async def _upload(self, session: aiohttp.ClientSession, path: Path) -> str:
        """Upload one local audio file to DashScope temporary OSS storage."""
        before = path.stat()
        policy = await self._request(
            session,
            "GET",
            "/uploads",
            params={"action": "getPolicy", "model": self.model_name},
        )
        upload_host = str(policy.get("upload_host") or "")
        host = urlparse(upload_host)
        if (
            host.scheme != "https"
            or not (host.hostname or "").endswith(".aliyuncs.com")
        ):
            raise ValueError("Unexpected ASR upload host")
        upload_dir = str(policy.get("upload_dir") or "").strip("/")
        key = f"{upload_dir}/{path.name}" if upload_dir else path.name
        content_type = (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        fields = {
            "OSSAccessKeyId": str(policy["oss_access_key_id"]),
            "Signature": str(policy["signature"]),
            "policy": str(policy["policy"]),
            "x-oss-object-acl": str(policy.get("x_oss_object_acl", "private")),
            "x-oss-forbid-overwrite": str(
                policy.get("x_oss_forbid_overwrite", "true")
            ),
            "key": key,
            "success_action_status": "200",
            "x-oss-content-type": content_type,
        }

        async def disk(fn, *args):
            return await asyncio.to_thread(fn, *args)

        async def chunks():
            source = await disk(path.open, "rb")
            remaining = before.st_size
            try:
                while remaining > 0:
                    chunk = await disk(source.read, min(65536, remaining))
                    if not chunk:
                        raise ValueError("ASR original truncated during upload")
                    remaining -= len(chunk)
                    yield chunk
            finally:
                await disk(source.close)

        async with aclosing(chunks()) as stream:
            form = aiohttp.MultipartWriter("form-data")
            # OSS expects Content-Disposition first and bare text policy fields.
            for name, value in fields.items():
                part = aiohttp.payload.StringPayload(value)
                part.headers.pop(aiohttp.hdrs.CONTENT_TYPE)
                part.set_content_disposition("form-data", name=name)
                form.append_payload(part)

            file_part = _SizedAudioPayload(stream, before.st_size, content_type)
            file_part.headers.pop(aiohttp.hdrs.CONTENT_TYPE)
            file_part.set_content_disposition(
                "form-data", name="file", filename=path.name
            )
            file_part.headers[aiohttp.hdrs.CONTENT_TYPE] = content_type
            form.append_payload(file_part)
            async with session.post(
                host.geturl(),
                data=form,
                timeout=aiohttp.ClientTimeout(total=120),
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ValueError("ASR complete upload was rejected")
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ValueError("ASR original changed during upload")
        return "oss://" + fields["key"]

    async def get_segments(
        self,
        url,
        task_id=None,
        on_task=None,
        on_usage=None,
        provider_guard=None,
        *,
        on_submit=None,
        timeout: float | None = None,
    ):
        """Use the selected asynchronous model and preserve resumable task evidence.

        Args:
            url: Actual complete local file or explicit public/temporary resource.
            task_id: A previously acknowledged task, never implicitly recreated.
            on_task: Async callback invoked once a task_id is acknowledged.
            on_usage: Async callback invoked with provider usage metadata.
            provider_guard: Async current-owner/config/source check before submission.
            on_submit: Sync or async callback invoked just before a new transcription request.
            timeout: Optional outer wall-clock budget in seconds across upload,
                submission, polling, and transcript fetch.

        Returns:
            Complete sentence timing and original channel/speaker/word metadata.

        Raises:
            ValueError: Selected protocol, source, response or current authority fails.
            ASRSubmissionRejected: A recognized error confirms no task was created.
            ASRTaskExpired: The known task is explicitly terminal or no longer exists.
            TimeoutError: The acknowledged task remains pending; retain its identity.
        """
        budget = (
            float(timeout)
            if timeout is not None and float(timeout) > 0
            else self.pipeline_timeout
        )
        try:
            async with asyncio.timeout(budget):
                return await self._run_get_segments(
                    url,
                    task_id=task_id,
                    on_task=on_task,
                    on_usage=on_usage,
                    provider_guard=provider_guard,
                    on_submit=on_submit,
                    budget=budget,
                )
        except TimeoutError:
            raise TimeoutError("ASR pending; task retained for next read") from None

    async def _run_get_segments(
        self,
        url,
        *,
        task_id=None,
        on_task=None,
        on_usage=None,
        provider_guard=None,
        on_submit=None,
        budget: float = DEFAULT_STT_PIPELINE_TIMEOUT_SECONDS,
    ):
        session = await self._session_for_request()
        resuming = bool(task_id)
        if not task_id:
            if not str(url).startswith(("https://", "http://", "oss://")):
                url = await self._upload(session, Path(url))
            if provider_guard is not None and not await provider_guard(self):
                raise ValueError(
                    "ASR source or configured provider changed before submission"
                )
            payload = {
                "model": self.model_name,
                "input": {"file_urls": [url]},
                "parameters": copy.deepcopy(
                    self.provider_config.get("parameters") or {}
                ),
            }
            if on_submit is not None:
                submit_res = on_submit()
                if inspect.isawaitable(submit_res):
                    await submit_res
            output, usage = await self._request(
                session,
                "POST",
                _TRANSCRIPTION_PATH,
                return_usage=True,
                headers={
                    "X-DashScope-Async": "enable",
                    "X-DashScope-OssResourceResolve": "enable",
                },
                json=payload,
            )
            task_id = output.get("task_id")
            if (
                not isinstance(task_id, str)
                or not task_id
                or any(char in task_id for char in "/?#")
            ):
                raise ValueError(
                    "ASR submission returned no valid task acknowledgement"
                )
            if on_task is not None:
                await on_task(task_id)
            if on_usage is not None and usage is not None:
                await on_usage(usage)
        if (
            not isinstance(task_id, str)
            or not task_id
            or any(char in task_id for char in "/?#")
        ):
            raise ValueError("Invalid acknowledged ASR task identity")
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            output, usage = await self._request(
                session, "GET", "/tasks/" + task_id, return_usage=True
            )
            if on_usage is not None and usage is not None:
                await on_usage(usage)
            status = output.get("task_status")
            if status == "SUCCEEDED":
                results = output.get("results") or []
                if len(results) != 1 or results[0].get("subtask_status") != "SUCCEEDED":
                    raise ASRTaskExpired(
                        "ASR source did not produce a complete transcript"
                    )
                target = results[0]["transcription_url"]
                parsed = urlparse(target)
                if (
                    parsed.scheme != "https"
                    or parsed.username
                    or parsed.password
                    or not (parsed.hostname or "").endswith(".aliyuncs.com")
                    or parsed.port not in {None, 443}
                ):
                    raise ValueError("Unexpected ASR result origin")
                async with session.get(target, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError("ASR result unavailable")
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        raw.extend(chunk)
                        if len(raw) > 16 * 1024 * 1024:
                            raise ValueError("ASR result exceeds budget")
                    data = json.loads(raw)
                if not isinstance(data, dict) or not isinstance(
                    data.get("transcripts"), list
                ):
                    raise ValueError("ASR result has no complete transcript structure")
                rows = []
                for transcript in data.get("transcripts", []):
                    sentences = transcript.get("sentences") or []
                    if not sentences and isinstance(transcript.get("text"), str):
                        if transcript["text"].strip():
                            rows.append(
                                {
                                    "start": None,
                                    "end": None,
                                    "text": transcript["text"],
                                    "kind": "audio_transcript",
                                    "channel_id": transcript.get("channel_id"),
                                }
                            )
                    for sentence in sentences:
                        if sentence.get("text", "").strip():
                            rows.append(
                                {
                                    "start": sentence["begin_time"] / 1000,
                                    "end": sentence["end_time"] / 1000,
                                    "text": sentence["text"],
                                    "kind": "audio_transcript",
                                    "channel_id": transcript.get("channel_id"),
                                    **{
                                        key: copy.deepcopy(sentence[key])
                                        for key in (
                                            "speaker_id",
                                            "sentence_id",
                                            "words",
                                        )
                                        if key in sentence
                                    },
                                }
                            )
                return rows
            if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                raise ASRTaskExpired("ASR task failed; no transcript adopted")
            if resuming:
                break
            await asyncio.sleep(3)
        raise TimeoutError("ASR pending; task retained for next read")

    async def get_text(self, audio_url: str) -> str:
        if self.get_model().endswith("filetrans") or audio_url.startswith("https://"):
            return "\n".join(v["text"] for v in await self.get_segments(audio_url))
        async with MediaResolver(audio_url, media_type="audio").as_path() as local_path:
            raw = await asyncio.to_thread(Path(local_path).read_bytes)
            encoded = base64.b64encode(raw).decode("ascii")
            ext = Path(local_path).suffix.lstrip(".").lower() or "wav"
            session = await self._session_for_request()
            output = await self._request(
                session,
                "POST",
                "/services/aigc/multimodal-generation/generation",
                json={
                    "model": self.model_name,
                    "input": {
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_audio",
                                        "input_audio": {
                                            "data": encoded,
                                            "format": ext,
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                },
            )
            choices = output.get("choices") or []
            if not choices:
                return ""
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "\n".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ).strip()
            return ""
