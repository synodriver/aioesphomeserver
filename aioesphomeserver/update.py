from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlsplit

from aioesphomeapi.api_pb2 import (
    ListEntitiesUpdateResponse, UpdateCheckRequest, UpdateCheckResultRequest,
    UpdateCommandRequest, UpdateStateResponse,
)
from aioesphomeapi.model import UpdateCommand

from aioesphomeserver.state_entity import _StateEntity

__all__ = ["UpdateEntity"]


class UpdateEntity(_StateEntity):
    """Expose application-defined update checks and installs to the Native API."""

    DOMAIN = "update"

    def __init__(
        self, *args: Any, missing_state: bool = False,
        manifest_url: str = "", chip_family: str = "", want_summary: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if manifest_url or chip_family:
            url = urlsplit(manifest_url)
            if url.scheme not in ("http", "https") or not url.hostname or not chip_family:
                raise ValueError("update checks require an HTTP(S) manifest_url and chip_family")
        self.manifest_url = manifest_url
        self.chip_family = chip_family
        self.want_summary = want_summary
        self.firmware_url = ""
        self.missing_state = bool(missing_state)
        self.in_progress = False
        self.has_progress = False
        self.progress = 0.0
        self.current_version = ""
        self.latest_version = ""
        self.title = ""
        self.release_summary = ""
        self.release_url = ""

    async def build_list_entities_response(self) -> ListEntitiesUpdateResponse:
        return ListEntitiesUpdateResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            icon=self.icon,
            entity_category=self.entity_category,
            device_class=self.device_class or "",
            disabled_by_default=self.disabled_by_default,
            device_id=self.device_id,
        )

    async def build_state_response(self) -> UpdateStateResponse:
        return UpdateStateResponse(
            key=self.key,
            missing_state=self.missing_state,
            in_progress=self.in_progress,
            has_progress=self.has_progress,
            progress=self.progress,
            current_version=self.current_version,
            latest_version=self.latest_version,
            title=self.title,
            release_summary=self.release_summary,
            release_url=self.release_url,
            device_id=self.device_id,
        )

    async def get_state(self) -> bool:
        return self.missing_state

    async def publish_update(
        self, *, current_version: str | None = None, latest_version: str | None = None,
        title: str | None = None, release_summary: str | None = None,
        release_url: str | None = None,
    ) -> None:
        """Publish an idle state. Omitted fields are retained, empty strings clear them."""
        if current_version is not None:
            self.current_version = current_version
        if latest_version is not None:
            self.latest_version = latest_version
        if title is not None:
            self.title = title
        if release_summary is not None:
            self.release_summary = release_summary
        if release_url is not None:
            self.release_url = release_url
        self.missing_state = False
        self.in_progress = self.has_progress = False
        self.progress = 0.0
        await self._publish_state()

    async def publish_progress(self, progress: float | None = None) -> None:
        """Report installation progress in percent, or None for an unknown duration."""
        if progress is not None and not 0 <= progress <= 100:
            raise ValueError("progress must be between 0 and 100")
        self.missing_state = False
        self.in_progress = True
        self.has_progress = progress is not None
        self.progress = 0.0 if progress is None else float(progress)
        await self._publish_state()

    def request_update_check(self) -> None:
        """Start a delegated check. Results arrive asynchronously via state updates."""
        if not self.manifest_url or not self.chip_family:
            raise ValueError("configure manifest_url and chip_family first")
        if self.device is None:
            raise RuntimeError("entity is not attached to a device")
        self.device._get_native_api_server().request_update_check(self)

    def matches_update_check(self, request: UpdateCheckRequest) -> bool:
        """Ignore a pending result after switching update sources or starting an install."""
        return (
            not self.in_progress and self.manifest_url == request.manifest_url
            and self.chip_family == request.chip_family and self.key == request.key
            and self.device_id == request.device_id and self.want_summary == request.want_summary
        )

    async def apply_update_check(
        self, request: UpdateCheckRequest, reply: UpdateCheckResultRequest,
    ) -> None:
        # Client-provided metadata is for display only. An installer must verify
        # the manifest independently before choosing a firmware image.
        try:
            url = urljoin(request.manifest_url, reply.firmware_path) if reply.firmware_path else ""
            self.firmware_url = url if urlsplit(url).scheme in ("http", "https") else ""
        except ValueError:
            self.firmware_url = ""
        await self.publish_update(
            latest_version=reply.latest_version, title=reply.title,
            release_url=reply.release_url,
            release_summary=reply.release_summary if request.want_summary else "",
        )

    async def on_update_check_failed(self) -> None:
        """Override for a local fallback. By default retain the last known state."""
        await self._publish_state()

    async def on_check(self) -> None:
        """Override to query your own version source and call publish_update()."""
        if self.manifest_url:
            self.request_update_check()
            return
        await self._publish_state()

    async def on_install(self) -> None:
        """Override to install from a trusted application backend and publish the result."""
        await self._publish_state()

    async def on_command(self, value: int) -> None:
        if self.in_progress:
            await self._publish_state()
        elif value == UpdateCommand.CHECK:
            await self.on_check()
        elif value == UpdateCommand.INSTALL:
            try:
                await self.on_install()
            finally:
                # Never infer success from a returned, failed or cancelled hook.
                if self.in_progress:
                    await self.publish_update()
        else:
            await self._publish_state()

    def matches_command(self, message: UpdateCommandRequest) -> bool:
        return message.key == self.key and message.device_id == self.device_id

    async def handle(self, key: str, message: Any) -> None:
        if type(message) is UpdateCommandRequest and self.matches_command(message):
            await self.on_command(message.command)
